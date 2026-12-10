"""Gemini AI retail-price estimation, <50% deal check, and offer message generator."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from scraper import Listing

logger = logging.getLogger(__name__)

CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}


class TransientAIError(RuntimeError):
    """Raised when Gemini API is temporarily unavailable (503/429/network)."""


@dataclass(frozen=True)
class AIValuation:
    """Structured valuation result produced by Gemini + verified in Python."""

    product_summary: str
    is_real_fitness_equipment: bool
    estimated_retail_eur: float
    estimated_resale_eur: float
    confidence: str
    reasoning_nl: str
    percent_of_retail: float | None
    estimated_profit_eur: float | None
    suggested_offer_eur: int | None
    suggested_message_nl: str | None


def _round_to_25(amount: float) -> int:
    if amount <= 50:
        return 50
    return max(50, int(round(amount / 25.0) * 25))


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


def _build_prompt(listing: Listing, min_profit_eur: float) -> str:
    price_desc = (
        "Gratis (€0)"
        if listing.price_type == "FREE"
        else (
            f"€{listing.price_eur:g} (type: {listing.price_type})"
            if listing.price_eur is not None
            else f"Geen vaste prijs — bieden ({listing.price_type})"
        )
    )
    condition = listing.condition or "Onbekend"
    desc = (listing.description or "")[:900]

    return f"""Je bent een zeer nuchtere, ervaren inkoper en doorverkoper (reseller) van fitnessapparatuur in Nederland en België (Marktplaats & 2dehands).
Beoordeel deze advertentie streng en realistisch. Overschat de waarde NOOIT.

Advertentie:
- Platform: {listing.platform}
- Zoekcategorie: {listing.search_name}
- Titel: {listing.title}
- Omschrijving: {desc}
- Vermelde prijs: {price_desc}
- Staat: {condition}
- Locatie: {listing.city}

Regels voor je schatting:
1. Bepaal het exacte merk, model, versie/generatie (bijv. Concept2 Model C PM2 is veel minder waard tweedehands dan Model D/E PM5; oud versleten spul of goedkope huismerken zoals Gorilla Sports / VirtuFit / Christopeit hebben lage doorverkoopwaarde).
2. `estimated_retail_eur`: realistische nieuwprijs in euro in NL/BE voor dít specifieke apparaat of deze exacte set (bij verouderd model: vergelijkbare nieuwprijs of oorspronkelijke nieuwprijs).
3. `estimated_resale_eur`: realistische prijs waarvoor een reseller dit binnen 1-3 weken SNELLER kan doorverkopen op Marktplaats/2dehands (dus conservatief, NIET de hoogste vraagprijs!).
4. `is_real_fitness_equipment`: false als het om accessoires (riem, mat, kabel, losse schijf, golfclub, kleding, losse monitor, alleen een rek zonder gewichten, of onduidelijke losse onderdelen) of een webshop/nieuw-aanbieding gaat.
5. `confidence`: "high" als merk & model duidelijk zijn, "medium" bij duidelijke set/partij met redelijke schatting, "low" als de advertentie te vaag is om de waarde betrouwbaar in te schatten.
6. `suggested_opening_offer_eur`: een scherp maar geloofwaardig laag openingsbod in euro waarmee je minstens €{int(min_profit_eur)} winst overhoudt na doorverkoop (bijv. rond 30-40% van nieuwprijs en ruim onder `estimated_resale_eur - {int(min_profit_eur)}`).
7. `suggested_message_nl`: een kort, natuurlijk, vriendelijk Nederlands bericht (max 2 zinnen) aan de verkoper met dat openingsbod en aanbod om snel op te halen.

