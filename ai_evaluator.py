"""Multimodal Gemini AI retail/resale valuation, <50% deal check, and offer generator."""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from typing import Any

from pokemon_checker import CardPriceResult, is_pokemon_listing, lookup_bundle_cards
from scraper import DEFAULT_HEADERS, Listing

logger = logging.getLogger(__name__)

CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}
DEMAND_RANK = {"low": 0, "medium": 1, "high": 2}


class TransientAIError(RuntimeError):
    """Raised when Gemini API is temporarily unavailable (503/429/network)."""


@dataclass(frozen=True)
class AIValuation:
    """Structured valuation result produced by Gemini Vision + verified in Python."""

    product_summary: str
    is_real_fitness_equipment: bool
    effective_asking_price_eur: float | None
    price_note_nl: str | None
    estimated_retail_eur: float
    estimated_resale_eur: float
    resale_demand: str
    confidence: str
    reasoning_nl: str
    percent_of_retail: float | None
    estimated_profit_eur: float | None
    roi_percent: float | None = None
    suggested_offer_eur: int | None = None
    suggested_message_nl: str | None = None
    market_search_query: str = ""
    retail_price_source: str = ""
    market_comps_count: int | None = None
    market_comps_min_eur: float | None = None
    market_comps_median_eur: float | None = None
    market_comps_max_eur: float | None = None
    market_comps_basis: str = "asking"
    market_comps_sold_count: int = 0
    market_comps_sold_median_eur: float | None = None
    pokemon_authenticity: str | None = None
    pokemon_authenticity_note_nl: str | None = None
    pokemon_condition_grade: str | None = None
    pokemon_condition_note_nl: str | None = None
    pokemon_cards: tuple[dict[str, str], ...] = ()
    pokemon_card_prices: tuple[CardPriceResult, ...] = ()
    is_hidden_gem: bool = False
    buyer_question_nl: str | None = None
    estimated_weight_kg: float | None = None
    bmw_x3_fit: str | None = None
    bmw_x3_fit_note_nl: str | None = None
    sell_speed: str = "fast"
    sell_risk_nl: str | None = None


def distance_extra_profit_eur(distance_km: float | None) -> float:
    """
    Extra required profit for long drives beyond 60 km straight-line (~1u40+ H&T):
    +€2.00 per km straight-line above 60 km (+€50 per extra 25 km / ~40 min H&T).
    - <= 60 km: +€0 (local <=30 km uses €100 base; 31-60 km uses €350 base)
    -  80 km (~2u10 H&T): +€40
    - 100 km (~2u40 H&T): +€80
    - 140 km (~3u45 H&T): +€160
    - 200 km (~5u15 H&T): +€280
    """
    if distance_km is None or distance_km <= 60.0:
        return 0.0
    return round((float(distance_km) - 60.0) * 2.0, 2)


def required_profit_for_stake(
    stake_eur: float,
    base_min_profit_eur: float,
    min_roi_percent: float = 50.0,
) -> float:
    """
    Compute required minimum profit using progressive marginal ROI brackets so
    small/mid deals require strict ROI (default 50% up to €1.000) while huge
    high-absolute-profit deals (e.g. €10k -> €4k profit) are still accepted:
    - First €1.000 of stake: min_roi_percent (50%)
    - €1.000 .. €3.000:      35% marginal (scaled proportionally if min_roi_percent != 50)
    - Above €3.000:          25% marginal
    """
    if stake_eur <= 0 or min_roi_percent <= 0:
        return float(base_min_profit_eur)

    r1 = min_roi_percent / 100.0
    r2 = r1 * 0.70  # 35% when r1=50%
    r3 = r1 * 0.50  # 25% when r1=50%

    tier1 = min(stake_eur, 1000.0)
    tier2 = min(max(0.0, stake_eur - 1000.0), 2000.0)
    tier3 = max(0.0, stake_eur - 3000.0)
    roi_required = (tier1 * r1) + (tier2 * r2) + (tier3 * r3)
    return round(max(float(base_min_profit_eur), roi_required), 2)


def max_stake_for_resale(
    resale_eur: float,
    base_min_profit_eur: float,
    min_roi_percent: float = 50.0,
) -> float:
    """Inverse of required_profit_for_stake: highest buy price that still satisfies profit & tiered ROI."""
    if resale_eur <= base_min_profit_eur:
        return 0.0
    if min_roi_percent <= 0:
        return max(0.0, resale_eur - base_min_profit_eur)

    r1 = min_roi_percent / 100.0
    r2 = r1 * 0.70
    r3 = r1 * 0.50

    # Resale boundary at stake=1000 and stake=3000
    resale_at_1k = 1000.0 * (1.0 + r1)
    resale_at_3k = resale_at_1k + 2000.0 * (1.0 + r2)

    if resale_eur <= resale_at_1k:
        roi_cap = resale_eur / (1.0 + r1)
    elif resale_eur <= resale_at_3k:
        roi_cap = 1000.0 + (resale_eur - resale_at_1k) / (1.0 + r2)
    else:
        roi_cap = 3000.0 + (resale_eur - resale_at_3k) / (1.0 + r3)

    return max(0.0, min(resale_eur - base_min_profit_eur, roi_cap))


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


