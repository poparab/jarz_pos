"""Jars made without our label + label swap log (pure mock / unittest).

No site and no real ``frappe`` needed: when ``frappe`` is not importable (the
local PC) a minimal stand-in is installed BEFORE the app modules are imported.
On CI, where frappe exists, the real one is used and every call is mocked.
"""

from __future__ import annotations

import sys
import types
import unittest
from datetime import date
from unittest.mock import MagicMock, patch


def _install_frappe_stub() -> None:
	try:
		import frappe  # noqa: F401

		return
	except Exception:
		pass
	frappe = types.ModuleType("frappe")

	class ValidationError(Exception):
		pass

	def throw(msg, *a, **k):
		raise ValidationError(msg)

	def whitelist(*a, **k):
		if len(a) == 1 and callable(a[0]) and not k:
			return a[0]
		return lambda f: f

	frappe.ValidationError = ValidationError
	frappe.DuplicateEntryError = type("DuplicateEntryError", (Exception,), {})
	frappe.UniqueValidationError = type("UniqueValidationError", (Exception,), {})
	frappe.throw = throw
	frappe.whitelist = whitelist
	frappe._ = lambda s, *a: s
	frappe._dict = dict
	frappe.db = MagicMock()
	frappe.get_all = MagicMock()
	frappe.new_doc = MagicMock()
	frappe.get_doc = MagicMock()
	frappe.log_error = MagicMock()
	frappe.get_traceback = lambda: ""
	frappe.session = types.SimpleNamespace(user="u@example.com")
	frappe.get_roles = lambda user=None: ["System Manager"]
	utils = types.ModuleType("frappe.utils")
	utils.today = lambda: "2026-12-10"
	utils.getdate = lambda v=None: v if isinstance(v, date) else date.fromisoformat(str(v))
	utils.flt = lambda v, p=None: round(float(v or 0), p) if p is not None else float(v or 0)
	frappe.utils = utils
	model = types.ModuleType("frappe.model")
	document = types.ModuleType("frappe.model.document")
	document.Document = type("Document", (), {})
	frappe.model = model
	sys.modules.update(
		{"frappe": frappe, "frappe.utils": utils, "frappe.model": model, "frappe.model.document": document}
	)


_install_frappe_stub()

import frappe  # noqa: E402

from jarz_pos.api import labels, manufacturing  # noqa: E402
from jarz_pos.services import label_stock as ls  # noqa: E402

JAR = "Pistachio Jar Label 212"
CARD = "Molten Instruction Card 212"


def _row(code, qty, cf=1, rate=0):
	return {"item_code": code, "qty": qty, "transfer_qty": qty * cf, "conversion_factor": cf,
		"s_warehouse": "WIP", "basic_rate": rate}


class TestOurJarLabelPredicate(unittest.TestCase):
	def test_names(self):
		for n in ("Pistachio Jar Label 212", "Jar label", "Mango  Jar Label 330", "RedVelvet Jar Label 147"):
			self.assertTrue(ls.is_our_jar_label("Labels", n), n)

	def test_instruction_card_and_other_groups_are_not_ours(self):
		self.assertFalse(ls.is_our_jar_label("Labels", CARD))
		self.assertFalse(ls.is_our_jar_label("Raw Material", JAR))
		self.assertFalse(ls.is_our_jar_label(None, None))


