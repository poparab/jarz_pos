"""Tests for the shift-close gates (``services.shift_close_gates``) and their wiring.

Pure ``unittest`` with mocks -- no site, no fixtures -- so they also run in the
CI ``logic-tests`` job. The collectors are driven through a tiny in-memory
``frappe.get_all`` that applies the filters it is given, which is what proves
the branch scoping: another branch's rows exist in the fake data and must never
show up.
"""

import json as _json
import unittest
from datetime import date, datetime, time, timedelta
from unittest.mock import MagicMock, patch

from jarz_pos.services import shift_close_gates as gates

GATES = "jarz_pos.services.shift_close_gates"


class _Boom(Exception):
	pass


def _raise_frappe(message=None, *args, **kwargs):
	raise Exception(str(message))


def _match(row, field, cond):
	value = row.get(field)
	if isinstance(cond, (list, tuple)):
		op, operand = cond[0], cond[1]
		if op == "in":
			return value in operand
		if op == "not in":
			return value not in operand
		if op == "<":
			return value is not None and value < operand
		if op == "=":
			return value == operand
		raise AssertionError(f"unsupported operator {op}")
	return value == cond


class _FakeFrappe:
	"""``frappe.get_all`` over in-memory tables, honouring filters and or_filters."""

	def __init__(self, tables, sql_rows=None, undelivered_rows=None, pos_profile_warehouse=None):
		self.tables = tables
		self.calls = []
		self.sql_calls = []
		self.sql_rows = sql_rows or []
		self.undelivered_rows = undelivered_rows or []
		self.db = MagicMock()
		self.db.get_value.side_effect = lambda dt, name, field=None, *a, **k: (
			(pos_profile_warehouse or {}).get(name) if dt == "POS Profile" else None
		)
		self.db.has_column.return_value = True
		self.db.sql.side_effect = self._sql
		self.session = MagicMock()
		self.session.user = "actor@example.com"
		self.throw = MagicMock(side_effect=_raise_frappe)
		self.log_error = MagicMock()
		self.enqueue = MagicMock()

	def _sql(self, query, params=None, **kwargs):
		self.sql_calls.append((query, params))
		profile = (params or {}).get("profile")
		if "NOT IN %(closed)s" in query:
			return [r for r in self.undelivered_rows if r.get("_branch") == profile]
		return [r for r in self.sql_rows if r.get("_branch") == profile]

	def get_all(self, doctype, filters=None, or_filters=None, fields=None, pluck=None, **kwargs):
		self.calls.append((doctype, filters, or_filters))
		rows = list(self.tables.get(doctype, []))
		for field, cond in (filters or {}).items():
			rows = [r for r in rows if _match(r, field, cond)]
		if or_filters:
			rows = [r for r in rows if any(_match(r, c[1], [c[2], c[3]]) for c in or_filters)]
		if pluck:
			return [r.get(pluck) for r in rows]
		return rows


def _tables():
	return {
		"Bin": [
			{"warehouse": "WH-A", "item_code": "MANGO", "actual_qty": -3},
			{"warehouse": "WH-A", "item_code": "OATS", "actual_qty": 5},
			{"warehouse": "WH-B", "item_code": "KIWI", "actual_qty": -9},
		],
		"Item": [
			{"name": "MANGO", "item_name": "Mango Jar"},
			{"name": "KIWI", "item_name": "Kiwi Jar"},
		],
		"Jarz Stock Handover": [
			{
				"name": "H-1",
				"status": "Pending",
				"from_warehouse": "WH-A",
				"to_warehouse": "FG",
				"kind": "Dispatch",
				"awaiting_side": "To",
				"creation": datetime(2026, 12, 1, 10, 0),
			},
			{
				"name": "H-2",
				"status": "Pending",
				"from_warehouse": "FG",
				"to_warehouse": None,
				"intended_to_warehouse": "WH-A",
				"kind": "Dispatch",
				"awaiting_side": "To",
				"creation": datetime(2026, 12, 2, 10, 0),
			},
			{"name": "H-3", "status": "Pending", "from_warehouse": "WH-B", "to_warehouse": "FG"},
			{"name": "H-4", "status": "Confirmed", "from_warehouse": "WH-A", "to_warehouse": "FG"},
		],
		"Jarz Expense Request": [
			{
				"name": "EXP-1",
				"docstatus": 0,
				"status": "Pending Approval",
				"pos_profile": "A",
				"reason_label": "Gas",
				"amount": 50,
				"creation": datetime(2026, 12, 3, 9, 0),
			},
			{"name": "EXP-2", "docstatus": 0, "status": "Pending Approval", "pos_profile": "B", "amount": 1},
			{"name": "EXP-3", "docstatus": 1, "status": "Approved", "pos_profile": "A", "amount": 7},
		],
		"POS Payment Receipt": [
			{
				"name": "RCPT-1",
				"status": "Unconfirmed",
				"pos_profile": "A",
				"sales_invoice": "SI-1",
				"payment_method": "InstaPay",
				"amount": 120,
				"creation": datetime(2026, 12, 4, 9, 0),
			},
			{"name": "RCPT-2", "status": "Unconfirmed", "pos_profile": "B", "sales_invoice": "SI-9"},
			{"name": "RCPT-3", "status": "Confirmed", "pos_profile": "A", "sales_invoice": "SI-2"},
		],
		"Sales Invoice": [{"name": "SI-1", "customer_name": "Mona"}],
	}


def _online_rows():
	return [
		{
			"_branch": "A",
			"name": "SI-7",
			"customer_name": "Sara",
			"grand_total": 300,
			"custom_payment_method": "Wallet",
			"posting_date": date(2026, 12, 4),
			"posting_time": timedelta(hours=14),
		},
		{"_branch": "B", "name": "SI-8", "customer_name": "Other", "grand_total": 1},
	]


def _fake(**kwargs):
	return _FakeFrappe(
		_tables(),
		sql_rows=_online_rows(),
		pos_profile_warehouse={"A": "WH-A", "B": "WH-B"},
		**kwargs,
	)


class PackagingNeverBlocksTests(unittest.TestCase):
	"""Owner, 2026-12-19: packaging only reminds; Nylon Inside bag is untracked."""

	def _fake(self):
		tables = {
			"Bin": [
				{"warehouse": "WH-A", "item_code": "MANGO", "actual_qty": -3},
				{"warehouse": "WH-A", "item_code": "colored bag", "actual_qty": -4},
				{"warehouse": "WH-A", "item_code": "Nylon Inside bag", "actual_qty": -32},
			],
			"Item": [
				{"name": "MANGO", "item_name": "Mango Jar", "item_group": "Medium"},
				{"name": "colored bag", "item_name": "colored bag", "item_group": "Consumable"},
				{"name": "Nylon Inside bag", "item_name": "Nylon Inside bag", "item_group": "Consumable"},
			],
		}
		return _FakeFrappe(tables, pos_profile_warehouse={"A": "WH-A"})

	def _refs(self, **kwargs):
		with patch(f"{GATES}.frappe", self._fake()), patch(f"{GATES}._negative_since", return_value={}):
			return [i["ref"] for i in gates.collect_negative_stock("A", **kwargs)]

	def test_close_gate_lists_only_non_packaging(self):
		self.assertEqual(self._refs(), ["MANGO"])

	def test_reminder_still_lists_packaging_but_never_untracked_items(self):
		self.assertEqual(sorted(self._refs(blocking_only=False)), ["MANGO", "colored bag"])

	def test_packaging_only_negative_does_not_block(self):
		fake = self._fake()
		fake.tables["Bin"] = [r for r in fake.tables["Bin"] if r["item_code"] != "MANGO"]
		with patch(f"{GATES}.frappe", fake), patch(f"{GATES}._negative_since", return_value={}):
			self.assertEqual(gates.collect_negative_stock("A"), [])


class CollectorTests(unittest.TestCase):
	def _collect(self, profile="A", switch=False):
		fake = _fake()
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.single_flag", return_value=switch),
		):
			return gates.collect_close_blockers(profile), fake

	def test_shape_and_category_order(self):
		result, _ = self._collect()
		self.assertEqual([c["key"] for c in result["categories"]], list(gates.CATEGORY_KEYS))
		self.assertEqual(set(result), {"enabled", "blocked", "total", "categories", "carried", "allowed"})
		for cat in result["categories"]:
			self.assertEqual(cat["count"], len(cat["items"]))
			for item in cat["items"]:
				self.assertEqual(set(item), {"ref", "label", "detail", "since", "invoice"})

	def test_each_category_for_branch_a(self):
		result, _ = self._collect("A")
		by = {c["key"]: c for c in result["categories"]}
		self.assertEqual([i["ref"] for i in by["negative_stock"]["items"]], ["MANGO"])
		self.assertEqual(by["negative_stock"]["items"][0]["label"], "Mango Jar")
		self.assertEqual(by["negative_stock"]["items"][0]["detail"], "-3")
		# H-1 names the branch as source, H-2 as the intended destination.
		self.assertEqual(sorted(i["ref"] for i in by["stock_movements"]["items"]), ["H-1", "H-2"])
		self.assertEqual(by["drawer_expenses"]["items"][0]["ref"], "EXP-1")
		self.assertEqual(by["drawer_expenses"]["items"][0]["detail"], "50.00")
		receipt = by["payment_receipts"]["items"][0]
		self.assertEqual((receipt["ref"], receipt["label"], receipt["invoice"]), ("RCPT-1", "Mona", "SI-1"))
		self.assertIn("InstaPay", receipt["detail"])
		online = by["online_payments"]["items"][0]
		self.assertEqual((online["ref"], online["invoice"], online["label"]), ("SI-7", "SI-7", "Sara"))
		self.assertEqual(online["since"], "2026-12-04T14:00:00")
		self.assertEqual(result["total"], 1 + 2 + 1 + 1 + 1)
		self.assertTrue(result["blocked"])

	def test_other_branch_items_are_not_counted(self):
		result, fake = self._collect("B")
		by = {c["key"]: c["count"] for c in result["categories"]}
		self.assertEqual(
			by,
			{
				"negative_stock": 1,
				"stock_movements": 1,
				"drawer_expenses": 1,
				"payment_receipts": 1,
				"online_payments": 1,
				"undelivered_orders": 0,
			},
		)
		refs = {i["ref"] for c in result["categories"] for i in c["items"]}
		self.assertNotIn("MANGO", refs)
		self.assertNotIn("EXP-1", refs)
		self.assertNotIn("SI-7", refs)
		# The online-payment query is parameterised by the branch and falls back to pos_profile.
		query, params = next((q, p) for q, p in fake.sql_calls if "Awaiting Payment" in q)
		self.assertEqual(params["profile"], "B")
		self.assertIn("custom_kanban_profile", query)
		self.assertIn("pos_profile", query)

	def test_online_payments_query_excludes_unresolvable_and_double_counted(self):
		# Prod 2026-12-05: credit notes and returned/cancelled orders sat "Awaiting Payment"
		# forever; counting them would lock the branch out of closing for good.
		_, fake = self._collect("A")
		query, params = next((q, p) for q, p in fake.sql_calls if "Awaiting Payment" in q)
		self.assertIn("is_return", query)
		self.assertEqual(set(params["dead"]), {"Returned", "Cancelled"})
		# An order whose receipt is Unconfirmed is already listed under payment_receipts.
		self.assertIn("tabPOS Payment Receipt", query)
		# Undispatched pre-orders for a later business day are not due tonight.
		self.assertIn("custom_delivery_date", query)
		self.assertIsInstance(params["business_date"], date)

	def test_business_date_rolls_over_at_three(self):
		with patch(f"{GATES}.now_datetime", return_value=datetime(2026, 12, 6, 0, 30)):
			self.assertEqual(gates._business_date(), date(2026, 12, 5))
		with patch(f"{GATES}.now_datetime", return_value=datetime(2026, 12, 6, 13, 0)):
			self.assertEqual(gates._business_date(), date(2026, 12, 6))

	def test_branch_with_nothing_open_is_not_blocked(self):
		fake = _FakeFrappe({}, sql_rows=[], pos_profile_warehouse={"C": "WH-C"})
		with patch(f"{GATES}.frappe", fake), patch(f"{GATES}.single_flag", return_value=False):
			result = gates.collect_close_blockers("C")
		self.assertEqual(result["total"], 0)
		self.assertFalse(result["blocked"])
		self.assertTrue(result["enabled"])

	def test_emergency_switch_disables_blocking_but_keeps_the_list(self):
		result, _ = self._collect("A", switch=True)
		self.assertFalse(result["enabled"])
		self.assertFalse(result["blocked"])
		self.assertEqual(result["total"], 6)

	def test_unset_switch_means_blocking_on(self):
		# "Never written" reads as None from tabSingles; a Check default must not silently disable the gate.
		with patch("jarz_pos.utils.settings_utils.raw_single_value", return_value=None):
			self.assertTrue(gates.gates_enabled())
		with patch("jarz_pos.utils.settings_utils.raw_single_value", return_value="0"):
			self.assertTrue(gates.gates_enabled())
		with patch("jarz_pos.utils.settings_utils.raw_single_value", return_value="1"):
			self.assertFalse(gates.gates_enabled())

	def test_a_failing_category_counts_as_empty_and_does_not_raise(self):
		fake = _fake()
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.single_flag", return_value=False),
			patch(f"{GATES}.collect_drawer_expenses", side_effect=_Boom("db down")),
		):
			result = gates.collect_close_blockers("A")
		by = {c["key"]: c["count"] for c in result["categories"]}
		self.assertEqual(by["drawer_expenses"], 0)
		self.assertEqual(by["negative_stock"], 1)

	def test_safe_close_blockers_never_raises(self):
		with patch(f"{GATES}.collect_close_blockers", side_effect=_Boom("x")), patch(f"{GATES}.frappe"):
			result = gates.safe_close_blockers("A")
		self.assertFalse(result["blocked"])
		self.assertEqual([c["key"] for c in result["categories"]], list(gates.CATEGORY_KEYS))