def _fetch_images_inline_parts(
    listing: Listing, max_images: int = 3
) -> list[dict[str, Any]]:
    """Download up to max_images listing photos as inlineData for Gemini Vision."""
    urls: list[str] = list(listing.image_urls[:max_images]) if listing.image_urls else []
    if not urls and listing.image_url:
        urls = [listing.image_url]

    parts: list[dict[str, Any]] = []
    for image_url in urls[:max_images]:
        req = urllib.request.Request(
            image_url,
            headers={"User-Agent": DEFAULT_HEADERS["User-Agent"], "Accept": "image/*"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                content_type = (
                    resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                )
                if not content_type.startswith("image/"):
                    continue
                raw = resp.read(1_500_000)  # cap at 1.5 MB per image
                if raw:
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": content_type,
                                "data": base64.b64encode(raw).decode("ascii"),
                            }
                        }
                    )
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError):
            continue
    return parts


def _build_prompt(
    listing: Listing, min_profit_eur: float, min_roi_percent: float = 50.0
) -> str:
    price_desc = (
        "Gratis (€0)"
        if listing.price_type == "FREE"
        else (
            f"€{listing.price_eur:g} (type: {listing.price_type})"
            if listing.price_eur is not None
            else f"Geen vaste prijs in prijsveld ({listing.price_type})"
        )
    )
    bid_lines: list[str] = []
    if listing.highest_bid_eur is not None:
        bid_lines.append(f"- Hoogste huidige bod op de site: €{listing.highest_bid_eur:g}")
    if listing.min_bid_eur is not None and listing.min_bid_eur > 0:
        bid_lines.append(f"- Minimumbod op de site: €{listing.min_bid_eur:g}")
    bid_block = ("\n" + "\n".join(bid_lines)) if bid_lines else ""

    condition = listing.condition or "Onbekend"
    desc = (listing.description or "")[:2000]
    pokemon_mode = is_pokemon_listing(listing.search_name, listing.title)
    pokemon_extra = ""
    pokemon_json_fields = ""
    if pokemon_mode:
        pokemon_extra = """
7. **EXTRA POKÉMON-CHECK (VERPLICHT bij Pokémon-advertenties):**
   - Inspecteer elke foto scherp op **nepkaarten (fakes)**:
     - Ontbrekende reliëf-textuur op Full Art / VMAX / Alt Art / GX / SIR kaarten → verdacht!
     - Verticale regenboog-/olieglans over de hele kaart, foute randkleur/dikte, verkeerd lettertype, spelfouten, onrealistische HP (bijv. 9999), gouden/zilveren/zwarte plastic AliExpress-kaarten → `pokemon_authenticity: "likely_fake"`.
     - Geef `pokemon_authenticity`: `"likely_real"` (duidelijk originele kaarten/textuur/randen), `"uncertain"` (te wazige foto's of twijfel), of `"likely_fake"` (duidelijk namaak/AliExpress/proxy).
   - Schat de **Cardmarket-staat** in (`pokemon_condition_grade`): `"NM"`, `"EX"`, `"GD"`, `"LP"`, `"PL"`, `"PO"`, `"MIXED"` of `"UNKNOWN"` (let op whitening op randen/hoeken, krassen, kreuken, sleeves/toploaders).
   - Noem in `pokemon_cards` tot maximaal 6 duidelijk leesbare/herkenbare waardevolle kaarten uit de foto's of tekst als `[{"name": "Umbreon VMAX", "number": "215"}]` (gebruik de Engelse kaartnaam + kaartnummer linksonder/rechtsonder indien zichtbaar; laat leeg `[]` als alleen vage bulk of sealed box).
"""
        pokemon_json_fields = """,
  "pokemon_authenticity": "likely_real|uncertain|likely_fake",
  "pokemon_authenticity_note_nl": "korte uitleg (max 1 zin) over echtheid/textuur/randen",
  "pokemon_condition_grade": "NM|EX|GD|LP|PL|PO|MIXED|UNKNOWN",
  "pokemon_condition_note_nl": "korte uitleg (max 1 zin) over staat/sleeves/whitening",
  "pokemon_cards": [{"name": "string", "number": "string"}]"""

    return f"""Je bent een keiharde, realistische tweedehands reseller in Nederland en België (2dehands & Marktplaats) gespecialiseerd in fitnessmateriaal, professioneel gereedschap, fietsen, koffiemachines, Apple/audio/gaming, Pokémon/Nintendo, tuin/BBQ en design.
Je koopt ALLEEN als je echt snel en betrouwbaar minstens €{int(min_profit_eur)} netto winst én een sterk rendement op je inleg kunt maken (min. {int(min_roi_percent)}% ROI t/m €1.000 inleg; bij grote partijen boven €1.000 loopt de vereiste % geleidelijk af naar ~30–40% omdat de absolute winst dan hoog genoeg is). Liever 10 twijfelgevallen afwijzen dan 1 slechte deal doorsturen!

Bekijk zowel de tekst ALS alle meegestuurde foto's (indien aanwezig — let op typeplaatjes, merk/model, accu's, accessoires, slijtage/schade en authenticiteit) zeer kritisch.

Advertentie:
- Platform: {listing.platform}
- Zoekcategorie: {listing.search_name}
- Titel: {listing.title}
- Volledige omschrijving:
{desc}
- Prijsveld: {price_desc}{bid_block}
- Staat: {condition}
- Locatie: {listing.city}

CRUCIALE REGELS (streng volgen):
1. **Lees de échte prijs uit de volledige omschrijving:**
   - Staat er bijv. "€150 per stuk" voor 3 stuks? Gebruik de totale prijs voor de set (OF beoordeel 1 stuk tegen 1 stuk nieuwprijs — VERGELIJK NOOIT een 1-stuk-prijs met een set-nieuwprijs!).
   - **LET OP BIJ `Gratis (€0)`:** Verkopers zetten vaak "Gratis" in het prijsveld maar zetten in de tekst toch een vraagprijs (bijv. "€250", "vraagprijs 180 euro", "bieden vanaf €100") of "niet gratis, doe een bod"! Pak dan ALTIJD die échte vraagprijs uit de tekst als `effective_asking_price_eur` (verwar dit NIET met "nieuwprijs €800" of "t.w.v. €500"!). Staat er "niet gratis / bieden" zonder bedrag, zet dan `effective_asking_price_eur` op `null` en zet in `price_note_nl`: "Niet echt gratis — bieden". Zet `effective_asking_price_eur` ALLEEN op `0` als het écht gratis af te halen is.
   - Staat er bij `SEE_DESCRIPTION` of `FAST_BID` toch een prijs in de tekst? Vul die in bij `effective_asking_price_eur`. Als er nergens een prijs staat, zet `effective_asking_price_eur` op `null`.
   - Zet in `price_note_nl` een korte notitie als de prijs afwijkt van het prijsveld (bijv. "Stond als Gratis, maar in beschrijving staat €250"), anders `""`.
2. **Realistische nieuwprijs & snelle doorverkoopwaarde (NL/BE):**
   - `estimated_retail_eur`: de **ACTUELE laagste online straatprijs in NL/BE van vandaag** (bijv. Bol/Coolblue/Hornbach/Google Shopping) — **NOOIT oude introductie-/adviesprijzen van 2–5 jaar geleden gebruiken!** (Bijv. een Worx Landroid Vision M600 kost nieuw online vaak ~€600–€750, niet de oude introductieprijs van €1.200.)
   - `estimated_resale_eur`: conservatieve prijs waarvoor je dit **binnen 1–2 weken** op 2dehands/Marktplaats daadwerkelijk verkoopt (NIET de hoogste vraagprijs!).
   - **VALKUILEN PER CATEGORIE (streng afwijzen of fors afwaarderen):**
     - *Fitness:* Oude (8–15 jaar oude) commerciële loopbanden/hometrainers/crosstrainers (Matrix/Technogym), gescheurde bekleding, oude PM2/PM3 monitors → `resale_demand: "low"`. **Gewichten / dumbbells / schijven:** tel ALTIJD het echte totaalgewicht in kg uit de beschrijving op! **Onpare / losse dumbbells (bijv. 1x 30kg, 1x 38kg zonder tweede stuk)** zijn moeilijk te verkopen en brengen max ~€1,20–€1,50/kg op! Realistische snelle doorverkoopprijs voor gebruikte dumbbells/schijven: normale merken ~€1,20–€1,80/kg, topmerken (Eleiko/Rogue/ATX) complete paren ~€2,50–€3,50/kg — **NOOIT** een klein los setje waarderen tegen de prijs van een complete sportschool-rack!
     - *Gereedschap (Festool/Makita/Milwaukee/DeWalt):* Kijk scherp of het **alleen body (zonder accu & lader)** is of een complete set met accu's/Systainer. Body-only kost nieuw veel minder!
     - *Fietsen / E-bikes:* Let op bouwjaar, staat, en bij e-bikes of accu + lader + sleutels aanwezig zijn (ontbrekende accu/lader/sleutels = `resale_demand: "low"`).
     - *Koffie (Sage/Jura/ECM/Rocket):* Oude modellen (bijv. Jura Impressa 10+ jaar oud) of meldingen van lekkage/storing/ontkalk-probleem → `resale_demand: "low"`.
     - *Apple / Audio / Gaming:* Oude Intel MacBooks (2012–2019), iCloud/MDM-lock, barst in scherm, losse lege doos, of namaak AirPods → afwijzen (`is_valid_resell_item: false` of `resale_demand: "low"`).
     - *Pokémon & Nintendo:* **PAS OP VOOR NAMAAK!** Gouden/regenboog AliExpress-kaarten, proxy's, nep-boosterboxen of bulk van alleen nieuwe common-kaartjes zonder waarde → `is_valid_resell_item: false`! Echte vintage verzamelingen (1999–2005), dure holo's/graded kaarten, sealed echte boxen, en Nintendo Switch OLED / GameCube / N64 / SNES / Game Boy / 3DS + originele topgames in goede staat → `resale_demand: "high"`.
     - *Tuin / BBQ / Design:* Gebarsten keramiek bij Kamado, robotmaaier zonder laadstation/pincode, merkloze imitatie-bureaustoel i.p.v. echte Herman Miller, oude Dyson V6/V7/V8 → `resale_demand: "low"`.
3. **`resale_demand` & `sell_speed` (ALGEMENE WINKELDOCHTER- & VERKOOPSNELHEIDSCHECK — geldt voor ALLE categorieën!):**
   - `resale_demand`:
     - `"high"`: Zeer gewild met actieve zoekers op 2dehands/Marktplaats.
     - `"medium"`: Solide interesse, OF een vage advertentie / zoldervondst waarvan het producttype populair is maar details nog nagevraagd moeten worden.
     - `"low"`: Oud, versleten, kapot of amper vraag.
   - `sell_speed` (realistische doorverkooptijd op 2dehands/Marktplaats — wees STRENG tegen winkeldochters!):
     - `"fast"` (**≤ 2 weken**): Compleet, gangbaar merk/model/maat, grote kopersgroep, makkelijk op te halen of te verzenden (bijv. Concept2 PM5, complete dumbbellparen, Makita/Festool met accu's, Switch OLED, Sage Barista, Apple M1–M4, gewilde Pokémon holo's).
     - `"moderate"` (**2–6 weken**): Prima verkoopbaar maar kleiner publiek of extra gedoe — bijv. groot demonteerbaar toestel (power rack, grote BBQ), niche topmerk, set met deels onpare/losse stukken naast een goede kern, of duurder toestel (>€1.500) met smallere markt.
     - `"slow"` (**> 6 weken / WINKELDOCHTER — wordt automatisch afgewezen!**): Zet ALTIJD op `"slow"` bij één of meer van deze rode vlaggen:
       - **Incompleet of onpaar:** vooral losse/onpare dumbbells, 1 enkele speaker i.p.v. paar, e-bike/gereedschap zonder accu/lader/sleutels, ontbrekende essentiële onderdelen.
       - **Logistieke nachtmerrie / enkel zakelijk:** loodzwaar commercieel toestel (>150 kg / past niet door normale deur / 380V / vaste wateraansluiting) waar bijna geen particulier op biedt.
       - **Incourante maat of te niche:** fietsmaat XS (<48 cm) of XXL (>62 cm), extreem niche/obscuur merk, of verouderd model waar bijna niemand op zoekt.
       - **Defect / ongetest / veel werk aan:** foutmelding, lekkage, zware roest, gescheurde bekleding, "werking onbekend" bij een duur apparaat.
   - `sell_risk_nl`: Als `sell_speed` `"moderate"` of `"slow"` is, geef in max 65 tekens de kernreden (bijv. `"Deels onpare dumbbells verkopen trager"` of `"Zwaar toestel (>160 kg), kleine kopersgroep"`). Bij `"fast"`, zet op `""`.
4. **`is_valid_resell_item`:** `false` bij losse accessoires/kabels/hoezen, lege dozen, kleding, namaak/replica, duidelijk kapotte rommel of zakelijke nieuwprijzen.
5. **`confidence` & `is_hidden_gem` (BELANGRIJK — VAGE ADVERTENTIES / HIDDEN GEMS):**
   - Verkopers die niet weten wat ze hebben zetten vaak **vage titels of weinig tekst** neer (*"oude kaarten van zolder"*, *"fitness spullen schuur opruiming"*, *"koffiemachine zilver"*, *"partij gereedschap van opa"*, *"bureaustoel zwart"*), onscherpe foto's of alleen *"bieden"*.
   - **WIJS EEN VAGE ADVERTENTIE NIET AF alleen omdat merk/modelnummer of details ontbreken!** Als de foto's of tekst echte signalen van verborgen waarde tonen (zwaar/degelijk materiaal, grote partij, vintage kaarten/map, degelijke machine, lage prijs/bieden), zet dan **`"is_hidden_gem": true`**, geef een nuchtere schatting van `estimated_retail_eur` & `estimated_resale_eur`, zet `resale_demand` op `"medium"` of `"high"`, en vul in **`"buyer_question_nl"`** **precies één korte, concrete koopvraag** in (max 70 tekens) waarmee de koper direct de echte waarde checkt (bijv. `"Zit de PM5-monitor erbij?"`, `"Welke accu's en lader zitten erbij?"`, `"Kun je een scherpe foto van de holo-kaarten sturen?"`). Bij een duidelijke niet-vage advertentie (`is_hidden_gem: false`), zet `buyer_question_nl` op `""`.
   - `"confidence"`: `"high"` als merk/model en staat duidelijk zijn, `"medium"` bij lichte onzekerheid, `"low"` bij vage advertenties / hidden gems zonder modelnummer.
6. **`suggested_opening_offer_eur`:** Een realistisch laag openingsbod waarmee je na doorverkoop minstens €{int(min_profit_eur)} winst overhoudt (altijd lager dan eventuele vraagprijs).
7. **BMW X3 laad- & gewichtscheck (`estimated_weight_kg`, `bmw_x3_fit`, `bmw_x3_fit_note_nl`):**
   - Schat het totale gewicht in kg (`estimated_weight_kg`, bijv. `120` voor 120 kg schijven, `185` voor commerciële loopband, `2` voor MacBook/Pokémon).
   - Beoordeel of het in een **BMW X3** past (laadruimte met achterbank plat: ~180 cm diep × 110 cm breed × 78 cm hoog, max ~500 kg laadvermogen; een 220 cm olympische stang past tussen de voorstoelen):
     - `"past_makkelijk"`: past zo in kofferbak of met achterbank plat (bijv. gereedschap, Pokémon, fiets met wiel eruit, Concept2 in 2 delen, dumbbells/schijven <450 kg).
     - `"past_gedemonteerd"`: past wél in de X3 maar moet eerst uit elkaar gehaald worden (bijv. power rack, halterbank, stang van 220 cm tussen voorstoelen).
     - `"aanhanger_nodig"`: te groot, te hoog of te zwaar (>500 kg) voor een X3 (bijv. commerciële loopband, complete sportschoolpartij, vaste cable crossover / leg press).
   - Geef in `bmw_x3_fit_note_nl` een superkorte praktische tip (max 55 tekens, bijv. `"Bank plat, past in 2 delen"` of `"Te groot/zwaar (~190 kg): busje/aanhanger"`).{pokemon_extra}

Antwoord UITSLUITEND met geldig JSON:
{{
  "product_summary": "string",
  "market_search_query": "korte 2-4 woorden zoekterm voor exact dit model op 2dehands/Marktplaats (bijv. 'Sage Barista Express' of 'Concept2 Model D PM5')",
  "is_valid_resell_item": true,
  "is_hidden_gem": false,
  "buyer_question_nl": "",
  "effective_asking_price_eur": null,
  "price_note_nl": "",
  "estimated_retail_eur": 0,
  "estimated_resale_eur": 0,
  "resale_demand": "high|medium|low",
  "sell_speed": "fast|moderate|slow",
  "sell_risk_nl": "",
  "confidence": "high|medium|low",
  "reasoning_nl": "string (max 2 nuchtere zinnen over echte marktwaarde, staat en risico's)",
  "suggested_opening_offer_eur": 0,
  "estimated_weight_kg": 0,
  "bmw_x3_fit": "past_makkelijk|past_gedemonteerd|aanhanger_nodig",
  "bmw_x3_fit_note_nl": "korte tip max 55 tekens"{pokemon_json_fields}
}}"""


