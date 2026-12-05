"""Order call tracking: logging, dedupe, branch scope, dispatch timing, compliance.

Real-DB test (runs on the dev site). It borrows existing submitted Sales
Invoices that have no 'Out for Delivery' history, writes its own state-log and
call rows in the year 2031 and deletes everything it created in tearDown.
"""

import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_system_timezone

from jarz_pos.api import order_calls as oc

TEST_SOURCE = "test_order_calls"
DISPATCH = datetime(2031, 3, 10, 12, 0, 0)


def ms(dt: datetime) -> int:
	"""Epoch ms for a naive datetime expressed in the site timezone."""
	return int(dt.replace(tzinfo=ZoneInfo(get_system_timezone())).timestamp() * 1000)


class TestOrderCalls(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		rows = frappe.db.sql(
			"""
			SELECT si.name, COALESCE(NULLIF(si.custom_kanban_profile, ''), si.pos_profile) AS branch
			FROM `tabSales Invoice` si
			WHERE si.docstatus = 1
			  AND COALESCE(NULLIF(si.custom_kanban_profile, ''), si.pos_profile) IS NOT NULL
			  AND NOT EXISTS (SELECT 1 FROM `tabInvoice State Log` l
			                  WHERE l.sales_invoice = si.name AND l.to_state = 'Out for Delivery')
			ORDER BY si.name
			""",
			as_dict=True,
		)
		by_branch: dict[str, list[str]] = {}
		for r in rows:
			by_branch.setdefault(r["branch"], []).append(r["name"])
		best = max(by_branch.items(), key=lambda kv: len(kv[1]), default=None)
		if not best or len(best[1]) < 4:
			self.skipTest("need 4 submitted invoices of one branch without dispatch history")
		self.branch = best[0]
		self.inv = best[1][:4]
		self._clean()
		# Tests run as Administrator; the staff-only rule has its own test.
		self._staff_patch = patch.object(oc, "_call_log_upload_allowed", return_value=True)
		self._staff_patch.start()
		# The fixtures live in 2031; "now" is pinned next to them so the age window
		# (3 d match / 7 d reject) treats them as fresh calls.
		self._now = DISPATCH.replace(hour=13)
		self._now_patch = patch.object(oc, "now_datetime", side_effect=lambda: self._now)
		self._now_patch.start()

	def tearDown(self):
		if getattr(self, "_now_patch", None):
			self._now_patch.stop()
		if getattr(self, "_staff_patch", None):
			self._staff_patch.stop()
		self._clean()
		frappe.set_user("Administrator")

	def _clean(self):
		for n in self.inv if hasattr(self, "inv") else []:
			frappe.db.delete("Jarz Order Call", {"sales_invoice": n})
		frappe.db.delete("Jarz Order Call", {"device_id": ["in", ["testdev", "testdev2"]]})
		if getattr(self, "_restore_posting", None):
			n, pd = self._restore_posting
			frappe.db.set_value("Sales Invoice", n, "posting_date", pd, update_modified=False)
			self._restore_posting = None
		if getattr(self, "_restore_phone", None):
			cust, old = self._restore_phone
			frappe.db.set_value("Customer", cust, "mobile_no", old, update_modified=False)
			self._restore_phone = None
		frappe.db.delete("Invoice State Log", {"source": TEST_SOURCE})
		frappe.db.commit()

	def _dispatch(self, invoice, at=DISPATCH):
		frappe.get_doc(
			{
				"doctype": "Invoice State Log",
				"sales_invoice": invoice,
				"to_state": "Out for Delivery",
				"changed_at": at,
				"source": TEST_SOURCE,
			}
		).insert(ignore_permissions=True)

	def _call(self, invoice, direction="Outgoing", at=None, dur=60, cid=None, device="dev1", **kw):
		c = {
			"invoice": invoice,
			"phone": "+20 100 123 4567",
			"direction": direction,
			"started_at": ms(at) if at else None,
			"duration_seconds": dur,
			"device_call_id": cid,
			"device_id": device,
			"source": "Call Log",
		}
		c.update(kw)
		return c

	# ── logging ──────────────────────────────────────────────────────────

	def test_epoch_ms_is_converted_to_site_timezone(self):
		at = datetime(2031, 3, 10, 9, 30, 15)
		res = oc.log_order_calls(json.dumps([self._call(self.inv[0], at=at, cid="c1")]))
		self.assertEqual(res["logged"], 1)
		row = frappe.db.get_value(
			"Jarz Order Call", {"sales_invoice": self.inv[0]}, ["started_at", "phone_key", "answered", "pos_profile"], as_dict=True
		)
		self.assertEqual(row.started_at, at)
		self.assertEqual(row.phone_key, "1001234567")
		self.assertEqual(row.answered, 1)
		self.assertEqual(row.pos_profile, self.branch)

	def test_call_long_before_the_order_existed_is_rejected(self):
		# A matched call from years before the invoice was created is about some
		# other conversation, not this order.
		created = frappe.db.get_value("Sales Invoice", self.inv[0], "creation").replace(microsecond=0)
		self._now = created + timedelta(hours=1)
		res = oc.log_order_calls([self._call(self.inv[0], at=created - timedelta(hours=3), cid="old")])
		self.assertEqual(res["logged"], 0)
		self.assertEqual(res["rejected"][0]["reason"], "Call is older than the order")

	def test_dedupe_by_device_call_id_and_by_time_fallback(self):
		at = datetime(2031, 3, 10, 9, 0, 0)
		first = oc.log_order_calls([self._call(self.inv[0], at=at, cid="same")])
		again = oc.log_order_calls([self._call(self.inv[0], at=at, cid="same")])
		self.assertEqual((first["logged"], again["logged"], again["duplicates"]), (1, 0, 1))
		# no device_call_id -> invoice|source|second|user
		tap = self._call(self.inv[1], at=at, source="Tap Only", dur=None)
		r1 = oc.log_order_calls([tap, tap])
		self.assertEqual((r1["logged"], r1["duplicates"]), (1, 1))
		self.assertEqual(oc.log_order_calls([tap])["duplicates"], 1)
		self.assertEqual(frappe.db.count("Jarz Order Call", {"sales_invoice": self.inv[1]}), 1)

	def test_branch_scope_rejection_and_unknown_invoice(self):
		with patch.object(oc, "_user_scope", return_value={"Some Other Branch"}):
			res = oc.log_order_calls([self._call(self.inv[0], cid="x"), self._call("NOPE-INV", cid="y")])
		self.assertEqual(res["logged"], 0)
		reasons = {r["invoice"]: r["reason"] for r in res["rejected"]}
		self.assertIn("branch", reasons[self.inv[0]].lower())
		self.assertIn("not found", reasons["NOPE-INV"].lower())
		with patch.object(oc, "_user_scope", return_value={self.branch}):
			self.assertEqual(oc.log_order_calls([self._call(self.inv[0], cid="z")])["logged"], 1)

	def test_get_order_calls_scope_and_order(self):
		oc.log_order_calls(
			[
				self._call(self.inv[0], at=datetime(2031, 3, 10, 8, 0, 0), cid="a"),
				self._call(self.inv[0], direction="Incoming", at=datetime(2031, 3, 10, 9, 0, 0), cid="b", dur=0),
			]
		)
		out = oc.get_order_calls(self.inv[0])
		self.assertEqual([c["direction"] for c in out], ["Incoming", "Outgoing"])
		self.assertEqual(
			set(out[0]),
			{"name", "woo_order_id", "phone", "direction", "started_at", "duration_seconds", "answered", "source", "logged_by", "logged_by_name", "before_dispatch"},
		)
		self.assertFalse(out[0]["answered"])
		with patch.object(oc, "_manager_scope", return_value=(True, set())):
			with self.assertRaises(frappe.PermissionError):
				oc.get_order_calls(self.inv[0])

	def test_before_dispatch_flag(self):
		a = datetime(2031, 3, 10, 11, 0, 0)
		res = oc.log_order_calls([self._call(self.inv[0], at=a, cid="pre")])  # no dispatch yet
		self.assertEqual(res["logged"], 1)
		row = frappe.db.get_value("Jarz Order Call", {"sales_invoice": self.inv[0]}, ["before_dispatch", "dispatched_at"], as_dict=True)
		self.assertEqual((row.before_dispatch, row.dispatched_at), (1, None))
		self._dispatch(self.inv[1])
		oc.log_order_calls(
			[
				self._call(self.inv[1], at=datetime(2031, 3, 10, 11, 59, 0), cid="before"),
				self._call(self.inv[1], at=datetime(2031, 3, 10, 12, 1, 0), cid="after"),
			]
		)
		flags = {
			r.device_call_id: r.before_dispatch
			for r in frappe.get_all("Jarz Order Call", filters={"sales_invoice": self.inv[1]}, fields=["device_call_id", "before_dispatch"])
		}
		self.assertEqual(flags, {"before": 1, "after": 0})

	def test_response_summary(self):
		res = oc.log_order_calls(
			[
				self._call(self.inv[0], at=datetime(2031, 3, 10, 8, 0, 0), cid="a", dur=30),
				self._call(self.inv[0], at=datetime(2031, 3, 10, 9, 0, 0), cid="b", dur=0),
			]
		)
		s = res["invoices"][self.inv[0]]
		self.assertEqual((s["call_count"], s["answered_call_count"], s["last_call_answered"]), (2, 1, False))
		self.assertTrue(s["last_call_at"].startswith("2031-03-10T09:00:00"))

	# ── compliance ───────────────────────────────────────────────────────

	def test_compliance_counts_and_percentages(self):
		for n in self.inv:
			self._dispatch(n)
		before = datetime(2031, 3, 10, 11, 0, 0)
		oc.log_order_calls(
			[
				self._call(self.inv[0], at=before, cid="1", dur=100),  # called + reached
				self._call(self.inv[1], at=datetime(2031, 3, 10, 11, 30, 0), cid="2", dur=0),  # called only
				self._call(self.inv[2], direction="Incoming", at=before, cid="3", dur=50),  # reached, not called
				self._call(self.inv[3], at=datetime(2031, 3, 10, 12, 30, 0), cid="4", dur=80),  # after dispatch
			]
		)
		res = oc.get_call_compliance("2031-03-10", "2031-03-10", self.branch)
		self.assertEqual(len(res["branches"]), 1)
		b = res["branches"][0]
		self.assertEqual(
			(b["pos_profile"], b["dispatched"], b["called"], b["reached"], b["called_pct"], b["reached_pct"]),
			(self.branch, 4, 2, 2, 50.0, 50.0),
		)
		self.assertEqual(res["totals"]["dispatched"], 4)
		unc = {u["invoice"]: u for u in res["uncalled"]}
		self.assertEqual(set(unc), {self.inv[2], self.inv[3]})
		self.assertEqual(unc[self.inv[3]]["calls_total"], 1)
		self.assertTrue(any(u["user"] == frappe.session.user and u["calls"] >= 4 for u in res["by_user"]))
		# outside the window nothing is counted
		empty = oc.get_call_compliance("2031-03-11", "2031-03-12", self.branch)
		self.assertEqual((empty["totals"]["dispatched"], empty["totals"]["called_pct"]), (0, 0))

	def test_compliance_requires_manager(self):
		with patch.object(oc, "_ensure_ops_report_access", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				oc.get_call_compliance("2031-03-10", "2031-03-10")

	# ── kanban ───────────────────────────────────────────────────────────

	def test_kanban_call_map_keys(self):
		from jarz_pos.api.kanban import _get_invoice_call_map

		oc.log_order_calls([self._call(self.inv[0], at=datetime(2031, 3, 10, 8, 0, 0), cid="k", dur=20)])
		m = _get_invoice_call_map([self.inv[0], self.inv[1]])
		self.assertEqual(set(m[self.inv[0]]), {"call_count", "answered_call_count", "last_call_at", "last_call_answered"})
		self.assertEqual(m[self.inv[0]]["call_count"], 1)
		self.assertNotIn(self.inv[1], m)  # card code defaults to zeros
		with patch("jarz_pos.api.kanban.frappe.db.table_exists", return_value=False):
			self.assertEqual(_get_invoice_call_map([self.inv[0]]), {})


	# ── device-wide tracking, matching and visibility ────────────────────

	def test_unmatched_row_is_stored_with_branch_hint_and_never_age_rejected(self):
		res = oc.log_order_calls(
			[self._call(None, at=datetime(2031, 3, 10, 9, 0, 0), cid="u1", device="testdev", pos_profile=self.branch, phone="+20 111 000 0001")]
		)
		self.assertEqual((res["logged"], res["rejected"]), (1, []))
		row = frappe.db.get_value(
			"Jarz Order Call", {"device_id": "testdev", "device_call_id": "u1"},
			["sales_invoice", "pos_profile", "dedupe_key", "call_uid", "before_dispatch"], as_dict=True,
		)
		self.assertFalse(row.sales_invoice)
		self.assertEqual(row.pos_profile, self.branch)
		self.assertEqual((row.dedupe_key, row.call_uid), ("-|testdev|u1", "testdev|u1"))
		again = oc.log_order_calls([self._call(None, at=datetime(2031, 3, 10, 9, 0, 0), cid="u1", device="testdev")])
		self.assertEqual(again["duplicates"], 1)

	def test_server_side_phone_match_attaches_to_the_right_invoice(self):
		# Borrowed invoices have posting dates unrelated to their creation; line them up
		# for the test and put the real value back in tearDown.
		inv = frappe.db.get_value("Sales Invoice", self.inv[0], ["customer", "creation", "posting_date"], as_dict=True)
		self._restore_posting = (self.inv[0], inv.posting_date)
		frappe.db.set_value("Sales Invoice", self.inv[0], "posting_date", inv.creation.date(), update_modified=False)
		old = frappe.db.get_value("Customer", inv.customer, "mobile_no")
		self._restore_phone = (inv.customer, old)
		frappe.db.set_value("Customer", inv.customer, "mobile_no", "+20 155 987 6543", update_modified=False)
		at = inv.creation.replace(microsecond=0)
		self._now = at + timedelta(hours=1)
		res = oc.log_order_calls(
			[self._call(None, at=at, cid="m1", device="testdev", phone="01559876543", pos_profile=self.branch)]
		)
		self.assertGreaterEqual(res["logged"], 1)
		self.assertIn(self.inv[0], res["invoices"])
		got = frappe.get_all(
			"Jarz Order Call", filters={"device_id": "testdev", "device_call_id": "m1"}, fields=["sales_invoice", "call_uid"]
		)
		self.assertIn(self.inv[0], {g.sales_invoice for g in got})
		self.assertEqual({g.call_uid for g in got}, {"testdev|m1"})
		# a number that belongs to nobody stays unmatched
		res2 = oc.log_order_calls([self._call(None, at=at, cid="m2", device="testdev", phone="+20 100 000 0000")])
		self.assertEqual(res2["invoices"], {})
		self.assertFalse(frappe.db.get_value("Jarz Order Call", {"device_call_id": "m2", "device_id": "testdev"}, "sales_invoice"))

	def test_non_manager_learns_nothing(self):
		with patch.object(oc, "_manager_scope", return_value=(False, set())), patch.object(
			oc, "_user_scope", return_value={self.branch}
		):
			res = oc.log_order_calls([self._call(self.inv[0], at=datetime(2031, 3, 10, 9, 0, 0), cid="n1")])
			self.assertEqual(res["logged"], 1)
			self.assertEqual(res["invoices"], {})
			with self.assertRaises(frappe.PermissionError):
				oc.get_order_calls(self.inv[0])
			with self.assertRaises(frappe.PermissionError):
				oc.get_device_calls("2031-03-10", "2031-03-10")
			with patch.object(oc, "call_summary_map") as q:
				from jarz_pos.api.kanban import _get_invoice_call_map

				self.assertEqual(_get_invoice_call_map([self.inv[0]]), {})
				q.assert_not_called()

	def test_line_manager_is_scoped_to_own_branches(self):
		oc.log_order_calls([self._call(self.inv[0], at=datetime(2031, 3, 10, 9, 0, 0), cid="l1", device="testdev")])
		with patch.object(oc, "_manager_scope", return_value=(True, {self.branch})):
			self.assertEqual(len(oc.get_order_calls(self.inv[0])), 1)
			self.assertEqual(oc.call_summary_map_for_user([self.inv[0]])[self.inv[0]]["call_count"], 1)
			self.assertEqual(len(oc.get_device_calls("2031-03-10", "2031-03-10")["calls"]), 1)
		with patch.object(oc, "_manager_scope", return_value=(True, {"Other Branch"})):
			with self.assertRaises(frappe.PermissionError):
				oc.get_order_calls(self.inv[0])
			self.assertEqual(oc.call_summary_map_for_user([self.inv[0]]), {})
			self.assertEqual(oc.get_device_calls("2031-03-10", "2031-03-10")["calls"], [])
			with self.assertRaises(frappe.PermissionError):
				oc.get_device_calls("2031-03-10", "2031-03-10", "Not Mine")

	def test_get_device_calls_groups_by_call_uid(self):
		at = datetime(2031, 3, 10, 9, 0, 0)
		oc.log_order_calls(
			[
				self._call(self.inv[0], at=at, cid="g1", device="testdev", dur=40),
				self._call(self.inv[1], at=at, cid="g1", device="testdev", dur=40),
				self._call(None, direction="Incoming", at=datetime(2031, 3, 10, 10, 0, 0), cid="g2", device="testdev", dur=0, pos_profile=self.branch),
			]
		)
		res = oc.get_device_calls("2031-03-10", "2031-03-10", self.branch)
		calls = {c["call_uid"]: c for c in res["calls"]}
		self.assertEqual(set(calls), {"testdev|g1", "testdev|g2"})
		self.assertEqual(set(calls["testdev|g1"]["invoices"]), {self.inv[0], self.inv[1]})
		self.assertEqual(calls["testdev|g2"]["invoices"], [])
		self.assertEqual(res["calls"][0]["call_uid"], "testdev|g2")  # newest first
		t = res["totals"]
		self.assertEqual((t["calls"], t["outgoing"], t["incoming"], t["answered"], t["unmatched"], t["talk_seconds"]), (2, 1, 1, 1, 1, 40))
		self.assertEqual(res["by_user"][0]["calls"], 2)
		only = oc.get_device_calls("2031-03-10", "2031-03-10", self.branch, 1)
		self.assertEqual([c["call_uid"] for c in only["calls"]], ["testdev|g2"])

	def test_call_log_rows_only_from_branch_staff(self):
		self._staff_patch.stop()
		try:
			at = datetime(2031, 3, 10, 9, 0, 0)
			rows = [
				self._call(self.inv[0], at=at, cid="s1", device="testdev"),
				self._call(self.inv[1], at=at, source="Tap Only", dur=None, device="testdev"),
			]
			# Administrator is in the manager tier: Call Log refused, Tap Only kept.
			res = oc.log_order_calls(rows)
			self.assertEqual(res["logged"], 1)
			self.assertEqual([r["reason"] for r in res["rejected"]], [oc.CALL_LOG_REFUSED])
			# A non-manager without the staff role is refused too; with it, accepted.
			with patch.object(oc, "_manager_scope", return_value=(False, set())), patch.object(
				oc, "_user_scope", return_value={self.branch}
			):
				with patch("frappe.get_roles", return_value=["Sales User"]):
					self.assertEqual(oc.log_order_calls([rows[0]])["rejected"][0]["reason"], oc.CALL_LOG_REFUSED)
				with patch("frappe.get_roles", return_value=["Sales User", "Jarz POS Staff"]):
					self.assertEqual(oc.log_order_calls([rows[0]])["logged"], 1)
				# Real branch accounts hold "POS User" (and often Moderator).
				branch_row = self._call(self.inv[0], at=at, cid="s2", device="testdev")
				with patch("frappe.get_roles", return_value=["POS User", "Moderator", "Sales User"]):
					self.assertEqual(oc.log_order_calls([branch_row])["logged"], 1)
				# A POS Manager runs the app on their own phone: never read.
				with patch("frappe.get_roles", return_value=["POS User", "POS Manager"]):
					refused = oc.log_order_calls([self._call(self.inv[0], at=at, cid="s3", device="testdev")])
					self.assertEqual([r["reason"] for r in refused["rejected"]], [oc.CALL_LOG_REFUSED])
		finally:
			self._staff_patch.start()

	# ── review fixes ─────────────────────────────────────────────────────

	def test_old_calls_are_rejected_or_stored_unmatched_without_matching(self):
		fresh = self._now
		with patch.object(oc, "_candidate_invoices", return_value=[]) as cand:
			ancient = oc.log_order_calls([self._call(None, at=fresh - timedelta(days=8), cid="o1", device="testdev")])
			self.assertEqual([r["reason"] for r in ancient["rejected"]], ["Call is too old"])
			epoch0 = oc.log_order_calls([dict(self._call(None, cid="o2", device="testdev"), started_at=0)])
			self.assertEqual(epoch0["logged"], 0)
			cand.assert_not_called()
			stale = oc.log_order_calls([self._call(None, at=fresh - timedelta(days=5), cid="o3", device="testdev")])
			self.assertEqual((stale["logged"], stale["rejected"]), (1, []))
			cand.assert_not_called()  # older than the match window: stored as-is
			oc.log_order_calls([self._call(None, at=fresh - timedelta(hours=2), cid="o4", device="testdev")])
			cand.assert_called_once()
		future = oc.log_order_calls([self._call(None, at=fresh + timedelta(days=3), cid="o5", device="testdev")])
		self.assertEqual([r["reason"] for r in future["rejected"]], ["Call time is in the future"])

	def test_known_call_is_dropped_before_matching(self):
		at = datetime(2031, 3, 10, 9, 0, 0)
		oc.log_order_calls([self._call(self.inv[0], at=at, cid="k1", device="testdev")])
		with patch.object(oc, "_candidate_invoices", return_value=[]) as cand:
			res = oc.log_order_calls([self._call(None, at=at, cid="k1", device="testdev")])
		cand.assert_not_called()
		self.assertEqual((res["logged"], res["duplicates"]), (0, 1))

	def test_unmatched_row_is_replaced_when_the_call_gets_an_invoice(self):
		at = datetime(2031, 3, 10, 9, 0, 0)
		oc.log_order_calls([self._call(None, at=at, cid="r1", device="testdev")])
		self.assertEqual(frappe.db.count("Jarz Order Call", {"call_uid": "testdev|r1"}), 1)
		oc.log_order_calls([self._call(self.inv[0], at=at, cid="r1", device="testdev")])
		rows = frappe.get_all("Jarz Order Call", filters={"call_uid": "testdev|r1"}, pluck="sales_invoice")
		self.assertEqual(rows, [self.inv[0]])

	def test_call_log_needs_a_device_id(self):
		res = oc.log_order_calls([self._call(None, at=datetime(2031, 3, 10, 9, 0, 0), cid="d1", device="")])
		self.assertEqual((res["logged"], [r["reason"] for r in res["rejected"]]), (0, ["Missing device id"]))

	def test_concurrent_unique_violation_counts_as_duplicate(self):
		from frappe.exceptions import UniqueValidationError

		with patch("frappe.model.document.Document.insert", side_effect=UniqueValidationError("dup")):
			res = oc.log_order_calls([self._call(self.inv[0], at=datetime(2031, 3, 10, 9, 0, 0), cid="q1", device="testdev")])
		self.assertEqual((res["logged"], res["duplicates"], res["rejected"]), (0, 1, []))

	def test_compliance_by_user_counts_physical_calls_and_first_dispatch_is_exact(self):
		at = datetime(2031, 3, 10, 9, 0, 0)
		for n in self.inv[:2]:
			self._dispatch(n)
		oc.log_order_calls(
			[
				self._call(self.inv[0], at=at, cid="p1", device="testdev", dur=30),
				self._call(self.inv[1], at=at, cid="p1", device="testdev", dur=30),
			]
		)
		res = oc.get_call_compliance("2031-03-10", "2031-03-10", self.branch)
		mine = [u for u in res["by_user"] if u["user"] == frappe.session.user][0]
		self.assertEqual((mine["calls"], mine["answered"]), (1, 1))
		# an invoice first dispatched long before the range is not in it, even if re-dispatched inside
		self._dispatch(self.inv[2], datetime(2031, 1, 1, 8, 0, 0))
		self._dispatch(self.inv[2], datetime(2031, 3, 10, 14, 0, 0))
		res2 = oc.get_call_compliance("2031-03-10", "2031-03-10", self.branch)
		self.assertEqual(res2["totals"]["dispatched"], 2)
		# first dispatch 3 days before the range start: also excluded
		self._dispatch(self.inv[3], datetime(2031, 3, 7, 8, 0, 0))
		self._dispatch(self.inv[3], datetime(2031, 3, 10, 15, 0, 0))
		self.assertEqual(oc.get_call_compliance("2031-03-10", "2031-03-10", self.branch)["totals"]["dispatched"], 2)

	def test_device_calls_totals_count_physical_calls(self):
		at = datetime(2031, 3, 10, 9, 0, 0)
		oc.log_order_calls(
			[
				self._call(self.inv[0], at=at, cid="t1", device="testdev", dur=10),
				self._call(self.inv[1], at=at, cid="t1", device="testdev", dur=10),
			]
		)
		res = oc.get_device_calls("2031-03-10", "2031-03-10", self.branch)
		self.assertEqual((res["totals"]["calls"], res["by_user"][0]["calls"], res["totals"]["talk_seconds"]), (1, 1, 10))


class TestCallDevices(unittest.TestCase):
	"""Heartbeat upsert, status derivation, scope and silent logins."""

	DEV = "testdev-hb"

	def setUp(self):
		frappe.set_user("Administrator")
		self.now = datetime(2031, 3, 10, 13, 0, 0)
		self._p = patch.object(oc, "now_datetime", side_effect=lambda: self.now)
		self._p.start()
		frappe.db.delete("Jarz Call Device", {"device_id": ["like", "testdev-%"]})

	def tearDown(self):
		self._p.stop()
		frappe.db.delete("Jarz Call Device", {"device_id": ["like", "testdev-%"]})
		frappe.db.commit()

	def _row(self, **kw):
		return frappe.db.get_value("Jarz Call Device", {"device_id": kw.pop("device", self.DEV)}, ["*"], as_dict=True)

	def test_upsert_overwrites_and_ignores_bad_values(self):
		oc.report_call_device(self.DEV, "granted", 1, last_sync_ms=ms(self.now), last_call_ms="junk", calls_seen_48h="x", platform="android")
		r = self._row()
		self.assertEqual((r.user, r.permission, r.tracking, r.last_sync_at, r.platform), ("Administrator", "granted", 1, self.now, "android"))
		self.assertIsNone(r.last_call_at)
		oc.report_call_device(self.DEV, "bogus", 0, calls_seen_48h=7, pos_profile="No Such Branch")
		r2 = self._row()
		self.assertEqual((r2.permission, r2.tracking, r2.calls_seen_48h, r2.pos_profile), ("granted", 0, 7, None))
		self.assertEqual(frappe.db.count("Jarz Call Device", {"device_id": self.DEV}), 1)
		with self.assertRaises(frappe.ValidationError):
			oc.report_call_device("")

	def test_status_derivation(self):
		now = self.now
		base = {"last_seen": now, "tracking": 1, "permission": "granted", "last_sync_at": now, "calls_seen_48h": 3}
		d = oc.derive_device_status
		self.assertEqual(d(base, now), "ok")
		self.assertEqual(d({**base, "last_seen": now - timedelta(hours=3)}, now), "stale")
		self.assertEqual(d({**base, "tracking": 0}, now), "not_tracked")
		self.assertEqual(d(base, now, True), "not_tracked")
		self.assertEqual(d({**base, "permission": "denied"}, now), "permission_off")
		self.assertEqual(d({**base, "last_sync_at": now - timedelta(hours=1)}, now), "not_syncing")
		self.assertEqual(d({**base, "calls_seen_48h": 0}, now), "no_calls")

	def test_get_call_devices_shapes_scope_and_access(self):
		oc.report_call_device(self.DEV, "granted", 1, last_sync_ms=ms(self.now), calls_seen_48h=2)
		res = oc.get_call_devices()
		mine = [x for x in res["devices"] if x["device_id"] == self.DEV][0]
		self.assertEqual(
			set(mine),
			{"device_id", "user", "full_name", "pos_profile", "permission", "tracking", "app_build", "last_seen",
			 "last_sync_at", "last_call_at", "calls_seen_48h", "uploads_48h", "status"},
		)
		self.assertEqual(mine["status"], "not_tracked")  # Administrator is a manager-tier login
		self.assertEqual(mine["uploads_48h"], 0)
		with patch.object(oc, "_manager_scope", return_value=(True, {"Other Branch"})):
			self.assertEqual([x for x in oc.get_call_devices()["devices"] if x["device_id"] == self.DEV], [])
		with patch.object(oc, "_manager_scope", return_value=(False, set())):
			with self.assertRaises(frappe.PermissionError):
				oc.get_call_devices()

	def test_silent_logins_are_staff_without_a_device_row(self):
		rows = frappe.db.sql(
			"""SELECT u.name, pu.parent FROM `tabUser` u
			   JOIN `tabHas Role` hr ON hr.parent = u.name AND hr.parenttype = 'User' AND hr.role IN ('POS User', 'Jarz POS Staff')
			   JOIN `tabPOS Profile User` pu ON pu.user = u.name AND pu.parenttype = 'POS Profile'
			   WHERE u.enabled = 1 AND u.name NOT IN ('Administrator', 'Guest') LIMIT 1""",
			as_dict=True,
		)
		if not rows:
			self.skipTest("no branch staff login on this site")
		user, branch = rows[0].name, rows[0].parent
		old = frappe.db.get_value("User", user, "last_active")
		frappe.db.set_value("User", user, "last_active", self.now - timedelta(hours=1), update_modified=False)
		try:
			tier = set(frappe.get_roles(user)) & {"JARZ Manager", "System Manager", "jarz line manager", "JARZ line manager"}
			names = {s["user"] for s in oc.get_call_devices()["silent_logins"]}
			if tier:
				self.assertNotIn(user, names)
			else:
				self.assertIn(user, names)
				entry = [s for s in oc.get_call_devices()["silent_logins"] if s["user"] == user][0]
				self.assertIn(branch, entry["branches"])
				with patch.object(oc, "_manager_scope", return_value=(True, {"Other Branch"})):
					self.assertNotIn(user, {s["user"] for s in oc.get_call_devices()["silent_logins"]})
				# once it reports, it is no longer silent
				frappe.set_user(user)
				try:
					oc.report_call_device(self.DEV + "-s", "granted", 1)
				finally:
					frappe.set_user("Administrator")
				self.assertNotIn(user, {s["user"] for s in oc.get_call_devices()["silent_logins"]})
		finally:
			frappe.db.set_value("User", user, "last_active", old, update_modified=False)