def _blocked(total=2):
	return {
		"enabled": True,
		"blocked": True,
		"total": total,
		"categories": [
			{"key": "negative_stock", "count": 1, "items": [gates._item("MANGO", "Mango Jar", "-3")]},
			{
				"key": "stock_movements",
				"count": 1,
				"items": [gates._item("H-1", "WH-A → FG", "Dispatch · To")],
			},
			{"key": "drawer_expenses", "count": 0, "items": []},
			{"key": "payment_receipts", "count": 0, "items": []},
			{"key": "online_payments", "count": 0, "items": []},
		],
	}


def _clear():
	return {"enabled": True, "blocked": False, "total": 0, "categories": []}


def _shift_world(mock_frappe):
	opening = MagicMock()
	opening.user = "staff@example.com"
	opening.status = "Open"
	opening.docstatus = 1
	opening.company = "JARZ"
	opening.pos_profile = "Dokki"
	opening.name = "POS-OPE-1"
	closing = MagicMock()
	closing.payment_reconciliation = [MagicMock(mode_of_payment="Cash", opening_amount=500)]
	closing.name = "POS-CLO-1"
	closing.status = "Closed"
	closing.net_total = 0
	closing.total_quantity = 0
	mock_frappe.get_doc.return_value = opening
	return opening, closing


def _frappe_mock(user="staff@example.com"):
	mock_frappe = MagicMock()
	mock_frappe.throw.side_effect = _raise_frappe
	mock_frappe.session.user = user
	mock_frappe.message_log = []
	return mock_frappe


class CloseShiftWiringTests(unittest.TestCase):
	def _patches(self, mock_frappe, closing, blockers):
		return (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_account_balance", return_value=100.0),
			patch("jarz_pos.api.shift._get_shift_account_movements", return_value=[]),
			patch("jarz_pos.api.shift._notify_shift_event"),
			patch("jarz_pos.api.shift.now_datetime", return_value=datetime(2026, 12, 5, 12, 0)),
			patch("jarz_pos.api.shift.shift_close_gates.collect_close_blockers", return_value=blockers),
		)

	def test_end_shift_refuses_when_blocked_before_any_courier_side_effect(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _frappe_mock()
		opening, closing = _shift_world(mock_frappe)
		gates_frappe = _frappe_mock()
		courier = MagicMock()
		ps = self._patches(mock_frappe, closing, _blocked())
		with (
			ps[0],
			ps[1] as make_closing,
			ps[2],
			ps[3],
			ps[4],
			ps[5],
			ps[6],
			ps[7],
			patch(f"{GATES}.frappe", gates_frappe),
			patch("jarz_pos.api.shift._throw_if_shift_has_unsettled_courier_transactions", courier),
		):
			with self.assertRaises(Exception) as ctx:
				end_shift("POS-OPE-1", [{"closing_amount": 100, "mode_of_payment": "Cash"}])
		self.assertIn("cannot be closed", str(ctx.exception))
		self.assertIn("Negative stock: 1", str(ctx.exception))
		self.assertEqual(gates_frappe.throw.call_args.kwargs["title"], "Shift Close Blocked")
		courier.assert_not_called()
		make_closing.assert_not_called()
		closing.submit.assert_not_called()

	def test_end_shift_closes_when_nothing_is_open(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _frappe_mock()
		opening, closing = _shift_world(mock_frappe)
		ps = self._patches(mock_frappe, closing, _clear())
		with (
			ps[0],
			ps[1],
			ps[2],
			ps[3],
			ps[4],
			ps[5],
			ps[6],
			ps[7],
			patch("jarz_pos.api.shift._throw_if_shift_has_unsettled_courier_transactions"),
		):
			result = end_shift("POS-OPE-1", [{"closing_amount": 100, "mode_of_payment": "Cash"}])
		self.assertEqual(result["closing_entry"], "POS-CLO-1")
		closing.submit.assert_called_once_with()

	def test_close_shift_with_override_proceeds_and_records_the_open_items(self):
		from jarz_pos.api.shift import _close_shift

		mock_frappe = _frappe_mock("mgr@example.com")
		opening, closing = _shift_world(mock_frappe)
		blockers = _blocked()
		ps = self._patches(mock_frappe, closing, blockers)
		with (
			ps[0],
			ps[1],
			ps[2],
			ps[3],
			ps[4],
			ps[5],
			ps[6],
			ps[7],
			patch("jarz_pos.api.shift._throw_if_shift_has_unsettled_courier_transactions"),
			patch("jarz_pos.api.shift._record_force_close_audit"),
			patch("jarz_pos.api.shift._get_shift_courier_close_block", return_value={}),
			patch("jarz_pos.api.shift.shift_close_gates.record_forced_close") as record,
		):
			_close_shift(
				opening,
				[{"closing_amount": 100, "mode_of_payment": "Cash"}],
				forced_by="mgr@example.com",
				reason="Branch closed early",
				close_blockers_override_by="mgr@example.com",
			)
		closing.submit.assert_called_once_with()
		record.assert_called_once()
		kwargs = record.call_args.kwargs
		self.assertIs(kwargs["blockers"], blockers)
		self.assertEqual(kwargs["actor"], "mgr@example.com")
		self.assertEqual(kwargs["reason"], "Branch closed early")

	def test_close_shift_without_override_refuses_even_for_a_forced_close(self):
		from jarz_pos.api.shift import _close_shift

		mock_frappe = _frappe_mock("mgr@example.com")
		opening, closing = _shift_world(mock_frappe)
		ps = self._patches(mock_frappe, closing, _blocked())
		with (
			ps[0],
			ps[1],
			ps[2],
			ps[3],
			ps[4],
			ps[5],
			ps[6],
			ps[7],
			patch(f"{GATES}.frappe", _frappe_mock()),
			patch("jarz_pos.api.shift.shift_close_gates.record_forced_close") as record,
		):
			with self.assertRaises(Exception):
				_close_shift(
					opening,
					[{"closing_amount": 100, "mode_of_payment": "Cash"}],
					forced_by="mgr@example.com",
					reason="x",
				)
		closing.submit.assert_not_called()
		record.assert_not_called()

	def _force_close(self, **extra):
		from jarz_pos.api.shift import force_close_shift

		mock_frappe = _frappe_mock("mgr@example.com")
		opening, _ = _shift_world(mock_frappe)
		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_shift_monitor_access"),
			patch("jarz_pos.utils.access_control.ensure_profile_scoped_invoice_access"),
			patch("jarz_pos.api.shift._close_shift", return_value={"ok": True}) as close,
		):
			force_close_shift(
				"POS-OPE-1",
				[{"closing_amount": 100, "mode_of_payment": "Cash"}],
				reason="Cashier left",
				**extra,
			)
		return close.call_args.kwargs

	def test_force_close_without_acknowledge_passes_no_override(self):
		self.assertIsNone(self._force_close()["close_blockers_override_by"])
		self.assertIsNone(self._force_close(acknowledge_close_blockers=0)["close_blockers_override_by"])

	def test_force_close_with_acknowledge_passes_the_actor_as_override(self):
		for value in (1, "1", True, "true"):
			self.assertEqual(
				self._force_close(acknowledge_close_blockers=value)["close_blockers_override_by"],
				"mgr@example.com",
			)

	def test_force_close_requires_a_written_reason(self):
		from jarz_pos.api.shift import force_close_shift

		with patch("jarz_pos.api.shift.frappe", _frappe_mock("mgr@example.com")):
			with self.assertRaises(Exception):
				force_close_shift("POS-OPE-1", [], reason="  ", acknowledge_close_blockers=1)

	def test_summary_and_force_preview_carry_close_blockers(self):
		from jarz_pos.api.shift import get_force_close_preview, get_shift_summary

		mock_frappe = _frappe_mock("staff@example.com")
		opening, closing = _shift_world(mock_frappe)
		opening.balance_details = []
		blockers = _blocked()
		mock_frappe.db.get_value.return_value = "Name"
		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing),
			patch("jarz_pos.api.shift._get_shift_payment_reconciliation_rows", return_value=[]),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_shift_account_movements", return_value=[]),
			patch("jarz_pos.api.shift._get_shift_courier_close_block", return_value={"blocked": False}),
			patch("jarz_pos.api.shift._get_account_balance", return_value=1.0),
			patch("jarz_pos.api.shift.now_datetime", return_value=datetime(2026, 12, 5, 12, 0)),
			patch("jarz_pos.api.manager._ensure_shift_monitor_access"),
			patch("jarz_pos.utils.access_control.ensure_profile_scoped_invoice_access"),
			patch("jarz_pos.api.shift.shift_close_gates.collect_close_blockers", return_value=blockers),
		):
			summary = get_shift_summary("POS-OPE-1")
			preview = get_force_close_preview("POS-OPE-1")
		self.assertEqual(summary["close_blockers"], blockers)
		self.assertEqual(preview["close_blockers"], blockers)


class _LiveRunMixin:
	"""These tests check what gets QUEUED, so they pretend not to be a test run.

	Under ``bench run-tests`` the real guard says "suppress", which is exactly
	what TestRunGuardTests below asserts.
	"""

	def setUp(self):
		patcher = patch(f"{GATES}._test_run_suppresses", return_value=False)
		patcher.start()
		self.addCleanup(patcher.stop)
		super().setUp()


class TestRunGuardTests(unittest.TestCase):
	"""A test run must not queue a real push (INV-201 / ITEM-001 rang staging, 2026-12-05)."""

	def test_shortage_alert_is_not_queued_during_a_test_run(self):
		fake = MagicMock()
		inv = MagicMock()
		inv.name = "INV-201"
		inv.get.side_effect = lambda field, default=None: {"pos_profile": "A"}.get(field, default)
		with (
			patch(f"{GATES}.frappe", fake),
			patch("jarz_pos.api.notifications.outbound_alerts_suppressed", return_value=True),
		):
			gates.enqueue_ofd_negative_stock_alert(
				inv, [{"item_name": "ITEM-001", "available_qty": 0, "required_qty": 2}], None, "x"
			)
		fake.enqueue.assert_not_called()

	def test_force_closed_alert_is_not_queued_during_a_test_run(self):
		fake = _fake()
		opening, closing = MagicMock(), MagicMock()
		with (
			patch(f"{GATES}.frappe", fake),
			patch("jarz_pos.api.notifications.outbound_alerts_suppressed", return_value=True),
		):
			gates.record_forced_close(
				opening=opening, closing=closing, blockers=_blocked(), actor="m", reason="r"
			)
		fake.enqueue.assert_not_called()
		opening.add_comment.assert_called_once()  # the audit trail is still written

	def test_guard_fails_open_to_send(self):
		with patch("jarz_pos.api.notifications.outbound_alerts_suppressed", side_effect=_Boom("x")):
			self.assertFalse(gates._test_run_suppresses("ctx"))


