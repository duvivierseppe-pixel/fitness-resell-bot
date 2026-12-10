"""Vavato & Troostwijk Auctions (TBAuctions) public lot fetcher & detail enricher."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from typing import Any

from scraper import DEFAULT_HEADERS, Listing

logger = logging.getLogger(__name__)

# Unified TBAuctions search endpoint returns both Troostwijk & Vavato lots
TBAUCTIONS_SEARCH_URL = "https://www.troostwijkauctions.com/search"
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL
)

# Typical BE/NL auction buyer fees: ~18% buyer's premium + 21% VAT (~1.428x)
DEFAULT_AUCTION_FEE_MULTIPLIER = 1.42


def _parse_coords(coord_str: str | None) -> tuple[float | None, float | None]:
    """TBAuctions coordinates are formatted as 'longitude,latitude'."""
    if not coord_str or "," not in coord_str:
        return None, None
    try:
        lon_s, lat_s = coord_str.split(",", 1)
        return float(lat_s.strip()), float(lon_s.strip())
    except ValueError:
        return None, None


def _format_time_left(hours_left: float) -> str:
    if hours_left < 1.0:
        return f"Sluit over {max(1, int(round(hours_left * 60)))} min"
    if hours_left < 24.0:
        return f"Sluit over {hours_left:.0f} uur"
    days = int(hours_left // 24)
    rem_h = int(round(hours_left % 24))
    return f"Sluit over {days}d {rem_h}u"


def fetch_auction_lots(
    query: str,
    search_name: str,
    allowed_countries: tuple[str, ...] = ("be", "nl"),
    max_hours_until_close: float = 48.0,
    min_hours_until_close: float = 0.5,
    fee_multiplier: float = DEFAULT_AUCTION_FEE_MULTIPLIER,
    limit: int = 30,
    timeout_seconds: int = 20,
    request_delay_seconds: float = 1.0,
) -> list[Listing]:
    """Fetch closing-soon BE/NL lots from Troostwijk & Vavato (TBAuctions)."""
    params = {
        "searchTerm": query.strip(),
        "sort": "closingSoonest",
    }
    url = f"{TBAUCTIONS_SEARCH_URL}?{urllib.parse.urlencode(params)}"
    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    headers["Accept-Language"] = "nl-BE,nl;q=0.9,en;q=0.8"

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            page_html = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        logger.warning(
            "HTTP-fout %s bij veiling-zoekopdracht '%s': %s",
            exc.code,
            search_name,
            exc.reason,
        )
        return []
    except (urllib.error.URLError, TimeoutError) as exc:
        logger.warning("Netwerkfout bij veiling-zoekopdracht '%s': %s", search_name, exc)
        return []
    finally:
        if request_delay_seconds > 0:
            time.sleep(request_delay_seconds)

    match = _NEXT_DATA_RE.search(page_html)
    if not match:
        logger.warning("Geen __NEXT_DATA__ gevonden voor veiling '%s'", search_name)
        return []

    try:
        data = json.loads(match.group(1))
        lots = (data.get("props") or {}).get("pageProps", {}).get("lots") or []
    except (json.JSONDecodeError, AttributeError):
        return []

    now_ts = time.time()
    allowed_set = {c.lower() for c in allowed_countries}
    results: list[Listing] = []

    for lot in lots:
        if len(results) >= limit:
            break
        if not isinstance(lot, dict):
            continue
        if lot.get("biddingStatus") != "BIDDING_OPEN":
            continue

        loc = lot.get("location") or {}
        country_code = str(loc.get("countryCode") or "").lower()
        if allowed_set and country_code not in allowed_set:
            continue

        end_ts = lot.get("endDate")
        if not isinstance(end_ts, (int, float)):
            continue
        hours_left = (float(end_ts) - now_ts) / 3600.0
        if hours_left < min_hours_until_close or hours_left > max_hours_until_close:
            continue

        bid_info = lot.get("currentBidAmount") or {}
        cents = bid_info.get("cents")
        if not isinstance(cents, (int, float)) or cents <= 0:
            continue
        raw_bid_eur = round(float(cents) / 100.0, 2)
        all_in_eur = round(raw_bid_eur * fee_multiplier, 2)

        raw_platform = str(lot.get("platform") or "TROOSTWIJK").upper()
        platform_key = "vavato" if raw_platform == "VAVATO" else "troostwijk"
        slug = str(lot.get("urlSlug") or "").strip()
        lot_id = str(lot.get("displayId") or lot.get("id") or "").strip()
        title = str(lot.get("title") or "").strip()
        if not lot_id or not title or not slug:
            continue

        if platform_key == "vavato":
            lot_url = f"https://www.vavato.com/nl/l/{slug}"
        else:
            lot_url = f"https://www.troostwijkauctions.com/l/{slug}"

        img_url = str((lot.get("image") or {}).get("url") or "").strip() or None
        lat, lon = _parse_coords(loc.get("coordinates"))
        city = str(loc.get("city") or "Onbekend")
        country_name = "België" if country_code == "be" else ("Nederland" if country_code == "nl" else country_code.upper())
        bids_count = int(lot.get("bidsCount") or 0)

        results.append(
            Listing(
                platform=platform_key,
                item_id=lot_id,
                title=title,
                description=(
                    f"Veilingkavel ({raw_platform}) — Huidig bod: €{raw_bid_eur:g} "
                    f"(geschat all-in incl. opgeld & BTW: €{all_in_eur:g}). "
                    f"Aantal biedingen: {bids_count}. {_format_time_left(hours_left)}."
                ),
                price_eur=all_in_eur,
                price_type="AUCTION",
                city=city,
                country=country_name,
                distance_km=None,
                date_label=_format_time_left(hours_left),
                url=lot_url,
                image_url=img_url,
                seller_name=raw_platform.title(),
                is_commercial=False,
                is_reserved=False,
                condition="Veilingkavel",
                search_name=search_name,
                image_urls=(img_url,) if img_url else (),
                latitude=lat,
                longitude=lon,
                highest_bid_eur=raw_bid_eur,
                auction_bids_count=bids_count,
                auction_hours_left=round(hours_left, 1),
            )
        )

    logger.info("Veilingen (Vavato/Troostwijk) | '%s': %d kavels binnen %.0fu", search_name, len(results), max_hours_until_close)
    return results


def enrich_auction_lot(
    listing: Listing,
    timeout_seconds: int = 15,
    request_delay_seconds: float = 0.6,
) -> Listing:
    """Fetch full lot specifications & extra photos from a Vavato/Troostwijk lot page."""
    if listing.details_fetched or not listing.url:
        return listing

    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    req = urllib.request.Request(listing.url, headers=headers, method="GET")

    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            page_html = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        logger.debug("Kon veilingdetailpagina niet ophalen (%s): %s", listing.url, exc)
        return listing
    finally:
        if request_delay_seconds > 0:
            time.sleep(request_delay_seconds)

    match = _NEXT_DATA_RE.search(page_html)
    if not match:
        return replace(listing, details_fetched=True)

    try:
        data = json.loads(match.group(1))
        lot = (data.get("props") or {}).get("pageProps", {}).get("lot") or {}
    except (json.JSONDecodeError, AttributeError):
        return replace(listing, details_fetched=True)

    parts: list[str] = [listing.description]
    desc_obj = lot.get("description")
    if isinstance(desc_obj, dict):
        for k in ("description", "additionalInformation"):
            val = str(desc_obj.get(k) or "").strip()
            if val:
                parts.append(val)
    elif isinstance(desc_obj, str) and desc_obj.strip():
        parts.append(desc_obj.strip())

    # Extract structured specifications (brand, model, year, etc.)
    specs = lot.get("specifications") or lot.get("attributes") or []
    if isinstance(specs, list):
        spec_lines = []
        for s in specs[:15]:
            if isinstance(s, dict):
                k = str(s.get("name") or s.get("key") or "").strip()
                v = str(s.get("value") or "").strip()
                if k and v:
                    spec_lines.append(f"{k}: {v}")
        if spec_lines:
            parts.append(" | ".join(spec_lines))

    # Extract up to 3 photos
    images: list[str] = list(listing.image_urls)
    for img in lot.get("images") or []:
        if isinstance(img, dict) and img.get("url"):
            u = str(img["url"])
            if u not in images:
                images.append(u)
        if len(images) >= 3:
            break

    return replace(
        listing,
        description="\n".join(parts),
        image_urls=tuple(images[:3]),
        image_url=images[0] if images else listing.image_url,
        details_fetched=True,
    )
