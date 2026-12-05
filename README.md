# Google Ads Transparency Scraper - Ad Library & Creatives

Scrape [Google's Ads Transparency Center](https://adstransparency.google.com) for any advertiser. Search by website domain, brand name or advertiser ID and get every ad creative as structured JSON: headline, description, images, video links, display URL, sitelinks, format, first/last shown dates and region.

Pure HTTP against the same anonymous JSON endpoints the Transparency Center web app uses. **No browser, no proxy, no captcha solving** - fast and cheap.

## Input

| Field | Type | Default | Description |
|---|---|---|---|
| `searchQuery` | string | `nike.com` | Advertiser website domain (e.g. `nike.com`), brand name (e.g. `Nike`), advertiser ID (`AR16735076323512287233`), or a Transparency Center URL |
| `country` | string | `US` | Two-letter country code (`US`, `GB`, `DE`, `FR`, `AU`, `JP`, `IN`, ...) or a numeric region ID |
| `adFormat` | select | `all` | `all` / `text` / `image` / `video` |
| `maxResults` | integer | `200` | Max creatives to return (1-10,000). 40 per page |
| `allAdvertisers` | boolean | `false` | When searching by brand name, scrape every matching advertiser instead of just the largest |
| `useProxy` | boolean | `false` | Route through Apify's datacenter proxy pool. Turn on if runs get rate-limited |

### Example input

```json
{
  "searchQuery": "nike.com",
  "country": "GB",
  "adFormat": "all",
  "maxResults": 200
}
```

## Output

One row per ad creative:

```json
{
  "creativeId": "CR10832993683381420033",
  "advertiserId": "AR18378488041124659201",
  "advertiserName": "Nike Retail BV",
  "advertiserDomain": "nike.com",
  "format": "text",
  "headline": "The Official Nike Site",
  "description": "Become An Icon Both On & Off Court With The Nike Basketball Collection...",
  "visibleUrl": "nike.com/Basketball/Shoes",
  "sitelinks": ["New Releases", "Unlock Nike Exclusives", "Shop At Nike.com", "Shop Jordan Luka"],
  "images": ["https://lh3.googleusercontent.com/Z51xbSRs...=w1024-h500"],
  "firstShown": "2025-09-19T13:31:40+00:00",
  "lastShown": "2026-12-05T10:32:12+00:00",
  "region": "GB",
  "transparencyUrl": "https://adstransparency.google.com/advertiser/AR18378488041124659201/creative/CR10832993683381420033?region=anywhere"
}
```

Image ads return `images` (from the `tpc.googlesyndication.com` snippet) plus `width`/`height`. Video ads return `videos`.

## Use cases

- **Competitor ad intelligence** - see every ad a competitor is running, with creative variations
- **Creative inspiration** - browse high-volume ad copy and images in your vertical
- **Compliance / brand monitoring** - schedule runs and diff outputs to catch new or changed creatives
- **Market research** - aggregate ad activity across a category

## Notes

- Searching by **domain** is most reliable and returns ads from every legal entity that advertises it (e.g. `nike.com` returns Nike Retail BV, Initiative Media, Nike Global Trading).
- Google rate-limits per IP with a captcha page. The actor backs off automatically; keep `maxResults` reasonable for very large advertisers.
- Image-ad `assets` blobs are binary and carry no text; the image URL is in the snippet, not the blob.

## Pricing

Pay per event: $0.0015 per result + $0.01 actor start. A 200-ad run costs ~$0.31.

## Links

- [Google Ads Transparency Center](https://adstransparency.google.com)
- [Apify Actor page](https://apify.com/sync-network/google-ads-transparency-scraper)