class TestReduceLabelRows(unittest.TestCase):
	def test_reduction_math_and_card_untouched(self):
		rows = [_row("L-A", 50, rate=2), _row("CARD", 50), _row("MILK", 10)]
		out = manufacturing._reduce_label_rows(rows, 20, 50, {"L-A"})
		self.assertEqual(rows[0]["qty"], 30)
		self.assertEqual(rows[0]["transfer_qty"], 30)
		self.assertEqual(rows[0]["basic_amount"], 60)
		self.assertEqual(rows[1]["qty"], 50)  # instruction card row untouched
		self.assertEqual(rows[2]["qty"], 10)
		self.assertEqual(out, [{"item_code": "L-A", "warehouse": "WIP", "qty": 20}])

	def test_multiple_label_rows_and_per_jar_share(self):
		rows = [_row("L-S", 10), _row("L-M", 20)]  # 10 jars: 1 and 2 per jar
		out = manufacturing._reduce_label_rows(rows, 5, 10, {"L-S", "L-M"})
		self.assertEqual([r["qty"] for r in rows], [5, 10])
		self.assertEqual([o["qty"] for o in out], [5, 10])

	def test_zero_does_nothing(self):
		rows = [_row("L-A", 50)]
		self.assertEqual(manufacturing._reduce_label_rows(rows, 0, 50, {"L-A"}), [])
		self.assertEqual(rows[0]["qty"], 50)

	def test_all_jars_unlabelled_floors_at_zero(self):
		rows = [_row("L-A", 50)]
		manufacturing._reduce_label_rows(rows, 50, 50, {"L-A"})
		self.assertEqual(rows[0]["qty"], 0)

	def test_all_jars_unlabelled_drops_the_zero_label_row(self):
		# ERPNext refuses a qty-0 row, so a fully unlabelled batch must lose it.
		label = _row("L-A", 50)
		other = _row("CHEESE", 7)
		se = {"items": [label, other], "remarks": None}
		reductions = []
		with patch.object(manufacturing, "_our_jar_label_codes", return_value={"L-A"}):
			manufacturing._apply_unlabelled_reduction(se, 50, 50, reductions)
		self.assertEqual([r["item_code"] for r in se["items"]], ["CHEESE"])
		self.assertEqual(reductions[0]["qty"], 50)

	def test_finished_item_and_unsourced_rows_skipped(self):
		fg = dict(_row("L-A", 5), is_finished_item=1)
		nosrc = dict(_row("L-A", 5), s_warehouse=None)
		manufacturing._reduce_label_rows([fg, nosrc], 5, 5, {"L-A"})
		self.assertEqual((fg["qty"], nosrc["qty"]), (5, 5))

	def test_conversion_factor_keeps_transfer_qty_consistent(self):
		rows = [_row("L-A", 10, cf=2)]  # 10 uom = 20 stock units
		out = manufacturing._reduce_label_rows(rows, 5, 10, {"L-A"})
		self.assertEqual((rows[0]["qty"], rows[0]["transfer_qty"]), (5, 10))
		self.assertEqual(out[0]["qty"], 10)  # stock units sent back


