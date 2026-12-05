"""
Offline parser tests against fixture data captured from the live API.
Run:  python -m pytest tests/ -q   (or: python tests/test_parser.py)
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.main import (  # noqa: E402
    parse_creative,
    parse_content_js_url,
    parse_html_snippet,
    decode_overlay,
)

HERE = os.path.dirname(__file__)


def load(name):
    with open(os.path.join(HERE, name)) as f:
        return json.load(f)


def test_fixture_page_parses_every_creative():
    page = load("fixture_nike_gb_page1.json")
    items = page["1"]
    assert len(items) == 4
    rows = [parse_creative(it, "GB") for it in items]
    assert all(r["creativeId"].startswith("CR") for r in rows)
    assert all(r["advertiserId"].startswith("AR") for r in rows)
    assert all(r["firstShown"] and r["firstShown"].startswith("20") for r in rows)
    assert {r["format"] for r in rows} <= {"text", "image", "video", "html5"}
    # every row should have at least SOME creative content
    with_content = [r for r in rows if r.get("headline") or r.get("images") or r.get("videos")]
    assert len(with_content) >= 3, f"only {len(with_content)}/4 rows have content"


def test_overlay_decode_extracts_copy_and_images():
    page = load("fixture_nike_gb_page1.json")
    # find a creative whose URL has an overlay param
    for it in page["1"]:
        url = (it.get("3", {}).get("1") or {}).get("4", "")
        if "overlay=" in url:
            parsed = parse_content_js_url(url)
            assert parsed.get("headline"), "headline missing from overlay decode"
            assert not parsed["headline"].startswith("\n"), "length-prefix not stripped from headline"
            assert parsed.get("description"), "description missing from overlay decode"
            assert parsed.get("images"), "images missing from overlay decode"
            assert parsed.get("creativeIdNumeric")
            return
    raise AssertionError("no overlay creative in fixture")


def test_assets_decode_extracts_copy():
    """assets= blobs are a different (image-ad) schema with no printable copy; the decode must not
    crash and must not set decodeError."""
    page = load("fixture_nike_gb_page1.json")
    for it in page["1"]:
        url = (it.get("3", {}).get("1") or {}).get("4", "")
        if "assets=" in url and "overlay=" not in url:
            parsed = parse_content_js_url(url)
            assert "decodeError" not in parsed, parsed.get("decodeError")
            assert parsed.get("creativeIdNumeric")
            assert "previewUrl" not in parsed, "previewUrl must be dropped when nothing decoded"
            return
    print("no assets-only creative in fixture")


def test_html_snippet_extracts_image():
    page = load("fixture_nike_gb_page1.json")
    for it in page["1"]:
        snippet = (it.get("3", {}).get("3") or {}).get("2")
        if snippet and "<img" in snippet:
            parsed = parse_html_snippet(snippet)
            assert parsed["images"][0].startswith("https://tpc.googlesyndication.com")
            return
    raise AssertionError("no <img> snippet in fixture")


def test_transparency_url_built():
    row = parse_creative(load("fixture_nike_gb_page1.json")["1"][0], "GB")
    assert row["transparencyUrl"].startswith("https://adstransparency.google.com/advertiser/AR")
    assert "/creative/CR" in row["transparencyUrl"]
    assert row["region"] == "GB"
    assert "previewUrl" not in row, "previewUrl must not ship in output"
    assert "imageHtml" not in row, "imageHtml must not ship in output"


def test_live_fixture_local_ads_and_videos():
    """Against a raw 40-row page captured from the live API: local ads expose store addresses,
    text ads expose clean headlines/descriptions/sitelinks."""
    path = os.path.join(HERE, "fixture_nike_gb_raw40.json")
    if not os.path.exists(path):
        print("raw fixture not present; skipping")
        return
    page = load("fixture_nike_gb_raw40.json")
    rows = [parse_creative(it, "GB") for it in page["1"]]
    assert len(rows) == 40
    assert sum(1 for r in rows if r.get("headline")) >= 4
    assert any(r.get("storeAddresses") for r in rows), "no store addresses extracted"
    assert any(r.get("sitelinks") for r in rows), "no sitelinks extracted"
    assert all(not r["headline"].startswith("\n") for r in rows if r.get("headline"))
    assert all("previewUrl" not in r and "imageHtml" not in r for r in rows)


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS  {name}")
            except AssertionError as e:
                fails += 1
                print(f"FAIL  {name}: {e}")
            except Exception as e:  # noqa: BLE001
                fails += 1
                print(f"ERROR {name}: {type(e).__name__}: {e}")
    sys.exit(1 if fails else 0)
