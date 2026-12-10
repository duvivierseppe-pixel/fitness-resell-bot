"""Live Pokémon card Cardmarket EUR price lookup via free TCGdex API."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

TCGDEX_BASE = "https://api.tcgdex.net/v2/en"
HEADERS = {
    "User-Agent": "fitness-resell-bot/1.0",
    "Accept": "application/json",
}

# Realistic Cardmarket EU condition multipliers relative to Near Mint (NM)
CONDITION_MULTIPLIERS: dict[str, float] = {
    "NM": 1.00,
    "MT": 1.05,
    "EX": 0.80,
    "GD": 0.65,
    "LP": 0.50,
    "PL": 0.35,
    "PO": 0.20,
    "MIXED": 0.70,
    "UNKNOWN": 0.70,
}


@dataclass(frozen=True)
class CardPriceResult:
    """Live Cardmarket EU price for one identified Pokémon card."""

    card_name: str
    card_number: str
    set_name: str
    cardmarket_trend_eur: float
    cardmarket_low_eur: float | None
    adjusted_eur: float
    condition_grade: str


def is_pokemon_listing(search_name: str, title: str) -> bool:
    hay = f"{search_name} {title}".lower()
    return any(
        tok in hay
        for tok in ("pokemon", "pokémon", "charizard", "pikachu", "boosterbox", "etb")
    )


def _normalize_card_number(raw_number: str) -> str:
    """Normalize '004/102' -> '4', 'TG23/TG30' -> 'tg23', '#215' -> '215'."""
    s = raw_number.strip().lstrip("#").split("/")[0].strip()
    if s.isdigit():
        return str(int(s))
    return s.lower()


def _get_json(url: str, timeout: int = 10) -> Any | None:
    req = urllib.request.Request(url, headers=HEADERS, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        logger.debug("TCGdex fout (%s): %s", url, exc)
        return None


def _extract_cm_eur(pricing: dict[str, Any] | None) -> tuple[float | None, float | None]:
    if not isinstance(pricing, dict):
        return None, None
    cm = pricing.get("cardmarket")
    if not isinstance(cm, dict):
        return None, None

    # Prefer trend, then avg7, avg30, avg, or holo equivalents
    trend_candidates = [
        cm.get("trend"),
        cm.get("avg7"),
        cm.get("avg30"),
        cm.get("avg"),
        cm.get("trend-holo"),
        cm.get("avg7-holo"),
        cm.get("avg-holo"),
    ]
    trend = next(
        (float(v) for v in trend_candidates if isinstance(v, (int, float)) and v > 0),
        None,
    )
    low_candidates = [cm.get("low"), cm.get("low-holo")]
    low = next(
        (float(v) for v in low_candidates if isinstance(v, (int, float)) and v > 0),
        None,
    )
    return trend, low


def lookup_card_price(
    card_name: str,
    card_number: str = "",
    condition_grade: str = "UNKNOWN",
    delay_seconds: float = 0.2,
) -> CardPriceResult | None:
    """Look up a single Pokémon card's live Cardmarket EUR trend price via TCGdex."""
    clean_name = re.sub(r"\s+", " ", card_name).strip()
    if len(clean_name) < 2:
        return None

    search_url = f"{TCGDEX_BASE}/cards?name={urllib.parse.quote(clean_name)}"
    matches = _get_json(search_url)
    if not isinstance(matches, list) or not matches:
        return None

    target_num = _normalize_card_number(card_number) if card_number else ""
    candidates: list[dict[str, Any]] = []

    if target_num:
        for item in matches:
            if not isinstance(item, dict):
                continue
            local_id = _normalize_card_number(str(item.get("localId") or ""))
            if local_id == target_num:
                candidates.append(item)

    # If no exact number match and only a few matches exist (e.g. specific VMAX/EX card), check up to 2
    if not candidates and len(matches) <= 4:
        candidates = [m for m in matches[:2] if isinstance(m, dict)]

    if not candidates:
        return None

    grade = condition_grade.upper() if condition_grade else "UNKNOWN"
    mult = CONDITION_MULTIPLIERS.get(grade, 0.70)

    best: CardPriceResult | None = None
    for cand in candidates[:2]:
        cid = str(cand.get("id") or "").strip()
        if not cid:
            continue
        detail = _get_json(f"{TCGDEX_BASE}/cards/{urllib.parse.quote(cid)}")
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        if not isinstance(detail, dict):
            continue
        trend, low = _extract_cm_eur(detail.get("pricing"))
        if trend is None:
            continue

        set_name = str((detail.get("set") or {}).get("name") or "")
        local_id = str(detail.get("localId") or card_number or "")
        result = CardPriceResult(
            card_name=str(detail.get("name") or clean_name),
            card_number=local_id,
            set_name=set_name,
            cardmarket_trend_eur=round(trend, 2),
            cardmarket_low_eur=round(low, 2) if low is not None else None,
            adjusted_eur=round(trend * mult, 2),
            condition_grade=grade,
        )
        if best is None or result.cardmarket_trend_eur > best.cardmarket_trend_eur:
            best = result

    return best


def lookup_bundle_cards(
    cards: list[dict[str, str]],
    condition_grade: str = "UNKNOWN",
    max_cards: int = 6,
) -> list[CardPriceResult]:
    """Look up live Cardmarket EUR prices for up to max_cards identified in a listing."""
    results: list[CardPriceResult] = []
    seen: set[tuple[str, str]] = set()
    for entry in cards[:max_cards]:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        num = str(entry.get("number") or "").strip()
        key = (name.lower(), _normalize_card_number(num))
        if not name or key in seen:
            continue
        seen.add(key)
        res = lookup_card_price(name, num, condition_grade=condition_grade)
        if res is not None:
            results.append(res)
    return results
