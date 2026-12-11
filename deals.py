"""Deal evaluation, noise filtering, and weight extraction for fitness resells."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, TYPE_CHECKING

from scraper import Listing

if TYPE_CHECKING:
    from ai_evaluator import AIValuation

# Patterns for extracting total weight in kg from Dutch/Flemish titles & descriptions
_MULTI_WEIGHT_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*[x×]\s*(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:kg|kilo|kilogram)\b",
    re.IGNORECASE,
)
_TOTAL_WEIGHT_RE = re.compile(
    r"(?:totaal|samen|set\s+van|in\s+totaal|gewicht)?\s*(?<!\d)(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:kg|kilo|kilogram)\b",
    re.IGNORECASE,
)
_PAIR_HINT_RE = re.compile(
    r"\b(?:paar|set\s+van\s+2|2\s+stuks|per\s+stuk|elk)\b",
    re.IGNORECASE,
)

_DUTCH_MONTHS: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mrt": 3,
    "maa": 3,
    "apr": 4,
    "mei": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "okt": 10,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_DATE_DMY_RE = re.compile(
    r"^\s*(\d{1,2})\s+([a-z]{3,4})\.?(?:\s+'?(\d{2,4}))?\s*$",
    re.IGNORECASE,
)

# Retail/MSRP context words right before a price that must NOT be mistaken for seller's asking price
_RETAIL_CONTEXT_RE = re.compile(
    r"(?:nieuw\s*prijs|winkel\s*prijs|advies\s*prijs|nieuw\s*waarde|nieuwe\s*prijs|"
    r"kost(?:te)?\s*nieuw|nieuw\s*kost(?:te)?|nieuw\s*voor|nieuw\s*[:=-]?|"
    r"t\.?\s*w\.?\s*v\.?|waarde(?:\s*van)?|gekocht\s*voor|betaald|aankoop\s*prijs|factuur|bon)"
    r"(?:\s+(?:was|is|bedraagt|ligt|rond|de|op|ongeveer|ca\.?|van|nu|nieuw)){0,4}\s*[:=-]?\s*$",
    re.IGNORECASE,
)

# Explicit asking-price labels in Dutch/Flemish descriptions
_LABELED_PRICE_RE = re.compile(
    r"\b(?P<label>vraagprijs|vaste\s+prijs|richtprijs|prijs|te\s+koop\s+voor|mag\s+weg\s+voor|"
    r"voor\s+slechts|bieden\s+vanaf|vanaf|minimum\s*prijs|min\.?\s*prijs|overname\s*prijs)\s*"
    r"[:=-]?\s*(?:€|eur(?:o)?\.?)?\s*(?P<amount>\d{1,2}\.\d{3}|\d{1,4}(?:[.,]\d{1,2})?)(?:\s*(?:€|eur(?:o)?\b|,-))?",
    re.IGNORECASE,
)

# Explicit currency amounts (€250, 1.250 euro, 250,-)
_CURRENCY_PRICE_RE = re.compile(
    r"(?:€\s*(?P<euro_first>\d{1,2}\.\d{3}|\d{1,4}(?:[.,]\d{1,2})?))|"
    r"(?:(?<!\d)(?P<euro_after>\d{1,2}\.\d{3}|\d{1,4}(?:[.,]\d{1,2})?)\s*(?:euro|eur\b|€|,-))",
    re.IGNORECASE,
)

# Phrases indicating a listing marked "Gratis" is NOT actually free
_NOT_FREE_RE = re.compile(
    r"\b(?:niet\s+gratis|is\s+niet\s+gratis|geen\s+gratis|n\.?o\.?t\.?k\.?|"
    r"doe\s+een\s+(?:goed|serieus|mooi|fatsoenlijk)?\s*bod|"
    r"tegen\s+elk\s+aannemelijk\s+bod|bieden\s+naar\s+waarde|prijs\s+op\s+aanvraag)\b",
    re.IGNORECASE,
)


def parse_listing_age_days(date_label: str, today: date | None = None) -> int | None:
    """
    Parse Marktplaats/2dehands Dutch date labels into age in whole days.

    Examples:
    - "Vandaag", "Nu", "2 uur geleden" -> 0
    - "Gisteren" -> 1
    - "Eergisteren" -> 2
    - "30 nov 26", "5 dec '26" -> exact day difference
    - "Sluit over 12u" (auctions) -> None
    """
    raw = (date_label or "").strip().lower()
    if not raw or raw.startswith("sluit"):
        return None
    raw = re.sub(r"\s+om\s+\d{1,2}:\d{2}$", "", raw).strip()

    ref = today or date.today()
    if raw in {"vandaag", "nu", "zojuist"} or any(
        tok in raw for tok in ("minuut", "minuten", "uur", "uren", "sec")
    ):
        return 0
    if raw == "gisteren":
        return 1
    if raw == "eergisteren":
        return 2

    m_rel = re.search(r"(\d+)\s*(dag|dagen|week|weken|maand|maanden)", raw)
    if m_rel:
        n = int(m_rel.group(1))
        unit = m_rel.group(2)
        if unit.startswith("dag"):
            return n
        if unit.startswith("we"):
            return n * 7
        return n * 30

    m_dmy = _DATE_DMY_RE.match(raw)
    if m_dmy:
        day = int(m_dmy.group(1))
        month = _DUTCH_MONTHS.get(m_dmy.group(2)[:3].lower())
        if month is None:
            return None
        year_str = m_dmy.group(3)
        if year_str:
            year = int(year_str)
            if year < 100:
                year += 2000
        else:
            year = ref.year
        try:
            posted = date(year, month, day)
        except ValueError:
            return None
        if not year_str and posted > ref + timedelta(days=1):
            try:
                posted = date(year - 1, month, day)
            except ValueError:
                return None
        return max(0, (ref - posted).days)

    return None


def _parse_eur_amount(raw: str) -> float | None:
    """Parse Dutch/EU price string like '250', '1.250', '150,50' into float."""
    s = raw.strip()
    if not s:
        return None
    # Handle thousands separator like 1.250 (dot followed by 3 digits)
    if re.fullmatch(r"\d{1,2}\.\d{3}", s):
        s = s.replace(".", "")
    else:
        s = s.replace(",", ".")
    try:
        val = float(s)
    except ValueError:
        return None
    # Ignore €0 or unrealistic tiny/huge numbers (e.g. phone numbers, model years)
    if val < 5.0 or val > 25000.0:
        return None
    return round(val, 2)


def extract_description_price(
    title: str, description: str = ""
) -> tuple[float | None, str | None]:
    """
    Extract a real seller asking price from a listing marked FREE.

    Returns (price_eur, price_type_override):
    - (250.0, "SEE_DESCRIPTION") or (120.0, "MIN_BID") if a real asking price is found
    - (None, "BID") if text says "niet gratis" / "doe een bod" without an amount
    - (None, None) if the listing appears genuinely free
    """
    text = f"{title}\n{description}".strip()
    if not text:
        return None, None

    # 1. Explicit asking-price labels take highest priority
    labeled_prices: list[tuple[float, str]] = []
    for match in _LABELED_PRICE_RE.finditer(text):
        prefix = text[max(0, match.start() - 35) : match.start()]
        if _RETAIL_CONTEXT_RE.search(prefix):
            continue
        amount = _parse_eur_amount(match.group("amount"))
        if amount is not None:
            label = match.group("label").lower()
            ptype = "MIN_BID" if "vanaf" in label else "SEE_DESCRIPTION"
            labeled_prices.append((amount, ptype))
    if labeled_prices:
        # Prefer the first explicit asking price mentioned by the seller
        return labeled_prices[0]

    # 2. Explicit currency expressions (€250, 250 euro, 250,-) not preceded by retail-price words
    currency_prices: list[float] = []
    for match in _CURRENCY_PRICE_RE.finditer(text):
        prefix = text[max(0, match.start() - 40) : match.start()]
        if _RETAIL_CONTEXT_RE.search(prefix):
            continue
        raw_amt = match.group("euro_first") or match.group("euro_after") or ""
        amount = _parse_eur_amount(raw_amt)
        if amount is not None:
            currency_prices.append(amount)
    if currency_prices:
        # Take the max plausible price if multiple items/prices are listed so we don't under-price a bundle
        return max(currency_prices), "SEE_DESCRIPTION"

    # 3. "Niet gratis" / "doe een goed bod" without explicit number -> treat as BID, not FREE
    if _NOT_FREE_RE.search(text):
        return None, "BID"

    return None, None


def resolve_free_listing_price(listing: Listing) -> Listing:
    """
    If a listing is marked FREE but mentions an asking price in its title/description,
    override price_eur and price_type so it is evaluated as a priced/bidding listing.
    """
    if listing.price_type != "FREE":
        return listing
    price_eur, new_type = extract_description_price(listing.title, listing.description)
    if new_type is None:
        return listing
    return replace(listing, price_eur=price_eur, price_type=new_type)


@dataclass(frozen=True)
class DealMatch:
    """Result when a listing passes all filters and qualifies as a resell deal."""

    listing: Listing
    reason: str
    detected_kg: float | None = None
    price_per_kg: float | None = None
    ai_valuation: AIValuation | None = None


def _to_float(raw: str) -> float:
    return float(raw.replace(",", "."))


def estimate_total_weight_kg(title: str, description: str = "") -> float | None:
    """
    Estimate total weight in kg from title (preferred) or description.

    Examples:
    - "2x20 kg dumbbells" -> 40.0
    - "4 x 5 kg + 2 x 10 kg halterschijven" -> 40.0
    - "Halterschijven totaal 85 kg" -> 85.0
    - "Dumbbells 20 kg per stuk" -> 40.0
    """
    for text in (title, f"{title} {description}"):
        if not text.strip():
            continue

        # 1. Explicit multiplication expressions like "2x15 kg" or "4 x 5kg"
        multi_matches = _MULTI_WEIGHT_RE.findall(text)
        if multi_matches:
            total = 0.0
            for count_str, kg_str in multi_matches:
                count = int(count_str)
                kg = _to_float(kg_str)
                if 1 <= count <= 30 and 0.5 <= kg <= 200:
                    total += count * kg
            if total > 0:
                return round(total, 2)

        # 2. Explicit total or single weight mention
        explicit_total = re.search(
            r"\b(?:totaal|in\s+totaal|samen)\s*(?:van\s*)?(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:kg|kilo|kilogram)\b",
            text,
            re.IGNORECASE,
        )
        if explicit_total:
            kg = _to_float(explicit_total.group(1))
            if 1.0 <= kg <= 1000.0:
                return round(kg, 2)

        # 3. Single weight mention in the title only (avoid noisy numbers in long descriptions)
        if text is title:
            single_matches = [
                _to_float(m)
                for m in _TOTAL_WEIGHT_RE.findall(title)
                if 1.0 <= _to_float(m) <= 500.0
            ]
            if len(single_matches) == 1:
                kg = single_matches[0]
                if _PAIR_HINT_RE.search(title) and kg <= 60.0:
                    return round(kg * 2.0, 2)
                return round(kg, 2)

    return None


def _contains_any(haystack: str, keywords: list[str]) -> str | None:
    for kw in keywords:
        token = kw.strip().lower()
        if token and token in haystack:
            return kw
    return None


def evaluate_listing(
    listing: Listing,
    search_rule: dict[str, Any],
    global_filters: dict[str, Any],
) -> DealMatch | None:
    """Return a DealMatch if the listing looks like a good resell, else None."""
    # Skip reserved listings if configured
    if global_filters.get("exclude_reserved", True) and listing.is_reserved:
        return None

    # Skip commercial/webshop listings if configured
    exclude_commercial = search_rule.get(
        "exclude_commercial", global_filters.get("exclude_commercial", True)
    )
    if exclude_commercial and listing.is_commercial:
        return None

    # Skip explicitly blocked resellers / opkopers (by seller name or numeric seller_id)
    blocked_sellers = [
        str(s).strip().lower()
        for s in (global_filters.get("blocked_sellers") or [])
        if str(s).strip()
    ]
    if blocked_sellers:
        s_name = (listing.seller_name or "").strip().lower()
        s_id = (listing.seller_id or "").strip().lower()
        if (s_id and s_id in blocked_sellers) or any(b in s_name for b in blocked_sellers):
            return None

    # Skip stale/old listings (e.g. from previous months) unless it's a fresh price drop or auction
    max_age_days = search_rule.get(
        "max_listing_age_days", global_filters.get("max_listing_age_days")
    )
    if (
        max_age_days is not None
        and listing.price_type != "AUCTION"
        and listing.previous_price_eur is None
    ):
        age_days = parse_listing_age_days(listing.date_label)
        if age_days is not None and age_days > int(max_age_days):
            return None

    # Free-only search rule: skip non-FREE ads (like MIN_BID €0 or SEE_DESCRIPTION)
    if search_rule.get("free_only", False) and listing.price_type != "FREE":
        return None

    # Local-only search rule (e.g. smaller flips within 30 km of home)
    if search_rule.get("local_only", False) and not listing.is_local:
        return None

    # Distance check (only when API returned a distance)
    max_dist = search_rule.get("max_distance_km", global_filters.get("max_distance_km"))
    if max_dist is not None and listing.distance_km is not None:
        if listing.distance_km > float(max_dist):
            return None

    full_text = f"{listing.title} {listing.description}".lower()
    title_lower = listing.title.lower()

    # Global + per-search excluded words
    excluded_words = list(global_filters.get("exclude_keywords") or []) + list(
        search_rule.get("exclude_keywords") or []
    )
    if _contains_any(full_text, excluded_words):
        return None

    # Required words (at least one must appear if specified)
    must_include_any = list(search_rule.get("must_include_any") or [])
    if must_include_any and not _contains_any(full_text, must_include_any):
        return None

    # Required words (all must appear if specified)
    must_include_all = list(search_rule.get("must_include_all") or [])
    for kw in must_include_all:
        if kw.strip().lower() not in full_text:
            return None

    # Optional: skip "prijs per kg" listings when looking for complete sets
    if "prijs per kg" in title_lower or "per kilo" in title_lower:
        return None

    # Price type check
    allow_bidding = bool(
        search_rule.get("allow_bidding", global_filters.get("allow_bidding", True))
    )
    allow_free = bool(
        search_rule.get("allow_free", global_filters.get("allow_free", True))
    )
    allow_no_price = bool(
        search_rule.get("allow_no_price", global_filters.get("allow_no_price", False))
    )

    if listing.price_type == "FREE":
        if allow_free:
            return DealMatch(listing=listing, reason="Gratis aangeboden!")
        return None

    if listing.price_type in {"BID", "FAST_BID", "MIN_BID"} and not allow_bidding:
        return None

    if listing.price_eur is None:
        if allow_no_price:
            return DealMatch(
                listing=listing,
                reason=f"Bieden / prijs op aanvraag ({listing.price_type})",
            )
        return None

    # Minimum price filter (helps skip €1 placeholder ads or tiny accessories)
    min_price = search_rule.get("min_price_eur", global_filters.get("min_price_eur", 5.0))
    if listing.is_local and search_rule.get("local_min_price_eur") is not None:
        min_price = search_rule["local_min_price_eur"]
    if min_price is not None and listing.price_eur < float(min_price):
        return None

    # Calculate optional weight & €/kg
    detected_kg = estimate_total_weight_kg(listing.title, listing.description)
    price_per_kg = (
        round(listing.price_eur / detected_kg, 2)
        if detected_kg and detected_kg > 0
        else None
    )

    max_price = search_rule.get("max_price_eur")
    max_price_per_kg = search_rule.get("max_price_per_kg")
    min_weight_kg = search_rule.get("min_weight_kg", 0.0)
    if listing.is_local and search_rule.get("local_min_weight_kg") is not None:
        min_weight_kg = search_rule["local_min_weight_kg"]

    # Rule A: Price-per-kg deal (great for dumbbells, weight plates, kettlebells)
    if max_price_per_kg is not None:
        if price_per_kg is not None and detected_kg is not None:
            within_budget = max_price is None or listing.price_eur <= float(max_price)
            enough_weight = detected_kg >= float(min_weight_kg)
            if within_budget and enough_weight and price_per_kg <= float(max_price_per_kg):
                return DealMatch(
                    listing=listing,
                    reason=(
                        f"€{price_per_kg:.2f}/kg (max €{float(max_price_per_kg):.2f}/kg) "
                        f"op ~{detected_kg:g} kg"
                    ),
                    detected_kg=detected_kg,
                    price_per_kg=price_per_kg,
                )
        # If require_weight_for_kg_rule is True (default), do NOT fall through to Rule B
        if search_rule.get("require_weight_for_kg_rule", True):
            return None

    # Rule B: Fixed maximum price deal (great for Concept2, Bowflex, power racks, benches)
    if max_price is not None and listing.price_eur <= float(max_price):
        extra = ""
        if detected_kg and price_per_kg is not None:
            extra = f" (~{detected_kg:g} kg, €{price_per_kg:.2f}/kg)"
        return DealMatch(
            listing=listing,
            reason=f"€{listing.price_eur:g} ≤ richtprijs €{float(max_price):g}{extra}",
            detected_kg=detected_kg,
            price_per_kg=price_per_kg,
        )

    return None