class ForcedCloseRecordTests(_LiveRunMixin, unittest.TestCase):
	def test_records_every_open_item_on_both_entries_and_queues_one_push(self):
		fake = _fake()
		opening, closing = MagicMock(), MagicMock()
		opening.pos_profile, opening.name = "A", "POS-OPE-1"
		fake.db.get_value.side_effect = lambda *a, **k: "Mona Manager"
		with patch(f"{GATES}.frappe", fake):
			gates.record_forced_close(
				opening=opening,
				closing=closing,
				blockers=_blocked(),
				actor="mgr@example.com",
				reason="Left early",
			)
		for doc in (opening, closing):
			text = doc.add_comment.call_args.args[1]
			self.assertIn("Left early", text)
			self.assertIn("MANGO", text)
			self.assertIn("H-1", text)
		call = fake.enqueue.call_args
		self.assertEqual(call.args[0], f"{GATES}.send_force_closed_alert")
		self.assertTrue(call.kwargs["enqueue_after_commit"])
		self.assertEqual(call.kwargs["queue"], "short")
		self.assertEqual(call.kwargs["counts"]["negative_stock"], 1)

	def test_never_raises_when_the_queue_is_down(self):
		fake = _fake()
		fake.enqueue.side_effect = _Boom("redis")
		opening, closing = MagicMock(), MagicMock()
		with patch(f"{GATES}.frappe", fake):
			gates.record_forced_close(
				opening=opening, closing=closing, blockers=_blocked(), actor="m", reason="r"
			)

	def test_force_closed_alert_goes_to_owner_and_managers_minus_actor(self):
		sent = {}

		def fake_push(recipients, **kwargs):
			sent["recipients"] = list(recipients)
			sent.update(kwargs)
			return {"ok": True}

		fake = _fake()
		fake.db.get_value.side_effect = lambda *a, **k: "Mona"
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.jarz_managers", return_value=["mgr@x", "boss@x"]),
			patch(f"{GATES}.owner_recipients", return_value=["owner@x", "boss@x"]),
			patch("jarz_pos.api.notifications.send_push_to_users", fake_push),
		):
			gates.send_force_closed_alert("A", "POS-OPE-1", "mgr@x", "why", {"negative_stock": 2})
		self.assertEqual(sent["recipients"], ["boss@x", "owner@x"])
		self.assertEqual(sent["msg_type"], "shift_force_closed_open_items")
		self.assertEqual(sent["notification_id"], "shift_force_closed:POS-OPE-1")


class WindowTests(unittest.TestCase):
	# Prod: every branch 13:00 -> 01:00 Next Day, all week.
	def _timings(
		self,
		same_day="Next Day",
		opening=timedelta(hours=13),
		closing=timedelta(hours=1),
		days=gates.WEEKDAYS,
	):
		return {d: {"opening_time": opening, "closing_time": closing, "same_day": same_day} for d in days}

	def test_evening_is_inside_todays_window(self):
		w = gates.current_window(self._timings(), datetime(2026, 12, 3, 20, 0))  # Thursday
		self.assertEqual(w["business_date"], date(2026, 12, 3))
		self.assertEqual(w["start"], datetime(2026, 12, 3, 13, 0))
		self.assertEqual(w["end"], datetime(2026, 12, 4, 1, 0))

	def test_half_past_midnight_belongs_to_the_previous_business_day(self):
		w = gates.current_window(self._timings(), datetime(2026, 12, 4, 0, 30))
		self.assertEqual(w["business_date"], date(2026, 12, 3))
		self.assertEqual(w["end"], datetime(2026, 12, 4, 1, 0))

	def test_edges_start_inclusive_end_exclusive_and_gap_is_closed(self):
		timings = self._timings()
		self.assertIsNotNone(gates.current_window(timings, datetime(2026, 12, 3, 13, 0)))
		self.assertIsNone(gates.current_window(timings, datetime(2026, 12, 3, 12, 59)))
		self.assertIsNone(gates.current_window(timings, datetime(2026, 12, 4, 1, 0)))
		self.assertIsNone(gates.current_window(timings, datetime(2026, 12, 4, 7, 0)))

	def test_same_day_window(self):
		timings = self._timings("Same Day", timedelta(hours=10), timedelta(hours=22))
		w = gates.current_window(timings, datetime(2026, 12, 3, 15, 0))
		self.assertEqual(w["end"], datetime(2026, 12, 3, 22, 0))
		self.assertIsNone(gates.current_window(timings, datetime(2026, 12, 3, 23, 0)))

	def test_same_day_with_closing_before_opening_is_read_as_past_midnight(self):
		timings = self._timings("Same Day", timedelta(hours=13), timedelta(hours=1))
		w = gates.window_for_date(timings, date(2026, 12, 3))
		self.assertEqual(w["end"], datetime(2026, 12, 4, 1, 0))

	def test_closed_weekday_has_no_window(self):
		timings = self._timings(days=("Monday",))
		self.assertIsNone(gates.window_for_date(timings, date(2026, 12, 3)))  # Thursday

	def test_time_values_are_accepted_as_timedelta_time_or_text(self):
		for opening, closing in (
			(timedelta(hours=13), timedelta(hours=1)),
			(time(13, 0), time(1, 0)),
			("13:00:00", "01:00"),
		):
			w = gates.window_for_date(self._timings(opening=opening, closing=closing), date(2026, 12, 3))
			self.assertEqual(w["start"], datetime(2026, 12, 3, 13, 0))
			self.assertEqual(w["end"], datetime(2026, 12, 4, 1, 0))

	def test_pre_close_stage_boundaries(self):
		end = datetime(2026, 12, 4, 1, 0)
		self.assertIsNone(gates.pre_close_stage(datetime(2026, 12, 3, 22, 59), end))
		self.assertEqual(gates.pre_close_stage(datetime(2026, 12, 3, 23, 0), end), "early")
		self.assertEqual(gates.pre_close_stage(datetime(2026, 12, 4, 0, 29), end), "early")
		self.assertEqual(gates.pre_close_stage(datetime(2026, 12, 4, 0, 30), end), "final")
		self.assertEqual(gates.pre_close_stage(datetime(2026, 12, 4, 0, 59), end), "final")
		self.assertIsNone(gates.pre_close_stage(datetime(2026, 12, 4, 1, 0), end))

	def test_load_timings_groups_by_branch(self):
		fake = _FakeFrappe(
			{
				"POS Profile Timetable": [{"name": "TT-A", "pos_profile": "A"}],
				"POS Profile Day Timing": [
					{
						"parent": "TT-A",
						"day": "Monday",
						"opening_time": timedelta(hours=13),
						"closing_time": timedelta(hours=1),
						"same_day": "Next Day",
					}
				],
			}
		)
		fake.get_all = MagicMock(
			side_effect=[
				[{"name": "TT-A", "pos_profile": "A"}],
				[
					{
						"parent": "TT-A",
						"day": "Monday",
						"opening_time": 1,
						"closing_time": 2,
						"same_day": "Next Day",
					}
				],
			]
		)
		with patch(f"{GATES}.frappe", fake):
			result = gates.load_timings()
		self.assertEqual(list(result), ["A"])
		self.assertIn("Monday", result["A"])


class _Claims:
	"""A once-per-key claim store standing in for Redis SET NX."""

	def __init__(self):
		self.taken = set()

	def __call__(self, key, ttl_seconds):
		if key in self.taken:
			return False
		self.taken.add(key)
		return True


class ReminderTests(unittest.TestCase):
	def setUp(self):
		self.claims = _Claims()
		self.timings = {
			"A": {
				d: {
					"opening_time": timedelta(hours=13),
					"closing_time": timedelta(hours=1),
					"same_day": "Next Day",
				}
				for d in gates.WEEKDAYS
			}
		}
		self.neg_push = MagicMock()
		self.close_push = MagicMock()

	def _run(self, now, *, negative=True, open_shift=True, blockers=None, enabled=True):
		items = [gates._item("MANGO", "Mango Jar", "-3")] if negative else []
		patches = [
			patch(f"{GATES}.load_timings", return_value=self.timings),
			patch(f"{GATES}.collect_negative_stock", return_value=items),
			patch(f"{GATES}._open_shift_profiles", return_value={"A"} if open_shift else set()),
			patch(f"{GATES}.collect_close_blockers", return_value=blockers or _blocked()),
			patch(f"{GATES}.claim", self.claims),
			patch(f"{GATES}.gates_enabled", return_value=enabled),
			patch(f"{GATES}._send_negative_stock_reminder", self.neg_push),
			patch(f"{GATES}._send_close_reminder", self.close_push),
		]
		for p in patches:
			started = p.start()
			self.addCleanup(p.stop)
			if p is patches[1]:
				self.neg_collect = started
		return gates.run_reminders(now)

	def test_negative_stock_reminder_is_hourly_per_branch(self):
		first = self._run(datetime(2026, 12, 3, 16, 0))
		self.assertEqual(first["negative_stock_reminder"], 1)
		again = self._run(datetime(2026, 12, 3, 16, 10))  # same hour: throttled
		self.assertEqual(again["negative_stock_reminder"], 0)
		self.assertEqual(self.neg_push.call_count, 1)
		self.claims.taken.clear()  # the Redis TTL expired
		later = self._run(datetime(2026, 12, 3, 17, 0))
		self.assertEqual(later["negative_stock_reminder"], 1)
		self.assertEqual(self.neg_push.call_count, 2)

	def test_reminder_asks_for_packaging_too(self):
		self._run(datetime(2026, 12, 3, 16, 0))
		self.assertEqual(self.neg_collect.call_args.kwargs, {"blocking_only": False})

	def test_no_reminder_without_negative_stock_or_outside_trading_hours(self):
		self.assertEqual(
			self._run(datetime(2026, 12, 3, 16, 0), negative=False)["negative_stock_reminder"], 0
		)
		outside = self._run(datetime(2026, 12, 3, 8, 0))
		self.assertEqual(outside["branches"], 0)
		self.assertEqual(self.neg_push.call_count, 0)

	def test_pre_close_two_hour_reminder_once_per_business_day(self):
		self.assertEqual(self._run(datetime(2026, 12, 3, 22, 50))["shift_close_reminder"], 0)
		self.assertEqual(self._run(datetime(2026, 12, 3, 23, 0))["shift_close_reminder"], 1)
		self.assertEqual(self._run(datetime(2026, 12, 3, 23, 10))["shift_close_reminder"], 0)
		self.assertEqual(self.close_push.call_args.args[1], "early")

	def test_final_call_at_thirty_minutes_after_midnight_still_belongs_to_the_old_day(self):
		self._run(datetime(2026, 12, 3, 23, 0))  # early, Thursday's business day
		final = self._run(datetime(2026, 12, 4, 0, 30))  # Friday 00:30: still Thursday's window
		self.assertEqual(final["shift_close_reminder"], 1)
		self.assertEqual(self.close_push.call_args.args[1], "final")
		self.assertEqual(self._run(datetime(2026, 12, 4, 0, 40))["shift_close_reminder"], 0)

	def test_first_run_inside_the_final_half_hour_sends_only_the_final_call(self):
		self.assertEqual(self._run(datetime(2026, 12, 4, 0, 45))["shift_close_reminder"], 1)
		self.assertEqual(self.close_push.call_args.args[1], "final")
		# the early call must not fire afterwards for the same day
		self.assertEqual(self._run(datetime(2026, 12, 4, 0, 50))["shift_close_reminder"], 0)
		self.assertEqual(self.close_push.call_count, 1)

	def test_pre_close_needs_an_open_shift_open_items_and_an_enabled_gate(self):
		now = datetime(2026, 12, 3, 23, 0)
		self.assertEqual(self._run(now, open_shift=False)["shift_close_reminder"], 0)
		self.assertEqual(self._run(now, blockers=_clear())["shift_close_reminder"], 0)
		self.assertEqual(self._run(now, enabled=False)["shift_close_reminder"], 0)
		self.assertEqual(self.close_push.call_count, 0)
		# a refused attempt must not burn the claim: the reminder still goes once items appear
		self.assertEqual(self._run(now)["shift_close_reminder"], 1)

	def test_branch_without_timetable_is_skipped(self):
		self.timings = {}
		self.assertEqual(self._run(datetime(2026, 12, 3, 23, 0))["branches"], 0)

	def test_run_reminders_never_raises(self):
		with patch(f"{GATES}.load_timings", side_effect=_Boom("db")), patch(f"{GATES}.frappe"):
			self.assertEqual(gates.run_reminders(datetime(2026, 12, 3, 23, 0))["branches"], 0)

	def test_claim_is_atomic_and_fails_closed_without_a_cache(self):
		redis_keys = set()

		class Cache:
			def make_key(self, key):
				return key

			def set(self, key, value, ex=None, nx=False):
				if nx and key in redis_keys:
					return None
				redis_keys.add(key)
				return True

		fake = MagicMock()
		fake.cache.return_value = Cache()
		with patch(f"{GATES}.frappe", fake):
			self.assertTrue(gates.claim("k", 60))
			self.assertFalse(gates.claim("k", 60))
		broken = MagicMock()
		broken.cache.side_effect = _Boom("no redis")
		with patch(f"{GATES}.frappe", broken):
			self.assertFalse(gates.claim("k2", 60))

	def test_scheduler_hook_is_registered_on_the_ten_minute_cron(self):
		from jarz_pos import hooks

		self.assertIn(
			"jarz_pos.services.shift_close_gates.run_reminders",
			hooks.scheduler_events["cron"]["*/10 * * * *"],
		)
		self.assertIn("staff_checkin_reminders", " ".join(hooks.scheduler_events["cron"]["*/10 * * * *"]))