Antwoord UITSLUITEND met geldig JSON met exact deze sleutels:
{{
  "product_summary": "string",
  "is_real_fitness_equipment": true,
  "estimated_retail_eur": 0,
  "estimated_resale_eur": 0,
  "confidence": "high|medium|low",
  "reasoning_nl": "string (max 2 korte zinnen)",
  "suggested_opening_offer_eur": 0,
  "suggested_message_nl": "string"
}}"""


class GeminiValuator:
    """Calls Gemini REST API (stdlib only) to estimate retail & resale value."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        fallback_model: str = "gemini-3-flash-preview",
        fallback_models: list[str] | None = None,
        max_percent_of_retail: float = 50.0,
        min_estimated_profit_eur: float = 350.0,
        min_resale_for_bidding_eur: float = 750.0,
        min_confidence: str = "medium",
        timeout_seconds: int = 30,
        request_delay_seconds: float = 1.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model
        self.fallback_model = fallback_model
        chain: list[str] = [model]
        for m in (fallback_models or [fallback_model, "gemini-3.1-flash-lite"]):
            if m and m not in chain:
                chain.append(m)
        self.model_chain = chain
        self.max_percent_of_retail = float(max_percent_of_retail)
        self.min_estimated_profit_eur = float(min_estimated_profit_eur)
        self.min_resale_for_bidding_eur = float(min_resale_for_bidding_eur)
        self.min_confidence = min_confidence.lower()
        self.timeout_seconds = timeout_seconds
        self.request_delay_seconds = request_delay_seconds

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key) and "PLAK_HIER" not in self.api_key

    def _call_model(self, model_name: str, prompt: str) -> dict[str, Any] | None:
        clean_model = model_name.removeprefix("models/")
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{clean_model}:generateContent"
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace")[:300]
            logger.warning("Gemini HTTP %s op %s: %s", exc.code, clean_model, err)
            return None
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.warning("Gemini netwerkfout op %s: %s", clean_model, exc)
            return None
        finally:
            if self.request_delay_seconds > 0:
                time.sleep(self.request_delay_seconds)

        candidates = data.get("candidates") or []
        if not candidates:
            return None
        parts = (candidates[0].get("content") or {}).get("parts") or []
        raw_text = "".join(str(p.get("text") or "") for p in parts)
        return _extract_json_object(raw_text)

    def evaluate(self, listing: Listing) -> AIValuation | None:
        """Estimate value with Gemini and return an AIValuation ONLY if it passes all profit rules."""
        prompt = _build_prompt(listing, self.min_estimated_profit_eur)
        parsed: dict[str, Any] | None = None
        for attempt in range(2):
            for model_name in self.model_chain:
                parsed = self._call_model(model_name, prompt)
                if parsed is not None:
                    break
            if parsed is not None:
                break
            if attempt == 0:
                time.sleep(2.0)

        if parsed is None:
            raise TransientAIError(
                f"Alle Gemini-modellen tijdelijk niet beschikbaar voor {listing.item_id}"
            )

        return verify_valuation_rules(
            listing=listing,
            parsed=parsed,
            max_percent_of_retail=self.max_percent_of_retail,
            min_estimated_profit_eur=self.min_estimated_profit_eur,
            min_resale_for_bidding_eur=self.min_resale_for_bidding_eur,
            min_confidence=self.min_confidence,
        )


def verify_valuation_rules(
    listing: Listing,
    parsed: dict[str, Any],
    max_percent_of_retail: float = 50.0,
    min_estimated_profit_eur: float = 350.0,
    min_resale_for_bidding_eur: float = 750.0,
    min_confidence: str = "medium",
) -> AIValuation | None:
    """Apply deterministic Python math and profit rules on top of the AI JSON output."""
    if not parsed.get("is_real_fitness_equipment", False):
        return None

    confidence = str(parsed.get("confidence") or "low").lower()
    if CONFIDENCE_RANK.get(confidence, 0) < CONFIDENCE_RANK.get(min_confidence, 1):
        return None

    try:
        retail = float(parsed.get("estimated_retail_eur") or 0)
        resale = float(parsed.get("estimated_resale_eur") or 0)
    except (TypeError, ValueError):
        return None

    if retail <= 0 or resale <= 0:
        return None

    # Sanity cap: resale shouldn't exceed retail
    resale = min(resale, retail)

    product_summary = str(parsed.get("product_summary") or listing.title).strip()
    reasoning_nl = str(parsed.get("reasoning_nl") or "").strip()

    # Compute smart low opening offer
    raw_offer = parsed.get("suggested_opening_offer_eur")
    try:
        ai_offer = float(raw_offer) if raw_offer else 0.0
    except (TypeError, ValueError):
        ai_offer = 0.0

    max_offer_for_profit = max(50.0, resale - min_estimated_profit_eur - 50.0)
    max_offer_retail = max(50.0, retail * 0.40)
    capped_offer = min(max_offer_for_profit, max_offer_retail)
    suggested_offer = _round_to_25(
        min(ai_offer, capped_offer) if ai_offer > 0 else capped_offer
    )

    suggested_msg = str(parsed.get("suggested_message_nl") or "").strip()
    if not suggested_msg:
        suggested_msg = (
            f"Hoi! Ik heb interesse in de {product_summary}. "
            f"Ik kan hem snel bij je ophalen voor €{suggested_offer}, komen we daar samen uit?"
        )

    # Case A: Listing has a concrete price
    if listing.price_eur is not None:
        pct_of_retail = round((listing.price_eur / retail) * 100.0, 1)
        est_profit = round(resale - listing.price_eur, 0)

        if pct_of_retail > max_percent_of_retail:
            return None
        if est_profit < min_estimated_profit_eur:
            return None

        return AIValuation(
            product_summary=product_summary,
            is_real_fitness_equipment=True,
            estimated_retail_eur=round(retail, 0),
            estimated_resale_eur=round(resale, 0),
            confidence=confidence,
            reasoning_nl=reasoning_nl,
            percent_of_retail=pct_of_retail,
            estimated_profit_eur=est_profit,
            suggested_offer_eur=suggested_offer if listing.price_type != "FREE" else None,
            suggested_message_nl=suggested_msg if listing.price_type != "FREE" else None,
        )

    # Case B: Bidding / no fixed price — only alert if resale value is big enough for €350+ profit
    if resale < min_resale_for_bidding_eur:
        return None
    if (resale - suggested_offer) < min_estimated_profit_eur:
        return None

    return AIValuation(
        product_summary=product_summary,
        is_real_fitness_equipment=True,
        estimated_retail_eur=round(retail, 0),
        estimated_resale_eur=round(resale, 0),
        confidence=confidence,
        reasoning_nl=reasoning_nl,
        percent_of_retail=None,
        estimated_profit_eur=round(resale - suggested_offer, 0),
        suggested_offer_eur=suggested_offer,
        suggested_message_nl=suggested_msg,
    )
