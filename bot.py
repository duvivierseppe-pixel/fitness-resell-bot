"""Main runner for the Marktplaats & 2dehands Fitness Resell Bot."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ai_evaluator import (
    GeminiValuator,
    TransientAIError,
    distance_extra_profit_eur,
    required_profit_for_stake,
)
from auctions import enrich_auction_lot, fetch_auction_lots
from deals import (
    DealMatch,
    evaluate_listing,
    parse_listing_age_days,
    resolve_free_listing_price,
)
from notifier import TelegramNotifier
from scraper import (
    PLATFORM_CONFIG,
    Listing,
    enrich_listing_details,
    fetch_coolblue_retail_price,
    fetch_listings,
    fetch_market_comps,
    haversine_km,
)
from storage import ListingStore
from tweakers import fetch_tweakers_listings

BASE_DIR = Path(__file__).resolve().parent


def setup_logging(log_file: Path, verbose: bool = False) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    # Under pythonw.exe (Task Scheduler), sys.stdout can be None
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise FileNotFoundError(
            f"Configbestand niet gevonden: {config_path}. "
            "Kopieer config.example.json naar config.json en vul je instellingen in."
        )
    with config_path.open("r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def print_deal_console(match: DealMatch) -> None:
    listing = match.listing
    platform_name = PLATFORM_CONFIG[listing.platform]["name"]
    price_str = (
        "Gratis"
        if listing.price_type == "FREE"
        else (
            f"€{listing.price_eur:g}"
            if listing.price_eur is not None
            else listing.price_type
        )
    )
    dist_str = (
        f" ({listing.distance_km:g} km)" if listing.distance_km is not None else ""
    )
    print(f"\n[DEAL] [{platform_name}] {listing.search_name}")
    print(f"  Titel   : {listing.title}")
    print(f"  Prijs   : {price_str} [{listing.price_type}]")
    if match.ai_valuation is not None:
        ai = match.ai_valuation
        pct = f" ({ai.percent_of_retail:g}%)" if ai.percent_of_retail is not None else ""
        print(f"  Nieuw   : ~€{ai.estimated_retail_eur:g}{pct} | Resell: ~€{ai.estimated_resale_eur:g} | Winst: ~€{ai.estimated_profit_eur:g}")
        print(f"  AI      : {ai.reasoning_nl}")
        if ai.suggested_message_nl:
            print(f"  Bod (€{ai.suggested_offer_eur}): {ai.suggested_message_nl}")
    else:
        print(f"  Reden   : {match.reason}")
    print(f"  Locatie : {listing.city}{dist_str} | {listing.date_label}")
    print(f"  Link    : {listing.url}")


def _build_notifier(config: dict[str, Any]) -> TelegramNotifier:
    tg_cfg = config.get("telegram") or {}
    home_cfg = config.get("home_location") or {}
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") or str(
        tg_cfg.get("bot_token") or ""
    )
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or str(tg_cfg.get("chat_id") or "")
    return TelegramNotifier(
        bot_token=bot_token,
        chat_id=chat_id,
        home_name=str(home_cfg.get("name") or ""),
        car_name=str(home_cfg.get("car_name") or "BMW X3"),
        fuel_l_per_100km=float(home_cfg.get("fuel_l_per_100km", 8.5)),
        fuel_price_eur_per_l=float(home_cfg.get("fuel_price_eur_per_l", 1.70)),
    )


def _build_valuator(config: dict[str, Any]) -> GeminiValuator | None:
    ai_cfg = config.get("ai_valuation") or {}
    if not ai_cfg.get("enabled", False):
        return None
    api_key = os.environ.get("GEMINI_API_KEY") or str(ai_cfg.get("api_key") or "")
    valuator = GeminiValuator(
        api_key=api_key,
        model=str(ai_cfg.get("model") or "gemini-3-flash-preview"),
        fallback_model=str(ai_cfg.get("fallback_model") or "gemini-3.5-flash-lite"),
        max_percent_of_retail=float(ai_cfg.get("max_percent_of_retail", 50.0)),
        min_estimated_profit_eur=float(ai_cfg.get("min_estimated_profit_eur", 350.0)),
        min_resale_for_bidding_eur=float(
            ai_cfg.get("min_resale_for_bidding_eur", 850.0)
        ),
        min_roi_percent=float(ai_cfg.get("min_roi_percent", 50.0)),
        min_confidence=str(ai_cfg.get("min_confidence") or "medium"),
        min_confidence_bidding=str(ai_cfg.get("min_confidence_bidding") or "medium"),
        min_resale_demand=str(ai_cfg.get("min_resale_demand") or "high"),
        allow_hidden_gems=bool(ai_cfg.get("allow_hidden_gems", True)),
        use_vision=bool(ai_cfg.get("use_vision", True)),
        max_images=int(ai_cfg.get("max_images", 3)),
        request_delay_seconds=float(ai_cfg.get("request_delay_seconds", 1.0)),
    )
    if not valuator.is_configured:
        logging.warning(
            "ai_valuation staat aan maar GEMINI_API_KEY ontbreekt; AI-waardecheck wordt overgeslagen."
        )
        return None
    return valuator


_GENERIC_QUERIES = {"", "fitness", "homegym", "gewichten", "tweakers"}


def _rule_allows_platform(
    rule: dict[str, Any], platform: str, platforms_cfg: dict[str, Any]
) -> bool:
    allowed = rule.get("platforms")
    if allowed:
        if platform in ("vavato", "troostwijk"):
            return "auctions" in allowed
        return platform in allowed
    return platform in ("marktplaats", "2dehands") and bool(
        (platforms_cfg.get(platform) or {}).get("enabled", False)
    )


def _rule_matches_listing_text(rule: dict[str, Any], listing: Listing) -> bool:
    """Check if an extra search rule's query or must_include_any matches the listing text."""
    if rule.get("free_only", False):
        return False
    full_text = f"{listing.title} {listing.description}".lower()
    must_any = [
        str(k).strip().lower()
        for k in (rule.get("must_include_any") or [])
        if str(k).strip()
    ]
    if must_any and any(kw in full_text for kw in must_any):
        return True
    query = str(rule.get("query") or "").strip().lower()
    if query:
        tokens = [t for t in query.split() if len(t) >= 2]
        if tokens and all(tok in full_text for tok in tokens):
            return True
    return False