class ReminderPushTests(unittest.TestCase):
	def test_new_push_types_are_on_the_approvals_channel(self):
		from jarz_pos.api import notifications

		for t in (
			"ofd_negative_stock",
			"shift_force_closed_open_items",
			"negative_stock_reminder",
			"shift_close_reminder",
		):
			self.assertIn(t, notifications.APPROVAL_NOTIFICATION_TYPES)

	def test_send_push_to_users_builds_a_per_event_payload(self):
		from jarz_pos.api import notifications

		with (
			patch.object(notifications, "outbound_alerts_suppressed", return_value=False),
			patch("frappe.utils.now_datetime", return_value=datetime(2026, 12, 5, 12, 0)),
			patch.object(notifications, "_send_branch_count_push", return_value={"ok": True}) as push,
		):
			notifications.send_push_to_users(
				["b@x", "a@x", "a@x"],
				msg_type="ofd_negative_stock",
				title="T",
				body="B",
				notification_id="ofd_negative_stock:SI-1",
				context="ofd_negative_stock",
				extra={"invoice_id": "SI-1", "skipped": None},
			)
		recipients, data = push.call_args.args[0], push.call_args.args[1]
		self.assertEqual(recipients, ["a@x", "b@x"])
		self.assertEqual(data["type"], "ofd_negative_stock")
		self.assertEqual(data["notification_id"], "ofd_negative_stock:SI-1")
		self.assertEqual((data["title"], data["body"], data["invoice_id"]), ("T", "B", "SI-1"))
		self.assertNotIn("skipped", data)

	def test_send_push_to_users_is_silent_during_tests_and_without_recipients(self):
		from jarz_pos.api import notifications

		with (
			patch.object(notifications, "outbound_alerts_suppressed", return_value=True),
			patch.object(notifications, "_send_branch_count_push") as push,
		):
			result = notifications.send_push_to_users(
				["a@x"], msg_type="t", title="T", body="B", notification_id="n", context="c"
			)
			self.assertEqual(result["status"], "suppressed_test_run")
			self.assertEqual(
				notifications.send_push_to_users(
					[], msg_type="t", title="T", body="B", notification_id="n", context="c"
				)["status"],
				"skipped_no_recipients",
			)
		push.assert_not_called()

	def test_negative_stock_reminder_goes_to_branch_line_managers_only(self):
		sent = {}
		with (
			patch(f"{GATES}.branch_line_managers", return_value=["lm@x"]),
			patch(f"{GATES}.jarz_managers", return_value=["mgr@x"]),
			patch(f"{GATES}.owner_recipients", return_value=["owner@x"]),
			patch(
				"jarz_pos.api.notifications.send_push_to_users", lambda r, **k: sent.update(r=list(r), **k)
			),
		):
			gates._send_negative_stock_reminder("A", [gates._item("MANGO", "Mango Jar", "-3")])
		self.assertEqual(sent["r"], ["lm@x"])
		self.assertEqual(sent["msg_type"], "negative_stock_reminder")
		self.assertIn("Mango Jar", sent["body"])

	def test_close_reminder_goes_to_branch_staff_managers_line_managers_and_owner(self):
		sent = {}
		with (
			patch(f"{GATES}.branch_staff", return_value=["cashier@x", "lm@x"]),
			patch(f"{GATES}.branch_line_managers", return_value=["lm@x", "dup@x"]),
			patch(f"{GATES}.jarz_managers", return_value=["mgr@x", "dup@x"]),
			patch(f"{GATES}.owner_recipients", return_value=["owner@x"]),
			patch(
				"jarz_pos.api.notifications.send_push_to_users", lambda r, **k: sent.update(r=list(r), **k)
			),
		):
			gates._send_close_reminder("A", "final", _blocked())
		self.assertEqual(sent["r"], ["cashier@x", "dup@x", "lm@x", "mgr@x", "owner@x"])
		self.assertEqual(sent["msg_type"], "shift_close_reminder")
		self.assertIn("2", sent["body"])
		self.assertIn("Mango Jar (-3)", sent["body"])
		self.assertEqual(sent["notification_id"], "shift_close_reminder:A:final")

	def test_close_reminder_body_names_items_per_category_with_overflow(self):
		blockers = {
			"total": 6,
			"categories": [
				{"key": "negative_stock", "count": 0, "items": []},
				{
					"key": "online_payments",
					"count": 5,
					"items": [gates._item(f"SI-{n}", f"Cust {n}", f"{n}00 EGP") for n in range(1, 6)],
				},
				{"key": "drawer_expenses", "count": 1, "items": [gates._item("EXP-1", "", "")]},
			],
		}
		lines = gates.close_reminder_body("Dokki", blockers).split("\n")
		self.assertEqual(lines[0], "Dokki · 6 بند مفتوح يمنع إغلاق الوردية")
		self.assertEqual(
			lines[1], "مدفوعات إلكترونية (5): Cust 1 (100 EGP)، Cust 2 (200 EGP)، Cust 3 (300 EGP) +2"
		)
		self.assertEqual(lines[2], "مصروفات الدرج (1): EXP-1")
		self.assertEqual(len(lines), 3)  # empty categories are left out

	def test_branch_staff_is_enabled_profile_users_without_administrator(self):
		fake = MagicMock()
		fake.get_all.side_effect = lambda doctype, **k: (
			["a@x", "Administrator", "off@x"] if doctype == "POS Profile User" else ["a@x", "Administrator"]
		)
		with patch(f"{GATES}.frappe", fake):
			self.assertEqual(gates.branch_staff("Dokki"), ["a@x"])
			self.assertEqual(gates.branch_staff(""), [])


class RecipientTests(unittest.TestCase):
	def test_union_dedupe_and_actor_exclusion(self):
		with (
			patch(f"{GATES}.branch_line_managers", return_value=["lm@x", "both@x", "actor@x"]),
			patch(f"{GATES}.jarz_managers", return_value=["mgr@x", "both@x"]),
			patch(f"{GATES}.owner_recipients", return_value=["owner@x", "mgr@x"]),
		):
			result = gates.resolve_recipients(
				"A", line_managers=True, managers=True, owner=True, exclude="actor@x"
			)
			self.assertEqual(result, ["both@x", "lm@x", "mgr@x", "owner@x"])
			self.assertEqual(gates.resolve_recipients("A", managers=True), ["both@x", "mgr@x"])
			self.assertEqual(gates.resolve_recipients("A"), [])

	def test_branch_line_managers_are_members_of_the_branch_and_never_administrator(self):
		fake = _FakeFrappe(
			{
				"Has Role": [
					{"parent": "lm@x", "role": "jarz line manager", "parenttype": "User"},
					{"parent": "other@x", "role": "jarz line manager", "parenttype": "User"},
					{"parent": "Administrator", "role": "System Manager", "parenttype": "User"},
					{"parent": "cashier@x", "role": "Cashier", "parenttype": "User"},
				],
				"User": [
					{"name": "lm@x", "enabled": 1},
					{"name": "other@x", "enabled": 1},
					{"name": "Administrator", "enabled": 1},
				],
				"POS Profile User": [
					{"parent": "A", "user": "lm@x"},
					{"parent": "B", "user": "other@x"},
					{"parent": "A", "user": "Administrator"},
				],
			}
		)
		# The fake treats ["in", ...] filters; roles come from the real tier set.
		with patch(f"{GATES}.frappe", fake):
			self.assertEqual(gates.branch_line_managers("A"), ["lm@x"])
			self.assertEqual(gates.branch_line_managers("B"), ["other@x"])

	def test_owner_recipients_use_the_settings_list_when_present(self):
		fake = _FakeFrappe(
			{
				"Jarz Weekly Count Approver": [
					{
						"user": "owner@x",
						"parenttype": "Jarz POS Settings",
						"parentfield": "owner_alert_recipients",
					},
					{
						"user": "gone@x",
						"parenttype": "Jarz POS Settings",
						"parentfield": "owner_alert_recipients",
					},
					{
						"user": "approver@x",
						"parenttype": "Jarz POS Settings",
						"parentfield": "weekly_count_approvers",
					},
				],
				"User": [{"name": "owner@x", "enabled": 1}, {"name": "approver@x", "enabled": 1}],
			}
		)
		with patch(f"{GATES}.frappe", fake):
			self.assertEqual(gates.owner_recipients(), ["owner@x"])

	def test_owner_recipients_fall_back_to_system_managers_without_administrator(self):
		fake = _FakeFrappe({"Jarz Weekly Count Approver": []})
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}._role_holders", return_value=["Administrator", "sysadmin@x"]) as holders,
		):
			self.assertEqual(gates.owner_recipients(), ["sysadmin@x"])
		self.assertEqual(holders.call_args.args[0], ["System Manager"])


