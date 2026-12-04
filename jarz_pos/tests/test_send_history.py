"""Send history for the "Send to branches" screen (site-less, mocked)."""

import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from jarz_pos.api import replenishment as rep

SRC = "Finished Goods - J"


def _handover(name, status="Confirmed", declared_at=datetime(2026, 12, 3, 22, 48, 59, 5), **kw):
	row = {
		"name": name, "status": status, "kind": "send", "from_warehouse": SRC,
		"to_warehouse": "Nasr city - J", "intended_to_warehouse": None,
		"declared_by": "a@x", "declared_at": declared_at, "confirmed_by": "b@x",
		"confirmed_at": datetime(2026, 12, 4, 8, 0, 0), "rejected_by": None,
		"rejected_at": None, "reject_reason": None, "cancelled_by": None,
		"cancelled_at": None, "was_changed": 0, "carton_plan": "", "stock_entry": None,
		"transit_entry": None,
	}
	row.update(kw)
	return row


class TestHelpers(unittest.TestCase):
	def test_status_mapping(self):
		self.assertEqual(rep.map_handover_status("Pending"), "pending")
		self.assertEqual(rep.map_handover_status("Confirmed"), "received")
		self.assertEqual(rep.map_handover_status("Rejected"), "rejected")
		self.assertEqual(rep.map_handover_status("Cancelled"), "cancelled")

	def test_carton_plan(self):
		raw = json.dumps({"total_cartons": 9, "large": 3, "b2b": 6, "cartons": []})
		self.assertEqual(rep.parse_carton_plan(raw), {"cartons": 9, "large": 3, "b2b": 6})
		self.assertEqual(rep.parse_carton_plan(""), {"cartons": 0, "large": 0, "b2b": 0})
		self.assertEqual(rep.parse_carton_plan("{not json"), {"cartons": 0, "large": 0, "b2b": 0})
		self.assertEqual(rep.parse_carton_plan("[1,2]"), {"cartons": 0, "large": 0, "b2b": 0})

	def test_declared_qty_fallback_and_received_totals(self):
		lines = [
			{"item_code": "B", "item_name": "Beta", "qty": 10, "declared_qty": 0},
			{"item_code": "A", "item_name": "Alpha", "qty": 5, "declared_qty": None},
		]
		out = rep.shape_handover_send(_handover("H1"), lines, {"Nasr city - J": "Nasr City"}, {"a@x": "Ann"})
		self.assertEqual(out["status"], "received")
		self.assertEqual(out["total_sent"], 15.0)
		self.assertEqual(out["total_received"], 15.0)
		self.assertFalse(out["was_changed"])
		self.assertEqual([i["item_name"] for i in out["items"]], ["Alpha", "Beta"])
		self.assertEqual(out["items"][0]["received_qty"], 5)
		self.assertEqual(out["branch_label"], "Nasr City")
		self.assertEqual(out["sent_by_name"], "Ann")
		self.assertEqual(out["sent_at"], "2026-12-03T22:48:59")

	def test_was_changed_from_qty_diff(self):
		lines = [{"item_code": "A", "item_name": "A", "qty": 4, "declared_qty": 5}]
		out = rep.shape_handover_send(_handover("H1"), lines, {}, {})
		self.assertTrue(out["was_changed"])
		self.assertEqual(out["total_sent"], 5.0)
		self.assertEqual(out["total_received"], 4.0)

	def test_received_totals_only_when_received(self):
		lines = [{"item_code": "A", "item_name": "A", "qty": 4, "declared_qty": 4}]
		out = rep.shape_handover_send(_handover("H1", status="Pending", confirmed_at=None, confirmed_by=None), lines, {}, {})
		self.assertEqual(out["status"], "pending")
		self.assertIsNone(out["total_received"])
		self.assertIsNone(out["items"][0]["received_qty"])
		self.assertIsNone(out["closed_at"])
		rej = rep.shape_handover_send(
			_handover("H2", status="Rejected", rejected_at=datetime(2026, 12, 4, 9, 0), rejected_by="b@x", reject_reason="short"),
			lines, {}, {"b@x": "Bob"},
		)
		self.assertEqual(rej["closed_by_name"], "Bob")
		self.assertEqual(rej["reject_reason"], "short")
		self.assertIsNone(rej["total_received"])

	def test_branch_falls_back_to_intended(self):
		out = rep.shape_handover_send(_handover("H1", to_warehouse=None, intended_to_warehouse="Dokki - J"), [], {}, {})
		self.assertEqual(out["to_warehouse"], "Dokki - J")
		self.assertEqual(out["branch_label"], "Dokki - J")

	def test_direct_posting_time_timedelta(self):
		entry = {"name": "STE-1", "owner": "a@x", "posting_date": "2026-12-03",
			"posting_time": timedelta(hours=22, minutes=5, seconds=3), "from_warehouse": SRC,
			"to_warehouse": "Dokki - J"}
		out = rep.shape_direct_send(entry, SRC, [{"s_warehouse": SRC, "item_code": "A", "item_name": "A", "qty": 3}], {}, {})
		self.assertEqual(out["sent_at"], "2026-12-03T22:05:03")
		self.assertEqual(out["status"], "direct")


