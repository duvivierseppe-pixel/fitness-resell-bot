"""Unit tests for fitness resell deal detection and weight parsing."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from ai_evaluator import verify_valuation_rules
from deals import (
    DealMatch,
    estimate_total_weight_kg,
    evaluate_listing,
    extract_description_price,
    parse_listing_age_days,
    resolve_free_listing_price,
)
from notifier import build_deal_reply_markup, format_deal_html
from scraper import Listing, haversine_km
from storage import ListingStore


def make_listing(**overrides: object) -> Listing:
    defaults: dict[str, object] = {
        "platform": "marktplaats",
        "item_id": "m123456",
        "title": "Halterschijven 4x10 kg gietijzer",
        "description": "Nette staat, ophalen.",
        "price_eur": 45.0,
        "price_type": "FIXED",
        "city": "Utrecht",
        "country": "Nederland",
        "distance_km": 15.0,
        "date_label": "Vandaag",
        "url": "https://www.marktplaats.nl/a/m123456",
        "image_url": None,
        "seller_name": "Jan",
        "is_commercial": False,
        "is_reserved": False,
        "condition": "Gebruikt",
        "search_name": "Halterschijven",
    }
    defaults.update(overrides)
    return Listing(**defaults)  # type: ignore[arg-type]


class TestDealEvaluation(unittest.TestCase):
    def test_weight_extraction_patterns(self) -> None:
        self.assertEqual(estimate_total_weight_kg("2x20 kg dumbbells"), 40.0)
        self.assertEqual(
            estimate_total_weight_kg("Halterschijven 4 x 5 kg + 2 x 10 kg"), 40.0
        )
        self.assertEqual(
            estimate_total_weight_kg("Gewichtenset totaal 85 kg"), 85.0
        )
        self.assertEqual(
            estimate_total_weight_kg("Paar dumbbells 15 kg"), 30.0
        )
        self.assertIsNone(estimate_total_weight_kg("Mooie fitnessbank inklapbaar"))

    def test_price_per_kg_match(self) -> None:
        listing = make_listing(title="Halterschijven 4x10 kg", price_eur=48.0)
        rule = {
            "max_price_eur": 300,
            "max_price_per_kg": 1.5,
            "min_weight_kg": 20,
            "require_weight_for_kg_rule": True,
        }
        match = evaluate_listing(listing, rule, {"exclude_commercial": True})
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.detected_kg, 40.0)
        self.assertEqual(match.price_per_kg, 1.2)

    def test_price_per_kg_too_expensive(self) -> None:
        listing = make_listing(title="Halterschijven 2x10 kg", price_eur=60.0)
        rule = {
            "max_price_eur": 300,
            "max_price_per_kg": 1.5,
            "min_weight_kg": 20,
            "require_weight_for_kg_rule": True,
        }
        match = evaluate_listing(listing, rule, {"exclude_commercial": True})
        self.assertIsNone(match)

    def test_kg_rule_rejects_listing_without_weight(self) -> None:
        rack_only = make_listing(
            title="Dumbbell rek zonder dumbbells",
            description="Stevig rek voor 10 paar.",
            price_eur=50.0,
        )
        rule = {
            "max_price_eur": 700,
            "max_price_per_kg": 1.5,
            "min_weight_kg": 50,
            "require_weight_for_kg_rule": True,
        }
        self.assertIsNone(
            evaluate_listing(rack_only, rule, {"exclude_commercial": True})
        )

    def test_excludes_commercial_and_noise(self) -> None:
        commercial = make_listing(
            title="Concept2 Model D", price_eur=450.0, is_commercial=True
        )
        wanted = make_listing(
            title="GEZOCHT: Concept2 Model D", price_eur=450.0
        )
        reserved = make_listing(
            title="Concept2 Model D", price_eur=450.0, is_reserved=True
        )
        rule = {"max_price_eur": 600}
        gf = {
            "exclude_commercial": True,
            "exclude_reserved": True,
            "exclude_keywords": ["gezocht", "defect"],
        }
        self.assertIsNone(evaluate_listing(commercial, rule, gf))
        self.assertIsNone(evaluate_listing(wanted, rule, gf))
        self.assertIsNone(evaluate_listing(reserved, rule, gf))

    def test_fixed_price_and_free_match(self) -> None:
        concept2 = make_listing(title="Concept2 Model D PM5", price_eur=520.0)
        match = evaluate_listing(concept2, {"max_price_eur": 600}, {})
        self.assertIsNotNone(match)

        free_bench = make_listing(
            title="Gratis fitnessbank ophalen", price_eur=0.0, price_type="FREE"
        )
        free_match = evaluate_listing(
            free_bench, {"max_price_eur": 70}, {"allow_free": True}
        )
        self.assertIsNotNone(free_match)

    def test_ai_valuation_rejects_over_50pct_or_low_profit(self) -> None:
        # Rogue Ohio Bar at €395 with ~€480 retail (~82% of retail) -> MUST reject
        ohio_bar = make_listing(title="Rogue Ohio Bar 20KG", price_eur=395.0)
        parsed = {
            "product_summary": "Rogue Ohio Bar 20kg Cerakote",
            "is_real_fitness_equipment": True,
            "effective_asking_price_eur": 395,
            "estimated_retail_eur": 480,
            "estimated_resale_eur": 360,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Te dicht bij nieuwprijs.",
            "suggested_opening_offer_eur": 180,
        }
        self.assertIsNone(verify_valuation_rules(ohio_bar, parsed, 50.0, 350.0, 850.0))

        # Good % of retail (40%), but only €180 profit (< €350 min) -> MUST reject
        small_deal = make_listing(title="Bowflex 552i", price_eur=160.0)
        parsed_small = {
            "product_summary": "Bowflex 552i dumbbells",
            "is_real_fitness_equipment": True,
            "effective_asking_price_eur": 160,
            "estimated_retail_eur": 400,
            "estimated_resale_eur": 340,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Te kleine winstmarge.",
            "suggested_opening_offer_eur": 100,
        }
        self.assertIsNone(
            verify_valuation_rules(small_deal, parsed_small, 50.0, 350.0, 850.0)
        )

        # Old commercial treadmill (low demand) -> MUST reject
        old_treadmill = make_listing(
            title="Matrix T7XE loopband", price_eur=None, price_type="FAST_BID"
        )
        parsed_old = {
            "product_summary": "Oude Matrix T7XE loopband",
            "is_real_fitness_equipment": True,
            "effective_asking_price_eur": None,
            "estimated_retail_eur": 9500,
            "estimated_resale_eur": 1100,
            "resale_demand": "low",
            "confidence": "medium",
            "reasoning_nl": "Oud zwaar commercieel apparaat, lastig verkoopbaar.",
            "suggested_opening_offer_eur": 400,
        }
        self.assertIsNone(
            verify_valuation_rules(old_treadmill, parsed_old, 50.0, 350.0, 850.0)
        )

        # "€150 per stuk" for 3 benches = €450 total vs €525 resale -> only €75 profit -> MUST reject
        per_stuk = make_listing(title="Matrix fitnessbanken", price_eur=150.0)
        parsed_per_stuk = {
            "product_summary": "3 Matrix fitnessbanken (gebruikt)",
            "is_real_fitness_equipment": True,
            "effective_asking_price_eur": 450,
            "price_note_nl": "€150 per stuk = €450 totaal",
            "estimated_retail_eur": 3000,
            "estimated_resale_eur": 525,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Te weinig marge bij €450 totaal.",
            "suggested_opening_offer_eur": 200,
        }
        self.assertIsNone(
            verify_valuation_rules(per_stuk, parsed_per_stuk, 50.0, 350.0, 850.0)
        )

    def test_ai_valuation_accepts_big_flip_and_bidding(self) -> None:
        # Big homegym €900 vs €3000 retail (30%) and €1650 resale (+€750 profit) -> ACCEPT
        big_gym = make_listing(
            title="Complete Rogue Monster Lite Homegym + 200kg bumpers",
            price_eur=900.0,
        )
        parsed_big = {
            "product_summary": "Rogue Monster Lite Homegym + 200kg",
            "is_real_fitness_equipment": True,
            "effective_asking_price_eur": 900,
            "estimated_retail_eur": 3000,
            "estimated_resale_eur": 1650,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Sterke set met hoge doorverkoopwaarde.",
            "suggested_opening_offer_eur": 800,
        }
        val = verify_valuation_rules(big_gym, parsed_big, 50.0, 350.0, 850.0)
        self.assertIsNotNone(val)
        assert val is not None
        self.assertEqual(val.percent_of_retail, 30.0)
        self.assertEqual(val.estimated_profit_eur, 750.0)
        self.assertIn(f"€{val.suggested_offer_eur}", val.suggested_message_nl or "")

        # Bidding listing with €1400 resale, high confidence & high demand -> ACCEPT
        bid_rack = make_listing(
            title="Rogue RML-390F Flat Foot Rack + bumpers",
            price_eur=None,
            price_type="FAST_BID",
        )
        parsed_bid = {
            "product_summary": "Rogue RML-390F Rack + bumpers",
            "is_real_fitness_equipment": True,
            "effective_asking_price_eur": None,
            "estimated_retail_eur": 2350,
            "estimated_resale_eur": 1400,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Veelgevraagd Rogue rack, goed door te verkopen.",
            "suggested_opening_offer_eur": 900,
        }
        val_bid = verify_valuation_rules(bid_rack, parsed_bid, 50.0, 350.0, 850.0)
        self.assertIsNotNone(val_bid)
        assert val_bid is not None
        self.assertIsNone(val_bid.percent_of_retail)
        self.assertGreaterEqual(val_bid.estimated_profit_eur or 0, 350.0)
        self.assertIn(f"€{val_bid.suggested_offer_eur}", val_bid.suggested_message_nl or "")

    def test_tremelo_local_100_eur_vs_far_350_eur(self) -> None:
        # Tremelo (50.9912, 4.7031) -> Leuven (50.8798, 4.7005) is ~12.4 km (local!)
        dist_leuven = haversine_km(50.9912, 4.7031, 50.8798, 4.7005)
        self.assertLessEqual(dist_leuven, 30.0)
        # Tremelo -> Utrecht (52.0907, 5.1214) is ~125 km (far!)
        dist_utrecht = haversine_km(50.9912, 4.7031, 52.0907, 5.1214)
        self.assertGreater(dist_utrecht, 30.0)

        # €140 profit deal: ACCEPTED locally (min €100), REJECTED far away (min €350)
        bowflex = make_listing(
            platform="2dehands",
            city="Leuven",
            title="Bowflex SelectTech 552i dumbbells",
            price_eur=140.0,
            distance_from_home_km=dist_leuven,
            is_local=True,
        )
        parsed = {
            "product_summary": "Bowflex SelectTech 552i",
            "is_real_fitness_equipment": True,
            "effective_asking_price_eur": 140,
            "estimated_retail_eur": 420,
            "estimated_resale_eur": 280,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Populaire set, snel verkocht rond €280.",
            "suggested_opening_offer_eur": 120,
        }
        # Local threshold €100 -> ACCEPTED (+€140 profit, 33.3% of retail)
        self.assertIsNotNone(verify_valuation_rules(bowflex, parsed, 50.0, 100.0, 300.0))
        # Nationwide threshold €350 -> REJECTED
        self.assertIsNone(verify_valuation_rules(bowflex, parsed, 50.0, 350.0, 850.0))

        # local_only rule rejects non-local listings
        far_listing = make_listing(city="Utrecht", is_local=False)
        self.assertIsNone(
            evaluate_listing(far_listing, {"local_only": True, "max_price_eur": 500}, {})
        )

    def test_blocked_sellers_by_name_and_id(self) -> None:
        opkoper = make_listing(
            title="Concept2 PM5",
            price_eur=400.0,
            seller_name="Fitness Handel BV",
            seller_id="987654",
        )
        self.assertIsNone(
            evaluate_listing(
                opkoper,
                {"max_price_eur": 600},
                {"blocked_sellers": ["fitness handel"]},
            )
        )
        self.assertIsNone(
            evaluate_listing(
                opkoper,
                {"max_price_eur": 600},
                {"blocked_sellers": ["987654"]},
            )
        )
        self.assertIsNotNone(
            evaluate_listing(
                opkoper,
                {"max_price_eur": 600},
                {"blocked_sellers": ["andere verkoper"]},
            )
        )

    def test_price_drop_tracking_and_daily_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "test.db"
            with ListingStore(db) as store:
                orig = make_listing(item_id="m999", price_eur=1000.0)
                status, prev = store.check_status("marktplaats", "m999", 1000.0, 15.0)
                self.assertEqual(status, "new")
                self.assertIsNone(prev)
                store.mark_seen(orig, notified=False)

                # Small 10% drop -> still 'seen'
                status, _ = store.check_status("marktplaats", "m999", 900.0, 15.0)
                self.assertEqual(status, "seen")

                # Big 35% drop -> triggers 'price_drop' with previous price 1000.0!
                status, prev = store.check_status("marktplaats", "m999", 650.0, 15.0)
                self.assertEqual(status, "price_drop")
                self.assertEqual(prev, 1000.0)

                # Daily stats accumulation
                s1 = store.record_run_stats("2026-12-10", 100, 5, 2, 1, 3, 1)
                self.assertEqual(s1["runs"], 1)
                self.assertEqual(s1["summary_sent"], 0)
                s2 = store.record_run_stats("2026-12-10", 100, 4, 1, 0, 2, 0)
                self.assertEqual(s2["runs"], 2)
                self.assertEqual(s2["new_listings"], 9)
                self.assertEqual(s2["local_new"], 3)
                store.mark_summary_sent("2026-12-10")
                self.assertEqual(store.get_day_stats("2026-12-10")["summary_sent"], 1)

        # Verify Telegram HTML shows price drop badge & percentage cleanly
        dropped = make_listing(
            price_eur=600.0,
            previous_price_eur=1000.0,
            is_local=True,
            distance_from_home_km=12.4,
            seller_name="Piet",
            seller_id="12345",
        )
        msg = format_deal_html(DealMatch(listing=dropped, reason="test"), home_name="Tremelo")
        self.assertIn("PRIJSDALING", msg)
        self.assertIn("-40%", msg)
        self.assertIn("12.4 km", msg)
        self.assertNotIn("id: 12345", msg)

    def test_free_only_rule_and_badge(self) -> None:
        free_item = make_listing(
            title="Gratis Concept2 roeitrainer ophalen",
            price_eur=0.0,
            price_type="FREE",
            is_local=True,
            distance_from_home_km=8.0,
        )
        bid_zero = make_listing(
            title="Bieden vanaf 0 euro",
            price_eur=None,
            price_type="MIN_BID",
            is_local=True,
        )
        rule = {"free_only": True, "local_only": True}
        self.assertIsNotNone(evaluate_listing(free_item, rule, {"allow_free": True}))
        self.assertIsNone(evaluate_listing(bid_zero, rule, {"allow_free": True}))

        msg = format_deal_html(DealMatch(listing=free_item, reason="Gratis!"), home_name="Tremelo")
        self.assertIn("🎁", msg)
        self.assertIn("GRATIS", msg)

    def test_market_comp_and_resale_tip_formatting(self) -> None:
        sage = make_listing(
            platform="2dehands",
            city="Leuven",
            title="Sage Barista Express",
            price_eur=180.0,
            is_local=True,
            distance_from_home_km=12.0,
            search_name="Koffiemachine — Sage Barista rond Tremelo (30 km)",
        )
        parsed = {
            "product_summary": "Sage Barista Express",
            "market_search_query": "Sage Barista Express",
            "is_valid_resell_item": True,
            "effective_asking_price_eur": 180,
            "estimated_retail_eur": 650,
            "estimated_resale_eur": 380,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Populaire espressomachine in nette staat.",
            "suggested_opening_offer_eur": 150,
        }
        val = verify_valuation_rules(sage, parsed, 50.0, 100.0, 300.0)
        assert val is not None
        from dataclasses import replace as dc_replace

        val_with_comps = dc_replace(
            val,
            market_comps_count=9,
            market_comps_min_eur=340.0,
            market_comps_median_eur=400.0,
        )
        msg = format_deal_html(
            DealMatch(listing=sage, reason="test", ai_valuation=val_with_comps),
            home_name="Tremelo",
        )
        self.assertIn("☕", msg)
        self.assertIn("Vraagprijzen (9)", msg)
        self.assertIn("Zet:", msg)
        # Ensure HTML tags are always balanced and caption stays under Telegram's 1024-char limit
        self.assertLessEqual(len(msg), 1024)
        self.assertEqual(msg.count("<code>"), msg.count("</code>"))
        self.assertEqual(msg.count("<b>"), msg.count("</b>"))
        markup = build_deal_reply_markup(
            DealMatch(listing=sage, reason="test", ai_valuation=val_with_comps)
        )
        self.assertIn("inline_keyboard", markup)
        self.assertGreaterEqual(len(markup["inline_keyboard"]), 1)

    def test_pokemon_fake_rejection_and_cardmarket_card_formatting(self) -> None:
        from dataclasses import replace as dc_replace
        from pokemon_checker import CardPriceResult

        poke_listing = make_listing(
            platform="2dehands",
            city="Aarschot",
            title="Pokemon kaarten bundel map vol holo",
            price_eur=90.0,
            is_local=True,
            distance_from_home_km=11.0,
            search_name="Pokémon — Kaarten & verzamelingen rond Tremelo (30 km)",
        )
        # 1. Fake bundle MUST be rejected even if price/resale look attractive
        fake_parsed = {
            "product_summary": "Gouden Pokemon kaarten",
            "is_valid_resell_item": True,
            "effective_asking_price_eur": 90,
            "estimated_retail_eur": 400,
            "estimated_resale_eur": 300,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Verdachte regenboogglans.",
            "suggested_opening_offer_eur": 70,
            "pokemon_authenticity": "likely_fake",
            "pokemon_authenticity_note_nl": "AliExpress gouden nepkaarten zonder textuur.",
            "pokemon_condition_grade": "NM",
            "pokemon_cards": [],
        }
        self.assertIsNone(verify_valuation_rules(poke_listing, fake_parsed, 50.0, 100.0, 300.0))

        # 2. Real bundle formats cleanly with Cardmarket live prices & Cardmarket button
        real_parsed = dict(fake_parsed)
        real_parsed["pokemon_authenticity"] = "likely_real"
        real_parsed["pokemon_authenticity_note_nl"] = "Juiste textuur op Full Arts en scherpe randen."
        real_parsed["pokemon_condition_grade"] = "EX"
        real_parsed["pokemon_condition_note_nl"] = "In sleeves, lichte whitening."
        real_parsed["pokemon_cards"] = [{"name": "Umbreon VMAX", "number": "TG23"}]

        val = verify_valuation_rules(poke_listing, real_parsed, 50.0, 100.0, 300.0)
        assert val is not None
        val = dc_replace(
            val,
            pokemon_card_prices=(
                CardPriceResult(
                    card_name="Umbreon VMAX",
                    card_number="TG23",
                    set_name="Brilliant Stars",
                    cardmarket_trend_eur=59.81,
                    cardmarket_low_eur=19.50,
                    adjusted_eur=47.85,
                    condition_grade="EX",
                ),
            ),
        )
        match = DealMatch(listing=poke_listing, reason="test", ai_valuation=val)
        msg = format_deal_html(match, home_name="Tremelo")
        self.assertIn("Lijkt echt", msg)
        self.assertIn("EX", msg)
        self.assertIn("Cardmarket (live)", msg)
        self.assertLessEqual(len(msg), 1024)
        self.assertEqual(msg.count("<code>"), msg.count("</code>"))
        markup = build_deal_reply_markup(match)
        all_btn_texts = [b["text"] for row in markup["inline_keyboard"] for b in row]
        self.assertIn("🃏 Cardmarket", all_btn_texts)
        self.assertIn("🔵 Vinted", all_btn_texts)
        vinted_btns = [
            b for row in markup["inline_keyboard"] for b in row if b["text"] == "🔵 Vinted"
        ]
        self.assertIn("vinted.be/catalog?search_text=pokemon+", vinted_btns[0]["url"])
        self.assertTrue(any("Kopieer bodbericht" in t for t in all_btn_texts))
        copy_btns = [
            b for row in markup["inline_keyboard"] for b in row if "copy_text" in b
        ]
        self.assertEqual(len(copy_btns), 1)
        self.assertIn("€", copy_btns[0]["copy_text"]["text"])

    def test_auction_lot_formatting_and_coords(self) -> None:
        from auctions import _parse_coords

        lat, lon = _parse_coords("4.38678,51.13412")
        self.assertAlmostEqual(lat or 0, 51.13412, places=4)
        self.assertAlmostEqual(lon or 0, 4.38678, places=4)
        # Aartselaar is ~27 km from Tremelo (local!)
        dist = haversine_km(50.9912, 4.7031, lat or 0, lon or 0)
        self.assertLessEqual(dist, 30.0)

        lot = make_listing(
            platform="vavato",
            item_id="A3-46211-20645",
            title="Life Fitness Cable Cross over Krachtstation",
            price_eur=710.0,
            price_type="AUCTION",
            city="Aartselaar",
            country="België",
            highest_bid_eur=500.0,
            auction_bids_count=1,
            auction_hours_left=14.0,
            distance_from_home_km=dist,
            is_local=True,
            date_label="Sluit over 14 uur",
            url="https://www.vavato.com/nl/l/life-fitness-cable-cross-over-krachtstation-A3-46211-20645",
            search_name="Veiling — Fitness & Kracht (Vavato / Troostwijk)",
        )
        msg = format_deal_html(DealMatch(listing=lot, reason="test"), home_name="Tremelo")
        self.assertIn("🔨", msg)
        self.assertIn("VEILING", msg)
        self.assertIn("all-in incl. opgeld", msg)
        self.assertNotIn("Tik om te kopiëren", msg)
        markup = build_deal_reply_markup(DealMatch(listing=lot, reason="test"))
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], "🔨 Naar veilingkavel")

    def test_listing_age_filter_rejects_old_november_ads(self) -> None:
        ref = date(2026, 12, 11)
        self.assertEqual(parse_listing_age_days("Vandaag", today=ref), 0)
        self.assertEqual(parse_listing_age_days("Gisteren", today=ref), 1)
        self.assertEqual(parse_listing_age_days("Eergisteren", today=ref), 2)
        self.assertEqual(parse_listing_age_days("8 dec 26", today=ref), 3)
        self.assertEqual(parse_listing_age_days("30 nov 26", today=ref), 11)
        self.assertEqual(parse_listing_age_days("15 nov '26", today=ref), 26)
        self.assertEqual(parse_listing_age_days("Vandaag om 22:14", today=ref), 0)
        self.assertEqual(parse_listing_age_days("Gisteren om 19:17", today=ref), 1)
        self.assertEqual(parse_listing_age_days("8 dec om 19:17", today=ref), 3)
        self.assertIsNone(parse_listing_age_days("Sluit over 14 uur", today=ref))

        from datetime import datetime, timezone
        from scraper import format_posted_since

        now_cet = datetime(2026, 12, 11, 22, 30, tzinfo=timezone.utc)  # 23:30 CET
        self.assertEqual(
            format_posted_since("2026-12-11T21:14:32Z", now_local=now_cet),
            "Vandaag om 22:14",
        )
        self.assertEqual(
            format_posted_since("2026-12-10T18:05:00Z", now_local=now_cet),
            "Gisteren om 19:05",
        )
        self.assertEqual(
            format_posted_since("2026-12-08T18:17:18Z", now_local=now_cet),
            "8 dec om 19:17",
        )

        old_ad = make_listing(date_label="15 nov 26", price_eur=100.0)
        fresh_ad = make_listing(date_label="Vandaag", price_eur=100.0)
        dropped_old_ad = make_listing(
            date_label="15 nov 26", price_eur=100.0, previous_price_eur=200.0
        )
        # Old ad rejected when max_listing_age_days=3
        self.assertIsNone(
            evaluate_listing(old_ad, {"max_price_eur": 200}, {"max_listing_age_days": 3})
        )
        # Fresh ad accepted
        self.assertIsNotNone(
            evaluate_listing(fresh_ad, {"max_price_eur": 200}, {"max_listing_age_days": 3})
        )
        # Fresh price drop on older ad is still accepted
        self.assertIsNotNone(
            evaluate_listing(
                dropped_old_ad, {"max_price_eur": 200}, {"max_listing_age_days": 3}
            )
        )

    def test_free_listing_price_extracted_from_description(self) -> None:
        # Case 1: Seller says "Vraagprijs €250" in description of a FREE listing
        self.assertEqual(
            extract_description_price("Power rack", "Mooi rack. Vraagprijs €250, ophalen."),
            (250.0, "SEE_DESCRIPTION"),
        )
        # Case 2: "Bieden vanaf €120" + retail price mentioned -> ignore retail, take 120
        self.assertEqual(
            extract_description_price(
                "Makita set", "Nieuwprijs was €650. Bieden vanaf €120."
            ),
            (120.0, "MIN_BID"),
        )
        # Case 3: Genuinely free item mentioning retail price -> stays FREE!
        self.assertEqual(
            extract_description_price(
                "Hometrainer gratis", "Gratis af te halen! Nieuwprijs was €400."
            ),
            (None, None),
        )
        # Case 4: Thousands separator "1.250 euro"
        self.assertEqual(
            extract_description_price("Technogym loopband", "In topstaat, 1.250 euro."),
            (1250.0, "SEE_DESCRIPTION"),
        )
        # Case 5: "Niet gratis, doe een goed bod" -> BID, not FREE
        self.assertEqual(
            extract_description_price("Pokemon map", "Niet gratis! Doe een goed bod."),
            (None, "BID"),
        )

        # resolve_free_listing_price updates Listing object cleanly
        fake_free = make_listing(
            title="Makita combiset",
            description="Nieuwprijs €700. Mag weg voor €200.",
            price_eur=0.0,
            price_type="FREE",
        )
        resolved = resolve_free_listing_price(fake_free)
        self.assertEqual(resolved.price_eur, 200.0)
        self.assertEqual(resolved.price_type, "SEE_DESCRIPTION")

        # AI fallback: even if regex didn't fire and listing is still FREE,
        # verify_valuation_rules MUST use AI's effective_asking_price_eur (NOT force 0.0!)
        still_free = make_listing(price_eur=0.0, price_type="FREE", is_local=True)
        # €250 out of €350 retail -> 71% -> REJECTED!
        parsed_overpriced = {
            "product_summary": "Makita boor",
            "is_valid_resell_item": True,
            "effective_asking_price_eur": 250,
            "estimated_retail_eur": 350,
            "estimated_resale_eur": 260,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Te duur t.o.v. nieuwprijs.",
            "suggested_opening_offer_eur": 125,
        }
        self.assertIsNone(verify_valuation_rules(still_free, parsed_overpriced, 50.0, 100.0, 300.0))

        # €200 out of €800 retail, €450 resale -> ACCEPTED with offer & €250 profit!
        parsed_good = {
            "product_summary": "Festool TS 55 set",
            "is_valid_resell_item": True,
            "effective_asking_price_eur": 200,
            "estimated_retail_eur": 800,
            "estimated_resale_eur": 450,
            "resale_demand": "high",
            "confidence": "high",
            "reasoning_nl": "Goede deal ondanks prijs in tekst.",
            "suggested_opening_offer_eur": 175,
        }
        val = verify_valuation_rules(still_free, parsed_good, 50.0, 100.0, 300.0)
        self.assertIsNotNone(val)
        assert val is not None
        self.assertEqual(val.effective_asking_price_eur, 200.0)
        self.assertEqual(val.percent_of_retail, 25.0)
        self.assertEqual(val.estimated_profit_eur, 250.0)
        self.assertIsNotNone(val.suggested_offer_eur)
        self.assertIsNotNone(val.suggested_message_nl)

    def test_duplicate_repost_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "dup.db"
            with ListingStore(db) as store:
                ad1 = make_listing(
                    platform="2dehands",
                    item_id="a1",
                    title="Concept2 Model D PM5",
                    seller_name="Koen",
                    price_eur=400.0,
                )
                store.mark_seen(ad1, notified=True, deal_reason="deal")
                # Same seller + same title on Marktplaats at same price -> duplicate!
                self.assertTrue(
                    store.was_notified_duplicate("Concept2 Model D PM5", "Koen", 400.0, 15.0)
                )
                # Different seller -> NOT duplicate!
                self.assertFalse(
                    store.was_notified_duplicate("Concept2 Model D PM5", "Sara", 400.0, 15.0)
                )
                # Same seller, >= 15% lower price -> NOT duplicate (allow price drop)!
                self.assertFalse(
                    store.was_notified_duplicate("Concept2 Model D PM5", "Koen", 300.0, 15.0)
                )

                # bot_state key-value persistence (for pinned live status message ID)
                self.assertIsNone(store.get_state("status_message_id"))
                store.set_state("status_message_id", "4242")
                self.assertEqual(store.get_state("status_message_id"), "4242")
                store.set_state("status_message_id", "4243")
                self.assertEqual(store.get_state("status_message_id"), "4243")

        from notifier import TelegramNotifier

        notif = TelegramNotifier("tok", "chat", home_name="Tremelo")
        status_html = notif.format_live_status_html(
            checked_at_label="11-12 01:49",
            day_stats={"runs": 5, "new_listings": 42, "deals_sent": 2},
            run_fetched=1050,
            run_new=12,
            run_local_new=3,
            run_price_drops=1,
            run_deals_sent=0,
        )
        self.assertIn("Resell Bot — Live Status", status_html)
        self.assertIn("11-12 01:49", status_html)
        self.assertIn("rond Tremelo", status_html)
        self.assertIn("5 checks", status_html)

    def test_hidden_gem_vague_listing_accepted_with_badge(self) -> None:
        vague_ad = make_listing(
            platform="2dehands",
            city="Leuven",
            title="Oude kaarten gevonden op zolder",
            description="Geen verstand van, doe een bod.",
            price_eur=None,
            price_type="FAST_BID",
            is_local=True,
            distance_from_home_km=12.4,
            search_name="Vage kans — Oude kaarten / verzameling (30 km)",
        )
        parsed_gem = {
            "product_summary": "Zoldervondst map oude Pokémon-kaarten",
            "is_valid_resell_item": True,
            "is_hidden_gem": True,
            "effective_asking_price_eur": None,
            "estimated_retail_eur": 500,
            "estimated_resale_eur": 260,
            "resale_demand": "medium",
            "confidence": "low",
            "reasoning_nl": "Vage foto van oude map met holo's; vraag extra close-ups!",
            "suggested_opening_offer_eur": 100,
        }
        # Accepted as local hidden gem (confidence=low, demand=medium, resale 260 >= 300*0.75=225)
        val = verify_valuation_rules(
            vague_ad, parsed_gem, 50.0, 100.0, 300.0, allow_hidden_gems=True
        )
        self.assertIsNotNone(val)
        assert val is not None
        self.assertTrue(val.is_hidden_gem)
        msg = format_deal_html(
            DealMatch(listing=vague_ad, reason="gem", ai_valuation=val),
            home_name="Tremelo",
        )
        self.assertIn("💎 VAGE KANS", msg)

        # Still REJECTED if demand is 'low' (actual unsellable junk)
        parsed_junk = dict(parsed_gem, resale_demand="low")
        self.assertIsNone(
            verify_valuation_rules(
                vague_ad, parsed_junk, 50.0, 100.0, 300.0, allow_hidden_gems=True
            )
        )
        # Still REJECTED if allow_hidden_gems=False
        self.assertIsNone(
            verify_valuation_rules(
                vague_ad, parsed_gem, 50.0, 100.0, 300.0, allow_hidden_gems=False
            )
        )

    def test_views_favorites_priority_sort_and_tweakers_rss(self) -> None:
        from bot import candidate_priority_key
        from tweakers import parse_tweakers_rss

        # 1. Views & favorites formatting + VERS badge when <= 25 views
        fresh_ad = make_listing(
            title="Concept2 Model D PM5",
            date_label="Vandaag om 22:14",
            view_count=8,
            favorited_count=1,
            is_local=True,
            distance_from_home_km=11.2,
        )
        msg = format_deal_html(DealMatch(listing=fresh_ad, reason="deal"), home_name="Tremelo")
        self.assertIn("8 views", msg)
        self.assertIn("❤️ 1 fav", msg)
        self.assertIn("VERS!", msg)

        # High view count -> no VERS badge
        older_ad = make_listing(date_label="Gisteren om 14:00", view_count=180, favorited_count=9)
        msg_old = format_deal_html(DealMatch(listing=older_ad, reason="deal"), home_name="Tremelo")
        self.assertIn("180 views", msg_old)
        self.assertIn("❤️ 9 favs", msg_old)
        self.assertNotIn("VERS!", msg_old)

        # 2. Smart priority sort: local Vandaag > local Gisteren > far Vandaag > far Gisteren
        c_far_old = make_listing(item_id="1", is_local=False, date_label="Gisteren")
        c_far_new = make_listing(item_id="2", is_local=False, date_label="Vandaag")
        c_loc_old = make_listing(item_id="3", is_local=True, date_label="Gisteren", distance_from_home_km=10.0)
        c_loc_new = make_listing(item_id="4", is_local=True, date_label="Vandaag", distance_from_home_km=15.0)
        ordered = sorted(
            [c_far_old, c_far_new, c_loc_old, c_loc_new], key=candidate_priority_key
        )
        self.assertEqual([x.item_id for x in ordered], ["4", "3", "2", "1"])

        # 3. Tweakers V&A RSS parser
        sample_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>A: Apple MacBook Pro M3 14 inch - \xe2\x82\xac 1.050,-</title>
            <link>https://tweakers.net/aanbod/4274766/macbook-pro-m3.html</link>
            <description>In nieuwstaat met doos en factuur.</description>
            <author>TechSeller</author>
            <category>Laptops</category>
            <guid>https://tweakers.net/aanbod/4274766</guid>
            <pubDate>Fri, 11 Dec 2026 23:29:14 +0100</pubDate>
          </item>
          <item>
            <title>V: Gezocht PlayStation 5 - \xe2\x82\xac 300,-</title>
            <link>https://tweakers.net/aanbod/9999999/gezocht-ps5.html</link>
            <description>Ik zoek een PS5</description>
            <author>Buyer</author>
            <category>Consoles</category>
            <guid>https://tweakers.net/aanbod/9999999</guid>
            <pubDate>Fri, 11 Dec 2026 23:20:00 +0100</pubDate>
          </item>
          <item>
            <title>A: Sonos Arc Ultra - Bieden</title>
            <link>https://tweakers.net/aanbod/4274770/sonos-arc.html</link>
            <description>Zwart, compleet.</description>
            <author>AudioFan</author>
            <category>Soundbars</category>
            <guid>https://tweakers.net/aanbod/4274770</guid>
            <pubDate>Fri, 11 Dec 2026 23:10:00 +0100</pubDate>
          </item>
        </channel></rss>"""
        parsed_tw = parse_tweakers_rss(sample_xml, search_name="Tweakers V&A", limit=40)
        self.assertEqual(len(parsed_tw), 2)
        self.assertEqual(parsed_tw[0].platform, "tweakers")
        self.assertEqual(parsed_tw[0].item_id, "4274766")
        self.assertEqual(parsed_tw[0].title, "Apple MacBook Pro M3 14 inch")
        self.assertEqual(parsed_tw[0].price_eur, 1050.0)
        self.assertEqual(parsed_tw[0].price_type, "FIXED")
        self.assertIn("23:29", parsed_tw[0].date_label)
        self.assertTrue(parsed_tw[0].details_fetched)
        self.assertEqual(parsed_tw[1].price_type, "BID")
        self.assertIsNone(parsed_tw[1].price_eur)

    def test_bmw_x3_drive_time_and_fuel_estimate(self) -> None:
        from notifier import estimate_drive_stats

        # Tremelo -> Utrecht (~125 km straight line -> ~305 km round trip, ~3u30, ~€44 fuel)
        far = estimate_drive_stats(125.0, fuel_l_per_100km=8.5, fuel_price_eur_per_l=1.70)
        self.assertGreaterEqual(int(far["round_trip_km"]), 280)
        self.assertGreaterEqual(int(far["round_trip_minutes"]), 180)
        self.assertGreaterEqual(int(far["fuel_eur"]), 35)

        # Heavy cargo on return leg + trailer increases fuel cost noticeably
        far_heavy = estimate_drive_stats(
            125.0,
            fuel_l_per_100km=8.5,
            fuel_price_eur_per_l=1.70,
            cargo_weight_kg=300.0,
            needs_trailer=True,
        )
        self.assertGreater(int(far_heavy["fuel_eur"]), int(far["fuel_eur"]))
        self.assertGreater(int(far_heavy["round_trip_minutes"]), int(far["round_trip_minutes"]))

        # Tremelo -> Leuven (~12 km straight line -> ~29 km round trip, ~35 min, ~€4 fuel)
        near = estimate_drive_stats(12.0, fuel_l_per_100km=8.5, fuel_price_eur_per_l=1.70)
        self.assertLessEqual(int(near["round_trip_minutes"]), 45)
        self.assertLessEqual(int(near["fuel_eur"]), 8)

        # Rendered cleanly in Telegram HTML with net profit after fuel & BMW X3 fit check
        ad = make_listing(
            city="Utrecht",
            distance_from_home_km=125.0,
            is_local=False,
        )
        val = verify_valuation_rules(
            ad,
            {
                "product_summary": "Rogue Monster Rack",
                "is_valid_resell_item": True,
                "effective_asking_price_eur": 600,
                "estimated_retail_eur": 2000,
                "estimated_resale_eur": 1100,
                "resale_demand": "high",
                "confidence": "high",
                "reasoning_nl": "Topdeal.",
                "suggested_opening_offer_eur": 550,
                "estimated_weight_kg": 180,
                "bmw_x3_fit": "past_gedemonteerd",
                "bmw_x3_fit_note_nl": "Rack loshalen, achterbank plat",
            },
            50.0,
            350.0,
            850.0,
        )
        assert val is not None
        self.assertEqual(val.estimated_weight_kg, 180.0)
        self.assertEqual(val.bmw_x3_fit, "past_gedemonteerd")
        msg = format_deal_html(
            DealMatch(listing=ad, reason="deal", ai_valuation=val),
            home_name="Tremelo",
            car_name="BMW X3",
            fuel_l_per_100km=8.5,
            fuel_price_eur_per_l=1.70,
        )
        self.assertIn("<blockquote>", msg)
        self.assertIn("BMW X3 H&amp;T", msg)
        self.assertIn("benzine", msg)
        self.assertIn("NETTO WINST:", msg)
        self.assertIn("Past gedemonteerd in X3 (~180 kg)", msg)
        self.assertLessEqual(len(msg), 1024)

        # >500 kg payload automatically forces aanhanger_nodig
        val_overweight = verify_valuation_rules(
            ad,
            {
                "product_summary": "Complete Sportschool Partij",
                "is_valid_resell_item": True,
                "effective_asking_price_eur": 600,
                "estimated_retail_eur": 3000,
                "estimated_resale_eur": 1500,
                "resale_demand": "high",
                "confidence": "high",
                "reasoning_nl": "Enorme partij.",
                "suggested_opening_offer_eur": 550,
                "estimated_weight_kg": 650,
                "bmw_x3_fit": "past_makkelijk",
            },
            50.0,
            350.0,
            850.0,
        )
        assert val_overweight is not None
        self.assertEqual(val_overweight.bmw_x3_fit, "aanhanger_nodig")

    def test_multi_rule_evaluation_does_not_drop_rogue_set_on_first_rule(self) -> None:
        from bot import evaluate_against_all_rules

        general_rule = {
            "name": "Fitnessmateriaal rond Tremelo (algemeen, 30 km)",
            "query": "fitness",
            "platforms": ["2dehands"],
            "local_only": True,
            "max_price_eur": 1200,
        }
        rogue_rule = {
            "name": "Rogue Fitness (racks, barbells, bumpers)",
            "query": "rogue",
            "max_price_eur": 2500,
            "must_include_any": ["rogue", "monster lite"],
        }
        platforms_cfg = {"2dehands": {"enabled": True}, "marktplaats": {"enabled": True}}

        # €1400 Rogue set fetched ONLY by the general fitness rule (max €1200) ->
        # rejected by general_rule, but MUST still match rogue_rule!
        rogue_ad = make_listing(
            platform="2dehands",
            item_id="a-rogue-1400",
            title="Rogue Monster Lite Power Rack + 180 kg bumpers",
            description="Complete set, zo goed als nieuw.",
            price_eur=1400.0,
            is_local=True,
            distance_from_home_km=12.0,
            search_name=general_rule["name"],
        )
        best = evaluate_against_all_rules(
            fetched_pairs=[(rogue_ad, general_rule)],
            all_enabled_rules=[general_rule, rogue_rule],
            global_filters={},
            platforms_cfg=platforms_cfg,
        )
        self.assertIsNotNone(best)
        assert best is not None
        win_listing, win_rule, _ = best
        self.assertEqual(win_rule["name"], rogue_rule["name"])
        self.assertEqual(win_listing.search_name, rogue_rule["name"])

        # When BOTH rules match (e.g. €900 Rogue set), specific Rogue rule wins over generic fitness rule
        cheaper_rogue = make_listing(
            platform="2dehands",
            item_id="a-rogue-900",
            title="Rogue Monster Lite Rack",
            price_eur=900.0,
            is_local=True,
            distance_from_home_km=12.0,
            search_name=general_rule["name"],
        )
        best2 = evaluate_against_all_rules(
            fetched_pairs=[(cheaper_rogue, general_rule)],
            all_enabled_rules=[general_rule, rogue_rule],
            global_filters={},
            platforms_cfg=platforms_cfg,
        )
        assert best2 is not None
        self.assertEqual(best2[1]["name"], rogue_rule["name"])

    def test_overflow_queue_persists_candidates_across_runs(self) -> None:
        from unittest.mock import patch
        import bot as bot_mod

        ad_local = make_listing(
            platform="2dehands",
            item_id="q-local-1",
            title="Rogue Rack lokaal",
            price_eur=500.0,
            is_local=True,
            latitude=50.8798,
            longitude=4.7005,
            date_label="Vandaag",
        )
        ad_far = make_listing(
            platform="marktplaats",
            item_id="q-far-2",
            title="Rogue Rack ver",
            price_eur=600.0,
            is_local=False,
            latitude=52.0907,
            longitude=5.1214,
            date_label="Vandaag",
        )

        cfg = {
            "telegram": {"bot_token": "tok", "chat_id": "123"},
            "home_location": {
                "name": "Tremelo",
                "latitude": 50.9912,
                "longitude": 4.7031,
                "local_radius_km": 30,
                "local_min_estimated_profit_eur": 100,
            },
            "ai_valuation": {"enabled": True, "api_key": "fake-key", "max_ai_calls_per_run": 1},
            "request_delay_seconds": 0,
            "platforms": {
                "2dehands": {"enabled": True},
                "marktplaats": {"enabled": True},
            },
            "global_filters": {"exclude_commercial": True, "exclude_reserved": True},
            "searches": [
                {
                    "name": "Rogue Fitness",
                    "query": "rogue",
                    "enabled": True,
                    "max_price_eur": 2500,
                }
            ],
        }

        sent_ids: list[str] = []

        class FakeValuator:
            is_configured = True
            max_percent_of_retail = 50.0
            min_estimated_profit_eur = 350.0

            def evaluate(self, listing, **_kwargs):
                return verify_valuation_rules(
                    listing,
                    {
                        "product_summary": listing.title,
                        "is_valid_resell_item": True,
                        "effective_asking_price_eur": listing.price_eur,
                        "estimated_retail_eur": 2000,
                        "estimated_resale_eur": 1100,
                        "resale_demand": "high",
                        "confidence": "high",
                        "reasoning_nl": "Goede deal.",
                        "suggested_opening_offer_eur": 450,
                    },
                    50.0,
                    100.0 if listing.is_local else 350.0,
                    300.0,
                )

        class FakeNotifier:
            is_configured = True

            def send_deal(self, match):
                sent_ids.append(match.listing.item_id)
                return True

            def update_live_status(self, **_kwargs):
                return 99

            def send_daily_summary(self, *_args, **_kwargs):
                return True

        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "queue_test.db"

            # Run 1: Both ads fetched, but max_ai_override=1 -> local runs now, far is queued!
            def fake_fetch_run1(platform, **_kwargs):
                return [ad_local] if platform == "2dehands" else [ad_far]

            with (
                patch.object(bot_mod, "fetch_listings", side_effect=fake_fetch_run1),
                patch.object(bot_mod, "enrich_listing_details", side_effect=lambda l: l),
                patch.object(bot_mod, "fetch_coolblue_retail_price", return_value=None),
                patch.object(bot_mod, "fetch_market_comps", return_value=None),
                patch.object(bot_mod, "_build_valuator", return_value=FakeValuator()),
                patch.object(bot_mod, "_build_notifier", return_value=FakeNotifier()),
            ):
                bot_mod.run_bot(cfg, db, max_ai_override=1)

            self.assertEqual(sent_ids, ["q-local-1"])
            with ListingStore(db) as store:
                self.assertEqual(store.count_queued(), 1)

            # Run 2: Scraper returns NOTHING (q-far-2 fell off search page 1!),
            # yet Run 2 MUST pick up q-far-2 from the persistent queue and send it!
            with (
                patch.object(bot_mod, "fetch_listings", return_value=[]),
                patch.object(bot_mod, "enrich_listing_details", side_effect=lambda l: l),
                patch.object(bot_mod, "fetch_coolblue_retail_price", return_value=None),
                patch.object(bot_mod, "fetch_market_comps", return_value=None),
                patch.object(bot_mod, "_build_valuator", return_value=FakeValuator()),
                patch.object(bot_mod, "_build_notifier", return_value=FakeNotifier()),
            ):
                bot_mod.run_bot(cfg, db, max_ai_override=5)

            self.assertEqual(sent_ids, ["q-local-1", "q-far-2"])
            with ListingStore(db) as store:
                self.assertEqual(store.count_queued(), 0)
                self.assertTrue(store.is_seen("marktplaats", "q-far-2"))

    def test_strict_market_comps_variant_sold_vs_asking_and_buyer_question(self) -> None:
        from unittest.mock import patch
        import scraper as scraper_mod
        from scraper import (
            _comp_matches_variant,
            extract_variant_tokens,
            fetch_market_comps,
            summarize_market_comps,
        )

        # 1. Variant strictness: PM5 must NEVER match PM2/PM3/PM4 or broken items
        q = "Concept2 Model D PM5"
        variants = extract_variant_tokens(q)
        self.assertIn("pm5", variants)
        self.assertIn("model d", variants)

        pm5_good = make_listing(item_id="c1", title="Concept2 Model D PM5 roeitrainer", price_eur=750.0)
        pm2_old = make_listing(item_id="c2", title="Concept2 Model D PM2 roeitrainer", price_eur=300.0)
        pm3_old = make_listing(item_id="c3", title="Concept2 Model D met PM3", price_eur=400.0)
        pm5_broken = make_listing(
            item_id="c4", title="Concept2 Model D PM5 defect ketting stuk", price_eur=250.0
        )
        self.assertTrue(_comp_matches_variant(pm5_good, q, variants))
        self.assertFalse(_comp_matches_variant(pm2_old, q, variants))
        self.assertFalse(_comp_matches_variant(pm3_old, q, variants))
        self.assertFalse(_comp_matches_variant(pm5_broken, q, variants))

        # MacBook Pro M3 must NEVER match M1 or Air
        mb_q = "MacBook Pro M3"
        mb_v = extract_variant_tokens(mb_q)
        self.assertTrue(
            _comp_matches_variant(make_listing(title="Apple MacBook Pro M3 14 inch"), mb_q, mb_v)
        )
        self.assertFalse(
            _comp_matches_variant(make_listing(title="Apple MacBook Pro M1 14 inch"), mb_q, mb_v)
        )
        self.assertFalse(
            _comp_matches_variant(make_listing(title="Apple MacBook Air M3"), mb_q, mb_v)
        )

        # fetch_market_comps must NEVER broaden by dropping PM5!
        queried_terms: list[str] = []

        def fake_fetch(platform, query, **_kwargs):
            queried_terms.append(query)
            return [pm5_good, pm2_old, pm3_old]

        with patch.object(scraper_mod, "fetch_listings", side_effect=fake_fetch):
            res = fetch_market_comps("2dehands", "Concept2 Model D PM5", request_delay_seconds=0)
        self.assertTrue(all("pm5" in t.lower() for t in queried_terms))
        # Only 1 unique PM5 comp -> returns None instead of polluting with PM2/PM3!
        self.assertIsNone(res)

        # 2. Realized/reserved sales preferred over asking prices + same condition tier preferred
        sold_1 = make_listing(
            item_id="s1", title="Concept2 Model D PM5", price_eur=700.0, is_reserved=True, condition="Zo goed als nieuw"
        )
        sold_2 = make_listing(
            item_id="s2", title="Concept2 Model D PM5", price_eur=760.0, is_reserved=True, condition="Zo goed als nieuw"
        )
        sold_used = make_listing(
            item_id="s3", title="Concept2 Model D PM5", price_eur=550.0, is_reserved=True, condition="Gebruikt"
        )
        ask_1 = make_listing(item_id="a1", title="Concept2 Model D PM5", price_eur=850.0, is_reserved=False)
        ask_2 = make_listing(item_id="a2", title="Concept2 Model D PM5", price_eur=950.0, is_reserved=False)

        sold_summary = summarize_market_comps(
            [sold_1, sold_2, sold_used, ask_1, ask_2], target_condition="Zo goed als nieuw"
        )
        assert sold_summary is not None
        self.assertEqual(sold_summary["price_basis"], "sold")
        self.assertEqual(sold_summary["count"], 2)
        self.assertEqual(sold_summary["min_eur"], 700.0)
        self.assertEqual(sold_summary["max_eur"], 760.0)
        self.assertTrue(sold_summary["condition_matched"])

        # When only asking prices exist -> price_basis='asking' with full min-max bandbreedte
        ask_summary = summarize_market_comps([ask_1, ask_2], target_condition="Gebruikt")
        assert ask_summary is not None
        self.assertEqual(ask_summary["price_basis"], "asking")
        self.assertEqual(ask_summary["min_eur"], 850.0)
        self.assertEqual(ask_summary["max_eur"], 950.0)

        # 3. Vage kans displays ONE concrete buyer question in Telegram card & offer text
        vague_c2 = make_listing(
            platform="2dehands",
            city="Leuven",
            title="Roeitrainer zwart op te halen",
            description="Staat in de garage, doe een bod.",
            price_eur=None,
            price_type="FAST_BID",
            is_local=True,
            distance_from_home_km=12.4,
        )
        val_gem = verify_valuation_rules(
            vague_c2,
            {
                "product_summary": "Concept2 roeitrainer",
                "is_valid_resell_item": True,
                "is_hidden_gem": True,
                "buyer_question_nl": "Zit de PM5-monitor erbij?",
                "effective_asking_price_eur": None,
                "estimated_retail_eur": 1200,
                "estimated_resale_eur": 750,
                "resale_demand": "medium",
                "confidence": "low",
                "reasoning_nl": "Lijkt op foto op een Concept2 Model D, monitor niet leesbaar.",
                "suggested_opening_offer_eur": 350,
            },
            50.0,
            100.0,
            300.0,
            allow_hidden_gems=True,
        )
        assert val_gem is not None
        self.assertEqual(val_gem.buyer_question_nl, "Zit de PM5-monitor erbij?")
        self.assertIn("Zit de PM5-monitor erbij?", val_gem.suggested_message_nl or "")

        from dataclasses import replace as dc_replace

        val_with_sold = dc_replace(
            val_gem,
            market_comps_count=2,
            market_comps_min_eur=700.0,
            market_comps_median_eur=730.0,
            market_comps_max_eur=760.0,
            market_comps_basis="sold",
            market_comps_sold_count=2,
            market_comps_sold_median_eur=730.0,
        )
        msg_sold = format_deal_html(
            DealMatch(listing=vague_c2, reason="gem", ai_valuation=val_with_sold),
            home_name="Tremelo",
        )
        self.assertIn("Verkocht/geres. (2)", msg_sold)
        self.assertIn("Zit de PM5-monitor erbij?", msg_sold)
        self.assertIn("Koopvraag:", msg_sold)
        self.assertLessEqual(len(msg_sold), 1024)

    def test_minimum_50pct_roi_scaling_with_stake(self) -> None:
        base_local = make_listing(
            platform="2dehands",
            city="Leuven",
            title="Professionele thuisgym set",
            price_eur=1000.0,
            is_local=True,
            distance_from_home_km=12.4,
        )
        # €1.000 inleg -> €1.100 verkoop (+€100 = 10% ROI) -> REJECTED even locally!
        self.assertIsNone(
            verify_valuation_rules(
                base_local,
                {
                    "product_summary": "Thuisgym set",
                    "is_valid_resell_item": True,
                    "effective_asking_price_eur": 1000,
                    "estimated_retail_eur": 2500,
                    "estimated_resale_eur": 1100,
                    "resale_demand": "high",
                    "confidence": "high",
                    "reasoning_nl": "Te lage ROI.",
                    "suggested_opening_offer_eur": 900,
                },
                50.0,
                100.0,
                300.0,
                min_roi_percent=50.0,
            )
        )
        # €1.000 inleg -> €1.400 verkoop (+€400 = 40% ROI) -> REJECTED (< 50% ROI)!
        self.assertIsNone(
            verify_valuation_rules(
                base_local,
                {
                    "product_summary": "Thuisgym set",
                    "is_valid_resell_item": True,
                    "effective_asking_price_eur": 1000,
                    "estimated_retail_eur": 2500,
                    "estimated_resale_eur": 1400,
                    "resale_demand": "high",
                    "confidence": "high",
                    "reasoning_nl": "40% ROI net te laag.",
                    "suggested_opening_offer_eur": 900,
                },
                50.0,
                100.0,
                300.0,
                min_roi_percent=50.0,
            )
        )
        # €1.000 inleg -> €1.500 verkoop (+€500 = 50% ROI) -> ACCEPTED & shows +50% ROI!
        val_ok = verify_valuation_rules(
            base_local,
            {
                "product_summary": "Thuisgym set",
                "is_valid_resell_item": True,
                "effective_asking_price_eur": 1000,
                "estimated_retail_eur": 2500,
                "estimated_resale_eur": 1500,
                "resale_demand": "high",
                "confidence": "high",
                "reasoning_nl": "Sterke 50% ROI deal.",
                "suggested_opening_offer_eur": 900,
            },
            50.0,
            100.0,
            300.0,
            min_roi_percent=50.0,
        )
        self.assertIsNotNone(val_ok)
        assert val_ok is not None
        self.assertEqual(val_ok.roi_percent, 50.0)
        msg = format_deal_html(
            DealMatch(listing=base_local, reason="deal", ai_valuation=val_ok),
            home_name="Tremelo",
        )
        self.assertIn("+50% ROI", msg)

        # €500 inleg -> €700 verkoop (+€200 = 40% ROI) -> REJECTED; €750 (+€250 = 50% ROI) -> ACCEPTED
        mid_local = make_listing(price_eur=500.0, is_local=True)
        self.assertIsNone(
            verify_valuation_rules(
                mid_local,
                {
                    "product_summary": "Festool set",
                    "is_valid_resell_item": True,
                    "effective_asking_price_eur": 500,
                    "estimated_retail_eur": 1200,
                    "estimated_resale_eur": 700,
                    "resale_demand": "high",
                    "confidence": "high",
                    "reasoning_nl": "40% ROI.",
                    "suggested_opening_offer_eur": 450,
                },
                50.0,
                100.0,
                300.0,
                min_roi_percent=50.0,
            )
        )
        self.assertIsNotNone(
            verify_valuation_rules(
                mid_local,
                {
                    "product_summary": "Festool set",
                    "is_valid_resell_item": True,
                    "effective_asking_price_eur": 500,
                    "estimated_retail_eur": 1200,
                    "estimated_resale_eur": 750,
                    "resale_demand": "high",
                    "confidence": "high",
                    "reasoning_nl": "50% ROI.",
                    "suggested_opening_offer_eur": 450,
                },
                50.0,
                100.0,
                300.0,
                min_roi_percent=50.0,
            )
        )

        # Big stake (€10.000 inleg -> €14.000 verkoop = +€4.000 winst = 40% ROI) -> ACCEPTED via tiered brackets!
        big_lot = make_listing(price_eur=10000.0, is_local=False)
        val_10k = verify_valuation_rules(
            big_lot,
            {
                "product_summary": "Complete sportschool inventaris",
                "is_valid_resell_item": True,
                "effective_asking_price_eur": 10000,
                "estimated_retail_eur": 28000,
                "estimated_resale_eur": 14000,
                "resale_demand": "high",
                "confidence": "high",
                "reasoning_nl": "Grote partij met €4.000 absolute winst.",
                "suggested_opening_offer_eur": 9000,
            },
            50.0,
            350.0,
            850.0,
            min_roi_percent=50.0,
        )
        self.assertIsNotNone(val_10k)
        assert val_10k is not None
        self.assertEqual(val_10k.estimated_profit_eur, 4000.0)
        self.assertEqual(val_10k.roi_percent, 40.0)

        # €250 inleg -> €350 verkoop (+€100 = 40% ROI) -> STILL REJECTED (needs >= €125 at 50%!)
        small_250 = make_listing(price_eur=250.0, is_local=True)
        self.assertIsNone(
            verify_valuation_rules(
                small_250,
                {
                    "product_summary": "Apparaat €250",
                    "is_valid_resell_item": True,
                    "effective_asking_price_eur": 250,
                    "estimated_retail_eur": 600,
                    "estimated_resale_eur": 350,
                    "resale_demand": "high",
                    "confidence": "high",
                    "reasoning_nl": "40% ROI onder €1000 is te laag.",
                    "suggested_opening_offer_eur": 225,
                },
                50.0,
                100.0,
                300.0,
                min_roi_percent=50.0,
            )
        )


    def test_market_comp_max_price_dedupe_and_min_bid_floor(self) -> None:
        from unittest.mock import patch
        import scraper as scraper_mod
        from scraper import fetch_market_comps, summarize_market_comps

        # 1. Cross-platform duplicate €11.000 commercial rack must NOT count as 2 comps!
        dup_mp = make_listing(
            platform="marktplaats",
            item_id="m1",
            title="Eleiko Vaste Rubberen Dumbells 1kg t/m 52,5kg",
            price_eur=11000.0,
        )
        dup_2d = make_listing(
            platform="2dehands",
            item_id="a1",
            title="Eleiko Vaste Rubberen Dumbells 1kg t/m 52,5kg",
            price_eur=11000.0,
        )
        self.assertIsNone(summarize_market_comps([dup_mp, dup_2d]))

        # 2. max_price_eur filters out €11.000 full-gym rack when checking a €1.200 dumbbell set
        realistic_1 = make_listing(platform="marktplaats", item_id="m2", title="Eleiko dumbbells 200 kg", price_eur=700.0)
        realistic_2 = make_listing(platform="2dehands", item_id="a2", title="Eleiko dumbbells set 250 kg", price_eur=850.0)
        with patch.object(
            scraper_mod,
            "fetch_listings",
            side_effect=lambda platform, **_kw: [dup_mp, realistic_1] if platform == "marktplaats" else [dup_2d, realistic_2],
        ):
            res = fetch_market_comps(
                "marktplaats",
                "Eleiko dumbbells",
                min_price_eur=250.0,
                max_price_eur=2600.0,
                request_delay_seconds=0,
            )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["max_eur"], 850.0)
        self.assertLess(res["max_eur"], 2600.0)

        # 3. min_bid_eur is deterministically enforced even when AI leaves effective_asking_price_eur=None
        min_bid_ad = make_listing(
            title="Eleiko Vulcano Dumbbells",
            price_eur=None,
            price_type="FAST_BID",
            min_bid_eur=650.0,
        )
        # €650 min_bid vs €800 resale = only €150 profit -> REJECTED!
        self.assertIsNone(
            verify_valuation_rules(
                min_bid_ad,
                {
                    "product_summary": "Eleiko Vulcano Dumbbells",
                    "is_valid_resell_item": True,
                    "effective_asking_price_eur": None,
                    "estimated_retail_eur": 1800,
                    "estimated_resale_eur": 800,
                    "resale_demand": "high",
                    "confidence": "high",
                    "reasoning_nl": "Te weinig marge op minimumbod €650.",
                    "suggested_opening_offer_eur": 400,
                },
                50.0,
                350.0,
                850.0,
            )
        )


    def test_slow_mover_and_distance_profit_rules(self) -> None:
        from ai_evaluator import distance_extra_profit_eur

        # 1. Distance profit surcharge formula (+€2/km straight-line above 60 km)
        self.assertEqual(distance_extra_profit_eur(None), 0.0)
        self.assertEqual(distance_extra_profit_eur(25.0), 0.0)
        self.assertEqual(distance_extra_profit_eur(60.0), 0.0)
        self.assertEqual(distance_extra_profit_eur(80.0), 40.0)
        self.assertEqual(distance_extra_profit_eur(140.0), 160.0)
        self.assertEqual(distance_extra_profit_eur(200.0), 280.0)

        base_parsed = {
            "product_summary": "Power Rack Pro",
            "is_valid_resell_item": True,
            "effective_asking_price_eur": 500,
            "estimated_retail_eur": 1600,
            "estimated_resale_eur": 900,
            "resale_demand": "high",
            "sell_speed": "fast",
            "sell_risk_nl": "",
            "confidence": "high",
            "reasoning_nl": "Sterke vraag.",
            "suggested_opening_offer_eur": 450,
            "estimated_weight_kg": 110,
            "bmw_x3_fit": "past_gedemonteerd",
            "bmw_x3_fit_note_nl": "Uit elkaar halen",
        }

        # 2. sell_speed == "slow" (winkeldochter) is ALWAYS rejected even with €400 profit!
        slow_ad = make_listing(price_eur=500.0, distance_from_home_km=40.0)
        self.assertIsNone(
            verify_valuation_rules(
                slow_ad,
                dict(base_parsed, sell_speed="slow", sell_risk_nl="Incourante fietsmaat XXL"),
                50.0,
                350.0,
                850.0,
            )
        )

        # 3. sell_speed == "moderate" requires +30% extra profit (€350 * 1.30 = €455)
        self.assertIsNone(
            verify_valuation_rules(
                slow_ad,
                dict(base_parsed, sell_speed="moderate", sell_risk_nl="Deels onpare dumbbells"),
                50.0,
                350.0,
                850.0,
            )
        )
        mod_ok = verify_valuation_rules(
            slow_ad,
            dict(
                base_parsed,
                estimated_resale_eur=1000,
                sell_speed="moderate",
                sell_risk_nl="Deels onpare dumbbells",
            ),
            50.0,
            350.0,
            850.0,
        )
        self.assertIsNotNone(mod_ok)
        assert mod_ok is not None
        self.assertEqual(mod_ok.sell_speed, "moderate")
        html_msg = format_deal_html(
            DealMatch(listing=slow_ad, reason="deal", ai_valuation=mod_ok),
            home_name="Tremelo",
        )
        self.assertIn("⏳ <b>Trager (2–6 wk):</b> Deels onpare dumbbells", html_msg)

        # 4. Trailer-required ("aanhanger_nodig") auto-downgrades "fast" -> "moderate" (+30% buffer!)
        self.assertIsNone(
            verify_valuation_rules(
                slow_ad,
                dict(base_parsed, sell_speed="fast", bmw_x3_fit="aanhanger_nodig"),
                50.0,
                350.0,
                850.0,
            )
        )

        # 5. Far drive (140 km straight-line -> +€160 extra required profit -> €510 total!)
        near_ad = make_listing(price_eur=500.0, distance_from_home_km=40.0)
        far_ad = make_listing(price_eur=500.0, distance_from_home_km=140.0)
        self.assertIsNotNone(verify_valuation_rules(near_ad, base_parsed, 50.0, 350.0, 850.0))
        self.assertIsNone(verify_valuation_rules(far_ad, base_parsed, 50.0, 350.0, 850.0))
        far_ok = verify_valuation_rules(
            far_ad,
            dict(base_parsed, estimated_resale_eur=1100),
            50.0,
            350.0,
            850.0,
        )
        self.assertIsNotNone(far_ok)


if __name__ == "__main__":
    unittest.main()