class ShortageCauseTests(unittest.TestCase):
	def test_cause_rules(self):
		ev = gates.evaluate_shortage_cause
		# not approved: never satisfied, no specific error
		self.assertEqual(ev(False, "count_wrong", "x"), (False, None, None))
		# legacy client: no cause, note required, stored as legacy
		self.assertEqual(ev(True, None, "Stock transfer in progress"), (True, "legacy", None))
		self.assertEqual(ev(True, "", None), (False, "legacy", None))
		self.assertEqual(ev(True, None, "   "), (False, "legacy", None))
		# the two named causes need no note
		self.assertEqual(ev(True, "received_not_entered", None), (True, "received_not_entered", None))
		self.assertEqual(ev(True, "count_wrong", ""), (True, "count_wrong", None))
		# other needs a real note
		self.assertEqual(ev(True, "other", "ok!"), (True, "other", None))
		for note in (None, "", "  ", "ab", " a "):
			satisfied, cause, error = ev(True, "other", note)
			self.assertFalse(satisfied)
			self.assertTrue(error)
		# unknown cause refused
		satisfied, cause, error = ev(True, "because", "note")
		self.assertFalse(satisfied)
		self.assertIn("because", error)

	def _inv(self, name="SI-1"):
		inv = MagicMock()
		inv.name = name
		inv.get.side_effect = lambda field, default=None: {"territory": "", "custom_sub_territory": ""}.get(
			field, default
		)
		return inv

	def _preview(self, requires=True):
		shortage = {"item_code": "MANGO", "item_name": "Mango Jar", "available_qty": 1, "required_qty": 4}
		return {
			"requires_reason": requires,
			"blocking": False,
			"invoice_previews": {"SI-1": {"shortages": [shortage] if requires else []}},
		}

	def _gates(self, **kwargs):
		from jarz_pos.services import delivery_handling as dh

		with (
			patch.object(
				dh, "get_ofd_shortage_preview", return_value=self._preview(kwargs.pop("requires", True))
			),
			patch.object(dh, "build_ofd_preview_errors", return_value=[]),
			patch("jarz_pos.api.territories.territory_has_children", return_value=False),
		):
			return dh.evaluate_dispatch_gates(self._inv(), **kwargs)

	def test_legacy_client_path_still_works(self):
		ok = self._gates(shortage_approved=True, shortage_reason="Transfer on its way")
		self.assertFalse(ok["requires_shortage_reason"])
		self.assertEqual(ok["audit_field_values"]["custom_ofd_shortage_cause"], "legacy")
		self.assertEqual(ok["audit_field_values"]["custom_ofd_shortage_reason"], "Transfer on its way")
		self.assertTrue(self._gates(shortage_approved=True)["requires_shortage_reason"])
		self.assertTrue(self._gates(shortage_approved=False, shortage_reason="x")["requires_shortage_reason"])

	def test_named_cause_without_a_note_is_enough(self):
		res = self._gates(shortage_approved=True, shortage_cause="received_not_entered")
		self.assertFalse(res["requires_shortage_reason"])
		self.assertIsNone(res["shortage_cause_error"])
		self.assertEqual(res["audit_field_values"]["custom_ofd_shortage_cause"], "received_not_entered")
		self.assertEqual(res["audit_field_values"]["custom_ofd_shortage_approved"], 1)

	def test_other_without_a_note_is_refused_with_its_own_message(self):
		res = self._gates(shortage_approved=True, shortage_cause="other", shortage_reason="no")
		self.assertTrue(res["requires_shortage_reason"])
		self.assertIn("3 characters", res["shortage_cause_error"])
		ok = self._gates(shortage_approved=True, shortage_cause="other", shortage_reason="boxes miscounted")
		self.assertFalse(ok["requires_shortage_reason"])

	def test_cause_is_irrelevant_when_there_is_no_shortage(self):
		res = self._gates(requires=False, shortage_approved=True, shortage_cause="bogus")
		self.assertIsNone(res["shortage_cause_error"])
		self.assertFalse(res["requires_shortage_reason"])
		self.assertEqual(res["audit_field_values"]["custom_ofd_shortage_approved"], 0)
		self.assertIsNone(res["audit_field_values"]["custom_ofd_shortage_cause"])

	def test_enforce_throws_on_a_bad_cause_and_stores_a_good_one(self):
		from jarz_pos.services import delivery_handling as dh

		inv = self._inv()
		fake = MagicMock()
		fake.throw.side_effect = _raise_frappe
		with (
			patch.object(dh, "frappe", fake),
			patch.object(dh, "update_submitted_sales_invoice_fields") as update,
			patch.object(dh, "notify_approved_shortage") as notify,
			patch.object(dh, "get_ofd_shortage_preview", return_value=self._preview()),
			patch.object(dh, "build_ofd_preview_errors", return_value=[]),
			patch("jarz_pos.api.territories.territory_has_children", return_value=False),
		):
			with self.assertRaises(Exception):
				dh.enforce_dispatch_gates(
					inv, shortage_approved=True, shortage_cause="other", shortage_reason=""
				)
			update.assert_not_called()
			notify.assert_not_called()
			dh.enforce_dispatch_gates(inv, shortage_approved=True, shortage_cause="count_wrong")
		stored = update.call_args.args[1]
		self.assertEqual(stored["custom_ofd_shortage_cause"], "count_wrong")
		self.assertEqual(stored["custom_ofd_shortage_approved"], 1)
		notify.assert_called_once()

	def test_builder_clears_the_cause_when_nothing_was_short(self):
		from jarz_pos.services.delivery_handling import build_ofd_shortage_field_values

		cleared = build_ofd_shortage_field_values(
			{"shortages": []}, shortage_approved=True, shortage_cause="x"
		)
		self.assertIsNone(cleared["custom_ofd_shortage_cause"])
		self.assertEqual(cleared["custom_ofd_shortage_approved"], 0)

	def test_custom_field_is_in_the_fixtures_and_the_settings_doctype_has_the_new_fields(self):
		import json
		import os

		root = os.path.dirname(os.path.dirname(__file__))
		with open(os.path.join(root, "fixtures", "custom_field.json"), encoding="utf-8") as fh:
			names = {row["name"] for row in json.load(fh)}
		self.assertIn("Sales Invoice-custom_ofd_shortage_cause", names)
		with open(
			os.path.join(root, "doctype", "jarz_pos_settings", "jarz_pos_settings.json"), encoding="utf-8"
		) as fh:
			meta = json.load(fh)
		by = {f["fieldname"]: f for f in meta["fields"]}
		self.assertEqual(by["disable_shift_close_gates"]["fieldtype"], "Check")
		self.assertEqual(by["owner_alert_recipients"]["fieldtype"], "Table")
		self.assertEqual(by["owner_alert_recipients"]["options"], "Jarz Weekly Count Approver")
		self.assertIn("owner_alert_recipients", meta["field_order"])


class ShortageAlertTests(_LiveRunMixin, unittest.TestCase):
	def test_enqueue_is_after_commit_and_carries_the_event(self):
		fake = MagicMock()
		fake.session.user = "cashier@x"
		inv = MagicMock()
		inv.name = "SI-1"
		inv.get.side_effect = lambda field, default=None: {
			"custom_kanban_profile": "A",
			"pos_profile": "Z",
			"woo_order_id": 4471,
		}.get(field, default)
		shortages = [
			{"item_code": "M", "item_name": "Mango Jar", "available_qty": 1, "required_qty": 4, "x": 1}
		]
		with patch(f"{GATES}.frappe", fake):
			gates.enqueue_ofd_negative_stock_alert(inv, shortages, "count_wrong", "")
		call = fake.enqueue.call_args
		self.assertEqual(call.args[0], f"{GATES}.send_ofd_negative_stock_alert")
		self.assertTrue(call.kwargs["enqueue_after_commit"])
		self.assertEqual(call.kwargs["queue"], "short")
		self.assertEqual(call.kwargs["order_label"], "4471")
		self.assertEqual(call.kwargs["branch"], "A")
		self.assertEqual(call.kwargs["actor"], "cashier@x")
		self.assertEqual(
			call.kwargs["shortages"][0], {"item_name": "Mango Jar", "available_qty": 1, "required_qty": 4}
		)

	def test_enqueue_falls_back_to_the_invoice_name_and_never_raises(self):
		fake = MagicMock()
		inv = MagicMock()
		inv.name = "SI-2"
		inv.get.side_effect = lambda field, default=None: {"pos_profile": "A"}.get(field, default)
		with patch(f"{GATES}.frappe", fake):
			gates.enqueue_ofd_negative_stock_alert(
				inv, [{"item_name": "M", "available_qty": 0, "required_qty": 1}], None, None
			)
			self.assertEqual(fake.enqueue.call_args.kwargs["order_label"], "SI-2")
			self.assertEqual(fake.enqueue.call_args.kwargs["cause"], "legacy")
			fake.enqueue.reset_mock()
			gates.enqueue_ofd_negative_stock_alert(
				inv, [], "count_wrong", None
			)  # nothing short: nothing queued
			fake.enqueue.assert_not_called()
			fake.enqueue.side_effect = _Boom("redis")
			gates.enqueue_ofd_negative_stock_alert(inv, [{"item_name": "M"}], "count_wrong", None)

	def test_worker_names_branch_order_items_cause_and_actor_and_skips_the_actor(self):
		sent = {}
		fake = MagicMock()
		fake.db.get_value.return_value = "Nour Cashier"
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.branch_line_managers", return_value=["lm@x", "cashier@x"]),
			patch(f"{GATES}.jarz_managers", return_value=["mgr@x"]),
			patch(f"{GATES}.owner_recipients", return_value=["owner@x", "lm@x"]),
			patch(
				"jarz_pos.api.notifications.send_push_to_users", lambda r, **k: sent.update(r=list(r), **k)
			),
		):
			gates.send_ofd_negative_stock_alert(
				"SI-1",
				"4471",
				"Dokki",
				[{"item_name": "Mango Jar", "available_qty": 1, "required_qty": 4}],
				"other",
				"boxes miscounted",
				"cashier@x",
			)
		self.assertEqual(sent["r"], ["lm@x", "mgr@x", "owner@x"])
		self.assertEqual(sent["msg_type"], "ofd_negative_stock")
		self.assertEqual(sent["notification_id"], "ofd_negative_stock:SI-1")
		body = sent["body"]
		for needle in ("Dokki", "4471", "Mango Jar", "1", "4", "boxes miscounted", "Nour Cashier"):
			self.assertIn(needle, body)

	def test_notify_approved_shortage_only_fires_for_an_approved_shortage(self):
		from jarz_pos.services import delivery_handling as dh

		preview = {"shortages": [{"item_name": "M"}]}
		with patch(f"{GATES}.enqueue_ofd_negative_stock_alert") as enqueue:
			dh.notify_approved_shortage(MagicMock(), preview, {"custom_ofd_shortage_approved": 0})
			dh.notify_approved_shortage(MagicMock(), {"shortages": []}, {"custom_ofd_shortage_approved": 1})
			dh.notify_approved_shortage(MagicMock(), None, None)
			enqueue.assert_not_called()
			dh.notify_approved_shortage(
				MagicMock(),
				preview,
				{
					"custom_ofd_shortage_approved": 1,
					"custom_ofd_shortage_cause": "count_wrong",
					"custom_ofd_shortage_reason": None,
				},
			)
			enqueue.assert_called_once()
			self.assertEqual(enqueue.call_args.args[2], "count_wrong")


