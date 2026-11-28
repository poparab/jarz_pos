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
		with patch.object(manufacturing, "_wip_remaining_by_item", return_value=remaining), patch.object(
			manufacturing.frappe, "get_precision", return_value=3
		):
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


if __name__ == "__main__":
	unittest.main()
