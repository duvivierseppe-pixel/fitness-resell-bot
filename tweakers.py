"""Tweakers Vraag & Aanbod RSS feed fetcher (standard library only)."""

from __future__ import annotations

import html
import logging
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from scraper import DEFAULT_HEADERS, Listing, format_posted_since

logger = logging.getLogger(__name__)

TWEAKERS_AANBOD_RSS = "https://tweakers.net/feeds/va/aanbod.xml"

_ITEM_ID_RE = re.compile(r"/aanbod/(\d+)")
_TRAILING_PRICE_RE = re.compile(
    r"\s+-\s+(?:€\s*(?P<eur>\d{1,2}\.\d{3}|\d{1,5}(?:[.,]\d{1,2})?)(?:,-)?|"
    r"(?P<word>Gratis|Bieden|T\.?e\.?a\.?b\.?|N\.?o\.?t\.?k\.?|Ruilen))\s*$",
    re.IGNORECASE,
)


def _parse_tweakers_price(raw_title: str) -> tuple[str, float | None, str]:
    """
    Parse Tweakers RSS title like 'A: Sony PS5 Pro - € 1.090,-' into
    (clean_title, price_eur, price_type).
    """
    title = raw_title.strip()
    if title.startswith("A: "):
        title = title[3:].strip()

    m = _TRAILING_PRICE_RE.search(title)
    if not m:
        return title, None, "SEE_DESCRIPTION"

    clean_title = title[: m.start()].strip()
    if m.group("eur"):
        amt = m.group("eur").strip()
        if re.fullmatch(r"\d{1,2}\.\d{3}", amt):
            amt = amt.replace(".", "")
        else:
            amt = amt.replace(",", ".")
        try:
            price = round(float(amt), 2)
            return clean_title, price, "FIXED"
        except ValueError:
            return clean_title, None, "SEE_DESCRIPTION"

    word = (m.group("word") or "").lower().replace(".", "")
    if word == "gratis":
        return clean_title, 0.0, "FREE"
    if word in ("bieden", "teab"):
        return clean_title, None, "BID"
    if word == "notk":
        return clean_title, None, "NOTK"
    return clean_title, None, "SEE_DESCRIPTION"


def parse_tweakers_rss(xml_bytes: bytes, search_name: str, limit: int = 40) -> list[Listing]:
    """Parse Tweakers V&A aanbod.xml RSS bytes into normalized Listing objects."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        logger.warning("Kon Tweakers RSS XML niet parsen: %s", exc)
        return []

    listings: list[Listing] = []
    for item in root.findall("./channel/item"):
        raw_title = (item.findtext("title") or "").strip()
        if not raw_title or raw_title.startswith("V: "):
            # Skip 'Gevraagd' (wanted) listings
            continue

        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        id_match = _ITEM_ID_RE.search(guid) or _ITEM_ID_RE.search(link)
        item_id = id_match.group(1) if id_match else guid
        if not item_id or not link:
            continue

        clean_title, price_eur, price_type = _parse_tweakers_price(raw_title)
        if not clean_title:
            continue

        category = (item.findtext("category") or "").strip()
        raw_desc = html.unescape((item.findtext("description") or "").strip())
        description = f"[{category}] {raw_desc}" if category else raw_desc
        author = (item.findtext("author") or "Onbekend").strip()

        pub_raw = (item.findtext("pubDate") or "").strip()
        date_label = ""
        if pub_raw:
            try:
                dt = parsedate_to_datetime(pub_raw)
                date_label = format_posted_since(dt.isoformat()) or pub_raw
            except (TypeError, ValueError):
                date_label = pub_raw

        listings.append(
            Listing(
                platform="tweakers",
                item_id=item_id,
                title=clean_title,
                description=description,
                price_eur=price_eur,
                price_type=price_type,
                city="NL/BE (Tweakers)",
                country="Nederland",
                distance_km=None,
                date_label=date_label,
                url=link,
                image_url=None,
                seller_name=author,
                is_commercial=False,
                is_reserved=False,
                condition=category or None,
                search_name=search_name,
                details_fetched=True,
            )
        )
        if len(listings) >= limit:
            break

    return listings


def fetch_tweakers_listings(
    search_name: str,
    limit: int = 40,
    timeout_seconds: int = 15,
    request_delay_seconds: float = 0.5,
) -> list[Listing]:
    """Fetch recent offered listings from Tweakers Vraag & Aanbod official RSS feed."""
    headers = {
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9",
    }
    req = urllib.request.Request(TWEAKERS_AANBOD_RSS, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            xml_bytes = resp.read()
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
        logger.warning("Kon Tweakers V&A RSS niet ophalen: %s", exc)
        return []
    finally:
        if request_delay_seconds > 0:
            time.sleep(request_delay_seconds)

    listings = parse_tweakers_rss(xml_bytes, search_name=search_name, limit=limit)
    logger.info("Tweakers V&A | '%s': %d advertenties opgehaald", search_name, len(listings))
    return listings
