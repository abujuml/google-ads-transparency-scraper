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
import os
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
    """Google rate-limits with a 302 to /sorry/ or a 429 captcha page."""
    if resp.status_code == 429:
        return True
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = resp.headers.get("Location", "")
        return "/sorry/" in loc or "google.com/sorry" in loc
    if resp.status_code == 200:
        return "/sorry/" in resp.url
    return False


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


def make_session(use_proxy: bool) -> requests.Session:
    """Direct connection by default. On the Apify platform, optionally route through
    Apify's datacenter proxy pool so each run gets a different egress IP."""
    s = requests.Session()
    if use_proxy:
        try:
            password = os.environ.get("APIFY_PROXY_PASSWORD")
            if password:
                s.proxies = {"http": f"http://auto:{password}@proxy.apify.com:8000", "https": f"http://auto:{password}@proxy.apify.com:8000"}
                Actor.log.info("Routing via Apify datacenter proxy pool")
        except Exception as e:  # noqa: BLE001
            Actor.log.warning(f"Proxy setup failed, using direct: {e}")
    return s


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


def _pb_strings(buf: bytes) -> list[str]:
    """Walk protobuf wire format and return every length-delimited string, in order,
    recursing into nested messages (heuristic: try to parse as message, fall back to string)."""
    out: list[str] = []
    i = 0
    n = len(buf)
    while i < n:
        try:
            tag, i = _pb_read(buf, i)
        except IndexError:
            break
        wire = tag & 7
        if wire == 0:  # varint
            try:
                _, i = _pb_read(buf, i)
            except IndexError:
                break
        elif wire == 2:  # length-delimited
            try:
                ln, i = _pb_read(buf, i)
            except IndexError:
                break
            if i + ln > n:
                break
            chunk = buf[i:i + ln]
            i += ln
            if ln == 0:
                continue
            # heuristic: printable → string; else recurse as nested message
            if all(0x20 <= c < 0x7F or c in (0x09, 0x0A, 0x0D) for c in chunk):
                out.append(chunk.decode("utf-8", "replace"))
            else:
                out.extend(_pb_strings(chunk))
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            break  # unknown wire type; bail
    return out


def _decode_overlay(param: str) -> list[str]:
    return _pb_strings(_decode_blob(param))


# protobuf-adjacent keys whose NEXT string is the value
_OVERLAY_KEYS = {
    "headline": "headline",
    "description": "description",
    "visurl": "visibleUrl",
}


def _is_sitelink(s: str) -> bool:
    """Sitelink labels: 3-35 chars, starts with a letter, no URL / newline / brand-mark cruft."""
    if not (3 <= len(s) <= 35):
        return False
    if s.startswith(("http", "=", "\n")) or "\n" in s or _OVERLAY_KEYS.get(s):
        return False
    if s.upper() == s or not re.match(r"^[A-Z0-9]", s):  # ALL-CAPS fragments like 'XXX' aren't labels
        return False
    return True


def parse_content_js_url(url: str) -> dict:
    """Extract ad copy + assets from a content.js preview URL without fetching it."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    out = {
        "creativeIdNumeric": qs.get("creativeId", [None])[0],
        "adGroupId": qs.get("adGroupId", [None])[0],
        "accountId": qs.get("obfuscatedCustomerId", [None])[0],
        "previewUrl": url,
    }
    strings: list[str] = []
    for key in ("overlay", "assets"):
        param = qs.get(key, [None])[0]
        if not param:
            continue
        try:
            strings = _decode_overlay(param)
            if strings:
                break
        except Exception as e:  # noqa: BLE001
            out["decodeError"] = f"{key}: {str(e)[:100]}"
    if not strings:
        # strip the heavy fields — nothing decoded, no reason to ship the URL
        out.pop("previewUrl", None)
        return out
    # pair known keys with following string (strip any protobuf length-prefix bytes: "\n0", "\x0al", etc.)
    def clean(s: str) -> str:
        return re.sub(r"^[\x00-\x1f]+[0-9A-Za-z]?", "", s).strip()

    for i, s in enumerate(strings):
        key = _OVERLAY_KEYS.get(s)
        if key and i + 1 < len(strings) and not _OVERLAY_KEYS.get(strings[i + 1]):
            out[key] = clean(strings[i + 1])
    # "additionalSearchAdData" block: business name, then optional store addresses (local ads),
    # then callouts / sitelinks
    if "additionalSearchAdData" in strings:
        idx = strings.index("additionalSearchAdData")
        tail = [clean(x) for x in strings[idx + 1:]]
        # local ads carry "Street" / "Town" / "0x...:0x..." triples; the business name sits just before
        addresses = []
        for j in range(len(tail) - 2):
            if tail[j + 2].startswith("0x") and not tail[j].startswith("http"):
                addresses.append(f"{tail[j]}, {tail[j + 1]}")
        if addresses:
            out["storeAddresses"] = addresses
        # sitelinks: link-like labels (skip address parts and the 0x IDs)
        skip = set()
        for j in range(len(tail) - 2):
            if tail[j + 2].startswith("0x"):
                skip.update(tail[j:j + 3])
        links = [x for x in tail if _is_sitelink(x) and x not in skip]
        if links:
            out["sitelinks"] = links
    # images / logos — nested-message strings may carry a 1-2 byte length prefix before the URL
    images = []
    for s in strings:
        m = re.search(r"https?://[^\s\"']+?(?:googleusercontent|gstatic)[^\s\"']*", s)
        if m:
            images.append(m.group(0))
    if images:
        out["images"] = list(dict.fromkeys(images))
    # anything after the images block that looks like a display/destination URL
    for s in strings:
        if s.startswith("http") and "google.com/shopping/ratings" not in s and "googleusercontent" not in s and "gstatic" not in s:
            out.setdefault("destinationUrl", s)
            break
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
        use_proxy = bool(inp.get("useProxy", False))

        session = make_session(use_proxy)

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
