"""``preview_base_batch`` measures a past-dated run at its own moment.

2026-12-03, production: the Bases tab was set to 30 Nov 16:00 for a Molten run.
"Add missing stock" posted fresh milk at 30 Nov 15:55, but a later count
(1 Dec 07:00, 0 Kg) still set today's Bin, and the preview read the Bin — so
the row stayed "short" while ``start_production_batch`` (which reads the ledger
at the posting moment) would have accepted it.
"""

import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

PAST = datetime(2026, 11, 30, 16, 0, 0)


class TestBasePreviewStockAsOf(unittest.TestCase):
	def _preview(self, scheduled_at, resolve_posting, qty_at):
		from jarz_pos.api import subassembly

		rows = [
			{
				"item_code": "fresh milk",
				"item_name": "fresh milk",
				"uom": "Kg",
				"stock_uom": "Kg",
				"required_qty": 0.413,
				"available_qty": 0.0,
				"source_warehouse": "Raw Material - J",
			},
			{
				"item_code": "Salt",
				"item_name": "Salt",
				"uom": "Kg",
				"stock_uom": "Kg",
				"required_qty": 0.004,
				"available_qty": 5.0,
				"source_warehouse": None,
			},
		]
		with (
			patch("jarz_pos.api.subassembly._ensure_production_view_access"),
			patch(
				"jarz_pos.api.subassembly._resolve_item_row",
				return_value={"name": "Chocolate ganache", "stock_uom": "Kg"},
			),
			patch(
				"jarz_pos.api.subassembly._resolve_bom_row",
				return_value={
					"name": "BOM-G",
					"item": "Chocolate ganache",
					"quantity": 3.9,
					"company": "Jarz Co",
					"docstatus": 1,
				},
			),
			patch("jarz_pos.api.subassembly._resolve_required_material_rows", return_value=rows),
			patch("jarz_pos.api.subassembly._resolve_valuation_rate", return_value=0.0),
			patch("jarz_pos.api.subassembly._resolve_mix_item", return_value=None),
			patch("jarz_pos.api.subassembly._resolve_mix_run_sizes", return_value=None),
			patch("jarz_pos.api.subassembly._resolve_has_sop", return_value=False),
			patch(
				"jarz_pos.api.subassembly._resolve_backdated_stock_helpers",
				return_value=(resolve_posting, qty_at),
			),
			patch("jarz_pos.services.production_planning._resolve_stock_elsewhere_rows", return_value=[]),
		):
			return subassembly.preview_base_batch(
				"Chocolate ganache",
				bom_name="BOM-G",
				qty=3.9,
				company="Jarz Co",
				scheduled_at=scheduled_at,
			)

	def _milk(self, payload):
		return [c for c in payload["components"] if c["item_code"] == "fresh milk"][0]

	def test_a_past_run_reads_the_ledger_at_its_moment(self):
		qty_at = MagicMock(return_value=0.414)
		payload = self._preview("2026-11-30 16:00:00", lambda _: PAST, qty_at)

		milk = self._milk(payload)
		self.assertAlmostEqual(0.414, milk["available_qty"])
		self.assertEqual(0.0, milk["shortfall"])
		self.assertFalse(payload["has_shortage"])
		self.assertEqual("2026-11-30 16:00:00", payload["stock_as_of"])
		qty_at.assert_called_once_with("fresh milk", "Raw Material - J", PAST)

	def test_a_component_with_no_warehouse_keeps_its_bin_figure(self):
		payload = self._preview("2026-11-30 16:00:00", lambda _: PAST, MagicMock(return_value=0.414))

		salt = [c for c in payload["components"] if c["item_code"] == "Salt"][0]
		self.assertAlmostEqual(5.0, salt["available_qty"])

	def test_an_unreadable_ledger_keeps_the_bin_rather_than_a_zero(self):
		payload = self._preview("2026-11-30 16:00:00", lambda _: PAST, MagicMock(return_value=None))

		self.assertAlmostEqual(0.0, self._milk(payload)["available_qty"])
		self.assertTrue(payload["has_shortage"])

	def test_today_or_no_date_reads_the_bin_exactly_as_before(self):
		qty_at = MagicMock(return_value=99.0)
		payload = self._preview(None, lambda _: None, qty_at)

		self.assertAlmostEqual(0.413, self._milk(payload)["shortfall"])
		self.assertIsNone(payload["stock_as_of"])
		qty_at.assert_not_called()


if __name__ == "__main__":
	unittest.main()
