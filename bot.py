"""Main runner for the Marktplaats & 2dehands Fitness Resell Bot."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from deals import DealMatch, evaluate_listing
from notifier import TelegramNotifier
from scraper import PLATFORM_CONFIG, fetch_listings
from storage import ListingStore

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
    with config_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def print_deal_console(match: DealMatch) -> None:
    listing = match.listing
    platform_name = PLATFORM_CONFIG[listing.platform]["name"]
    price_str = "Gratis" if listing.price_type == "FREE" else (
        f"€{listing.price_eur:g}" if listing.price_eur is not None else listing.price_type
    )
    dist_str = f" ({listing.distance_km:g} km)" if listing.distance_km is not None else ""
    print(f"\n[DEAL] [{platform_name}] {listing.search_name}")
    print(f"  Titel   : {listing.title}")
    print(f"  Prijs   : {price_str} [{listing.price_type}]")
    print(f"  Reden   : {match.reason}")
    print(f"  Locatie : {listing.city}{dist_str} | {listing.date_label}")
    print(f"  Link    : {listing.url}")


def _build_notifier(config: dict[str, Any]) -> TelegramNotifier:
    tg_cfg = config.get("telegram") or {}
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") or str(tg_cfg.get("bot_token") or "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or str(tg_cfg.get("chat_id") or "")
    return TelegramNotifier(bot_token=bot_token, chat_id=chat_id)


def run_bot(
    config: dict[str, Any],
    db_path: Path,
    dry_run: bool = False,
    seed_only: bool = False,
) -> int:
    notifier = _build_notifier(config)

    if not dry_run and not seed_only and not notifier.is_configured:
        logging.error(
            "Telegram is nog niet ingesteld in config.json (bot_token en chat_id). "
            "Gebruik --dry-run om eerst zonder Telegram te testen."
        )
        return 1

    platforms_cfg = config.get("platforms") or {}
    global_filters = config.get("global_filters") or {}
    searches = config.get("searches") or []
    request_delay = float(config.get("request_delay_seconds", 1.5))
    max_alerts_per_run = int(config.get("max_alerts_per_run", 20))

    total_fetched = 0
    total_new = 0
    total_deals = 0
    total_sent = 0

    with ListingStore(db_path) as store:
        for search_rule in searches:
            if not search_rule.get("enabled", True):
                continue

            search_name = str(search_rule.get("name") or search_rule.get("query") or "Zoekopdracht")
            query = str(search_rule.get("query") or "").strip()
            if not query:
                continue

            limit = int(search_rule.get("limit", 30))
            category_id = search_rule.get("category_id")
            allowed_platforms = search_rule.get("platforms") or list(platforms_cfg.keys())

            for platform in allowed_platforms:
                pcfg = platforms_cfg.get(platform) or {}
                if not pcfg.get("enabled", False):
                    continue

                postcode = str(pcfg.get("postcode") or "").strip() or None
                distance_km = pcfg.get("distance_km")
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
                    request_delay_seconds=request_delay,
                )
                total_fetched += len(listings)

                for listing in listings:
                    if store.is_seen(listing.platform, listing.item_id):
                        continue

                    total_new += 1

                    if seed_only:
                        store.mark_seen(listing, notified=False, deal_reason="seed")
                        continue

                    match = evaluate_listing(listing, search_rule, global_filters)
                    if match is None:
                        if not dry_run:
                            store.mark_seen(listing, notified=False)
                        continue

                    total_deals += 1
                    print_deal_console(match)

                    if dry_run:
                        continue

                    if total_sent >= max_alerts_per_run:
                        logging.warning(
                            "Limiet max_alerts_per_run (%d) bereikt; overige deals blijven voor de volgende run.",
                            max_alerts_per_run,
                        )
                        continue

                    ok = notifier.send_deal(match)
                    if ok:
                        total_sent += 1
                        store.mark_seen(listing, notified=True, deal_reason=match.reason)
                        time.sleep(0.5)
                    else:
                        logging.warning(
                            "Melding versturen mislukt voor %s; wordt volgende keer opnieuw geprobeerd.",
                            listing.url,
                        )

        logging.info(
            "Klaar | Opgehaald: %d | Nieuw: %d | Deals: %d | Verstuurd: %d | Totaal in DB: %d",
            total_fetched,
            total_new,
            total_deals,
            total_sent,
            store.count_seen(),
        )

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
        help="Sla alle huidige advertenties op als 'gezien' zonder meldingen te sturen (handig voor de allereerste keer).",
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
            "Je ontvangt hier straks automatisch meldingen bij goede deals op Marktplaats & 2dehands."
        )
        if ok:
            logging.info("Testbericht succesvol verzonden naar Telegram!")
            return 0
        logging.error("Testbericht kon niet worden verzonden. Controleer bot_token en chat_id.")
        return 1

    return run_bot(
        config=config,
        db_path=Path(args.db),
        dry_run=args.dry_run,
        seed_only=args.seed,
    )


if __name__ == "__main__":
    raise SystemExit(main())