class NewlyGatedRouteTests(unittest.TestCase):
	def test_api_mark_courier_outstanding_applies_the_gate_before_marking(self):
		from jarz_pos.api import couriers

		inv = MagicMock()
		fake = MagicMock()
		fake.get_doc.return_value = inv
		with (
			patch.object(couriers, "frappe", fake),
			patch.object(couriers, "_guard_invoice_action"),
			patch.object(couriers, "_mark_courier_outstanding", return_value={"ok": 1}) as mark,
			patch.object(couriers._delivery_services, "enforce_dispatch_gates") as gate,
		):
			result = couriers.mark_courier_outstanding(
				"SI-1",
				party_type="Employee",
				party="E-1",
				shortage_approved=1,
				shortage_reason="r",
				shortage_cause="count_wrong",
			)
		self.assertEqual(result, {"ok": 1})
		gate.assert_called_once_with(
			inv, shortage_approved=1, shortage_reason="r", shortage_cause="count_wrong"
		)
		mark.assert_called_once()

	def test_api_mark_courier_outstanding_stops_when_the_gate_refuses(self):
		from jarz_pos.api import couriers

		with (
			patch.object(couriers, "frappe", MagicMock()),
			patch.object(couriers, "_guard_invoice_action"),
			patch.object(couriers, "_mark_courier_outstanding") as mark,
			patch.object(couriers._delivery_services, "enforce_dispatch_gates", side_effect=_Boom("short")),
		):
			with self.assertRaises(_Boom):
				couriers.mark_courier_outstanding("SI-1", party_type="Employee", party="E-1")
		mark.assert_not_called()

	def _service_frappe(self, cmd):
		fake = MagicMock()
		fake.throw.side_effect = _raise_frappe
		fake.local.form_dict = {"cmd": cmd}
		inv = MagicMock()
		inv.custom_is_pickup = 1  # stops the function right after the gate
		fake.get_doc.return_value = inv
		return fake, inv

	def test_service_mark_courier_outstanding_is_gated_only_when_called_directly(self):
		from jarz_pos.services import delivery_handling as dh

		direct = "jarz_pos.jarz_pos.services.delivery_handling.mark_courier_outstanding"
		fake, inv = self._service_frappe(direct)
		with (
			patch.object(dh, "frappe", fake),
			patch.object(dh, "_guard_courier_money_action"),
			patch.object(dh, "enforce_dispatch_gates") as gate,
		):
			with self.assertRaises(Exception):
				dh._mark_courier_outstanding_locked(
					"SI-1",
					None,
					"Employee",
					"E-1",
					shortage_approved=1,
					shortage_reason="r",
					shortage_cause="count_wrong",
				)
		gate.assert_called_once_with(
			inv, shortage_approved=1, shortage_reason="r", shortage_cause="count_wrong"
		)

	def test_service_mark_courier_outstanding_is_not_gated_for_in_process_callers(self):
		from jarz_pos.services import delivery_handling as dh

		for cmd in (
			"jarz_pos.api.trips.send_trip_for_delivery",
			"jarz_pos.api.couriers.confirm_settlement",
			"jarz_pos.api.couriers.mark_courier_outstanding",
			"",
		):
			fake, inv = self._service_frappe(cmd)
			with (
				patch.object(dh, "frappe", fake),
				patch.object(dh, "_guard_courier_money_action"),
				patch.object(dh, "enforce_dispatch_gates") as gate,
			):
				with self.assertRaises(Exception):
					dh._mark_courier_outstanding_locked("SI-1", None, "Employee", "E-1")
			gate.assert_not_called()

	def test_service_wrapper_forwards_the_shortage_arguments(self):
		from jarz_pos.services import delivery_handling as dh

		fake = MagicMock()
		fake.db.sql.return_value = [[1]]
		with (
			patch.object(dh, "frappe", fake),
			patch.object(dh, "_mark_courier_outstanding_locked", return_value={"ok": 1}) as locked,
		):
			dh.mark_courier_outstanding(
				"SI-1", None, "Employee", "E-1", shortage_approved=1, shortage_cause="count_wrong"
			)
		self.assertEqual(locked.call_args.kwargs["shortage_cause"], "count_wrong")
		self.assertEqual(locked.call_args.kwargs["shortage_approved"], 1)

	def test_sales_partner_unpaid_out_for_delivery_applies_the_gate(self):
		from jarz_pos.services import delivery_handling as dh

		fake = MagicMock()
		fake.throw.side_effect = _raise_frappe
		inv = MagicMock()
		inv.docstatus = 1
		fake.get_doc.return_value = inv
		with (
			patch.object(dh, "frappe", fake),
			patch.object(dh, "_guard_courier_money_action_by_name"),
			patch.object(dh, "enforce_dispatch_gates", side_effect=_Boom("short")) as gate,
		):
			with self.assertRaises(_Boom):
				dh.sales_partner_unpaid_out_for_delivery(
					"SI-1", "Dokki", shortage_approved=True, shortage_reason="r", shortage_cause="other"
				)
		gate.assert_called_once_with(inv, shortage_approved=True, shortage_reason="r", shortage_cause="other")

	def test_every_dispatch_endpoint_accepts_shortage_cause(self):
		import inspect

		from jarz_pos.api import couriers, kanban, trips
		from jarz_pos.services import delivery_handling as dh

		for fn in (
			couriers.deliver_online_unconfirmed,
			couriers.deliver_credit_on_account,
			couriers.handle_out_for_delivery_paid,
			couriers.handle_out_for_delivery_transition,
			couriers.confirm_settlement,
			couriers.mark_courier_outstanding,
			kanban.update_invoice_state,
			trips.send_trip_for_delivery,
			dh.mark_courier_outstanding,
			dh.sales_partner_unpaid_out_for_delivery,
		):
			self.assertIn("shortage_cause", inspect.signature(fn).parameters, fn.__name__)


class KanbanCauseTests(unittest.TestCase):
	"""``update_invoice_state`` keeps its own inline copy of the dispatch gate."""

	def _run(self, **kwargs):
		from jarz_pos.api.kanban import update_invoice_state

		mock_inv = MagicMock()
		mock_inv.name = "INV-300"
		mock_inv.docstatus = 1
		mock_inv.flags = MagicMock()
		mock_inv.get.side_effect = lambda fieldname: {
			"custom_sales_invoice_state": "In Progress",
			"sales_invoice_state": "In Progress",
			"territory": "",
			"custom_sub_territory": "",
			"custom_shipping_override_status": "",
		}.get(fieldname)
		fields = {
			"custom_sales_invoice_state",
			"sales_invoice_state",
			"custom_ofd_shortage_approved",
			"custom_ofd_shortage_reason",
			"custom_ofd_shortage_details",
			"custom_ofd_shortage_cause",
		}
		mock_meta = MagicMock()
		mock_meta.get_field.side_effect = lambda name: MagicMock() if name in fields else None
		preview = {
			"blocking": False,
			"requires_reason": True,
			"validation_errors": [],
			"warehouse_mismatches": [],
			"blocking_shortages": [],
			"invoice_previews": {
				"INV-300": {
					"shortages": [
						{"item_code": "M", "item_name": "Mango Jar", "required_qty": 2, "available_qty": 0}
					]
				}
			},
		}
		with (
			patch("jarz_pos.api.kanban.frappe") as mock_frappe,
			patch(
				"jarz_pos.api.kanban._get_allowed_states", return_value=["In Progress", "Out for Delivery"]
			),
			patch("jarz_pos.api.kanban.get_ofd_shortage_preview", return_value=preview),
			patch(
				"jarz_pos.api.kanban.ensure_delivery_note_for_invoice",
				return_value={"delivery_note": "DN-1", "error": None},
			) as dn,
			patch("jarz_pos.api.kanban.notify_approved_shortage") as notify,
			patch("jarz_pos.utils.access_control.is_unrestricted_user", return_value=True),
		):
			mock_frappe.get_doc.return_value = mock_inv
			mock_frappe.get_meta.return_value = mock_meta
			mock_frappe.utils.now.return_value = "2026-12-05 08:00:00"
			mock_frappe.session.user = "tester@example.com"
			result = update_invoice_state("INV-300", "Out for Delivery", **kwargs)
		return result, mock_inv, dn, notify

	def test_other_without_a_note_is_refused_and_nothing_is_dispatched(self):
		result, _inv, dn, notify = self._run(shortage_approved=1, shortage_cause="other")
		self.assertFalse(result.get("success"))
		self.assertTrue(result.get("requires_shortage_reason"))
		self.assertIn("3 characters", result.get("error", "") or str(result))
		dn.assert_not_called()
		notify.assert_not_called()

	def test_named_cause_dispatches_without_a_note_stores_cause_and_alerts(self):
		result, inv, dn, notify = self._run(shortage_approved=1, shortage_cause="received_not_entered")
		self.assertTrue(result.get("success"))
		dn.assert_called_once_with("INV-300")
		inv.set.assert_any_call("custom_ofd_shortage_cause", "received_not_entered")
		inv.set.assert_any_call("custom_ofd_shortage_approved", 1)
		notify.assert_called_once()

	def test_legacy_client_without_cause_still_needs_a_note(self):
		result, _inv, dn, _notify = self._run(shortage_approved=1)
		self.assertFalse(result.get("success"))
		self.assertTrue(result.get("requires_shortage_reason"))
		dn.assert_not_called()
		ok, inv, dn, _ = self._run(shortage_approved=1, shortage_reason="transfer on its way")
		self.assertTrue(ok.get("success"))
		inv.set.assert_any_call("custom_ofd_shortage_cause", "legacy")


class TripCauseTests(unittest.TestCase):
	def test_trip_send_refuses_other_without_a_note_and_stores_the_cause(self):
		from jarz_pos.api import trips

		trip = MagicMock()
		trip.name = "TRIP-9"
		trip.status = "Created"
		trip.is_double_shipping = 0
		trip.invoices = []
		fake = MagicMock()
		fake.get_doc.return_value = trip
		fake.throw.side_effect = _raise_frappe
		preview = {"blocking": False, "requires_reason": True, "invoice_previews": {}}
		with (
			patch.object(trips, "frappe", fake),
			patch.object(trips, "_collect_trip_ofd_candidates", return_value=([], [])),
			patch.object(trips, "get_ofd_shortage_preview", return_value=preview),
			patch.object(trips, "_build_ofd_preview_errors", return_value=[]),
		):
			with self.assertRaises(Exception) as ctx:
				trips.send_trip_for_delivery(
					"TRIP-9", shortage_approved=True, shortage_cause="other", shortage_reason=""
				)
		self.assertIn("3 characters", str(ctx.exception))


if __name__ == "__main__":
	unittest.main()


# ---------------------------------------------------------------------------
# Online orders dispatched this shift carry to the next one (Dokki, 2026-12-09)
# ---------------------------------------------------------------------------


class _CarryFake(_FakeFrappe):
	"""Answers the carry query with *in_flight* names per branch."""

	def __init__(self, tables, in_flight, **kwargs):
		super().__init__(tables, **kwargs)
		self.in_flight = in_flight

	def _sql(self, query, params=None, **kwargs):
		if params and "carry_profile" in params:
			self.sql_calls.append((query, params))
			return [{"name": n} for n in self.in_flight.get(params["carry_profile"], [])]
		return super()._sql(query, params, **kwargs)


SHIFT_START = datetime(2026, 12, 8, 13, 20)


class OnlineCarryCollectorTests(unittest.TestCase):
	def _collect(self, tables, in_flight, shift_start=SHIFT_START, warehouses=None):
		fake = _CarryFake(
			tables,
			in_flight,
			sql_rows=_online_rows(),
			pos_profile_warehouse=warehouses if warehouses is not None else {"A": "WH-A", "B": "WH-B"},
		)
		with patch(f"{GATES}.frappe", fake), patch(f"{GATES}.single_flag", return_value=False):
			return gates.collect_close_blockers("A", shift_start), fake

	def test_receipt_of_an_order_dispatched_this_shift_is_carried_not_blocking(self):
		result, _ = self._collect(_tables(), {"A": ["SI-1"]})
		by = {c["key"]: c for c in result["categories"]}
		self.assertEqual(by["payment_receipts"]["count"], 0)
		self.assertEqual(by["online_payments"]["count"], 1)  # SI-7 was dispatched earlier
		self.assertEqual(result["carried"]["count"], 1)
		self.assertEqual(result["carried"]["items"][0]["invoice"], "SI-1")
		self.assertEqual(result["total"], 5)
		self.assertTrue(result["blocked"])

	def test_branch_whose_only_items_are_in_flight_online_orders_can_close(self):
		# The Dokki case: the last order went out at 00:13, InstaPay, no screenshot yet.
		tables = {k: v for k, v in _tables().items() if k in ("POS Payment Receipt", "Sales Invoice")}
		result, _ = self._collect(tables, {"A": ["SI-1", "SI-7"]}, warehouses={})
		self.assertFalse(result["blocked"])
		self.assertEqual(result["total"], 0)
		self.assertEqual(sorted(i["invoice"] for i in result["carried"]["items"]), ["SI-1", "SI-7"])

	def test_an_order_dispatched_in_an_earlier_shift_still_blocks(self):
		tables = {k: v for k, v in _tables().items() if k in ("POS Payment Receipt", "Sales Invoice")}
		result, _ = self._collect(tables, {"A": []}, warehouses={})
		self.assertTrue(result["blocked"])
		self.assertEqual(result["total"], 2)
		self.assertEqual(result["carried"]["count"], 0)

	def test_carry_query_is_scoped_to_awaiting_orders_since_the_shift_start(self):
		_, fake = self._collect(_tables(), {"A": []})
		query, params = next((q, p) for q, p in fake.sql_calls if "carry_profile" in (p or {}))
		self.assertEqual(params["carry_profile"], "A")
		self.assertEqual(params["shift_start"], SHIFT_START)
		self.assertIn("custom_ofd_unconfirmed_since >= %(shift_start)s", query)
		self.assertIn("Awaiting Payment", query)
		self.assertIn("is_return", query)

	def test_shift_start_is_looked_up_from_the_open_shift_when_not_given(self):
		tables = _tables()
		tables["POS Opening Entry"] = [
			{"pos_profile": "A", "status": "Open", "docstatus": 1, "period_start_date": SHIFT_START}
		]
		result, fake = self._collect(tables, {"A": ["SI-1"]}, shift_start=None)
		self.assertEqual(result["carried"]["count"], 1)
		params = next(p for _, p in fake.sql_calls if "carry_profile" in (p or {}))
		self.assertEqual(params["shift_start"], SHIFT_START)

	def test_no_open_shift_means_nothing_is_carried(self):
		result, fake = self._collect(_tables(), {"A": ["SI-1"]}, shift_start=None)
		self.assertEqual(result["carried"]["count"], 0)
		self.assertFalse(any("carry_profile" in (p or {}) for _, p in fake.sql_calls))

	def test_a_failing_carry_query_carries_nothing_and_does_not_raise(self):
		fake = _fake()
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.single_flag", return_value=False),
			patch(f"{GATES}.online_dispatched_since", side_effect=_Boom("db down")),
		):
			result = gates.collect_close_blockers("A", SHIFT_START)
		self.assertEqual(result["carried"]["count"], 0)
		self.assertEqual(result["total"], 6)


