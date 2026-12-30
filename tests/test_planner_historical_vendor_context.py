"""Historical Cartobot vendor hints reach planner context without authorizing buys."""
from __future__ import annotations

import unittest

from dod_bot_pkg.planner import TaskPlanner


class _DB:
    def get_kv(self, key):
        return None


class _PersistentKnowledge:
    def decision_context(self, **kwargs):
        return {}

    def search_shops(self, query, limit=20):
        return {
            "available": True,
            "populated": True,
            "shops": [{
                "shopkeeper": None,
                "shopkeeper_identified": False,
                "area": "Town of Knat",
                "room_vnum": 80061,
                "room_title": "The Dart Board",
            }],
            "shop_items": [{"item_name": "a bag of seeds", "price_text": "1 sp 3 cp"}],
            "shopkeeper_names_available": False,
            "evidence_class": "historical_cartobot_vendor_stock",
            "verification_status": "documented_not_live_verified",
        }


class TestPlannerHistoricalVendorContext(unittest.TestCase):
    def test_vendor_stock_is_exposed_as_advisory_not_purchase_authority(self):
        planner = TaskPlanner(
            _DB(), object(), object(), object(), object(),
            persistent_knowledge=_PersistentKnowledge(),
        )
        context = planner._build_decision_knowledge_context(
            {"area": "Town of Knat", "level": 1, "class_name": "Cleric"}
        )
        vendor = context["historical_vendor_context"]
        self.assertEqual(vendor["shops"][0]["room_vnum"], 80061)
        self.assertFalse(vendor["shops"][0]["shopkeeper_identified"])
        self.assertEqual(
            vendor["command_authorization"],
            "not_authorized_by_historical_vendor_stock",
        )
        self.assertIn("verify the live room", vendor["policy"])


if __name__ == "__main__":
    unittest.main()