def _rule_specificity_key(rule: dict[str, Any], match: DealMatch) -> tuple[int, int, int]:
    """Higher tuple = more specific/preferred search rule when multiple rules match."""
    query = str(rule.get("query") or "").strip().lower()
    has_must = 1 if rule.get("must_include_any") else 0
    is_specific_query = 1 if query not in _GENERIC_QUERIES else 0
    has_kg = 1 if match.detected_kg is not None else 0
    return (has_must, is_specific_query, has_kg)


def evaluate_against_all_rules(
    fetched_pairs: list[tuple[Listing, dict[str, Any]]],
    all_enabled_rules: list[dict[str, Any]],
    global_filters: dict[str, Any],
    platforms_cfg: dict[str, Any],
) -> tuple[Listing, dict[str, Any], DealMatch] | None:
    """
    Evaluate a unique listing against ALL search rules that fetched it PLUS any other
    compatible search rules matching its title/description, returning the best match.
    """
    if not fetched_pairs:
        return None

    base_listing = fetched_pairs[0][0]
    candidate_rules: list[tuple[Listing, dict[str, Any]]] = []
    seen_rule_ids: set[int] = set()

    for lst, rule in fetched_pairs:
        rid = id(rule)
        if rid not in seen_rule_ids:
            seen_rule_ids.add(rid)
            candidate_rules.append((lst, rule))

    for rule in all_enabled_rules:
        rid = id(rule)
        if rid in seen_rule_ids:
            continue
        if not _rule_allows_platform(rule, base_listing.platform, platforms_cfg):
            continue
        if not _rule_matches_listing_text(rule, base_listing):
            continue
        rule_name = str(rule.get("name") or rule.get("query") or base_listing.search_name)
        seen_rule_ids.add(rid)
        candidate_rules.append((replace(base_listing, search_name=rule_name), rule))

    matches: list[tuple[tuple[int, int, int], Listing, dict[str, Any], DealMatch]] = []
    for cand_listing, rule in candidate_rules:
        match = evaluate_listing(cand_listing, rule, global_filters)
        if match is not None:
            matches.append((_rule_specificity_key(rule, match), cand_listing, rule, match))

    if not matches:
        return None

    matches.sort(key=lambda item: item[0], reverse=True)
    _, win_listing, win_rule, win_match = matches[0]
    return win_listing, win_rule, win_match