def _build_offer_message(
    listing: Listing,
    product_summary: str,
    offer_eur: int,
    buyer_question_nl: str | None = None,
) -> str:
    """Generate a clean, natural Dutch offer message guaranteed to match offer_eur."""
    city_part = (
        f" in {listing.city}"
        if listing.city and listing.city.lower() != "onbekend"
        else ""
    )
    clean_summary = product_summary.strip().rstrip(".!?")
    q_part = ""
    if buyer_question_nl:
        q_clean = buyer_question_nl.strip().strip('"').strip("'")
        if q_clean:
            if not q_clean.endswith("?"):
                q_clean += "?"
            q_part = f" {q_clean}"
    return (
        f"Hoi! Ik heb serieuze interesse in de {clean_summary}.{q_part} "
        f"Ik kan hem snel bij je{city_part} ophalen voor €{offer_eur}, komen we daar samen uit?"
    )


class GeminiValuator:
    """Calls Gemini Vision REST API (stdlib only) to estimate retail & resale value."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3-flash-preview",
        fallback_model: str = "gemini-3.5-flash-lite",
        fallback_models: list[str] | None = None,
        max_percent_of_retail: float = 50.0,
        min_estimated_profit_eur: float = 350.0,
        min_resale_for_bidding_eur: float = 850.0,
        min_roi_percent: float = 50.0,
        min_confidence: str = "medium",
        min_confidence_bidding: str = "medium",
        min_resale_demand: str = "high",
        allow_hidden_gems: bool = True,
        use_vision: bool = True,
        max_images: int = 3,
        timeout_seconds: int = 35,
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
        self.min_roi_percent = float(min_roi_percent)
        self.min_confidence = min_confidence.lower()
        self.min_confidence_bidding = min_confidence_bidding.lower()
        self.min_resale_demand = min_resale_demand.lower()
        self.allow_hidden_gems = bool(allow_hidden_gems)
        self.use_vision = use_vision
        self.max_images = max(1, min(int(max_images), 5))
        self.timeout_seconds = timeout_seconds
        self.request_delay_seconds = request_delay_seconds

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key) and "PLAK_HIER" not in self.api_key

    def _call_model(
        self,
        model_name: str,
        prompt: str,
        image_parts: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        clean_model = model_name.removeprefix("models/")
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{clean_model}:generateContent"
        )
        parts: list[dict[str, Any]] = [{"text": prompt}]
        if image_parts:
            parts.extend(image_parts)

        payload = {
            "contents": [{"parts": parts}],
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
        out_parts = (candidates[0].get("content") or {}).get("parts") or []
        raw_text = "".join(str(p.get("text") or "") for p in out_parts)
        return _extract_json_object(raw_text)

    def evaluate(
        self,
        listing: Listing,
        min_profit_override: float | None = None,
        min_resale_bidding_override: float | None = None,
    ) -> AIValuation | None:
        """Estimate value with Gemini Vision and return AIValuation ONLY if all strict rules pass."""
        min_profit = (
            float(min_profit_override)
            if min_profit_override is not None
            else self.min_estimated_profit_eur
        )
        dist_extra = distance_extra_profit_eur(listing.distance_from_home_km)
        min_resale_bidding = (
            float(min_resale_bidding_override)
            if min_resale_bidding_override is not None
            else self.min_resale_for_bidding_eur
        )
        prompt = _build_prompt(listing, min_profit + dist_extra, self.min_roi_percent)
        img_limit = 5 if is_pokemon_listing(listing.search_name, listing.title) else self.max_images
        image_parts = (
            _fetch_images_inline_parts(listing, max_images=img_limit)
            if self.use_vision
            else []
        )

        parsed: dict[str, Any] | None = None
        for attempt in range(2):
            for model_name in self.model_chain:
                parsed = self._call_model(model_name, prompt, image_parts=image_parts)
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

        valuation = verify_valuation_rules(
            listing=listing,
            parsed=parsed,
            max_percent_of_retail=self.max_percent_of_retail,
            min_estimated_profit_eur=min_profit,
            min_resale_for_bidding_eur=min_resale_bidding,
            min_roi_percent=self.min_roi_percent,
            min_confidence=self.min_confidence,
            min_confidence_bidding=self.min_confidence_bidding,
            min_resale_demand=self.min_resale_demand,
            allow_hidden_gems=self.allow_hidden_gems,
        )
        if valuation is None:
            return None

        # Live Cardmarket EUR lookup via TCGdex for recognized Pokémon cards
        if valuation.pokemon_cards:
            card_prices = lookup_bundle_cards(
                list(valuation.pokemon_cards),
                condition_grade=valuation.pokemon_condition_grade or "UNKNOWN",
                max_cards=6,
            )
            if card_prices:
                valuation = replace(valuation, pokemon_card_prices=tuple(card_prices))
                # Guardrail: if listing is a single recognized card and live Cardmarket adjusted price
                # doesn't support needed profit, reject overestimate
                if (
                    len(valuation.pokemon_cards) == 1
                    and len(card_prices) == 1
                    and valuation.effective_asking_price_eur is not None
                    and (card_prices[0].adjusted_eur - valuation.effective_asking_price_eur)
                    < (min_profit * 0.65)
                ):
                    logger.info(
                        "Cardmarket-check afgewezen: %s (prijs €%g vs live CM aangepast €%g)",
                        listing.title,
                        valuation.effective_asking_price_eur,
                        card_prices[0].adjusted_eur,
                    )
                    return None

        return valuation


def verify_valuation_rules(
    listing: Listing,
    parsed: dict[str, Any],
    max_percent_of_retail: float = 50.0,
    min_estimated_profit_eur: float = 350.0,
    min_resale_for_bidding_eur: float = 850.0,
    min_roi_percent: float = 50.0,
    min_confidence: str = "medium",
    min_confidence_bidding: str = "medium",
    min_resale_demand: str = "high",
    allow_hidden_gems: bool = True,
) -> AIValuation | None:
    """Apply strict deterministic Python math & liquidity rules on top of AI JSON."""
    is_valid = parsed.get(
        "is_valid_resell_item", parsed.get("is_real_fitness_equipment", False)
    )
    if not is_valid:
        return None

    # Auto-reject obvious fake Pokémon cards/bundles
    poke_auth = str(parsed.get("pokemon_authenticity") or "").strip().lower() or None
    if poke_auth == "likely_fake":
        return None
    poke_auth_note = str(parsed.get("pokemon_authenticity_note_nl") or "").strip() or None
    poke_cond = str(parsed.get("pokemon_condition_grade") or "").strip().upper() or None
    poke_cond_note = str(parsed.get("pokemon_condition_note_nl") or "").strip() or None
    raw_cards = parsed.get("pokemon_cards")
    poke_cards: tuple[dict[str, str], ...] = ()
    if isinstance(raw_cards, list):
        cleaned_cards: list[dict[str, str]] = []
        for item in raw_cards[:8]:
            if isinstance(item, dict) and str(item.get("name") or "").strip():
                cleaned_cards.append(
                    {
                        "name": str(item.get("name") or "").strip(),
                        "number": str(item.get("number") or "").strip(),
                    }
                )
        poke_cards = tuple(cleaned_cards)

    is_hidden_gem = bool(parsed.get("is_hidden_gem", False))
    resale_demand = str(parsed.get("resale_demand") or "low").lower()
    # Hidden gems allow "medium" demand (never "low" unsellable junk!)
    effective_min_demand = (
        "medium" if (allow_hidden_gems and is_hidden_gem) else min_resale_demand
    )
    if DEMAND_RANK.get(resale_demand, 0) < DEMAND_RANK.get(effective_min_demand, 2):
        return None

    confidence = str(parsed.get("confidence") or "low").lower()
    try:
        retail = float(parsed.get("estimated_retail_eur") or 0)
        resale = float(parsed.get("estimated_resale_eur") or 0)
    except (TypeError, ValueError):
        return None

    if retail <= 0 or resale <= 0:
        return None
    resale = min(resale, retail)

    # Determine real effective asking price (text override > listing field, plus existing highest bid floor)
    raw_eff = parsed.get("effective_asking_price_eur")
    ai_eff_price: float | None = None
    if raw_eff is not None and raw_eff != "":
        try:
            val = float(raw_eff)
            if val >= 0:
                ai_eff_price = val
        except (TypeError, ValueError):
            pass

    price_note_nl = str(parsed.get("price_note_nl") or "").strip() or None

    if listing.price_type == "FREE":
        if ai_eff_price is not None and ai_eff_price > 0:
            # Falsely marked FREE: seller actually mentioned an asking price in description!
            effective_price: float | None = ai_eff_price
            if not price_note_nl:
                price_note_nl = f"Stond als Gratis, maar prijs uit beschrijving: €{ai_eff_price:g}"
        elif (
            raw_eff is None
            and price_note_nl
            and any(
                w in price_note_nl.lower()
                for w in ("niet gratis", "niet echt gratis", "bieden")
            )
        ):
            effective_price = None
        else:
            effective_price = 0.0
    elif ai_eff_price is not None and ai_eff_price > 0:
        # Take the higher of listed price vs extracted total price (catches "€150 per stuk = €450" & SEE_DESCRIPTION)
        effective_price = max(ai_eff_price, listing.price_eur or 0.0)
    else:
        effective_price = listing.price_eur

    # Factor in existing highest bid AND seller's minimum bid floor on Marktplaats/2dehands
    if listing.highest_bid_eur is not None and listing.highest_bid_eur > 0:
        effective_price = max(effective_price or 0.0, listing.highest_bid_eur)
    if listing.min_bid_eur is not None and listing.min_bid_eur > 0:
        effective_price = max(effective_price or 0.0, listing.min_bid_eur)

    # Hidden gems are allowed even with "low" confidence (vague title/photos = often the best bargains!)
    required_conf = (
        "low"
        if (allow_hidden_gems and is_hidden_gem)
        else (min_confidence if effective_price is not None else min_confidence_bidding)
    )
    if CONFIDENCE_RANK.get(confidence, 0) < CONFIDENCE_RANK.get(required_conf, 1):
        return None

    product_summary = str(parsed.get("product_summary") or listing.title).strip()
    market_search_query = str(parsed.get("market_search_query") or "").strip()[:60]
    reasoning_nl = str(parsed.get("reasoning_nl") or "").strip()
    raw_q = str(parsed.get("buyer_question_nl") or "").strip().strip('"').strip("'")
    buyer_question_nl = (raw_q[:80] if (is_hidden_gem and raw_q) else None)

    raw_weight = parsed.get("estimated_weight_kg")
    est_weight_kg: float | None = None
    if raw_weight is not None and raw_weight != "":
        try:
            w_val = float(raw_weight)
            if 0 < w_val <= 10000:
                est_weight_kg = round(w_val, 1)
        except (TypeError, ValueError):
            pass

    raw_fit = str(parsed.get("bmw_x3_fit") or "").strip().lower()
    bmw_x3_fit = (
        raw_fit
        if raw_fit in {"past_makkelijk", "past_gedemonteerd", "aanhanger_nodig"}
        else None
    )
    if est_weight_kg is not None and est_weight_kg > 500.0:
        bmw_x3_fit = "aanhanger_nodig"
    bmw_x3_fit_note = str(parsed.get("bmw_x3_fit_note_nl") or "").strip()[:70] or None

    # General illiquidity / slow-mover filter across ALL categories:
    # - "slow" (>6 weken / winkeldochter) -> ALWAYS rejected
    # - "moderate" (2-6 weken) OR trailer-required bulky item -> requires +30% extra profit margin!
    raw_speed = str(parsed.get("sell_speed") or "fast").strip().lower()
    sell_speed = raw_speed if raw_speed in {"fast", "moderate", "slow"} else "fast"
    sell_risk_nl = str(parsed.get("sell_risk_nl") or "").strip()[:70] or None
    if sell_speed == "slow":
        return None
    if bmw_x3_fit == "aanhanger_nodig" and sell_speed == "fast":
        sell_speed = "moderate"
        if not sell_risk_nl:
            sell_risk_nl = "Groot/zwaar (aanhanger nodig), kleinere kopersgroep"
    speed_profit_multiplier = 1.30 if sell_speed == "moderate" else 1.0
    effective_min_profit_eur = round(min_estimated_profit_eur * speed_profit_multiplier, 2)
    effective_min_roi_pct = round(min_roi_percent * speed_profit_multiplier, 2)
    dist_extra_eur = distance_extra_profit_eur(listing.distance_from_home_km)

    # Compute synchronized smart low opening offer
    raw_offer = parsed.get("suggested_opening_offer_eur")
    try:
        ai_offer = float(raw_offer) if raw_offer else 0.0
    except (TypeError, ValueError):
        ai_offer = 0.0

    max_offer_for_profit = max(
        50.0, resale - (effective_min_profit_eur + dist_extra_eur) - 50.0
    )
    max_offer_for_roi = max(
        50.0,
        max_stake_for_resale(
            max(0.0, resale - dist_extra_eur),
            effective_min_profit_eur,
            effective_min_roi_pct,
        ),
    )
    max_offer_retail = max(50.0, retail * 0.40)
    capped_offer = min(max_offer_for_profit, max_offer_for_roi, max_offer_retail)
    if effective_price is not None and effective_price > 0:
        capped_offer = min(capped_offer, effective_price)

    suggested_offer = _round_to_25(
        min(ai_offer, capped_offer) if ai_offer > 0 else capped_offer
    )
    if effective_price is not None and effective_price > 0:
        suggested_offer = min(suggested_offer, int(round(effective_price)))

    # If there's already a higher bid than our max profitable/ROI offer, skip!
    max_bid_allowed = min(max_offer_for_profit, max_offer_for_roi)
    if listing.highest_bid_eur is not None and listing.highest_bid_eur > max_bid_allowed:
        return None

    is_actually_free = (effective_price == 0.0)
    suggested_msg = (
        _build_offer_message(
            listing,
            product_summary,
            suggested_offer,
            buyer_question_nl=buyer_question_nl,
        )
        if not is_actually_free
        else None
    )

    # Case A: Concrete effective price (from price field, full description, or existing highest bid)
    if effective_price is not None:
        pct_of_retail = round((effective_price / retail) * 100.0, 1)
        est_profit = round(resale - effective_price, 0)
        required_profit = (
            required_profit_for_stake(
                effective_price, effective_min_profit_eur, effective_min_roi_pct
            )
            + dist_extra_eur
        )
        roi_pct = (
            round(((resale - effective_price) / effective_price) * 100.0, 0)
            if effective_price > 0
            else None
        )

        if pct_of_retail > max_percent_of_retail:
            return None
        if est_profit < required_profit:
            return None

        return AIValuation(
            product_summary=product_summary,
            is_real_fitness_equipment=True,
            effective_asking_price_eur=round(effective_price, 2),
            price_note_nl=price_note_nl,
            estimated_retail_eur=round(retail, 0),
            estimated_resale_eur=round(resale, 0),
            resale_demand=resale_demand,
            confidence=confidence,
            reasoning_nl=reasoning_nl,
            percent_of_retail=pct_of_retail,
            estimated_profit_eur=est_profit,
            roi_percent=roi_pct,
            suggested_offer_eur=suggested_offer if not is_actually_free else None,
            suggested_message_nl=suggested_msg,
            market_search_query=market_search_query,
            pokemon_authenticity=poke_auth,
            pokemon_authenticity_note_nl=poke_auth_note,
            pokemon_condition_grade=poke_cond,
            pokemon_condition_note_nl=poke_cond_note,
            pokemon_cards=poke_cards,
            is_hidden_gem=is_hidden_gem,
            buyer_question_nl=buyer_question_nl,
            estimated_weight_kg=est_weight_kg,
            bmw_x3_fit=bmw_x3_fit,
            bmw_x3_fit_note_nl=bmw_x3_fit_note,
            sell_speed=sell_speed,
            sell_risk_nl=sell_risk_nl if sell_speed != "fast" else None,
        )

    # Case B: True bidding with no price anywhere — hidden gems get slightly wider resale floor (0.75x)
    effective_min_bidding_resale = (
        min_resale_for_bidding_eur * 0.75
        if (allow_hidden_gems and is_hidden_gem)
        else min_resale_for_bidding_eur
    )
    if sell_speed == "moderate":
        effective_min_bidding_resale *= 1.15
    effective_min_bidding_resale += dist_extra_eur
    if resale < effective_min_bidding_resale:
        return None
    bid_profit = round(resale - suggested_offer, 0)
    required_bid_profit = (
        required_profit_for_stake(
            suggested_offer, effective_min_profit_eur, effective_min_roi_pct
        )
        + dist_extra_eur
    )
    if bid_profit < required_bid_profit:
        return None
    bid_roi_pct = (
        round(((resale - suggested_offer) / suggested_offer) * 100.0, 0)
        if suggested_offer > 0
        else None
    )

    return AIValuation(
        product_summary=product_summary,
        is_real_fitness_equipment=True,
        effective_asking_price_eur=None,
        price_note_nl=price_note_nl,
        estimated_retail_eur=round(retail, 0),
        estimated_resale_eur=round(resale, 0),
        resale_demand=resale_demand,
        confidence=confidence,
        reasoning_nl=reasoning_nl,
        percent_of_retail=None,
        estimated_profit_eur=bid_profit,
        roi_percent=bid_roi_pct,
        suggested_offer_eur=suggested_offer,
        suggested_message_nl=suggested_msg,
        market_search_query=market_search_query,
        pokemon_authenticity=poke_auth,
        pokemon_authenticity_note_nl=poke_auth_note,
        pokemon_condition_grade=poke_cond,
        pokemon_condition_note_nl=poke_cond_note,
        pokemon_cards=poke_cards,
        is_hidden_gem=is_hidden_gem,
        buyer_question_nl=buyer_question_nl,
        estimated_weight_kg=est_weight_kg,
        bmw_x3_fit=bmw_x3_fit,
        bmw_x3_fit_note_nl=bmw_x3_fit_note,
        sell_speed=sell_speed,
        sell_risk_nl=sell_risk_nl if sell_speed != "fast" else None,
    )
