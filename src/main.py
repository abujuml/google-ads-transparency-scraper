"""
Google Ads Transparency Center scraper — pure HTTP, no browser, no proxy.

Hits the same anonymous gRPC-web JSON endpoints the Transparency Center web app
uses (adstransparency.google.com/anji/_/rpc/...) and decodes creative content
offline (base64url -> gzip -> protobuf `overlay` param, or inline HTML snippet).
"""
import asyncio
import base64
import gzip
import json

import re
import time
import urllib.parse
from datetime import datetime, timezone

import requests
from apify import Actor

RPC_BASE = "https://adstransparency.google.com/anji/_/rpc/"
PAGE_SIZE = 40
MAX_PAGES = 250  # 10,000 creatives hard cap per advertiser
FORMAT_CODES = {"text": 1, "image": 2, "video": 3, "html5": 4}

# 2000 + ISO 3166-1 numeric country code
REGIONS = {
    "US": 2840, "GB": 2826, "CA": 2124, "AU": 2036, "DE": 2276, "FR": 2250,
    "ES": 2724, "IT": 2380, "NL": 2528, "SE": 2752, "PL": 2616, "BR": 2076,
    "MX": 2484, "IN": 2356, "JP": 2392, "KR": 2410, "SG": 2702, "AE": 2784,
    "IE": 2372, "CH": 2756, "AT": 2740, "BE": 2056, "DK": 2208, "NO": 2578,
    "FI": 2246, "PT": 2620, "GR": 2300, "CZ": 2203, "HU": 2348, "RO": 2642,
    "ZA": 2710, "NZ": 2554, "HK": 2344, "CN": 2156, "TW": 2158, "TH": 2764,
    "VN": 2704, "PH": 2608, "ID": 2360, "MY": 2458, "TR": 2792, "SA": 2682,
    "EG": 2818, "NG": 2566, "KE": 2404, "AR": 2032, "CL": 2152, "CO": 2170,
    "PE": 2604, "RU": 2643, "UA": 2804, "IL": 2376,
}

HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Origin": "https://adstransparency.google.com",
    "Referer": "https://adstransparency.google.com/",
    "Accept": "*/*",
}


# --------------------------------------------------------------------------- #
# RPC transport
# --------------------------------------------------------------------------- #
def _detect_sorry(resp) -> bool:
    """Google rate-limits with a 429 or a redirect to /sorry/ (requests follows it, so it
    arrives as a 200 whose final URL is the captcha page)."""
    if resp.status_code == 429:
        return True
    return resp.status_code in (200, 301, 302, 303, 307, 308) and "/sorry/" in str(getattr(resp, "url", ""))


def rpc(session: requests.Session, method: str, payload: dict) -> dict:
    body = "f.req=" + urllib.parse.quote(json.dumps(payload, separators=(",", ":")))
    last = ""
    for attempt in range(4):
        resp = session.post(RPC_BASE + method + "?authuser=0", data=body, headers=HEADERS, timeout=25)
        text = resp.text
        if resp.status_code == 200 and text.lstrip()[:1] == "{":
            return json.loads(text)
        # 4xx other than 429 = malformed payload, retrying won't help
        if 400 <= resp.status_code < 500 and resp.status_code != 429:
            raise RuntimeError(f"Google rejected the {method} payload (HTTP {resp.status_code}): {text[:200]}")
        # 429 / sorry-page / 5xx / transient -> exponential backoff, then raise
        last = f"HTTP {resp.status_code}, {len(text)} bytes" + (" (rate-limited)" if _detect_sorry(resp) else "")
        wait = 2 ** attempt * 3
        try:
            Actor.log.warning(f"{method} returned {last}; backing off {wait}s (attempt {attempt + 1}/4)")
        except Exception:  # noqa: BLE001 - outside Actor context (local tests)
            print(f"[rpc] {method} returned {last}; backing off {wait}s")
        time.sleep(wait)
    raise RuntimeError(f"Google returned a non-JSON response for {method} ({last}). Likely rate-limited; retry later.")


def make_session() -> requests.Session:
    """Plain direct connection. The Transparency Center RPCs are anonymous and open;
    no browser, cookies or proxy needed."""
    return requests.Session()


