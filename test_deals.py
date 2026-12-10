"""Unit tests for fitness resell deal detection and weight parsing."""

from __future__ import annotations

import unittest

from deals import estimate_total_weight_kg, evaluate_listing
from scraper import Listing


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


if __name__ == "__main__":
    unittest.main()
