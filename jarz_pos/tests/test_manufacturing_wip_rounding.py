"""The Manufacture entry must not ask for one rounding step more than WIP holds.

Tiramisu Medium x 35 (2026-11-29): the transfer moved 0.712 kg of cream
(0.7125 rounded down), the BOM backflush asked for 0.713 (0.712500005 rounded
up), and the batch was refused for 0.001 kg missing from Work In Progress.
"""

import unittest
from unittest.mock import patch

WIP = "Work In Progress - J"


def _rows():
	return [
		{"item_code": "dr baker cream", "s_warehouse": WIP, "qty": 0.713, "transfer_qty": 0.713, "conversion_factor": 1},
		{"item_code": "Glass Jar", "s_warehouse": WIP, "qty": 35, "transfer_qty": 35, "conversion_factor": 1},
		{"item_code": "Savoiardi", "s_warehouse": WIP, "qty": 1.2, "transfer_qty": 1.2, "conversion_factor": 1},
		{"item_code": "Tiramisu Medium", "t_warehouse": "Finished Goods - J", "qty": 35, "is_finished_item": 1},
	]


class TestClampConsumptionToTransferred(unittest.TestCase):
	def _run(self, remaining):
		from jarz_pos.api import manufacturing

		se = {"items": _rows()}
		# Siteless: flt(x, 3) reads System Settings for the rounding method and, with no
		# site, swallows the error and returns 0.0.  Pin the default method instead.
		with patch.object(manufacturing, "_wip_remaining_by_item", return_value=remaining), patch.object(
			manufacturing.frappe, "get_precision", return_value=3
		), patch.object(manufacturing.frappe, "get_system_settings", return_value=None):
			changed = manufacturing._clamp_consumption_to_transferred(se, "WO-1")
		return se["items"], changed

	def test_one_rounding_step_is_trimmed_to_what_was_transferred(self):
		items, changed = self._run(
			{("dr baker cream", WIP): 0.712, ("Glass Jar", WIP): 35.0, ("Savoiardi", WIP): 1.2}
		)
		self.assertEqual(0.712, items[0]["qty"])
		self.assertEqual(0.712, items[0]["transfer_qty"])
		self.assertEqual([{"item_code": "dr baker cream", "warehouse": WIP, "from": 0.713, "to": 0.712}], changed)
		self.assertEqual(35, items[1]["qty"])

	def test_a_real_shortage_is_left_for_erpnext_to_refuse(self):
		# 0.5 kg missing is not rounding: the entry must still fail loudly.
		items, changed = self._run({("dr baker cream", WIP): 0.712, ("Savoiardi", WIP): 0.7, ("Glass Jar", WIP): 35.0})
		self.assertEqual(1.2, items[2]["qty"])
		self.assertEqual(0.712, items[0]["qty"])
		self.assertEqual(1, len(changed))

	def test_rows_this_work_order_never_transferred_are_untouched(self):
		items, changed = self._run({})
		self.assertEqual([], changed)
		self.assertEqual(0.713, items[0]["qty"])

	def test_finished_item_row_is_never_touched(self):
		items, _ = self._run({("Tiramisu Medium", "Finished Goods - J"): 34.999})
		self.assertEqual(35, items[3]["qty"])


class TestClampFloatResidueAndConversion(unittest.TestCase):
	"""Review of 5dce251: float residue and conversion_factor != 1."""

	def _run(self, rows, remaining):
		from jarz_pos.api import manufacturing

		se = {"items": rows}
		# Siteless: flt(x, 3) reads System Settings for the rounding method and, with no
		# site, swallows the error and returns 0.0.  Pin the default method instead.
		with patch.object(manufacturing, "_wip_remaining_by_item", return_value=remaining), patch.object(
			manufacturing.frappe, "get_precision", return_value=3
		), patch.object(manufacturing.frappe, "get_system_settings", return_value=None):
			changed = manufacturing._clamp_consumption_to_transferred(se, "WO-1")
		return se["items"], changed

	def test_float_residue_in_wip_never_trims_a_row_to_zero(self):
		# Earlier batches used the WIP up: 0.712 - 0.407 - 0.305 leaves ~5e-17, not 0.
		# Trimming 0.001 to that would post qty 0 -> "Row N: Qty is mandatory".
		rows = [{"item_code": "dr baker cream", "s_warehouse": WIP, "qty": 0.001, "transfer_qty": 0.001, "conversion_factor": 1}]
		items, changed = self._run(rows, {("dr baker cream", WIP): 5e-17})
		self.assertEqual([], changed)
		self.assertEqual(0.001, items[0]["qty"])
		self.assertEqual(0.001, items[0]["transfer_qty"])

	def test_running_drawdown_stays_at_stock_precision(self):
		# Three rows draw one WIP balance; the leftover after two is exactly 0, so the third
		# (a real 0.001 shortage against an empty WIP) is left for ERPNext to refuse.
		rows = [
			{"item_code": "cream", "s_warehouse": WIP, "qty": 0.407, "transfer_qty": 0.407, "conversion_factor": 1},
			{"item_code": "cream", "s_warehouse": WIP, "qty": 0.305, "transfer_qty": 0.305, "conversion_factor": 1},
			{"item_code": "cream", "s_warehouse": WIP, "qty": 0.001, "transfer_qty": 0.001, "conversion_factor": 1},
		]
		items, changed = self._run(rows, {("cream", WIP): 0.712})
		self.assertEqual([], changed)
		self.assertEqual([0.407, 0.305, 0.001], [r["qty"] for r in items])

	def test_conversion_factor_that_round_trips_is_trimmed(self):
		# Row in grams, stock in kg: 713 g asked, 0.712 kg in WIP -> 712 g.
		rows = [{"item_code": "cream", "s_warehouse": WIP, "qty": 713, "transfer_qty": 0.713, "conversion_factor": 0.001}]
		items, changed = self._run(rows, {("cream", WIP): 0.712})
		self.assertEqual(1, len(changed))
		self.assertEqual(712.0, items[0]["qty"])
		self.assertEqual(0.712, items[0]["transfer_qty"])

	def test_conversion_factor_that_lands_off_by_a_step_is_left_alone(self):
		# cf 3: 0.712 / 3 = 0.237 and 0.237 x 3 = 0.711, not 0.712.  Trimming would
		# leave ERPNext recomputing a transfer_qty one step off, so leave the row.
		rows = [{"item_code": "cream", "s_warehouse": WIP, "qty": 0.238, "transfer_qty": 0.713, "conversion_factor": 3}]
		items, changed = self._run(rows, {("cream", WIP): 0.712})
		self.assertEqual([], changed)
		self.assertEqual(0.238, items[0]["qty"])
		self.assertEqual(0.713, items[0]["transfer_qty"])


if __name__ == "__main__":
	unittest.main()