class TestEndpoint(unittest.TestCase):
	def setUp(self):
		self.handovers = []
		self.h_items = []
		self.entries = []
		self.e_lines = []
		self.users = [{"name": "a@x", "full_name": "Ann"}]
		self.owner_rows = []

		def get_all(doctype, **kw):
			if doctype == "Jarz Stock Handover":
				if kw.get("or_filters"):
					# The owner look-up for entries in the window.
					return self.handovers + self.owner_rows
				return self.handovers
			if doctype == "Jarz Stock Handover Item":
				return self.h_items
			if doctype == "Stock Entry":
				return self.entries
			if doctype == "Stock Entry Detail":
				if "parent" in kw["filters"]:
					return self.e_lines
				return [{"parent": e["name"]} for e in self.entries]
			if doctype == "User":
				return self.users
			return []

		self.get_all = MagicMock(side_effect=get_all)
		for p in (
			patch.object(rep, "_ensure_transfer_access"),
			patch.object(rep, "_resolve_company", return_value="J"),
			patch.object(rep, "_resolve_warehouse_rows", return_value=[]),
			patch.object(rep, "_resolve_source_warehouse", return_value=SRC),
			patch.object(rep, "_resolve_branch_labels", return_value={"Nasr city - J": "Nasr City"}),
			patch.object(rep.frappe, "get_all", self.get_all),
			patch.object(rep, "now_datetime", return_value=datetime(2026, 12, 4, 12, 0, 0)),
			patch.object(
				rep.plan,
				"select_selling_warehouses",
				return_value=[{"warehouse": "Nasr city - J"}, {"warehouse": "Dokki - J"}],
			),
		):
			p.start()
			self.addCleanup(p.stop)

	def test_no_source(self):
		with patch.object(rep, "_resolve_source_warehouse", return_value=None):
			out = rep.get_send_history(days=500)
		self.assertEqual(out, {"source_warehouse": None, "days": 90, "sends": []})

	def test_gate_is_called_first_and_not_soft(self):
		with patch.object(rep, "_ensure_transfer_access", side_effect=PermissionError):
			with self.assertRaises(PermissionError):
				rep.get_send_history()

	def test_direct_excluded_when_owned_by_handover(self):
		self.handovers = [_handover("H1", stock_entry="STE-OWNED", transit_entry="STE-TRANSIT")]
		self.h_items = [{"parent": "H1", "item_code": "A", "item_name": "A", "qty": 2, "declared_qty": 2}]
		self.entries = [
			{"name": "STE-OWNED", "owner": "a@x", "creation": datetime(2026, 12, 3), "posting_date": "2026-12-03",
				"posting_time": "10:00:00", "from_warehouse": SRC, "to_warehouse": "Nasr city - J"},
			{"name": "STE-TRANSIT", "owner": "a@x", "creation": datetime(2026, 12, 3), "posting_date": "2026-12-03",
				"posting_time": "10:00:00", "from_warehouse": SRC, "to_warehouse": "Nasr city - J"},
			{"name": "STE-DIRECT", "owner": "a@x", "creation": datetime(2026, 12, 3), "posting_date": "2026-12-03",
				"posting_time": "10:00:00", "from_warehouse": SRC, "to_warehouse": "Nasr city - J"},
		]
		self.e_lines = [{"parent": "STE-DIRECT", "item_code": "A", "item_name": "A", "qty": 7,
			"s_warehouse": SRC, "t_warehouse": "Nasr city - J"}]
		out = rep.get_send_history()
		self.assertEqual(sorted(s["name"] for s in out["sends"]), ["H1", "STE-DIRECT"])
		direct = [s for s in out["sends"] if s["kind"] == "direct"][0]
		self.assertEqual(direct["total_sent"], 7.0)
		self.assertEqual(direct["sent_by_name"], "Ann")
		self.assertEqual(direct["branch_label"], "Nasr City")

	def test_direct_excluded_when_owner_declared_before_window(self):
		# Declared 20 days ago (outside the window), confirmed yesterday: its
		# entry is in the window but the handover is not.
		self.owner_rows = [{"stock_entry": "STE-LATE", "transit_entry": None}]
		self.entries = [
			{"name": "STE-LATE", "owner": "a@x", "creation": datetime(2026, 12, 3), "posting_date": "2026-12-03",
				"posting_time": "10:00:00", "from_warehouse": SRC, "to_warehouse": "Nasr city - J"},
		]
		self.e_lines = [{"parent": "STE-LATE", "item_code": "A", "item_name": "A", "qty": 7,
			"s_warehouse": SRC, "t_warehouse": "Nasr city - J"}]
		self.assertEqual(rep.get_send_history()["sends"], [])

	def test_direct_to_a_non_branch_is_not_a_send(self):
		self.entries = [
			{"name": "STE-STORE", "owner": "a@x", "creation": datetime(2026, 12, 3), "posting_date": "2026-12-03",
				"posting_time": "10:00:00", "from_warehouse": SRC, "to_warehouse": "Stores - J"},
		]
		self.e_lines = [{"parent": "STE-STORE", "item_code": "A", "item_name": "A", "qty": 7,
			"s_warehouse": SRC, "t_warehouse": "Stores - J"}]
		self.assertEqual(rep.get_send_history()["sends"], [])

	def test_direct_to_source_is_dropped(self):
		self.entries = [{"name": "STE-X", "owner": "a@x", "creation": datetime(2026, 12, 3), "posting_date": "2026-12-03",
			"posting_time": "10:00:00", "from_warehouse": SRC, "to_warehouse": SRC}]
		self.e_lines = [{"parent": "STE-X", "item_code": "A", "item_name": "A", "qty": 1,
			"s_warehouse": SRC, "t_warehouse": SRC}]
		self.assertEqual(rep.get_send_history()["sends"], [])

	def test_sort_newest_first_and_limit(self):
		self.handovers = [
			_handover("H-OLD", declared_at=datetime(2026, 12, 1, 9, 0, 0)),
			_handover("H-NEW", declared_at=datetime(2026, 12, 3, 9, 0, 0)),
		]
		self.entries = [{"name": "STE-MID", "owner": "a@x", "creation": datetime(2026, 12, 2), "posting_date": "2026-12-02",
			"posting_time": "10:00:00", "from_warehouse": SRC, "to_warehouse": "Nasr city - J"}]
		self.e_lines = [{"parent": "STE-MID", "item_code": "A", "item_name": "A", "qty": 1,
			"s_warehouse": SRC, "t_warehouse": "Nasr city - J"}]
		out = rep.get_send_history()
		self.assertEqual([s["name"] for s in out["sends"]], ["H-NEW", "STE-MID", "H-OLD"])
		self.assertEqual(out["source_warehouse"], SRC)
		self.assertEqual(out["days"], 14)
		out = rep.get_send_history(limit=2)
		self.assertEqual([s["name"] for s in out["sends"]], ["H-NEW", "STE-MID"])

	def test_read_failure_is_soft(self):
		self.get_all.side_effect = RuntimeError("db down")
		with patch.object(rep, "_log_failure") as log:
			out = rep.get_send_history()
		self.assertEqual(out["sends"], [])
		self.assertTrue(log.called)


if __name__ == "__main__":
	unittest.main()