def resolve_advertisers(session: requests.Session, query: str, region: int | None) -> list[dict]:
    """SearchSuggestions -> [{id, name, country, adCountMin, adCountMax}]"""
    payload = {"1": query, "2": 10, "3": 10}
    data = rpc(session, "SearchService/SearchSuggestions", payload)
    out = []
    for item in data.get("1", []) or []:
        adv = item.get("1")
        if not adv or not adv.get("2"):
            continue
        rng = (adv.get("4") or {}).get("2") or {}
        out.append({
            "advertiserId": adv["2"],
            "advertiserName": adv.get("1"),
            "verificationCountry": adv.get("3"),
            "adCountMin": int(rng.get("1")) if rng.get("1") else None,
            "adCountMax": int(rng.get("2")) if rng.get("2") else None,
        })
    return out


# --------------------------------------------------------------------------- #
# Creative content decoding
#
# content.js preview URLs carry the whole ad in an `overlay=` (or `assets=`) param:
#   base64url -> gzip -> protobuf. The schema (reverse-engineered from live data):
#     top-level:  repeated field 9  { 1: key ("headline"/"description"/"visurl"/"additionalSearchAdData"),
#                                      2: { 1: value | nested } }
#     additionalSearchAdData.2.4:
#        4   repeated  sitelink        { 1: label }
#        31  repeated  store address   { 1: { 1: street, 2: city, 27: "0x..:0x.." place id } }
#        108 promotion                 { 1: label, 2: "Up to", 3: percent*1e6, 9: "Black Friday",
#                                        11: lang, 13/14: {1:y,2:m,3:d} start/end }
#        125 merchant ratings          { 1: { 3: ratings url, 5: domain, 20: count, 22/23: score... } }
#        131 brand / logo images       (nested message with embedded URLs)
# --------------------------------------------------------------------------- #
def _decode_blob(param: str) -> bytes:
    """overlay= / assets= params are '=' + base64url(gzip(protobuf))."""
    raw = urllib.parse.unquote(param)
    if raw.startswith("="):
        raw = raw[1:]
    return gzip.decompress(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


def _pb_read(buf: bytes, i: int):
    """Read one protobuf varint."""
    shift = 0
    val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7


def _pb_parse(buf: bytes) -> dict[int, list]:
    """Parse one protobuf message into {field_number: [values...]}. Length-delimited values are
    returned as bytes; the caller decides whether they're strings or nested messages."""
    out: dict[int, list] = {}
    i = 0
    n = len(buf)
    while i < n:
        try:
            tag, i = _pb_read(buf, i)
        except IndexError:
            break
        wire = tag & 7
        field = tag >> 3
        try:
            if wire == 0:
                val, i = _pb_read(buf, i)
                out.setdefault(field, []).append(val)
            elif wire == 2:
                ln, i = _pb_read(buf, i)
                if i + ln > n:
                    break
                out.setdefault(field, []).append(buf[i:i + ln])
                i += ln
            elif wire == 5:
                out.setdefault(field, []).append(buf[i:i + 4])
                i += 4
            elif wire == 1:
                out.setdefault(field, []).append(buf[i:i + 8])
                i += 8
            else:
                break
        except IndexError:
            break
    return out


def _is_text(b: bytes) -> bool:
    return len(b) > 0 and all(0x20 <= c < 0x7F or c in (0x09, 0x0A, 0x0D) for c in b)


def _str(v) -> str | None:
    if isinstance(v, bytes) and _is_text(v):
        return v.decode("utf-8", "replace")
    return None


def _msg(v) -> dict[int, list] | None:
    if isinstance(v, bytes) and not _is_text(v):
        try:
            return _pb_parse(v)
        except Exception:  # noqa: BLE001
            return None
    return None


_IMG_URL_RE = re.compile(rb"https?://[^\s\"'\x00-\x1f]+?(?:googleusercontent\.com|gstatic\.com|simgad)[^\s\"'\x00-\x1f]*")


def _collect_urls(node, acc: list[str]) -> None:
    """DFS for any embedded string that looks like a Google-hosted image URL.
    Nested messages may concatenate a length prefix + URL, so we regex over raw bytes."""
    if isinstance(node, dict):
        for vals in node.values():
            for v in vals:
                _collect_urls(v, acc)
    elif isinstance(node, bytes):
        if b"http" in node:
            for m in _IMG_URL_RE.finditer(node):
                acc.append(m.group(0).decode("utf-8", "replace"))


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _ymd(node: dict[int, list] | None) -> str | None:
    if not node:
        return None
    y = node.get(1, [None])[0]
    m = node.get(2, [None])[0]
    d = node.get(3, [None])[0]
    if isinstance(y, int) and isinstance(m, int) and isinstance(d, int):
        return f"{y:04d}-{m:02d}-{d:02d}"
    return None


def decode_overlay(param: str) -> dict:
    """Structurally decode the overlay protobuf into ad copy + assets."""
    root = _pb_parse(_decode_blob(param))
    out: dict = {}
    entries = []  # (key, nested-message)
    for raw in root.get(9, []):
        m = _msg(raw)
        if not m:
            continue
        key = _str(m.get(1, [b""])[0])
        entries.append((key, m))
    for key, m in entries:
        if key in ("headline", "description", "visurl"):
            # value is nested: field 2 { 1: "text" }; strip any leading protobuf length-prefix byte
            nested = _msg(m.get(2, [b""])[0])
            val = _str(nested.get(1, [b""])[0]) if nested else _str(m.get(2, [b""])[0])
            if val:
                val = re.sub(r"^[\x00-\x1f]+[0-9]?", "", val).strip()
            if val:
                out[{"headline": "headline", "description": "description", "visurl": "visibleUrl"}[key]] = val
        elif key == "additionalSearchAdData":
            data = _msg(m.get(2, [b""])[0])
            if not data:
                continue
            inner = _msg(data.get(4, [b""])[0]) if data.get(4) else None
            if not inner:
                continue
            # sitelinks: repeated field 4 { 1: label }
            links = []
            for raw_link in inner.get(4, []):
                lm = _msg(raw_link)
                label = _str(lm.get(1, [b""])[0]) if lm and lm.get(1) else _str(raw_link)
                if label and label.strip():
                    links.append(label.strip())
            if links:
                out["sitelinks"] = links
            # store addresses: repeated field 31 { 1: { 1: street, 2: city, 27: place id } }
            addresses = []
            for raw_addr in inner.get(31, []):
                a = _msg(raw_addr)
                a = _msg(a.get(1, [b""])[0]) if a and a.get(1) else a
                street = _str(a.get(1, [b""])[0]) if a and a.get(1) else None
                city = _str(a.get(2, [b""])[0]) if a and a.get(2) else None
                if street or city:
                    addresses.append(", ".join(x for x in (street, city) if x))
            if addresses:
                out["storeAddresses"] = addresses
            # promotion: field 108 { 1: label, 2: "Up to", 3: percent*1e6, 9: "Black Friday", 13/14: dates }
            if inner.get(108):
                promo = _msg(inner[108][0])
                if promo:
                    label = _str(promo.get(1, [b""])[0])
                    up_to = _str(promo.get(2, [b""])[0])
                    percent = promo.get(3, [0])[0]
                    event = _str(promo.get(9, [b""])[0])
                    parts = [x for x in (label, up_to, f"{percent / 1e6:.0f}%" if isinstance(percent, int) and percent else None, event) if x]
                    if parts:
                        out["promotion"] = " ".join(parts)
                    start, end = _ymd(_msg(promo.get(13, [b""])[0])), _ymd(_msg(promo.get(14, [b""])[0]))
                    if start or end:
                        out["promotionDates"] = {"start": start, "end": end}
            # merchant rating: field 125 { 1: { 3: ratings url, 5: domain, 20: review count, 22: rating*10 } }
            if inner.get(125):
                mr = _msg(inner[125][0])
                mr = _msg(mr.get(1, [b""])[0]) if mr and mr.get(1) else None
                if mr:
                    count = mr.get(20, [None])[0]
                    score = mr.get(22, [None])[0]
                    out["merchantRating"] = {
                        "domain": _str(mr.get(5, [b""])[0]),
                        "rating": (score / 10) if isinstance(score, int) else None,
                        "reviewCount": count if isinstance(count, int) else None,
                        "url": _str(mr.get(3, [b""])[0]),
                    }
    # images: DFS for googleusercontent/gstatic/simgad URLs anywhere in the tree
    urls: list[str] = []
    _collect_urls(root, urls)
    if urls:
        out["images"] = list(dict.fromkeys(urls))
    return out


def parse_content_js_url(url: str) -> dict:
    """Extract ad copy + assets from a content.js preview URL without fetching it."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    out = {
        "creativeIdNumeric": qs.get("creativeId", [None])[0],
        "adGroupId": qs.get("adGroupId", [None])[0],
        "accountId": qs.get("obfuscatedCustomerId", [None])[0],
    }
    decoded_any = False
    for key in ("overlay", "assets"):
        param = qs.get(key, [None])[0]
        if not param:
            continue
        try:
            decoded = decode_overlay(param)
        except Exception as e:  # noqa: BLE001
            out["decodeError"] = f"{key}: {str(e)[:100]}"
            continue
        if decoded:
            out.update(decoded)
            decoded_any = True
            break
    if not decoded_any and "decodeError" not in out:
        # assets-only (image ads): nothing text-like inside, but not an error
        pass
    return out


_IMG_RE = re.compile(r'<img[^>]+src="([^"]+)"', re.I)
_VIDEO_RE = re.compile(r'(https?://[^"\'\s]*(?:youtube\.com/[^"\'\s]*|\.mp4[^"\'\s]*))', re.I)
_DIM_RE = re.compile(r'(?:height|width)="(\d+)"', re.I)


def parse_html_snippet(html: str) -> dict:
    out = {}
    imgs = _IMG_RE.findall(html)
    if imgs:
        out["images"] = [i for i in imgs if i.startswith("http")]
        out["imageHtml"] = html
    vids = _VIDEO_RE.findall(html)
    if vids:
        out["videos"] = list(dict.fromkeys(vids))
    dims = _DIM_RE.findall(html)
    if len(dims) == 2:
        out["height"], out["width"] = dims
    return out


FORMAT_NAMES = {1: "text", 2: "image", 3: "video", 4: "html5"}


def _ts(node) -> str | None:
    try:
        return datetime.fromtimestamp(int(node["1"]), tz=timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError):
        return None


def parse_creative(item: dict, region_code: str | None) -> dict:
    advertiser_id, creative_id = item.get("1"), item.get("2")
    fmt = item.get("4")
    row = {
        "creativeId": creative_id,
        "advertiserId": advertiser_id,
        "advertiserName": item.get("12"),
        "advertiserDomain": item.get("14"),
        "format": FORMAT_NAMES.get(fmt, str(fmt)),
        "firstShown": _ts(item.get("6")),
        "lastShown": _ts(item.get("7")),
        "region": region_code,
        "transparencyUrl": f"https://adstransparency.google.com/advertiser/{advertiser_id}/creative/{creative_id}?region=anywhere",
    }
    content = item.get("3") or {}
    # Shape A: content.js preview URL (text / shopping / responsive display)
    url = (content.get("1") or {}).get("4")
    if url:
        parsed = parse_content_js_url(url)
        parsed.pop("previewUrl", None)  # internal; adds bulk, no value to the user
        row.update(parsed)
    # Shape B: inline HTML snippet (image / banner / video)
    snippet = (content.get("3") or {}).get("2")
    if snippet:
        parsed = parse_html_snippet(snippet)
        parsed.pop("imageHtml", None)
        row.update(parsed)
    # destination URL if present
    dest = (content.get("1") or {}).get("1") or (content.get("1") or {}).get("2")
    if isinstance(dest, str) and dest.startswith("http"):
        row["destinationUrl"] = dest
    return row


# --------------------------------------------------------------------------- #
# Main crawl
# --------------------------------------------------------------------------- #
def _looks_like_domain(q: str) -> bool:
    q = q.strip().lower()
    q = re.sub(r"^https?://(www\.)?", "", q).split("/")[0]
    return bool(re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", q))


def normalize_domain(q: str) -> str:
    q = q.strip().lower()
    q = re.sub(r"^https?://(www\.)?", "", q)
    return q.split("/")[0]


async def main() -> None:
    async with Actor:
        inp = await Actor.get_input() or {}
        query = (inp.get("searchQuery") or "").strip()
        if not query:
            # also accept startUrls (list of strings or {url}) for consistency with other actors
            su = inp.get("startUrls")
            if isinstance(su, list) and su:
                first = su[0]
                query = (first.get("url") if isinstance(first, dict) else str(first)).strip()
        if not query:
            raise ValueError("Provide `searchQuery` (advertiser domain, brand name, AR... advertiser ID, or Transparency Center URL).")

        region_in = (inp.get("country") or inp.get("region") or "US").upper()
        region_id = REGIONS.get(region_in) or (int(region_in) if region_in.isdigit() else None)
        region_code = region_in if region_in in REGIONS else "ANY"

        fmt_in = (inp.get("adFormat") or "all").lower()
        fmt_code = FORMAT_CODES.get(fmt_in)

        max_results = int(inp.get("maxResults") or 200)
        max_results = max(1, min(max_results, 10000))
        debug_raw = bool(inp.get("debugRaw", False))
        resolve_all = bool(inp.get("allAdvertisers", False))

        session = make_session()

        # 1) Resolve advertiser(s)
        #    - Transparency Center URL or bare AR... ID  -> use directly
        #    - domain                                      -> query creatives BY DOMAIN (most reliable),
        #                                                   advertiser IDs come back on each creative
        #    - brand name                                  -> SearchSuggestions, pick largest (or all)
        m = re.search(r"adstransparency\.google\.com/advertiser/(AR\d+)", query)
        if m or (query.startswith("AR") and query[2:].isdigit()):
            advertisers = [{"advertiserId": m.group(1) if m else query, "advertiserName": None}]
        elif _looks_like_domain(query):
            advertisers = [{"advertiserId": None, "domain": normalize_domain(query), "advertiserName": None}]
        else:
            advertisers = resolve_advertisers(session, query, region_id)
            if not advertisers:
                raise RuntimeError(f"No advertisers found for '{query}'. Try the website domain (e.g. nike.com) instead.")
            if not resolve_all:
                advertisers = [max(advertisers, key=lambda a: a["adCountMax"] or 0)]

        Actor.log.info(f"Resolved {len(advertisers)} advertiser(s): {[a.get('advertiserId') or a.get('domain') for a in advertisers][:5]} region={region_code} format={fmt_in} max={max_results}")

        # 2) Page creatives for each advertiser
        pushed = 0
        pages = 0
        for adv in advertisers:
            if pushed >= max_results:
                break
            req_query: dict = {"8": [region_id]} if region_id else {}
            if adv.get("advertiserId"):
                # advertiser ID goes in top-level field 1 of the query, not inside 12
                req_query["1"] = adv["advertiserId"]
            else:
                req_query["12"] = {"1": adv.get("domain") or query, "2": True}
            if fmt_code:
                req_query["4"] = fmt_code
            token = None
            for _ in range(MAX_PAGES):
                req = {"2": min(PAGE_SIZE, max_results - pushed), "3": req_query, "7": {"1": 1}}
                if token:
                    req["4"] = token
                res = rpc(session, "SearchService/SearchCreatives", req)
                items = res.get("1") or []
                if not items:
                    break
                rows = []
                for it in items:
                    row = parse_creative(it, region_code)
                    if adv.get("advertiserName") and not row["advertiserName"]:
                        row["advertiserName"] = adv["advertiserName"]
                    if debug_raw:
                        row["_raw"] = it
                    rows.append(row)
                await Actor.push_data(rows)
                pushed += len(rows)
                pages += 1
                Actor.log.info(f"Page {pages}: +{len(rows)} creatives (total {pushed})")
                token = res.get("2")
                if not token or pushed >= max_results:
                    break
                time.sleep(1.0)  # polite; Google rate-limits per IP with a /sorry/ captcha

        await Actor.set_value("STATS", {
            "advertisers": len(advertisers),
            "creatives": pushed,
            "pages": pages,
            "region": region_code,
            "format": fmt_in,
        })
        Actor.log.info(f"Done: {pushed} creatives from {pages} pages")


if __name__ == "__main__":
    asyncio.run(main())