def _carried_only():
	item = gates._item("POS-RCPT-697", "Asmaa", "480.00 · InstaPay", invoice="SI-20678")
	return {
		"enabled": True,
		"blocked": False,
		"total": 0,
		"categories": [],
		"carried": {"count": 1, "items": [item]},
	}


class OnlineCarryCloseTests(_LiveRunMixin, unittest.TestCase):
	def test_end_shift_closes_and_records_the_carried_orders(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _frappe_mock()
		opening, closing = _shift_world(mock_frappe)
		opening.period_start_date = SHIFT_START
		blockers = _carried_only()
		ps = CloseShiftWiringTests._patches(None, mock_frappe, closing, blockers)
		with (
			ps[0],
			ps[1],
			ps[2],
			ps[3],
			ps[4],
			ps[5],
			ps[6],
			ps[7] as collect,
			patch("jarz_pos.api.shift._throw_if_shift_has_unsettled_courier_transactions"),
			patch("jarz_pos.api.shift.shift_close_gates.record_online_carry") as record,
		):
			result = end_shift("POS-OPE-1", [{"closing_amount": 100, "mode_of_payment": "Cash"}])
		self.assertEqual(result["closing_entry"], "POS-CLO-1")
		self.assertEqual(collect.call_args.args, ("Dokki", SHIFT_START))
		record.assert_called_once()
		self.assertIs(record.call_args.kwargs["blockers"], blockers)
		self.assertEqual(record.call_args.kwargs["actor"], "staff@example.com")

	def test_record_writes_both_entries_and_queues_one_push(self):
		fake = _fake()
		fake.db.get_value.side_effect = lambda *a, **k: "Hassan"
		opening, closing = MagicMock(), MagicMock()
		opening.pos_profile, opening.name = "Dokki", "POS-OPE-1"
		with patch(f"{GATES}.frappe", fake):
			gates.record_online_carry(
				opening=opening, closing=closing, blockers=_carried_only(), actor="hassan@x"
			)
		opening.add_comment.assert_called_once()
		closing.add_comment.assert_called_once()
		self.assertIn("SI-20678", opening.add_comment.call_args.args[1])
		fake.enqueue.assert_called_once()
		kwargs = fake.enqueue.call_args.kwargs
		self.assertEqual(kwargs["pos_profile"], "Dokki")
		self.assertEqual(kwargs["items"][0]["invoice"], "SI-20678")

	def test_record_with_nothing_carried_does_nothing(self):
		fake = _fake()
		opening, closing = MagicMock(), MagicMock()
		with patch(f"{GATES}.frappe", fake):
			gates.record_online_carry(opening=opening, closing=closing, blockers=_clear(), actor="a")
		opening.add_comment.assert_not_called()
		fake.enqueue.assert_not_called()

	def test_alert_reaches_managers_and_names_the_woo_order(self):
		fake = _FakeFrappe({"Sales Invoice": [{"name": "SI-20678", "woo_order_id": 23426}]})
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.resolve_recipients", return_value=["belal@x"]) as resolve,
			patch("jarz_pos.api.notifications.send_push_to_users", return_value={"ok": True}) as push,
		):
			gates.send_online_carry_alert(
				"Dokki",
				"POS-OPE-1",
				"hassan@x",
				[{"invoice": "SI-20678", "label": "Asmaa", "detail": "480.00 · InstaPay"}],
			)
		self.assertEqual(
			resolve.call_args.kwargs,
			{"line_managers": True, "managers": True, "owner": True, "exclude": "hassan@x"},
		)
		push.assert_called_once()
		self.assertEqual(push.call_args.args[0], ["belal@x"])
		self.assertIn("23426", push.call_args.kwargs["body"])
		self.assertEqual(push.call_args.kwargs["msg_type"], "shift_online_carried")


# ---------------------------------------------------------------------------
# Shift Monitor "Allow close": a manager lets ONE shift close over its open items
# ---------------------------------------------------------------------------


_REAL_CAN_ALLOW = gates._can_allow

#: What a real grant stores beside the ref (see gates.snapshot_entry).
_SNAPSHOT_EXTRA = {
	("negative_stock", "MANGO"): {"qty": -3.0},
	("payment_receipts", "RCPT-1"): {"invoice": "SI-1"},
	("online_payments", "SI-7"): {"invoice": "SI-7"},
}


def _allowance_row(keys, by="belal@x", at=datetime(2026, 12, 9, 0, 40)):
	entries = [
		k if isinstance(k, dict) else {"key": k[0], "ref": k[1], **_SNAPSHOT_EXTRA.get(tuple(k), {})}
		for k in keys
	]
	return {
		"name": "POS-OPE-1",
		"pos_profile": "A",
		"status": "Open",
		"docstatus": 1,
		"period_start_date": SHIFT_START,
		"custom_close_allowed_by": by,
		"custom_close_allowed_at": at,
		"custom_close_allowed_reason": "courier will not come back",
		"custom_close_allowed_items": _json.dumps(entries),
	}


class AllowanceTests(unittest.TestCase):
	def setUp(self):
		patcher = patch(f"{GATES}._can_allow", side_effect=lambda user: user == "belal@x")
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_read_allowance_parses_the_snapshot(self):
		allowance = gates.read_allowance(
			_allowance_row([("payment_receipts", "RCPT-1"), ("negative_stock", "MANGO")])
		)
		# Payments are keyed by invoice; a negative bin keeps the qty it was allowed at.
		self.assertEqual(allowance["keys"], {("payment", "SI-1"): None, ("negative_stock", "MANGO"): -3.0})
		self.assertEqual(allowance["by"], "belal@x")
		self.assertEqual(allowance["at"], "2026-12-09T00:40:00")

	def test_read_allowance_fails_closed(self):
		for raw in (None, "", "not json", "{}", "[]", _json.dumps([{"key": "x"}])):
			self.assertIsNone(gates.read_allowance({"custom_close_allowed_items": raw}), raw)
		self.assertIsNone(gates.read_allowance(MagicMock()))

	def test_an_allowance_not_written_by_a_manager_is_ignored(self):
		# The opener writing the field themselves must not open the gate.
		row = _allowance_row([("negative_stock", "MANGO")], by="hassan@x")
		self.assertIsNone(gates.read_allowance(row))
		self.assertIsNone(gates.read_allowance({**row, "custom_close_allowed_by": None}))

	def test_an_allowance_older_than_the_shift_is_ignored(self):
		row = _allowance_row([("negative_stock", "MANGO")], at=SHIFT_START - timedelta(minutes=1))
		self.assertIsNone(gates.read_allowance(row))
		self.assertIsNone(gates.read_allowance({**row, "custom_close_allowed_at": None}))

	def test_can_allow_reads_the_users_roles(self):
		fake = MagicMock()
		fake.get_roles.side_effect = lambda u: {"m": ["JARZ Line Manager"], "s": ["Sales User"]}.get(u, [])
		with patch(f"{GATES}.frappe", fake), patch(f"{GATES}._ALLOWER_ROLES", {"JARZ Line Manager"}):
			self.assertTrue(_REAL_CAN_ALLOW("m"))
			self.assertFalse(_REAL_CAN_ALLOW("s"))
			self.assertFalse(_REAL_CAN_ALLOW(None))

	def _collect(self, keys, extra_tables=None, shift_start=SHIFT_START, allowance="row"):
		tables = _tables()
		tables.update(extra_tables or {})
		fake = _CarryFake(
			tables, {"A": []}, sql_rows=_online_rows(), pos_profile_warehouse={"A": "WH-A", "B": "WH-B"}
		)
		with patch(f"{GATES}.frappe", fake), patch(f"{GATES}.single_flag", return_value=False):
			if allowance == "row":
				allowance = gates.read_allowance(_allowance_row(keys))
			return gates.collect_close_blockers("A", shift_start, allowance=allowance)

	def test_allowed_items_stop_blocking(self):
		every = [
			("negative_stock", "MANGO"),
			("stock_movements", "H-1"),
			("stock_movements", "H-2"),
			("drawer_expenses", "EXP-1"),
			("payment_receipts", "RCPT-1"),
			("online_payments", "SI-7"),
		]
		result = self._collect(every)
		self.assertFalse(result["blocked"])
		self.assertEqual(result["total"], 0)
		self.assertEqual(result["allowed"]["count"], 6)
		self.assertEqual(result["allowed"]["by"], "belal@x")
		self.assertEqual({(i["key"], i["ref"]) for i in result["allowed"]["items"]}, set(every))

	def test_an_item_opened_after_the_allowance_still_blocks(self):
		result = self._collect([("negative_stock", "MANGO"), ("stock_movements", "H-1")])
		self.assertTrue(result["blocked"])
		by = {c["key"]: c["count"] for c in result["categories"]}
		self.assertEqual(by["negative_stock"], 0)
		self.assertEqual(by["stock_movements"], 1)  # H-2 was not in the snapshot
		self.assertEqual(result["total"], 4)
		self.assertEqual(result["allowed"]["count"], 2)

	def test_a_negative_bin_that_went_deeper_blocks_again(self):
		row = _allowance_row([{"key": "negative_stock", "ref": "MANGO", "qty": -1}])
		result = self._collect([], allowance=gates.read_allowance(row))
		by = {c["key"]: c["count"] for c in result["categories"]}
		self.assertEqual(by["negative_stock"], 1)  # allowed at -1, now -3
		self.assertEqual(result["allowed"]["count"], 0)

	def test_a_payment_allowed_under_one_list_stays_allowed_under_the_other(self):
		# Allowed while awaiting (online_payments, ref = invoice); the screenshot then
		# made it an Unconfirmed receipt (payment_receipts, ref = receipt).
		row = _allowance_row([{"key": "online_payments", "ref": "SI-1", "invoice": "SI-1"}])
		result = self._collect([], allowance=gates.read_allowance(row))
		by = {c["key"]: c["count"] for c in result["categories"]}
		self.assertEqual(by["payment_receipts"], 0)
		self.assertEqual(result["allowed"]["items"][0]["ref"], "RCPT-1")

	def test_a_category_at_the_item_cap_is_never_allowed_away(self):
		blockers = {
			"enabled": True,
			"blocked": True,
			"total": gates.ITEM_LIMIT,
			"categories": [
				{
					"key": "drawer_expenses",
					"count": gates.ITEM_LIMIT,
					"items": [gates._item(f"EXP-{i}", "x", "1") for i in range(gates.ITEM_LIMIT)],
				}
			],
		}
		allowance = {"keys": {("drawer_expenses", f"EXP-{i}"): None for i in range(gates.ITEM_LIMIT)}}
		with patch(f"{GATES}.frappe", MagicMock()):
			gates.apply_allowance(blockers, allowance)
		self.assertTrue(blockers["blocked"])
		self.assertEqual(blockers["total"], gates.ITEM_LIMIT)

	def test_no_allowance_keeps_the_empty_shape(self):
		result = self._collect([], allowance=None)
		self.assertEqual(result["allowed"]["count"], 0)
		self.assertTrue(result["blocked"])

	def test_allowance_is_looked_up_from_the_open_shift(self):
		row = _allowance_row([("negative_stock", "MANGO")])
		result = self._collect(
			[], extra_tables={"POS Opening Entry": [row]}, shift_start=None, allowance=None
		)
		self.assertEqual(result["allowed"]["count"], 1)
		self.assertEqual(result["allowed"]["items"][0]["ref"], "MANGO")