class TestFinishValidation(unittest.TestCase):
	def _finish(self, unlabelled, actual=10):
		wo = types.SimpleNamespace(docstatus=1, material_transferred_for_manufacturing=50, produced_qty=0,
			qty=50, status="In Process", bom_no="BOM-1", company="C")
		patches = [
			patch.object(manufacturing, "_ensure_production_execute_access"),
			patch.object(manufacturing, "_resolve_work_order_doc", return_value=wo),
			patch.object(manufacturing, "_resolve_scheduled_datetime", return_value=None),
			patch.object(manufacturing, "_assert_posting_date_allowed"),
			patch.object(manufacturing, "_assert_finish_not_before_transfer"),
			patch.object(manufacturing, "_make_and_submit_se", return_value="MFG-1"),
			patch.object(manufacturing, "_stamp_work_order"),
			patch.object(manufacturing, "_set_work_order_actual_dates"),
			patch.object(manufacturing, "_resolve_update_work_order_status", return_value=None),
			patch.object(manufacturing, "_compute_batch_cost", return_value={}),
			patch.object(manufacturing, "_resolve_current_user", return_value="u"),
			patch.object(manufacturing, "_setting_flag", return_value=False),
			patch.object(manufacturing, "_return_labels_on_finish"),
			patch.object(manufacturing, "_return_leftover_on_finish"),
		]
		mocks = [p.start() for p in patches]
		self.addCleanup(lambda: [p.stop() for p in patches])
		out = manufacturing.finish_production_batch("WO-1", actual, unlabelled_qty=unlabelled)
		return out, dict(zip(["x", "y", "z", "a", "b", "make", "s", "d", "r", "c", "u", "f", "ret", "left"], mocks))

	def test_more_than_actual_throws(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self._finish(11)
		self.assertIn("can't be more than", str(cm.exception))

	def test_negative_throws(self):
		with self.assertRaises(frappe.ValidationError):
			self._finish(-1)

	def test_equal_to_actual_ok_and_rounds_down(self):
		out, m = self._finish("10.9")  # floors to 10 == actual
		self.assertEqual(out["unlabelled_qty"], 10)
		self.assertEqual(m["make"].call_args.kwargs["unlabelled_qty"], 10.0)

	def test_zero_keeps_old_call_shape(self):
		out, m = self._finish(0)
		self.assertEqual(out["unlabelled_qty"], 0)
		self.assertEqual(out["labels_returned"], [])
		self.assertNotIn("unlabelled_qty", m["make"].call_args.kwargs)
		m["ret"].assert_not_called()


class TestLabelReturn(unittest.TestCase):
	def test_return_scoped_to_label_items_and_capped(self):
		out = {}
		with patch.object(manufacturing, "_post_wip_return",
			return_value={"returned_items": [{"item_code": "L-A", "qty": 20}]}) as post:
			manufacturing._return_labels_on_finish(out, object(), "WO-1", [{"item_code": "L-A", "qty": 20}])
		self.assertEqual(post.call_args.kwargs["only_items"], {"L-A": 20.0})
		self.assertEqual(out["labels_returned"], [{"item_code": "L-A", "qty": 20.0}])
		self.assertNotIn("labels_return_error", out)

	def test_failure_is_reported_not_raised(self):
		out = {}
		with patch.object(manufacturing, "_post_wip_return", side_effect=RuntimeError("boom")):
			manufacturing._return_labels_on_finish(out, object(), "WO-1", [{"item_code": "L-A", "qty": 2}])
		self.assertEqual(out["labels_return_error"], "boom")

	def test_post_wip_return_only_items_caps_qty_and_skips_others(self):
		rows = [
			{"item_code": "L-A", "warehouse": "WIP", "qty": 30},  # 30 left but only 20 are ours to return
			{"item_code": "MILK", "warehouse": "WIP", "qty": 5},
		]
		with patch.object(manufacturing, "_get_wip_leftover_rows", return_value=rows), \
			patch.object(manufacturing, "_resolve_work_order_source_warehouses", return_value={"L-A": "Store"}), \
			patch.object(manufacturing, "_apply_posting_datetime"), \
			patch.object(manufacturing, "_resolve_now_datetime", return_value=None), \
			patch.object(manufacturing, "get_datetime", return_value=None), \
			patch.object(frappe, "get_doc") as get_doc:
			get_doc.return_value.name = "SE-1"
			res = manufacturing._post_wip_return(types.SimpleNamespace(company="C", source_warehouse=""),
				"WO-1", "r", only_items={"L-A": 20})
		self.assertEqual(res["returned_items"], [{"item_code": "L-A", "qty": 20, "s_warehouse": "WIP", "t_warehouse": "Store"}])


class TestRunningBoardFlag(unittest.TestCase):
	def test_one_batched_pair_of_queries_and_card_does_not_count(self):
		def get_all(doctype, **kw):
			if doctype == "Work Order Item":
				return [{"parent": "WO-1", "item_code": "L-A"}, {"parent": "WO-2", "item_code": "CARD"}]
			return [{"name": "L-A", "item_name": JAR, "item_group": "Labels"},
				{"name": "CARD", "item_name": CARD, "item_group": "Labels"}]
		with patch.object(frappe, "get_all", side_effect=get_all) as ga:
			res = manufacturing._work_orders_using_jar_label(["WO-1", "WO-2"])
		self.assertEqual(res, {"WO-1"})
		self.assertEqual(ga.call_count, 2)


class TestSwap(unittest.TestCase):
	def test_resolution_picks_jar_label_not_instruction_card(self):
		def get_value(doctype, filt, field=None, **kw):
			return "BOM-1"
		def get_all(doctype, **kw):
			if doctype == "BOM Item":
				return [{"item_code": "CARD", "source_warehouse": None}, {"item_code": "L-A", "source_warehouse": "Store"}]
			return [{"name": "CARD", "item_name": CARD, "item_group": "Labels"},
				{"name": "L-A", "item_name": JAR, "item_group": "Labels"}]
		with patch.object(frappe.db, "get_value", side_effect=get_value), patch.object(frappe, "get_all", side_effect=get_all):
			self.assertEqual(ls.resolve_our_label("Pistachio Medium"),
				{"item_code": "L-A", "source_warehouse": "Store"})

	def test_no_bom_gives_empty(self):
		with patch.object(frappe.db, "get_value", return_value=None):
			self.assertIsNone(ls.resolve_our_label("X")["item_code"])

	def _record(self, **kw):
		doc = types.SimpleNamespace(name="JLSW-00001", insert=MagicMock())
		with patch.object(labels, "_can_access", return_value=True), \
			patch.object(labels, "_require_label", return_value="LBL-1"), \
			patch.object(frappe.db, "get_value", return_value={"item": "Pist M", "storage_location": "WH"}), \
			patch.object(frappe, "new_doc", return_value=doc), 			patch.object(frappe.utils, "today", return_value="2026-12-10"), \
			patch.object(ls, "resolve_our_label", return_value=kw.get("ours", {"item_code": "L-A", "source_warehouse": "S"})), \
			patch.object(ls, "our_label_unit_cost", return_value=kw.get("cost", 1.2345)), \
			patch.object(labels, "_swap_for_request", return_value=kw.get("existing")), \
			patch.object(labels, "_swap_result", side_effect=lambda n, deduplicated: {"name": n, "deduplicated": deduplicated}):
			res = labels.record_label_swap("LBL-1", kw.get("qty", 7), client_request_id=kw.get("rid"))
		return res, doc

	def test_value_calc(self):
		res, doc = self._record()
		self.assertEqual(doc.value, round(7 * 1.2345, 2))
		self.assertEqual(doc.our_label_item, "L-A")
		self.assertFalse(res["deduplicated"])

	def test_no_bom_label_still_recorded_at_zero(self):
		res, doc = self._record(ours={"item_code": None, "source_warehouse": None}, cost=0.0)
		self.assertEqual((doc.value, doc.unit_cost, doc.qty), (0.0, 0.0, 7))

	def test_dedup_by_client_request_id_inserts_nothing(self):
		res, doc = self._record(existing="JLSW-00009", rid="req-1")
		self.assertTrue(res["deduplicated"])
		doc.insert.assert_not_called()

	def test_qty_zero_and_future_date_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._record(qty=0)
		with patch.object(labels, "_can_access", return_value=True), patch.object(labels, "_require_label", return_value="L"), \
			patch.object(frappe.db, "get_value", return_value={"item": "I", "storage_location": "W"}), \
			patch.object(labels, "_swap_for_request", return_value=None):
			with self.assertRaises(frappe.ValidationError):
				labels.record_label_swap("L", 1, posting_date="2999-01-01")


class TestBranchSwapAccess(unittest.TestCase):
	def _record(self, label_wh, branch_wh, can_access=False):
		doc = types.SimpleNamespace(name="JLSW-1", insert=MagicMock())
		with patch.object(labels, "_can_access", return_value=can_access), \
			patch.object(labels, "_user_branch_warehouses", return_value=branch_wh), \
			patch.object(labels, "_require_label", return_value="LBL-1"), \
			patch.object(frappe.db, "get_value", return_value={"item": "I", "storage_location": label_wh}), \
			patch.object(frappe, "new_doc", return_value=doc), 			patch.object(frappe.utils, "today", return_value="2026-12-10"), \
			patch.object(ls, "resolve_our_label", return_value={"item_code": "L", "source_warehouse": "S"}), \
			patch.object(ls, "our_label_unit_cost", return_value=1.0), \
			patch.object(labels, "_swap_for_request", return_value=None), \
			patch.object(labels, "_swap_result", side_effect=lambda n, deduplicated: {"name": n}):
			res = labels.record_label_swap("LBL-1", 2)
		return res, doc

	def test_branch_user_allowed_on_own_branch(self):
		res, doc = self._record("WH-A", {"WH-A"})
		self.assertEqual(res["name"], "JLSW-1")
		doc.insert.assert_called_once()

	def test_branch_user_refused_on_other_branch(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self._record("WH-B", {"WH-A"})
		self.assertIn("not stored at your branch", str(cm.exception))

	def test_user_without_branch_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._record("WH-A", set())

	def test_label_access_user_allowed_anywhere(self):
		res, _ = self._record("WH-Z", None, can_access=True)
		self.assertEqual(res["name"], "JLSW-1")


class TestBranchSwapLabels(unittest.TestCase):
	LABELS = [
		{"name": "L3", "customer": "C2", "customer_name": "Zed", "item": "I2", "size": "M", "storage_location": "WH-A"},
		{"name": "L1", "customer": "C1", "customer_name": "Acme", "item": "I2", "size": "M", "storage_location": "WH-A"},
		{"name": "L2", "customer": "C1", "customer_name": "Acme", "item": "I1", "size": "S", "storage_location": "WH-A"},
	]

	def _call(self, warehouses):
		def get_all(doctype, **kw):
			if doctype == labels.LABEL_DOCTYPE:
				get_all.filters = kw["filters"]
				return list(self.LABELS)
			return [{"name": "I1", "item_name": "Apple"}, {"name": "I2", "item_name": "Banana"}]
		with patch.object(labels, "_user_branch_warehouses", return_value=warehouses), \
			patch.object(frappe, "get_all", side_effect=get_all), \
			patch.object(ls, "swap_month_summary", return_value=({}, {"L1": 4})):
			res = labels.get_branch_swap_labels()
		return res, get_all.filters

	def test_branch_scoping_and_grouping(self):
		res, filters = self._call({"WH-A"})
		self.assertEqual(filters["storage_location"], ["in", ["WH-A"]])
		self.assertEqual(filters["enabled"], 1)
		self.assertTrue(res["can_record"])
		self.assertEqual(res["branches"], ["WH-A"])
		self.assertEqual([c["customer_name"] for c in res["customers"]], ["Acme", "Zed"])
		acme = res["customers"][0]["labels"]
		self.assertEqual([l["item_name"] for l in acme], ["Apple", "Banana"])
		self.assertEqual(acme[1], {"name": "L1", "item": "I2", "item_name": "Banana", "size": "M",
			"storage_location": "WH-A", "swapped_qty_month": 4})
		self.assertEqual(acme[0]["swapped_qty_month"], 0)

	def test_label_access_user_gets_all_unfiltered_by_branch(self):
		res, filters = self._call(None)
		self.assertNotIn("storage_location", filters)
		self.assertEqual(res["branches"], [])

	def test_no_branch_no_access_refused(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self._call(set())
		self.assertIn("Not permitted", str(cm.exception))


class TestDashboardMonth(unittest.TestCase):
	def test_month_aggregate(self):
		rows = [
			{"customer_label": "A", "qty": 3, "value": 3.5},
			{"customer_label": "A", "qty": 2, "value": 2.25},
			{"customer_label": "B", "qty": 1, "value": 1.0},
		]
		with patch.object(ls, "_doctype_exists", return_value=True), \
			patch.object(ls, "_today", return_value=date(2026, 12, 10)), \
			patch.object(frappe, "get_all", return_value=rows) as ga:
			total, per = ls.swap_month_summary(["A", "B", "C"])
		self.assertEqual(total, {"qty": 6, "value": 6.75})
		self.assertEqual(per, {"A": 5, "B": 1})
		self.assertEqual(ga.call_args.kwargs["filters"]["posting_date"][1][0], date(2026, 12, 1))

	def test_dashboard_adds_keys_additively(self):
		snaps = [{"name": "A", "storage_location": "W"}, {"name": "B"}]
		with patch.object(labels, "_ensure_access"), \
			patch.object(ls, "list_label_snapshots", return_value=snaps), \
			patch.object(ls, "get_label_settings", return_value={}), \
			patch.object(ls, "summarise", return_value={}), \
			patch.object(labels, "_settings_payload", return_value={}), \
			patch.object(ls, "swap_month_summary", return_value=({"qty": 5, "value": 5.0}, {"A": 5})):
			res = labels.get_label_dashboard()
		self.assertEqual(res["swaps_this_month"], {"qty": 5, "value": 5.0})
		self.assertEqual([s["swapped_qty_month"] for s in res["labels"]], [5, 0])
		for key in ("summary", "labels", "locations", "settings"):
			self.assertIn(key, res)

	def test_before_migrate_is_zero(self):
		with patch.object(ls, "_doctype_exists", return_value=False):
			self.assertEqual(ls.swap_month_summary(["A"]), ({"qty": 0, "value": 0.0}, {}))


if __name__ == "__main__":
	unittest.main()