def candidate_priority_key(listing: Listing) -> tuple[int, int, int, float]:
    """
    Sort candidates so the highest-opportunity deals go to Gemini AI first:
    1. Local within 30 km of home first
    2. Freshness (Vandaag=0, Gisteren=1, Eergisteren=2, ...)
    3. Urgent events first (fresh >=15% price drop, FREE, or auction closing <= 6h)
    4. Closest distance to home
    """
    local_rank = 0 if listing.is_local else 1
    age = parse_listing_age_days(listing.date_label)
    age_rank = age if age is not None else (0 if listing.price_type == "AUCTION" else 2)
    is_urgent = (
        listing.previous_price_eur is not None
        or listing.price_type == "FREE"
        or (listing.auction_hours_left is not None and listing.auction_hours_left <= 6.0)
    )
    urgent_rank = 0 if is_urgent else 1
    dist_rank = (
        float(listing.distance_from_home_km)
        if listing.distance_from_home_km is not None
        else 9999.0
    )
    return (local_rank, age_rank, urgent_rank, dist_rank)


def run_bot(
    config: dict[str, Any],
    db_path: Path,
    dry_run: bool = False,
    seed_only: bool = False,
    max_ai_override: int | None = None,
) -> int:
    notifier = _build_notifier(config)
    valuator = None if seed_only else _build_valuator(config)

    if not dry_run and not seed_only and not notifier.is_configured:
        logging.error(
            "Telegram is nog niet ingesteld in config.json (bot_token en chat_id). "
            "Gebruik --dry-run om eerst zonder Telegram te testen."
        )
        return 1

    platforms_cfg = config.get("platforms") or {}
    global_filters = config.get("global_filters") or {}
    searches = config.get("searches") or []
    request_delay = float(config.get("request_delay_seconds", 0.5))
    max_alerts_per_run = int(config.get("max_alerts_per_run", 15))
    min_price_drop_pct = float(config.get("min_price_drop_percent", 15.0))
    ai_cfg = config.get("ai_valuation") or {}
    home_cfg = config.get("home_location") or {}
    summary_cfg = config.get("daily_summary") or {}
    home_lat = home_cfg.get("latitude")
    home_lon = home_cfg.get("longitude")
    local_radius_km = float(home_cfg.get("local_radius_km", 30.0))
    local_min_profit = home_cfg.get("local_min_estimated_profit_eur")
    local_min_resale_bidding = home_cfg.get("local_min_resale_for_bidding_eur")
    max_ai_calls = (
        max_ai_override
        if max_ai_override is not None
        else int(ai_cfg.get("max_ai_calls_per_run", 35))
    )

    total_fetched = 0
    total_new = 0
    total_local_new = 0
    total_price_drops = 0
    total_candidates = 0
    total_ai_checked = 0
    total_deals = 0
    total_sent = 0
    enabled_searches = [r for r in searches if r.get("enabled", True)]
    rules_by_name: dict[str, dict[str, Any]] = {
        str(r.get("name") or r.get("query") or "Zoekopdracht"): r
        for r in enabled_searches
    }
    fetched_by_key: dict[str, list[tuple[Listing, dict[str, Any]]]] = {}
    status_by_key: dict[str, tuple[str, float | None]] = {}
    skipped_keys: set[str] = set()
    pending_candidates: list[tuple[Listing, dict[str, Any], DealMatch]] = []

    with ListingStore(db_path) as store:
        # Phase 1A: Fetch all searches and collect EVERY (listing, search_rule) pair per unique_key
        # without marking seen prematurely after the first rule!
        for search_rule in enabled_searches:
            search_name = str(
                search_rule.get("name") or search_rule.get("query") or "Zoekopdracht"
            )
            query = str(search_rule.get("query") or "").strip()
            category_id = search_rule.get("category_id")
            free_only = bool(search_rule.get("free_only", False))
            if not query and category_id is None:
                continue

            limit = int(search_rule.get("limit", 30))
            allowed_platforms = search_rule.get("platforms") or [
                p for p in platforms_cfg.keys() if p not in ("auctions", "tweakers")
            ]

            for platform in allowed_platforms:
                pcfg = platforms_cfg.get(platform) or {}
                if not pcfg.get("enabled", False):
                    continue

                if platform == "auctions":
                    countries = tuple(pcfg.get("countries") or ["be", "nl"])
                    max_hours = float(
                        search_rule.get(
                            "max_hours_until_close",
                            pcfg.get("max_hours_until_close", 48.0),
                        )
                    )
                    fee_mult = float(pcfg.get("fee_multiplier", 1.42))
                    listings = fetch_auction_lots(
                        query=query,
                        search_name=search_name,
                        allowed_countries=countries,
                        max_hours_until_close=max_hours,
                        fee_multiplier=fee_mult,
                        limit=limit,
                        request_delay_seconds=request_delay,
                    )
                elif platform == "tweakers":
                    listings = fetch_tweakers_listings(
                        search_name=search_name,
                        limit=limit,
                        request_delay_seconds=request_delay,
                    )
                else:
                    postcode = (
                        str(search_rule.get("postcode") or pcfg.get("postcode") or "").strip()
                        or None
                    )
                    distance_km = search_rule.get("distance_km", pcfg.get("distance_km"))
                    if distance_km is not None:
                        distance_km = int(distance_km)

                    listings = fetch_listings(
                        platform=platform,
                        query=query,
                        search_name=search_name,
                        limit=limit,
                        postcode=postcode,
                        distance_km=distance_km,
                        category_id=category_id,
                        free_only=free_only,
                        request_delay_seconds=request_delay,
                    )
                total_fetched += len(listings)

                for listing in listings:
                    ukey = listing.unique_key
                    if ukey in skipped_keys:
                        continue

                    if ukey not in status_by_key:
                        status, prev_price = store.check_status(
                            listing.platform,
                            listing.item_id,
                            listing.price_eur,
                            min_drop_pct=min_price_drop_pct,
                        )
                        if status == "seen":
                            skipped_keys.add(ukey)
                            continue

                        if status == "new" and store.was_notified_duplicate(
                            listing.title,
                            listing.seller_name,
                            listing.price_eur,
                            min_drop_pct=min_price_drop_pct,
                        ):
                            skipped_keys.add(ukey)
                            if not dry_run:
                                store.mark_seen(
                                    listing, notified=False, deal_reason="duplicate_repost"
                                )
                                store.remove_from_queue(listing.platform, listing.item_id)
                            continue

                        status_by_key[ukey] = (status, prev_price)
                    else:
                        status, prev_price = status_by_key[ukey]

                    # Tag distance from home location (e.g. Tremelo) for local €100 profit rule
                    if (
                        home_lat is not None
                        and home_lon is not None
                        and listing.latitude is not None
                        and listing.longitude is not None
                    ):
                        dist_home = haversine_km(
                            float(home_lat),
                            float(home_lon),
                            listing.latitude,
                            listing.longitude,
                        )
                        listing = replace(
                            listing,
                            distance_from_home_km=dist_home,
                            is_local=(dist_home <= local_radius_km),
                        )

                    if status == "price_drop" and prev_price is not None:
                        listing = replace(listing, previous_price_eur=prev_price)

                    fetched_by_key.setdefault(ukey, []).append((listing, search_rule))

        # Phase 1B: Evaluate each unique listing against ALL matching search rules!
        # Only mark as seen if NO rule matches at all.
        for ukey, pairs in fetched_by_key.items():
            base_listing = pairs[0][0]
            status, _ = status_by_key[ukey]
            if status == "price_drop":
                total_price_drops += 1
            else:
                total_new += 1
                if base_listing.is_local:
                    total_local_new += 1

            if seed_only:
                store.mark_seen(base_listing, notified=False, deal_reason="seed")
                store.remove_from_queue(base_listing.platform, base_listing.item_id)
                continue

            best = evaluate_against_all_rules(
                fetched_pairs=pairs,
                all_enabled_rules=enabled_searches,
                global_filters=global_filters,
                platforms_cfg=platforms_cfg,
            )
            if best is None:
                if not dry_run:
                    store.mark_seen(base_listing, notified=False)
                    store.remove_from_queue(base_listing.platform, base_listing.item_id)
                continue

            total_candidates += 1
            pending_candidates.append(best)

        # Phase 2A: Merge persisted overflow candidates from previous runs' queue
        if not seed_only:
            queued_items = store.load_queued_candidates()
            queued_loaded = 0
            for q_listing, q_search_name, q_reason, q_kg, q_ppkg in queued_items:
                if q_listing.unique_key in fetched_by_key or q_listing.unique_key in skipped_keys:
                    continue
                q_status, _ = store.check_status(
                    q_listing.platform,
                    q_listing.item_id,
                    q_listing.price_eur,
                    min_drop_pct=min_price_drop_pct,
                )
                if q_status == "seen":
                    if not dry_run:
                        store.remove_from_queue(q_listing.platform, q_listing.item_id)
                    continue
                q_rule = rules_by_name.get(q_search_name, {})
                q_match = DealMatch(
                    listing=q_listing,
                    reason=q_reason or "Uit wachtrij",
                    detected_kg=q_kg,
                    price_per_kg=q_ppkg,
                )
                pending_candidates.append((q_listing, q_rule, q_match))
                queued_loaded += 1
            if queued_loaded > 0:
                logging.info(
                    "Wachtrij: %d eerder uitgestelde kandidaten geladen voor beoordeling.",
                    queued_loaded,
                )

        # Phase 2B: Prioritize freshest & closest local candidates first for AI valuation!
        pending_candidates.sort(key=lambda item: candidate_priority_key(item[0]))

        def _enqueue_remaining(start_idx: int) -> int:
            if dry_run:
                return 0
            saved = 0
            for rem_listing, rem_rule, rem_match in pending_candidates[start_idx:]:
                rem_name = str(
                    rem_rule.get("name")
                    or rem_rule.get("query")
                    or rem_listing.search_name
                )
                store.enqueue_candidate(
                    rem_listing,
                    search_name=rem_name,
                    match_reason=rem_match.reason,
                    detected_kg=rem_match.detected_kg,
                    price_per_kg=rem_match.price_per_kg,
                )
                saved += 1
            return saved

        for idx, (listing, search_rule, match) in enumerate(pending_candidates):
            # Run Gemini AI retail-price & profit valuation when enabled
            if valuator is not None:
                if total_ai_checked >= max_ai_calls:
                    queued_now = _enqueue_remaining(idx)
                    logging.info(
                        "Limiet max_ai_calls_per_run (%d) bereikt; %d overige kandidaten opgeslagen in wachtrij voor volgende run.",
                        max_ai_calls,
                        queued_now,
                    )
                    break

                total_ai_checked += 1
                # Fetch full untruncated description + current bids + views/favs before AI valuation
                was_listed_free = listing.price_type == "FREE"
                if listing.price_type == "AUCTION":
                    listing = enrich_auction_lot(listing)
                else:
                    listing = enrich_listing_details(listing)
                    if listing.price_type == "FREE":
                        listing = resolve_free_listing_price(listing)
                if global_filters.get("exclude_reserved", True) and listing.is_reserved:
                    if not dry_run:
                        store.mark_seen(listing, notified=False, deal_reason="reserved")
                        store.remove_from_queue(listing.platform, listing.item_id)
                    continue

                # Re-check exact age after enrichment (catches bumped old ads that faked "Vandaag")
                max_age_days = search_rule.get(
                    "max_listing_age_days", global_filters.get("max_listing_age_days")
                )
                if (
                    max_age_days is not None
                    and listing.price_type != "AUCTION"
                    and listing.previous_price_eur is None
                ):
                    exact_age = parse_listing_age_days(listing.date_label)
                    if exact_age is not None and exact_age > int(max_age_days):
                        if not dry_run:
                            store.mark_seen(listing, notified=False, deal_reason="bumped_too_old")
                            store.remove_from_queue(listing.platform, listing.item_id)
                        continue

                try:
                    valuation = valuator.evaluate(
                        listing,
                        min_profit_override=(
                            float(local_min_profit)
                            if listing.is_local and local_min_profit is not None
                            else None
                        ),
                        min_resale_bidding_override=(
                            float(local_min_resale_bidding)
                            if listing.is_local and local_min_resale_bidding is not None
                            else None
                        ),
                    )
                except TransientAIError as exc:
                    logging.warning(
                        "Tijdelijke AI-fout (%s) — advertentie opgeslagen in wachtrij voor volgende run.",
                        exc,
                    )
                    if not dry_run:
                        store.enqueue_candidate(
                            listing,
                            search_name=str(
                                search_rule.get("name")
                                or search_rule.get("query")
                                or listing.search_name
                            ),
                            match_reason=match.reason,
                            detected_kg=match.detected_kg,
                            price_per_kg=match.price_per_kg,
                        )
                    continue
                if valuation is None:
                    logging.debug(
                        "AI afgewezen: %s (€%s)",
                        listing.title,
                        listing.price_eur,
                    )
                    if not dry_run:
                        store.mark_seen(
                            listing, notified=False, deal_reason="ai_rejected"
                        )
                        store.remove_from_queue(listing.platform, listing.item_id)
                    continue

                # If listing was marked FREE, but regex or Gemini found a real price in description,
                # ensure the displayed price & badge reflect the real price (never "GRATIS")!
                if was_listed_free:
                    if (
                        valuation.effective_asking_price_eur is not None
                        and valuation.effective_asking_price_eur > 0
                    ):
                        if listing.price_type == "FREE":
                            listing = replace(
                                listing,
                                price_eur=valuation.effective_asking_price_eur,
                                price_type="SEE_DESCRIPTION",
                            )
                        if not valuation.price_note_nl:
                            valuation = replace(
                                valuation,
                                price_note_nl=(
                                    f"Stond als Gratis, maar in beschrijving staat €{valuation.effective_asking_price_eur:g}"
                                ),
                            )
                    elif valuation.effective_asking_price_eur is None and listing.price_type == "FREE":
                        listing = replace(
                            listing, price_eur=None, price_type="BID"
                        )

                # Live Coolblue.be retail price check (prevents outdated MSRP overestimates!)
                comp_query = valuation.market_search_query or listing.title
                live_retail = fetch_coolblue_retail_price(
                    comp_query,
                    min_plausible_eur=max(80.0, valuation.estimated_retail_eur * 0.30),
                )
                if live_retail is not None:
                    _, cb_price = live_retail
                    if cb_price < valuation.estimated_retail_eur:
                        eff_p = valuation.effective_asking_price_eur
                        new_pct = (
                            round((eff_p / cb_price) * 100.0, 1)
                            if eff_p is not None and cb_price > 0
                            else None
                        )
                        if (
                            new_pct is not None
                            and new_pct > valuator.max_percent_of_retail
                        ):
                            logging.info(
                                "Coolblue nieuwprijs-check afgewezen: %s (prijs €%g is %g%% van Coolblue live €%g)",
                                listing.title,
                                eff_p,
                                new_pct,
                                cb_price,
                            )
                            if not dry_run:
                                store.mark_seen(
                                    listing,
                                    notified=False,
                                    deal_reason="coolblue_retail_rejected",
                                )
                                store.remove_from_queue(listing.platform, listing.item_id)
                            continue
                        valuation = replace(
                            valuation,
                            estimated_retail_eur=round(cb_price, 0),
                            percent_of_retail=new_pct,
                            retail_price_source="Coolblue live",
                        )

                # Live comparable market-price check on 2dehands / Marktplaats
                comp_platform = (
                    listing.platform
                    if listing.platform in ("marktplaats", "2dehands")
                    else ("2dehands" if listing.country == "België" else "marktplaats")
                )
                comps = fetch_market_comps(
                    platform=comp_platform,
                    model_query=comp_query,
                    exclude_item_id=listing.item_id,
                    min_price_eur=max(25.0, valuation.estimated_resale_eur * 0.25),
                    max_price_eur=max(
                        valuation.estimated_retail_eur * 1.4,
                        valuation.estimated_resale_eur * 2.2,
                    ),
                    request_delay_seconds=request_delay,
                    target_condition=listing.condition,
                )
                if comps is not None:
                    base_required_profit = (
                        float(local_min_profit)
                        if listing.is_local and local_min_profit is not None
                        else valuator.min_estimated_profit_eur
                    )
                    comp_median = float(comps["median_eur"])
                    eff_p = valuation.effective_asking_price_eur
                    speed_mult = 1.30 if valuation.sell_speed == "moderate" else 1.0
                    roi_min = float(getattr(valuator, "min_roi_percent", 50.0)) * speed_mult
                    req_base_profit = base_required_profit * speed_mult
                    dist_extra = distance_extra_profit_eur(listing.distance_from_home_km)
                    required_profit = (
                        required_profit_for_stake(eff_p, req_base_profit, roi_min)
                        + dist_extra
                        if eff_p is not None
                        else req_base_profit + dist_extra
                    )
                    # Guardrail: reject if >= 3 strict comps show market median is way below needed profit/ROI
                    if (
                        int(comps["count"]) >= 3
                        and eff_p is not None
                        and (comp_median - eff_p) < (required_profit * 0.7)
                    ):
                        logging.info(
                            "Marktcheck afgewezen (%s): %s (prijs €%g vs live mediaan €%g op %d advertenties)",
                            comps.get("price_basis", "asking"),
                            listing.title,
                            eff_p,
                            comp_median,
                            int(comps["count"]),
                        )
                        if not dry_run:
                            store.mark_seen(
                                listing,
                                notified=False,
                                deal_reason="market_comp_rejected",
                            )
                            store.remove_from_queue(listing.platform, listing.item_id)
                        continue

                    valuation = replace(
                        valuation,
                        market_comps_count=int(comps["count"]),
                        market_comps_min_eur=float(comps["min_eur"]),
                        market_comps_median_eur=comp_median,
                        market_comps_max_eur=float(comps.get("max_eur") or comp_median),
                        market_comps_basis=str(comps.get("price_basis") or "asking"),
                        market_comps_sold_count=int(comps.get("sold_count") or 0),
                        market_comps_sold_median_eur=(
                            float(comps["sold_median_eur"])
                            if comps.get("sold_median_eur") is not None
                            else None
                        ),
                    )

                pct_txt = (
                    f"{valuation.percent_of_retail:g}% van nieuw (~€{valuation.estimated_retail_eur:g})"
                    if valuation.percent_of_retail is not None
                    else f"Bieden (nieuw ~€{valuation.estimated_retail_eur:g})"
                )
                match = replace(
                    match,
                    listing=listing,
                    reason=f"{pct_txt}, geschatte winst ~€{valuation.estimated_profit_eur:g}",
                    ai_valuation=valuation,
                )

            total_deals += 1
            print_deal_console(match)

            if dry_run:
                continue

            if total_sent >= max_alerts_per_run:
                queued_now = _enqueue_remaining(idx)
                logging.warning(
                    "Limiet max_alerts_per_run (%d) bereikt; %d overige deals opgeslagen in wachtrij voor volgende run.",
                    max_alerts_per_run,
                    queued_now,
                )
                break

            ok = notifier.send_deal(match)
            if ok:
                total_sent += 1
                store.mark_seen(listing, notified=True, deal_reason=match.reason)
                store.remove_from_queue(listing.platform, listing.item_id)
                time.sleep(0.5)
            else:
                logging.warning(
                    "Melding versturen mislukt voor %s; opgeslagen in wachtrij voor volgende run.",
                    listing.url,
                )
                store.enqueue_candidate(
                    listing,
                    search_name=str(
                        search_rule.get("name")
                        or search_rule.get("query")
                        or listing.search_name
                    ),
                    match_reason=match.reason,
                    detected_kg=match.detected_kg,
                    price_per_kg=match.price_per_kg,
                )

        logging.info(
            "Klaar | Opgehaald: %d | Nieuw: %d (lokaal: %d) | Prijsdalingen: %d | Kandidaten: %d | AI-gecheckt: %d | Topdeals: %d | Verstuurd: %d | Wachtrij: %d | DB: %d",
            total_fetched,
            total_new,
            total_local_new,
            total_price_drops,
            total_candidates,
            total_ai_checked,
            total_deals,
            total_sent,
            store.count_queued(),
            store.count_seen(),
        )

        # Record daily stats, update single pinned live status message, and send 20:00 summary
        if not dry_run and not seed_only:
            tz_offset = int(summary_cfg.get("timezone_offset_hours", 1))
            try:
                now_local = datetime.now(ZoneInfo("Europe/Brussels"))
            except Exception:
                now_local = datetime.now(timezone(timedelta(hours=tz_offset)))
            day_key = now_local.strftime("%Y-%m-%d")
            day_stats = store.record_run_stats(
                day_key=day_key,
                fetched=total_fetched,
                new_listings=total_new,
                local_new=total_local_new,
                price_drops=total_price_drops,
                ai_checked=total_ai_checked,
                deals_sent=total_sent,
            )

            # Update single pinned live status message in Telegram (keeps chat clean)
            raw_status_id = store.get_state("status_message_id")
            status_msg_id = int(raw_status_id) if raw_status_id and raw_status_id.isdigit() else None
            checked_label = now_local.strftime("%d-%m %H:%M")
            new_status_id = notifier.update_live_status(
                message_id=status_msg_id,
                checked_at_label=checked_label,
                day_stats=day_stats,
                run_fetched=total_fetched,
                run_new=total_new,
                run_local_new=total_local_new,
                run_price_drops=total_price_drops,
                run_deals_sent=total_sent,
            )
            if new_status_id is not None and new_status_id != status_msg_id:
                store.set_state("status_message_id", str(new_status_id))

            if (
                summary_cfg.get("enabled", False)
                and day_stats.get("summary_sent", 0) == 0
                and now_local.hour >= int(summary_cfg.get("hour_local", 20))
            ):
                if notifier.send_daily_summary(day_stats, day_key):
                    store.mark_summary_sent(day_key)
                    logging.info("Dagelijkse statusmelding verzonden voor %s.", day_key)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fitness Resell Bot voor Marktplaats.nl en 2dehands.be"
    )
    parser.add_argument(
        "--config",
        default=str(BASE_DIR / "config.json"),
        help="Pad naar config.json (standaard: ./config.json)",
    )
    parser.add_argument(
        "--db",
        default=str(BASE_DIR / "seen_listings.db"),
        help="Pad naar SQLite database (standaard: ./seen_listings.db)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Toon gevonden deals in de terminal zonder Telegram-meldingen of DB-updates.",
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Sla alle huidige advertenties op als 'gezien' zonder meldingen te sturen.",
    )
    parser.add_argument(
        "--max-ai",
        type=int,
        default=None,
        help="Overschrijf max aantal AI-beoordelingen voor deze run (handig bij testen).",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Stuur één testbericht naar Telegram om je bot_token en chat_id te controleren.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Toon uitgebreide debug-logging.",
    )
    args = parser.parse_args()

    setup_logging(BASE_DIR / "bot.log", verbose=args.verbose)
    config = load_config(Path(args.config))

    if args.test_telegram:
        notifier = _build_notifier(config)
        if not notifier.is_configured:
            logging.error("Vul eerst bot_token en chat_id in config.json in.")
            return 1
        ok = notifier.send_text(
            "✅ <b>Fitness Resell Bot is verbonden!</b>\n"
            "Je ontvangt hier straks automatisch meldingen bij topdeals op Marktplaats & 2dehands."
        )
        if ok:
            logging.info("Testbericht succesvol verzonden naar Telegram!")
            return 0
        logging.error(
            "Testbericht kon niet worden verzonden. Controleer bot_token en chat_id."
        )
        return 1

    return run_bot(
        config=config,
        db_path=Path(args.db),
        dry_run=args.dry_run,
        seed_only=args.seed,
        max_ai_override=args.max_ai,
    )


if __name__ == "__main__":
    raise SystemExit(main())
