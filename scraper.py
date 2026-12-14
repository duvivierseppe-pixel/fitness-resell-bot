"""Scrapers for Marktplaats.nl and 2dehands.be public search endpoints."""

from __future__ import annotations

import html
import json
import logging
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

PLATFORM_CONFIG: dict[str, dict[str, str]] = {
    "marktplaats": {
        "name": "Marktplaats",
        "base_url": "https://www.marktplaats.nl",
        "api_url": "https://www.marktplaats.nl/lrp/api/search",
    },
    "2dehands": {
        "name": "2dehands",
        "base_url": "https://www.2dehands.be",
        "api_url": "https://www.2dehands.be/lrp/api/search",
    },
    "vavato": {
        "name": "Vavato Veiling",
        "base_url": "https://www.vavato.com",
        "api_url": "https://www.troostwijkauctions.com/search",
    },
    "troostwijk": {
        "name": "Troostwijk Veiling",
        "base_url": "https://www.troostwijkauctions.com",
        "api_url": "https://www.troostwijkauctions.com/search",
    },
    "tweakers": {
        "name": "Tweakers V&A",
        "base_url": "https://tweakers.net",
        "api_url": "https://tweakers.net/feeds/va/aanbod.xml",
    },
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
}


@dataclass(frozen=True)
class Listing:
    """Normalized representation of a Marktplaats or 2dehands listing."""

    platform: str
    item_id: str
    title: str
    description: str
    price_eur: float | None
    price_type: str
    city: str
    country: str
    distance_km: float | None
    date_label: str
    url: str
    image_url: str | None
    seller_name: str
    is_commercial: bool
    is_reserved: bool
    condition: str | None
    search_name: str
    seller_id: str = ""
    image_urls: tuple[str, ...] = ()
    latitude: float | None = None
    longitude: float | None = None
    distance_from_home_km: float | None = None
    is_local: bool = False
    previous_price_eur: float | None = None
    highest_bid_eur: float | None = None
    min_bid_eur: float | None = None
    auction_bids_count: int | None = None
    auction_hours_left: float | None = None
    view_count: int | None = None
    favorited_count: int | None = None
    details_fetched: bool = False

    @property
    def unique_key(self) -> str:
        return f"{self.platform}:{self.item_id}"


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute straight-line distance in kilometers between two WGS84 coordinates."""
    r = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return round(2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a)), 1)


def _extract_condition(raw: dict[str, Any]) -> str | None:
    for attr in raw.get("attributes") or []:
        if attr.get("key") == "condition" and attr.get("value"):
            return str(attr["value"])
    return None


def _extract_image_urls(raw: dict[str, Any], max_images: int = 3) -> tuple[str, ...]:
    urls: list[str] = []
    for pic in raw.get("pictures") or []:
        if not isinstance(pic, dict):
            continue
        for key in ("largeUrl", "mediumUrl", "extraExtraLargeUrl", "url"):
            val = pic.get(key)
            if val:
                u = str(val)
                if u.startswith("//"):
                    u = f"https:{u}"
                if u not in urls:
                    urls.append(u)
                break
        if len(urls) >= max_images:
            return tuple(urls)

    for raw_url in raw.get("imageUrls") or []:
        u = str(raw_url)
        if u.startswith("//"):
            u = f"https:{u}"
        if u and u not in urls:
            urls.append(u)
        if len(urls) >= max_images:
            break
    return tuple(urls)


def _parse_listing(platform: str, raw: dict[str, Any], search_name: str) -> Listing | None:
    item_id = str(raw.get("itemId") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not item_id or not title:
        return None

    base_url = PLATFORM_CONFIG[platform]["base_url"]
    vip_url = str(raw.get("vipUrl") or "").strip()
    if vip_url.startswith("http://") or vip_url.startswith("https://"):
        full_url = vip_url
    elif vip_url.startswith("/"):
        full_url = f"{base_url}{vip_url}"
    else:
        full_url = f"{base_url}/a/{item_id}"

    price_info = raw.get("priceInfo") or {}
    price_type = str(price_info.get("priceType") or "UNKNOWN").upper()
    price_cents = price_info.get("priceCents")

    if price_type == "FREE":
        price_eur: float | None = 0.0
    elif isinstance(price_cents, (int, float)) and price_cents >= 0:
        # Some bidding/NOTK listings report 0 cents when no price is set
        if price_cents == 0 and price_type in {"BID", "FAST_BID", "SEE_DESCRIPTION", "NOTK", "RESERVED"}:
            price_eur = None
        else:
            price_eur = round(float(price_cents) / 100.0, 2)
    else:
        price_eur = None

    location = raw.get("location") or {}
    city = str(location.get("cityName") or "Onbekend")
    country = str(location.get("countryName") or "")
    raw_dist = location.get("distanceMeters")
    if isinstance(raw_dist, (int, float)) and raw_dist >= 0:
        distance_km: float | None = round(float(raw_dist) / 1000.0, 1)
    else:
        distance_km = None

    raw_lat = location.get("latitude")
    raw_lon = location.get("longitude")
    latitude = float(raw_lat) if isinstance(raw_lat, (int, float)) else None
    longitude = float(raw_lon) if isinstance(raw_lon, (int, float)) else None

    seller_info = raw.get("sellerInformation") or {}
    seller_name = str(seller_info.get("sellerName") or "Onbekend")
    seller_id = str(seller_info.get("sellerId") or "").strip()
    is_commercial = bool(
        item_id.lower().startswith("a")
        or seller_info.get("showWebsiteUrl")
        or raw.get("priorityProduct") == "ADMARKT"
    )

    description = str(
        raw.get("categorySpecificDescription") or raw.get("description") or ""
    ).strip()

    image_urls = _extract_image_urls(raw, max_images=5)

    return Listing(
        platform=platform,
        item_id=item_id,
        title=title,
        description=description,
        price_eur=price_eur,
        price_type=price_type,
        city=city,
        country=country,
        distance_km=distance_km,
        date_label=str(raw.get("date") or ""),
        url=full_url,
        image_url=image_urls[0] if image_urls else None,
        seller_name=seller_name,
        is_commercial=is_commercial,
        is_reserved=bool(raw.get("reserved")),
        condition=_extract_condition(raw),
        search_name=search_name,
        seller_id=seller_id,
        image_urls=image_urls,
        latitude=latitude,
        longitude=longitude,
    )


def fetch_listings(
    platform: str,
    query: str,
    search_name: str,
    limit: int = 30,
    postcode: str | None = None,
    distance_km: int | None = None,
    category_id: int | None = None,
    free_only: bool = False,
    timeout_seconds: int = 20,
    request_delay_seconds: float = 1.5,
) -> list[Listing]:
    """Fetch recent listings from Marktplaats or 2dehands for a single query."""
    if platform not in PLATFORM_CONFIG:
        raise ValueError(f"Onbekend platform: {platform!r}")

    params: dict[str, str] = {
        "limit": str(min(max(limit, 1), 100)),
        "offset": "0",
        "sortBy": "DATE",
        "sortOrder": "DECREASING",
    }
    if query.strip():
        params["query"] = query.strip()
    if postcode:
        params["postcode"] = postcode.replace(" ", "").upper()
        if distance_km and distance_km > 0:
            params["distanceMeters"] = str(int(distance_km * 1000))
    if category_id is not None:
        params["l1CategoryId"] = str(category_id)
    if free_only:
        params["attributeRanges[]"] = "PriceCents:0:1"

    url = f"{PLATFORM_CONFIG[platform]['api_url']}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers=DEFAULT_HEADERS, method="GET")

    logger.debug("Ophalen van %s (%s): %s", platform, search_name, url)

    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            payload = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        logger.warning(
            "HTTP-fout %s bij %s voor zoekopdracht '%s': %s",
            exc.code,
            platform,
            search_name,
            exc.reason,
        )
        if exc.code in (403, 429):
            time.sleep(5.0)
        return []
    except (urllib.error.URLError, TimeoutError) as exc:
        logger.warning(
            "Netwerkfout bij %s voor zoekopdracht '%s': %s",
            platform,
            search_name,
            exc,
        )
        return []
    finally:
        if request_delay_seconds > 0:
            time.sleep(request_delay_seconds)

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        logger.warning("Ongeldige JSON van %s voor '%s': %s", platform, search_name, exc)
        return []

    listings: list[Listing] = []
    for raw in data.get("listings") or []:
        parsed = _parse_listing(platform, raw, search_name)
        if parsed is not None:
            listings.append(parsed)

    logger.info(
        "%s | '%s': %d advertenties opgehaald",
        PLATFORM_CONFIG[platform]["name"],
        search_name,
        len(listings),
    )
    return listings


_FULL_DESC_RE = re.compile(
    r'<div[^>]*data-collapsable="description"[^>]*>(.*?)</div>',
    re.IGNORECASE | re.DOTALL,
)
_CONFIG_RE = re.compile(r"window\.__CONFIG__\s*=\s*(\{.*?\});", re.DOTALL)

_MONTH_ABBR_NL = (
    "",
    "jan",
    "feb",
    "mrt",
    "apr",
    "mei",
    "jun",
    "jul",
    "aug",
    "sep",
    "okt",
    "nov",
    "dec",
)


def format_posted_since(
    since_iso: str, now_local: datetime | None = None
) -> str | None:
    """Format an ISO UTC timestamp (e.g. '2026-12-11T21:14:32Z') into Dutch Brussels time."""
    raw = (since_iso or "").strip()
    if not raw:
        return None
    try:
        dt_utc = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo("Europe/Brussels")
    except Exception:
        tz = timezone(timedelta(hours=1))
    dt_local = dt_utc.astimezone(tz)
    ref = now_local.astimezone(tz) if now_local is not None else datetime.now(tz)
    hhmm = dt_local.strftime("%H:%M")
    delta_days = (ref.date() - dt_local.date()).days
    if delta_days == 0:
        return f"Vandaag om {hhmm}"
    if delta_days == 1:
        return f"Gisteren om {hhmm}"
    if delta_days == 2:
        return f"Eergisteren om {hhmm}"
    mon = _MONTH_ABBR_NL[dt_local.month]
    if dt_local.year == ref.year:
        return f"{dt_local.day} {mon} om {hhmm}"
    return f"{dt_local.day} {mon} '{dt_local.year % 100:02d} om {hhmm}"


def enrich_listing_details(
    listing: Listing,
    timeout_seconds: int = 15,
    request_delay_seconds: float = 0.6,
) -> Listing:
    """Fetch the full listing page to get the untruncated description and current bids."""
    if listing.details_fetched or not listing.url:
        return listing

    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    req = urllib.request.Request(listing.url, headers=headers, method="GET")

    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            page_html = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        logger.debug("Kon detailpagina niet ophalen (%s): %s", listing.url, exc)
        return listing
    finally:
        if request_delay_seconds > 0:
            time.sleep(request_delay_seconds)

    full_desc = listing.description
    desc_match = _FULL_DESC_RE.search(page_html)
    if desc_match:
        raw_desc = re.sub(r"<br\s*/?>", "\n", desc_match.group(1), flags=re.IGNORECASE)
        raw_desc = re.sub(r"<[^>]+>", " ", raw_desc)
        cleaned = html.unescape(raw_desc)
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        cleaned = re.sub(r"\n\s*\n+", "\n", cleaned).strip()
        if len(cleaned) > len(full_desc):
            full_desc = cleaned

    highest_bid: float | None = listing.highest_bid_eur
    min_bid: float | None = listing.min_bid_eur
    is_reserved = listing.is_reserved
    date_label = listing.date_label
    view_count: int | None = listing.view_count
    favorited_count: int | None = listing.favorited_count

    cfg_match = _CONFIG_RE.search(page_html)
    if cfg_match:
        try:
            cfg = json.loads(cfg_match.group(1))
            l_data = cfg.get("listing") or {}
            if l_data.get("isReserved"):
                is_reserved = True
            stats = l_data.get("stats") or {}
            since_iso = stats.get("since")
            if isinstance(since_iso, str) and since_iso.strip():
                formatted = format_posted_since(since_iso)
                if formatted:
                    date_label = formatted
            raw_views = stats.get("viewCount")
            if isinstance(raw_views, (int, float)) and raw_views >= 0:
                view_count = int(raw_views)
            raw_favs = stats.get("favoritedCount")
            if isinstance(raw_favs, (int, float)) and raw_favs >= 0:
                favorited_count = int(raw_favs)
            bids_info = l_data.get("bidsInfo") or {}
            cur_min = bids_info.get("currentMinimumBid")
            if isinstance(cur_min, (int, float)) and cur_min > 0:
                min_bid = round(float(cur_min) / 100.0, 2)
            bids = bids_info.get("bids") or []
            bid_values: list[float] = []
            for b in bids:
                val = b.get("value") if isinstance(b, dict) else None
                if isinstance(val, (int, float)) and val > 0:
                    bid_values.append(round(float(val) / 100.0, 2))
            if bid_values:
                highest_bid = max(bid_values)
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    return replace(
        listing,
        description=full_desc,
        date_label=date_label,
        highest_bid_eur=highest_bid,
        min_bid_eur=min_bid,
        is_reserved=is_reserved,
        view_count=view_count,
        favorited_count=favorited_count,
        details_fetched=True,
    )


# Mutually exclusive variant / generation groups (never mix e.g. PM2 with PM5, or M1 with M3!)
_VARIANT_CONFLICT_GROUPS: tuple[tuple[str, ...], ...] = (
    ("pm2", "pm3", "pm4", "pm5"),
    ("model b", "model c", "model d", "model e"),
    ("m1", "m2", "m3", "m4"),
    ("v6", "v7", "v8", "v10", "v11", "v12", "v15"),
    ("552", "552i", "1090", "1090i"),
    ("ps4", "ps5"),
    ("lite", "oled"),
    ("express", "pro", "touch", "impress", "oracle"),
    ("air", "pro"),
    ("ebq", "feq", "rebq"),
    ("digital", "disc"),
)

_CRITICAL_VARIANT_RE = re.compile(
    r"\b(?:pm[2-5]|m[1-4]|v(?:6|7|8|10|11|12|15)|552i?|1090i?|ps[45]|"
    r"oled|lite|pro|max|ultra|air|mini|plus|slim|touch|express|impress|oracle|"
    r"feq|ebq|rebq|disc|digital|carbon|di2|ultegra|105|tiagra|dura-ace|"
    r"rtx\s?\d{4}|(?:128|256|512)\s?gb|[124]\s?tb|body|18v|36v|40v)\b",
    re.IGNORECASE,
)

_BROKEN_COMP_WORDS = (
    "defect",
    "kapot",
    "onderdelen",
    "voor onderdelen",
    "stuk",
    "werkt niet",
    "doet het niet",
    "barst",
    "schade",
    "lege doos",
    "alleen doos",
)

_BODY_ONLY_HINTS = ("body only", "alleen body", "zonder accu", "losse body", "zonder batterij")


def _normalize_condition_tier(condition: str | None) -> str | None:
    c = (condition or "").strip().lower()
    if not c:
        return None
    if "nieuw" in c and "als" not in c:
        return "new"
    if "als nieuw" in c or "zo goed" in c:
        return "like_new"
    if "gebruikt" in c:
        return "used"
    return None


def extract_variant_tokens(text: str) -> set[str]:
    """Extract normalized critical model/edition/generation tokens from a query or listing."""
    low = (text or "").lower()
    tokens: set[str] = set()
    for m in _CRITICAL_VARIANT_RE.finditer(low):
        tokens.add(re.sub(r"\s+", "", m.group(0)))
    for phrase in ("model b", "model c", "model d", "model e"):
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            tokens.add(phrase)
    if any(h in low for h in _BODY_ONLY_HINTS):
        tokens.add("body_only")
    return tokens


def _comp_matches_variant(
    comp: Listing,
    target_query: str,
    target_variants: set[str],
    allow_broken: bool = False,
) -> bool:
    """
    Strictly verify that a comparable listing matches the target model & edition:
    - Never compare broken/parts listings against working items
    - Require every critical variant token (e.g. PM5, M3, OLED, Pro) to be present
    - Reject conflicting generations/editions (e.g. PM2/PM3/PM4 when target is PM5)
    - Require at least the primary brand/model words from target_query to appear
    """
    comp_text = f"{comp.title} {comp.description}".lower()

    if not allow_broken and any(w in comp_text for w in _BROKEN_COMP_WORDS):
        return False

    comp_variants = extract_variant_tokens(comp_text)

    # Every critical variant token in target MUST appear in comp (except soft body_only)
    for tv in target_variants:
        if tv == "body_only":
            if "body_only" not in comp_variants:
                return False
        elif tv not in comp_variants:
            return False

    # Reject conflicting variants from the same mutually exclusive group
    for group in _VARIANT_CONFLICT_GROUPS:
        target_in_grp = [g for g in group if g in target_variants]
        if target_in_grp:
            for g in group:
                if g not in target_in_grp and g in comp_variants:
                    return False

    # Also reject body-only comps when target is NOT body-only
    if "body_only" not in target_variants and "body_only" in comp_variants:
        return False

    # Require core non-variant brand/product tokens (>=3 chars) from target_query to appear
    core_tokens = [
        t
        for t in re.findall(r"[a-z0-9]+", target_query.lower())
        if len(t) >= 3 and t not in target_variants and t not in ("model", "set", "met", "voor")
    ]
    if core_tokens:
        matched_core = sum(1 for t in core_tokens if t in comp_text)
        needed = len(core_tokens) if len(core_tokens) <= 2 else max(2, len(core_tokens) - 1)
        if matched_core < needed:
            return False

    return True


def _single_platform_comp_listings(
    platform: str,
    query: str,
    exclude_item_id: str,
    min_price_eur: float,
    max_price_eur: float | None,
    limit: int,
    request_delay_seconds: float,
    target_query: str,
    target_variants: set[str],
) -> list[Listing]:
    comps = fetch_listings(
        platform=platform,
        query=query,
        search_name=f"Marktcheck:{query}",
        limit=limit,
        request_delay_seconds=request_delay_seconds,
    )
    return [
        l
        for l in comps
        if l.item_id != exclude_item_id
        and not l.is_commercial
        and l.price_eur is not None
        and l.price_eur >= min_price_eur
        and (max_price_eur is None or l.price_eur <= max_price_eur)
        and _comp_matches_variant(l, target_query, target_variants)
    ]


def _summarize_prices(prices: list[float]) -> tuple[float, float, float]:
    ordered = sorted(prices)
    trimmed = ordered[1:-1] if len(ordered) >= 5 else ordered
    mid = len(trimmed) // 2
    if len(trimmed) % 2 == 1:
        median_val = trimmed[mid]
    else:
        median_val = (trimmed[mid - 1] + trimmed[mid]) / 2.0
    return (
        round(float(trimmed[0]), 0),
        round(float(median_val), 0),
        round(float(trimmed[-1]), 0),
    )


def summarize_market_comps(
    comp_listings: list[Listing],
    target_condition: str | None = None,
) -> dict[str, Any] | None:
    """
    Build a strict market summary from filtered comparable listings:
    - Prefers realized/reserved sales (is_reserved=True) of the same edition & condition
    - Falls back to active asking prices with a clear min-max bandbreedte
    """
    if not comp_listings:
        return None

    # Deduplicate by unique_key AND cross-platform (normalized title, rounded price)
    unique_map: dict[str, Listing] = {}
    seen_title_price: set[tuple[str, int]] = set()
    for l in comp_listings:
        if l.price_eur is None or l.unique_key in unique_map:
            continue
        norm_key = (re.sub(r"\s+", " ", (l.title or "").strip().lower()), int(round(l.price_eur)))
        if norm_key in seen_title_price:
            continue
        seen_title_price.add(norm_key)
        unique_map[l.unique_key] = l
    deduped = list(unique_map.values())
    if not deduped:
        return None

    target_tier = _normalize_condition_tier(target_condition)

    def _pick_condition_subset(items: list[Listing]) -> tuple[list[Listing], bool]:
        if target_tier is None:
            return items, False
        same_cond = [
            l for l in items if _normalize_condition_tier(l.condition) == target_tier
        ]
        if len(same_cond) >= 2:
            return same_cond, True
        return items, False

    reserved_all = [l for l in deduped if l.is_reserved]
    asking_all = [l for l in deduped if not l.is_reserved]

    reserved_use, res_cond_matched = _pick_condition_subset(reserved_all)
    asking_use, ask_cond_matched = _pick_condition_subset(asking_all)

    # Prefer realized/reserved sales when we have >= 2 matching reserved comps!
    if len(reserved_use) >= 2:
        sold_prices = [float(l.price_eur) for l in reserved_use if l.price_eur is not None]
        lo, med, hi = _summarize_prices(sold_prices)
        return {
            "price_basis": "sold",
            "count": len(sold_prices),
            "min_eur": lo,
            "median_eur": med,
            "max_eur": hi,
            "sold_count": len(sold_prices),
            "sold_median_eur": med,
            "condition_matched": res_cond_matched,
        }

    # Otherwise use active asking prices and clearly return min-max bandbreedte
    if len(asking_use) < 2:
        # If 1 reserved + 1 asking exist, combine as asking bandbreedte with sold hint
        if len(deduped) >= 2:
            all_prices = [float(l.price_eur) for l in deduped if l.price_eur is not None]
            lo, med, hi = _summarize_prices(all_prices)
            sold_med = (
                round(float(reserved_use[0].price_eur), 0)
                if len(reserved_use) == 1 and reserved_use[0].price_eur is not None
                else None
            )
            return {
                "price_basis": "asking",
                "count": len(all_prices),
                "min_eur": lo,
                "median_eur": med,
                "max_eur": hi,
                "sold_count": len(reserved_use),
                "sold_median_eur": sold_med,
                "condition_matched": False,
            }
        return None

    ask_prices = [float(l.price_eur) for l in asking_use if l.price_eur is not None]
    lo, med, hi = _summarize_prices(ask_prices)
    sold_med = (
        round(float(reserved_use[0].price_eur), 0)
        if len(reserved_use) == 1 and reserved_use[0].price_eur is not None
        else None
    )
    return {
        "price_basis": "asking",
        "count": len(ask_prices),
        "min_eur": lo,
        "median_eur": med,
        "max_eur": hi,
        "sold_count": len(reserved_use),
        "sold_median_eur": sold_med,
        "condition_matched": ask_cond_matched,
    }


def fetch_market_comps(
    platform: str,
    model_query: str,
    exclude_item_id: str = "",
    min_price_eur: float = 25.0,
    max_price_eur: float | None = None,
    limit: int = 20,
    request_delay_seconds: float = 0.3,
    target_condition: str | None = None,
) -> dict[str, Any] | None:
    """
    Query live listings for strict model/edition comparable prices (preferring realized/reserved
    sales of the same variant & condition, and showing a bandbreedte when only asking prices exist).
    Never broadens by dropping critical model/edition tokens like PM5, M3, OLED, Pro, etc.
    """
    q = model_query.strip()
    if len(q) < 3:
        return None

    target_variants = extract_variant_tokens(q)
    other = "marktplaats" if platform == "2dehands" else "2dehands"

    matched = _single_platform_comp_listings(
        platform,
        q,
        exclude_item_id,
        min_price_eur,
        max_price_eur,
        limit,
        request_delay_seconds,
        target_query=q,
        target_variants=target_variants,
    )

    # Cross-platform check with the EXACT same strict variant query if < 3 matches
    if len(matched) < 3:
        matched.extend(
            _single_platform_comp_listings(
                other,
                q,
                exclude_item_id,
                min_price_eur,
                max_price_eur,
                limit,
                request_delay_seconds,
                target_query=q,
                target_variants=target_variants,
            )
        )

    # Careful broadening ONLY if we can drop a NON-critical filler word while keeping ALL critical variant tokens!
    words = q.split()
    if len(matched) < 3 and len(words) >= 3:
        non_critical_indices = [
            i
            for i, w in enumerate(words)
            if i > 0
            and not _CRITICAL_VARIANT_RE.fullmatch(w.lower())
            and w.lower() not in ("model", "b", "c", "d", "e")
        ]
        if non_critical_indices:
            drop_i = non_critical_indices[-1]
            broader = " ".join(w for i, w in enumerate(words) if i != drop_i)
            if broader and broader.lower() != q.lower():
                matched.extend(
                    _single_platform_comp_listings(
                        platform,
                        broader,
                        exclude_item_id,
                        min_price_eur,
                        max_price_eur,
                        limit,
                        request_delay_seconds,
                        target_query=q,
                        target_variants=target_variants,
                    )
                )
                if len(matched) < 3:
                    matched.extend(
                        _single_platform_comp_listings(
                            other,
                            broader,
                            exclude_item_id,
                            min_price_eur,
                            max_price_eur,
                            limit,
                            request_delay_seconds,
                            target_query=q,
                            target_variants=target_variants,
                        )
                    )

    return summarize_market_comps(matched, target_condition=target_condition)


_ACCESSORY_WORDS = (
    "standaard",
    "dock",
    "dok",
    "oplaadstation",
    "laadstation",
    "hoes",
    "case",
    "tas",
    "kabel",
    "adapter",
    "filter",
    "borstel",
    "cleaning kit",
    "reiniging",
    "mesjes",
    "onderdeel",
    "vervang",
    "bandje",
    "screenprotector",
    "controller",
)
_LD_JSON_RE = re.compile(
    r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL
)


def fetch_coolblue_retail_price(
    model_query: str,
    min_plausible_eur: float = 80.0,
    timeout_seconds: int = 10,
) -> tuple[str, float] | None:
    """
    Look up live Belgian new retail price on Coolblue.be via standard Schema.org JSON-LD.

    Returns (product_name, lowest_matching_retail_eur) or None.
    """
    q = model_query.strip()
    if len(q) < 4:
        return None

    tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9]{2,}", q)]
    if len(tokens) < 2:
        return None

    url = "https://www.coolblue.be/nl/zoeken?query=" + urllib.parse.quote_plus(q)
    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    headers["Accept-Language"] = "nl-BE,nl;q=0.9"

    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers), timeout=timeout_seconds
        ) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError):
        return None

    best_match: tuple[str, float] | None = None
    for raw_ld in _LD_JSON_RE.findall(body):
        try:
            data = json.loads(raw_ld)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "ItemList":
            continue
        for el in (data.get("itemListElement") or [])[:10]:
            if not isinstance(el, dict):
                continue
            name = str(el.get("name") or "").strip()
            name_low = name.lower()
            if not name or any(acc in name_low for acc in _ACCESSORY_WORDS):
                continue
            # Require at least the first token (brand) + >=60% of query tokens to appear in product name
            if tokens[0] not in name_low:
                continue
            matched = sum(1 for t in tokens if t in name_low)
            if (matched / len(tokens)) < 0.6:
                continue

            offers = el.get("offers") or {}
            raw_price = offers.get("price") or offers.get("lowPrice")
            try:
                price = float(raw_price)
            except (TypeError, ValueError):
                continue
            if price < min_plausible_eur:
                continue

            if best_match is None or price < best_match[1]:
                best_match = (name, round(price, 2))

    return best_match