class GrantAllowanceTests(_LiveRunMixin, unittest.TestCase):
	def test_grant_stores_every_open_item_comments_and_queues_one_push(self):
		fake = _fake()
		fake.db.get_value.side_effect = lambda *a, **k: "Belal"
		opening = MagicMock()
		opening.name, opening.pos_profile, opening.user = "POS-OPE-1", "Dokki", "hassan@x"
		with patch(f"{GATES}.frappe", fake), patch(f"{GATES}.now_datetime", return_value=SHIFT_START):
			count = gates.grant_close_allowance(
				opening=opening, blockers=_blocked(), actor="belal@x", reason="courier stays out"
			)
		self.assertEqual(count, 2)
		doctype, name, values = fake.db.set_value.call_args.args
		self.assertEqual((doctype, name), ("POS Opening Entry", "POS-OPE-1"))
		self.assertEqual(values["custom_close_allowed_by"], "belal@x")
		self.assertEqual(values["custom_close_allowed_reason"], "courier stays out")
		self.assertEqual(
			_json.loads(values["custom_close_allowed_items"]),
			[
				{"key": "negative_stock", "ref": "MANGO", "qty": -3.0},
				{"key": "stock_movements", "ref": "H-1"},
			],
		)
		opening.add_comment.assert_called_once()
		fake.enqueue.assert_called_once()
		self.assertEqual(fake.enqueue.call_args.kwargs["opener"], "hassan@x")

	def test_alert_reaches_the_opener_managers_and_owner(self):
		fake = _FakeFrappe({})
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.resolve_recipients", return_value=["owner@x"]) as resolve,
			patch("jarz_pos.api.notifications.send_push_to_users", return_value={"ok": True}) as push,
		):
			gates.send_close_allowed_alert(
				"Dokki", "POS-OPE-1", "hassan@x", "belal@x", "r", {"payment_receipts": 1}
			)
		self.assertEqual(resolve.call_args.kwargs, {"managers": True, "owner": True, "exclude": "belal@x"})
		self.assertEqual(push.call_args.args[0], ["hassan@x", "owner@x"])
		self.assertEqual(push.call_args.kwargs["msg_type"], "shift_close_allowed")

	def test_record_allowed_close_notes_the_closing_entry(self):
		closing = MagicMock()
		blockers = _clear()
		blockers["allowed"] = {
			"count": 1,
			"items": [{**gates._item("MANGO", "Mango Jar", "-3"), "key": "negative_stock"}],
			"by": "belal@x",
			"by_name": "Belal",
			"at": "2026-12-09T00:40:00",
			"reason": "r",
		}
		with patch(f"{GATES}.frappe", _fake()):
			gates.record_allowed_close(closing=closing, blockers=blockers)
		closing.add_comment.assert_called_once()
		self.assertIn("Belal", closing.add_comment.call_args.args[1])
		self.assertIn("MANGO", closing.add_comment.call_args.args[1])


class AllowShiftCloseEndpointTests(unittest.TestCase):
	def _call(self, collect_results, reason="courier stays out", columns=True, status="Open"):
		from jarz_pos.api.shift import allow_shift_close

		mock_frappe = _frappe_mock("belal@x")
		opening, _ = _shift_world(mock_frappe)
		opening.status = status
		opening.period_start_date = SHIFT_START
		mock_frappe._dict.side_effect = lambda d: d
		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_shift_monitor_access") as access,
			patch("jarz_pos.utils.access_control.ensure_profile_scoped_invoice_access") as scope,
			patch(f"{GATES}.allowance_columns_available", return_value=columns),
			patch(f"{GATES}.read_allowance", return_value=None),
			patch(f"{GATES}.collect_close_blockers", side_effect=collect_results) as collect,
			patch(f"{GATES}.grant_close_allowance", return_value=2) as grant,
		):
			result = allow_shift_close("POS-OPE-1", reason)
		return result, grant, collect, access, scope

	def test_grants_when_blocked_and_returns_the_new_blockers(self):
		after = _clear()
		after["allowed"] = {"count": 2, "by_name": "Belal", "at": "2026-12-09T00:40:00"}
		result, grant, collect, access, scope = self._call([_blocked(), _blocked(), after])
		access.assert_called_once()
		scope.assert_called_once()
		grant.assert_called_once()
		self.assertEqual(grant.call_args.kwargs["actor"], "belal@x")
		self.assertEqual(grant.call_args.kwargs["reason"], "courier stays out")
		# The snapshot is taken with NO allowance applied.
		self.assertNotIn("allowance", collect.call_args_list[1].kwargs)
		self.assertEqual(result["allowed_count"], 2)
		self.assertIs(result["close_blockers"], after)

	def test_refuses_when_nothing_blocks(self):
		with self.assertRaises(Exception) as ctx:
			self._call([_clear()])
		self.assertIn("Nothing is blocking", str(ctx.exception))

	def test_refuses_without_a_reason(self):
		with self.assertRaises(Exception):
			self._call([_blocked()], reason=" a ")

	def test_refuses_a_closed_shift_and_a_premigrate_server(self):
		with self.assertRaises(Exception):
			self._call([_blocked()], status="Closed")
		with self.assertRaises(Exception):
			self._call([_blocked()], columns=False)


class AllowedCloseWiringTests(unittest.TestCase):
	def test_end_shift_under_an_allowance_closes_and_notes_it(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _frappe_mock()
		opening, closing = _shift_world(mock_frappe)
		opening.period_start_date = SHIFT_START
		blockers = _clear()
		blockers["allowed"] = {"count": 1, "items": [{"key": "negative_stock", "ref": "MANGO"}]}
		ps = CloseShiftWiringTests._patches(None, mock_frappe, closing, blockers)
		with (
			ps[0],
			ps[1],
			ps[2],
			ps[3],
			ps[4],
			ps[5],
			ps[6],
			ps[7],
			patch("jarz_pos.api.shift._throw_if_shift_has_unsettled_courier_transactions"),
			patch("jarz_pos.api.shift.shift_close_gates.record_allowed_close") as record,
		):
			result = end_shift("POS-OPE-1", [{"closing_amount": 100, "mode_of_payment": "Cash"}])
		self.assertEqual(result["closing_entry"], "POS-CLO-1")
		record.assert_called_once_with(closing=closing, blockers=blockers)


class UndeliveredOrdersGateTests(unittest.TestCase):
	"""Delayed / undelivered orders block shift close unless allowed by a manager."""

	def test_collect_undelivered_orders_formats_and_queries_correctly(self):
		undelivered = [
			{
				"_branch": "6th of october",
				"name": "ACC-SINV-2026-20872",
				"woo_order_id": 23714,
				"customer_name": "عبدالرحمن خالد",
				"custom_sales_invoice_state": "Recieved",
				"custom_delivery_date": date(2026, 12, 13),
				"custom_delivery_time_from": timedelta(hours=14, minutes=30),
				"posting_date": date(2026, 12, 12),
				"posting_time": timedelta(hours=23, minutes=36),
			},
			{
				"_branch": "6th of october",
				"name": "ACC-SINV-2026-20999",
				"woo_order_id": 0,
				"customer_name": "Walk-in",
				"custom_sales_invoice_state": "Out for Delivery",
				"custom_delivery_date": None,
				"custom_delivery_time_from": None,
				"posting_date": date(2026, 12, 13),
				"posting_time": timedelta(hours=20, minutes=0),
			},
			{
				"_branch": "Dokki",
				"name": "ACC-SINV-2026-99999",
				"woo_order_id": 29999,
				"customer_name": "Other Branch",
				"custom_sales_invoice_state": "Recieved",
			},
		]
		fake = _FakeFrappe({}, undelivered_rows=undelivered)
		with (
			patch(f"{GATES}.frappe", fake),
			patch(f"{GATES}.single_flag", return_value=False),
			patch(f"{GATES}.now_datetime", return_value=datetime(2026, 12, 14, 0, 37)),
		):
			result = gates.collect_close_blockers("6th of october")

		self.assertTrue(result["blocked"])
		self.assertEqual(result["total"], 2)
		by = {c["key"]: c for c in result["categories"]}
		items = by["undelivered_orders"]["items"]
		self.assertEqual(len(items), 2)
		self.assertEqual(items[0]["ref"], "ACC-SINV-2026-20872")
		self.assertEqual(items[0]["label"], "#23714 · عبدالرحمن خالد")
		self.assertEqual(items[0]["detail"], "Recieved · 2026-12-13 14:30")
		self.assertEqual(items[0]["since"], "2026-12-13T14:30:00")
		self.assertEqual(items[0]["invoice"], "ACC-SINV-2026-20872")
		self.assertEqual(items[1]["label"], "Walk-in")
		self.assertEqual(items[1]["detail"], "Out for Delivery")

		query, params = next((q, p) for q, p in fake.sql_calls if "NOT IN %(closed)s" in q)
		self.assertEqual(params["profile"], "6th of october")
		self.assertEqual(set(params["closed"]), {"", "Delivered", "Cancelled", "Returned"})
		self.assertEqual(params["business_date"], date(2026, 12, 13))
		self.assertEqual(params["rollover_hours"], 3)
		self.assertIn("Out for Delivery", query)
		self.assertIn("DATE_SUB", query)

	def test_undelivered_orders_are_never_carried_and_can_be_allowed_by_manager(self):
		undelivered = [
			{
				"_branch": "A",
				"name": "ACC-SINV-1",
				"woo_order_id": 1001,
				"customer_name": "Late Customer",
				"custom_sales_invoice_state": "Recieved",
				"custom_delivery_date": date(2026, 12, 8),
				"custom_delivery_time_from": timedelta(hours=15),
				"posting_date": date(2026, 12, 8),
				"posting_time": timedelta(hours=14),
			},
		]
		fake = _CarryFake({}, {"A": ["ACC-SINV-1"]}, undelivered_rows=undelivered)
		with patch(f"{GATES}.frappe", fake), patch(f"{GATES}.single_flag", return_value=False):
			# Even when in_flight contains ACC-SINV-1, undelivered_orders still blocks
			result = gates.collect_close_blockers("A", SHIFT_START)
			self.assertTrue(result["blocked"])
			self.assertEqual(result["total"], 1)
			self.assertEqual(result["carried"]["count"], 0)

			# Manager allowance snapshot can clear it
			with patch(f"{GATES}._can_allow", side_effect=lambda u: u == "belal@x"):
				allowance = gates.read_allowance(_allowance_row([("undelivered_orders", "ACC-SINV-1")]))
			allowed_result = gates.collect_close_blockers("A", SHIFT_START, allowance=allowance)
			self.assertFalse(allowed_result["blocked"])
			self.assertEqual(allowed_result["total"], 0)
			self.assertEqual(allowed_result["allowed"]["count"], 1)

	def test_close_reminder_body_includes_undelivered_orders_arabic_label(self):
		blockers = {
			"total": 1,
			"categories": [
				{
					"key": "undelivered_orders",
					"count": 1,
					"items": [gates._item("ACC-SINV-1", "#23714 · علي", "Recieved · 2026-12-13 14:30")],
				}
			],
		}
		text = gates.close_reminder_body("6th of october", blockers)
		self.assertIn("طلبات لم تُسلَّم (1)", text)
		self.assertIn("#23714 · علي", text)
