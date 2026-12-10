"""Past orders in the chat, and "order again" without the AI -- pure, no site.

Pins that an invoice's bundle children land under the bundle that precedes
them (also when the order holds the same bundle twice), that a reorder skips
free promo lines and repeats an N-bundle line N times, and that the result
goes through the same catalog check as an AI-read chat order. Also pins the
courier name / phone the Kanban card carries.

Plain ``unittest.TestCase``; a stub ``frappe`` is registered when frappe is not
installed.
"""

import datetime
import sys
import types
import unittest
from types import SimpleNamespace

try:  # pragma: no cover - depends on the environment
	import frappe
except ImportError:  # pragma: no cover
	frappe = types.ModuleType("frappe")
	frappe.whitelist = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda fn: fn))
	frappe._ = lambda m: m
	frappe.local = SimpleNamespace()
	frappe.session = SimpleNamespace(user="Guest")
	frappe.db = SimpleNamespace()
	frappe.log_error = lambda *a, **k: None
	frappe.get_traceback = lambda *a, **k: ""
	sys.modules["frappe"] = frappe
	_utils = types.ModuleType("frappe.utils")
	_utils.get_datetime = lambda d=None: d
	_utils.now_datetime = lambda: datetime.datetime(2026, 12, 10, 12, 0)
	_utils.nowdate = lambda: "2026-12-10"
	_utils.cint = lambda v=0: int(float(v or 0))
	_utils.flt = lambda v=0, p=None: float(v or 0)
	sys.modules["frappe.utils"] = _utils
	frappe.utils = _utils

from jarz_pos.services import chat_order as o
from jarz_pos.services import chat_reorder as r
from jarz_pos.services import courier_contact as cc

TRIO = {
	"id": "BNDL-TRIO",
	"name": "Jarz Signature Trio",
	"erpnext_item": "Jarz Signature Trio",
	"item_groups": [
		{
			"group_key": "g1",
			"group_name": "Large Jars",
			"quantity": 3,
			"items": [
				{"id": "Chocolate Hazelnut Large", "name": "Chocolate Hazelnut Large"},
				{"id": "Lotus Large", "name": "Lotus Large"},
				{"id": "Mango Large", "name": "Mango Large"},
			],
		}
	],
}
PRODUCTS = [
	{"id": "Chocolate Hazelnut Large", "name": "Chocolate Hazelnut Large"},
	{"id": "Lotus Large", "name": "Lotus Large"},
	{"id": "Lotus Medium", "name": "Lotus Medium"},
]
PAUSED = [{"id": "Mango Large", "name": "Mango Large"}]
CATALOG = o.build_catalog(PRODUCTS, [TRIO], PAUSED)


def _parent(idx, qty=1, code="Jarz Signature Trio", bundle="BNDL-TRIO"):
	return {
		"idx": idx,
		"item_code": code,
		"item_name": code,
		"qty": qty,
		"amount": 0,
		"is_bundle_parent": 1,
		"bundle_code": bundle,
	}


def _child(idx, code, qty, amount=100.0, bundle="BNDL-TRIO"):
	return {
		"idx": idx,
		"item_code": code,
		"item_name": code,
		"qty": qty,
		"amount": amount,
		"is_bundle_child": 1,
		"parent_bundle": bundle,
	}


class GroupLinesTest(unittest.TestCase):
	def test_bundle_children_and_plain_items(self):
		lines = r.group_lines(
			[
				_parent(1, qty=2),
				_child(2, "Chocolate Hazelnut Large", 4, 300),
				_child(3, "Lotus Large", 2, 150),
				{"idx": 4, "item_code": "Lotus Medium", "item_name": "Lotus Medium", "qty": 2, "amount": 240},
			]
		)
		self.assertEqual([line["kind"] for line in lines], ["bundle", "item"])
		bundle = lines[0]
		self.assertEqual(bundle["qty"], 2)
		# Per-bundle quantities, and the bundle billed what its children were.
		self.assertEqual(
			[(c["item_code"], c["qty"]) for c in bundle["children"]],
			[("Chocolate Hazelnut Large", 2), ("Lotus Large", 1)],
		)
		self.assertEqual(bundle["amount"], 450)
		self.assertEqual(lines[1]["qty"], 2)

	def test_same_bundle_twice_keeps_each_copys_flavours(self):
		lines = r.group_lines(
			[
				_parent(1),
				_child(2, "Lotus Large", 3),
				_parent(3),
				_child(4, "Chocolate Hazelnut Large", 3),
			]
		)
		self.assertEqual(len(lines), 2)
		self.assertEqual([c["item_code"] for c in lines[0]["children"]], ["Lotus Large"])
		self.assertEqual([c["item_code"] for c in lines[1]["children"]], ["Chocolate Hazelnut Large"])

	def test_rows_are_ordered_by_idx(self):
		lines = r.group_lines([_child(2, "Lotus Large", 3), _parent(1)])
		self.assertEqual(len(lines), 1)
		self.assertEqual(lines[0]["children"][0]["qty"], 3)

	def test_orphan_child_is_still_listed(self):
		lines = r.group_lines([_child(1, "Lotus Large", 1, bundle="GONE")])
		self.assertEqual(lines[0]["kind"], "item")
		self.assertEqual(lines[0]["item_code"], "Lotus Large")

	def test_free_line_is_marked(self):
		lines = r.group_lines(
			[{"idx": 1, "item_code": "Lotus Medium", "qty": 1, "amount": 0, "is_free_item": 1}]
		)
		self.assertTrue(lines[0]["free"])


