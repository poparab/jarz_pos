"""Made-to-order items (Small 147 ml jars) are never a shortage in the briefing or in low stock.

Owner, 2026-12-04: Small jars are made when a B2B order comes in, never to stock, so an empty shelf is normal.
"""

import unittest
from unittest import mock

from jarz_pos.services import assistant_ask as ask
from jarz_pos.tests.test_assistant_ask import MANAGER, access


class ShortageSectionTests(unittest.TestCase):
	def run_section(self, items):
		with mock.patch("jarz_pos.api.production.get_production_suggestions", return_value={"items": items}):
			return ask._shortage_section()

	def test_small_jars_are_not_production_shortages(self):
		items = [
			{"item_name": "Blueberry Small", "item_group": "Small", "status": "critical", "on_hand": 0, "days_of_cover": 0},
			{"item_name": "Tiramisu Small", "item_group": "Small", "status": "critical", "on_hand": 0, "days_of_cover": 0},
			{"item_name": "Redvelvet Medium", "item_group": "Medium", "status": "critical", "on_hand": 26, "days_of_cover": 4.1},
		]
		out = self.run_section(items)
		self.assertEqual(out["count"], 1)
		self.assertEqual([r["label"] for r in out["rows"]], ["Redvelvet Medium"])

	def test_only_small_shortages_leave_the_section_empty(self):
		items = [{"item_name": "Pistachio Small", "item_group": "Small", "status": "critical", "on_hand": 0, "days_of_cover": 0}]
		out = self.run_section(items)
		self.assertEqual(out["count"], 0)
		self.assertEqual(out["rows"], [])


class LowStockMadeToOrderTests(unittest.TestCase):
	def test_small_items_are_skipped(self):
		usage = [
			{"item_code": "TIRA-S", "warehouse": "Raw - J", "used": 28},
			{"item_code": "CREAM", "warehouse": "Raw - J", "used": 14},
		]
		bins = [
			{"item_code": "TIRA-S", "warehouse": "Raw - J", "actual_qty": 0},
			{"item_code": "CREAM", "warehouse": "Raw - J", "actual_qty": 2},
		]
		items = {
			"TIRA-S": {"name": "TIRA-S", "item_name": "Tiramisu Small", "stock_uom": "Nos", "item_group": "Small"},
			"CREAM": {"name": "CREAM", "item_name": "Cream", "stock_uom": "Kg", "item_group": "Raw Material"},
		}
		with mock.patch.object(ask, "_db_excluded_warehouses", return_value=set()), mock.patch.object(
			ask, "_factory_warehouses", return_value=[]
		), mock.patch.object(ask, "_db_warehouses_like", return_value=[]), mock.patch.object(
			ask, "_db_usage", return_value=usage
		), mock.patch.object(ask, "_db_bins_of", return_value=bins), mock.patch.object(
			ask, "_db_reorder_levels", return_value=[]
		), mock.patch.object(ask, "_db_items_by_codes", side_effect=lambda codes: {c: items[c] for c in codes if c in items}):
			res = ask.tool_get_low_stock(access(MANAGER), {})
		self.assertEqual([i["item_code"] for i in res["items"]], ["CREAM"])
		self.assertEqual(res["flagged"], 1)


if __name__ == "__main__":
	unittest.main()