class ReorderTest(unittest.TestCase):
	def test_reorder_validates_against_todays_menu(self):
		lines = r.group_lines(
			[
				_parent(1, qty=2),
				_child(2, "Chocolate Hazelnut Large", 4),
				_child(3, "Lotus Large", 2),
				{"idx": 4, "item_code": "Lotus Medium", "qty": 1, "amount": 120},
				{"idx": 5, "item_code": "Lotus Medium", "qty": 1, "amount": 0, "is_free_item": 1},
				{"idx": 6, "item_code": "Discontinued Jar", "qty": 1, "amount": 100},
			]
		)
		raw = r.raw_order_from_lines(lines, {"BNDL-TRIO": "Jarz Signature Trio"})
		# One bundle row per bundle bought; the free line is not repeated.
		self.assertEqual(len(raw["bundles"]), 2)
		self.assertEqual(
			raw["items"],
			[{"item_code": "Lotus Medium", "qty": 1.0}, {"item_code": "Discontinued Jar", "qty": 1.0}],
		)
		order_lines, warnings = o.validate_order(raw, CATALOG)
		bundles = [line for line in order_lines if line["kind"] == "bundle"]
		self.assertEqual(len(bundles), 2)
		for bundle in bundles:
			self.assertTrue(bundle["complete"])
			self.assertEqual(bundle["bundle_id"], "BNDL-TRIO")
			self.assertEqual(
				sorted((p["item_code"], p["qty"]) for p in bundle["selections"]["g1"]),
				[("Chocolate Hazelnut Large", 2), ("Lotus Large", 1)],
			)
		items = [line for line in order_lines if line["kind"] == "item"]
		self.assertEqual([(i["item_code"], i["qty"]) for i in items], [("Lotus Medium", 1)])
		self.assertTrue(any("Discontinued Jar" in w for w in warnings))

	def test_paused_flavour_is_named(self):
		lines = r.group_lines([_parent(1), _child(2, "Mango Large", 3)])
		order_lines, warnings = o.validate_order(r.raw_order_from_lines(lines, {}), CATALOG)
		self.assertEqual(len(order_lines), 1)
		self.assertTrue(any("Mango Large is paused" in w for w in warnings))

	def test_renamed_bundle_parent_maps_through_its_bundle_id(self):
		lines = r.group_lines([_parent(1, code="Old Trio Item"), _child(2, "Lotus Large", 3)])
		raw = r.raw_order_from_lines(lines, {"BNDL-TRIO": "Jarz Signature Trio"})
		self.assertEqual(raw["bundles"][0]["bundle_code"], "Jarz Signature Trio")


class CourierFieldsTest(unittest.TestCase):
	def test_assigned_courier_carries_name_and_phone(self):
		contacts = {("Employee", "HR-EMP-1"): {"name": "Ahmed Ali", "phone": "01012345678"}}
		row = {"custom_courier_party_type": "Employee", "custom_courier_party": "HR-EMP-1"}
		self.assertEqual(
			cc.courier_fields(row, contacts),
			{
				"courier": "Ahmed Ali",
				"courier_party_type": "Employee",
				"courier_party": "HR-EMP-1",
				"courier_phone": "01012345678",
			},
		)

	def test_no_courier_is_all_none(self):
		fields = cc.courier_fields({"custom_courier_party": ""}, {})
		self.assertTrue(all(v is None for v in fields.values()))

	def test_unknown_party_falls_back_to_its_id(self):
		row = {"custom_courier_party_type": "Supplier", "custom_courier_party": "Bosta"}
		fields = cc.courier_fields(row, {})
		self.assertEqual(fields["courier"], "Bosta")
		self.assertEqual(fields["courier_party_type"], "Supplier")
		self.assertIsNone(fields["courier_phone"])


if __name__ == "__main__":
	unittest.main()
