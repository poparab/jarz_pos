"""Tests for "one person, one side" on Stock Handover (Feature: handover-one-side).

Owner-approved 2026-12-02 after HND-2026-00028 (a manager with no shift answered a
branch's receipt as that branch). Fully mocked like ``test_api_stock_handover``: no
row, no DocType, no Stock Entry is posted.

* Rule 1: a branch side is ONLY a user with an open shift there (no manager bypass).
* Rule 3: a user who acted for one side of a handover never acts for the other
  (``actor_log``, with a fallback for rows that predate it).
* Rule 5: managers still see every row, but a row awaiting a branch is never theirs.
* Rule 6: branch pushes go to whoever is on shift, else the branch's non-managers.
* The ``JARZ Side Tester`` switch (``act_as``).
"""

import json
import types
import unittest
from datetime import datetime
from unittest.mock import patch

import frappe

from jarz_pos.api import stock_handover as handover_api
from jarz_pos.constants import ROLES
from jarz_pos.services import stock_handover as svc
from jarz_pos.tests import test_api_stock_handover as base
from jarz_pos.tests.test_api_stock_handover import (
	DOKKI,
	FACTORY,
	ZAMALEK,
	_branch_actor,
	_fake_lock_dispatches,
	_item_meta,
	_manager_actor,
	_pending,
	_sides,
)

_NOW_PATCH = patch.object(svc, "_now", return_value=datetime(2026, 12, 2, 12, 0, 0))

TESTER = "tester@jarz.test"
BOTH = "both@jarz.test"


def setUpModule():
	_NOW_PATCH.start()


def tearDownModule():
	_NOW_PATCH.stop()


def _tester(act_as=None, user=TESTER, pos_profile=None):
	"""A JARZ Manager who also holds JARZ Side Tester; no shift anywhere."""
	return svc._Actor(
		user=user,
		roles=["Stock Manager", ROLES.JARZ_MANAGER, ROLES.JARZ_SIDE_TESTER],
		sides=_sides(),
		assigned_profiles=[],
		open_profiles=[],
		pos_profile=pos_profile,
		act_as=act_as,
	)


def _both_sides_actor(user=BOTH):
	"""Production AND an open shift on Dokki: may act for the factory and for Dokki."""
	return svc._Actor(
		user=user,
		roles=["Production Operator"],
		sides=_sides(),
		assigned_profiles=["Dokki"],
		open_profiles=["Dokki"],
		pos_profile="Dokki",
	)


def _log(*entries):
	return json.dumps(
		[
			{"user": u, "side": s, "action": a, "at": "2026-12-02 09:00:00", "as_test": bool(t)}
			for u, s, a, t in entries
		]
	)


def _respond(actor, doc, action, **kwargs):
	with (
		patch.object(svc, "_build_actor", return_value=actor),
		patch.object(svc, "_lock", return_value=doc),
		patch.object(svc, "_lock_dispatches", side_effect=_fake_lock_dispatches(())),
		patch.object(
			svc.frappe.db,
			"get_value",
			side_effect=lambda doctype, *a, **k: doc.from_warehouse if doctype == svc.DOCTYPE else 0,
		),
		patch.object(svc, "_allowed_item_codes", return_value={"JAR-L", "JAR-M"}),
		patch.object(svc, "_item_meta", side_effect=_item_meta),
		patch.object(svc, "_pending_dispatch_sources", return_value=set()),
		patch.object(svc, "_after_dispatch_closed"),
		patch.object(svc, "_enqueue_push"),
		patch.object(svc, "_user_names", return_value={}),
		patch.object(svc, "_on_shift_by_warehouse", return_value={}),
		patch.object(svc, "_post_stock_entry", return_value="MAT-STE-1"),
		patch.object(svc.frappe.db, "savepoint"),
	):
		return svc.respond(doc.name, action, **kwargs)


def _cancel(actor, doc):
	with (
		patch.object(svc, "_build_actor", return_value=actor),
		patch.object(svc, "_lock", return_value=doc),
		patch.object(svc, "_lock_dispatches", side_effect=_fake_lock_dispatches(())),
		patch.object(svc.frappe.db, "get_value", return_value=doc.from_warehouse),
		patch.object(svc, "_pending_dispatch_sources", return_value=set()),
		patch.object(svc, "_after_dispatch_closed"),
		patch.object(svc, "_maybe_push_balanced"),
		patch.object(svc, "_enqueue_push"),
		patch.object(svc, "_user_names", return_value={}),
		patch.object(svc, "_on_shift_by_warehouse", return_value={}),
	):
		return svc.cancel(doc.name)


def _entries(doc):
	return json.loads(doc.actor_log)


def _factory_sends_to_dokki(**extra):
	"""The factory declared "Dokki took 12": it awaits Dokki."""
	extra.setdefault("declared_by", "factory@jarz.test")
	by = extra.pop("declared_by")
	return _pending(by, svc.SIDE_FROM, **extra)


def _dokki_received_from_factory(**extra):
	"""Dokki declared "I received 12 from Factory": it awaits the factory."""
	extra.setdefault("declared_by", "dokki@jarz.test")
	by = extra.pop("declared_by")
	return _pending(by, svc.SIDE_TO, **extra)


class TestManagerHasNoBranchSide(unittest.TestCase):
	def test_a_manager_acts_for_the_factory_but_never_a_branch(self):
		manager = _manager_actor()
		self.assertTrue(manager.can_act_for(FACTORY))
		self.assertFalse(manager.can_act_for(DOKKI))
		self.assertFalse(manager.can_act_for(ZAMALEK))
		# They still SEE every handover.
		self.assertIsNone(manager.my_scope())

	def test_a_manager_without_a_shift_cannot_respond_for_a_branch(self):
		doc = _factory_sends_to_dokki()
		with self.assertRaises(frappe.PermissionError):
			_respond(_manager_actor(), doc, "confirm")
		with self.assertRaises(frappe.PermissionError):
			_respond(_manager_actor(), doc, "change", lines=[{"item_code": "JAR-L", "qty": 8}])
		self.assertEqual(doc.status, svc.STATUS_PENDING)
		self.assertEqual(doc.items[0].qty, 12.0)
		self.assertEqual(doc.saved, 0)
		self.assertFalse(svc._can_respond(doc, _manager_actor()))

	def test_a_manager_without_a_shift_cannot_cancel_a_branch_declaration(self):
		doc = _dokki_received_from_factory()
		self.assertFalse(svc._can_cancel(doc, list(doc.items), _manager_actor()))
		with self.assertRaises(frappe.PermissionError):
			_cancel(_manager_actor(), doc)
		self.assertEqual(doc.status, svc.STATUS_PENDING)

	def test_a_manager_withdraws_their_factory_send_before_the_branch_answers(self):
		# Cancelling acts for the declared (factory) side, never for the branch.
		doc = _pending("manager@jarz.test", svc.SIDE_FROM)
		self.assertTrue(svc._can_cancel(doc, list(doc.items), _manager_actor()))
		self.assertFalse(svc._can_respond(doc, _manager_actor()))
		_cancel(_manager_actor(), doc)
		self.assertEqual(doc.status, svc.STATUS_CANCELLED)
		self.assertEqual(_entries(doc)[-1]["side"], svc.SIDE_FROM)

	def test_the_branch_shift_holder_answers_it(self):
		doc = _factory_sends_to_dokki()
		self.assertTrue(svc._can_respond(doc, _branch_actor()))
		result = _respond(_branch_actor(), doc, "confirm")
		self.assertEqual(doc.status, svc.STATUS_CONFIRMED)
		self.assertEqual(doc.confirmed_by, "dokki@jarz.test")
		entry = _entries(doc)[-1]
		self.assertEqual(
			(entry["user"], entry["side"], entry["action"], entry["as_test"]),
			("dokki@jarz.test", svc.SIDE_TO, svc.ACTION_CONFIRM, False),
		)
		self.assertEqual(result["handover"]["test_actions"], [])

	def test_the_branch_shift_holder_cancels_their_own_declaration(self):
		doc = _dokki_received_from_factory()
		self.assertTrue(svc._can_cancel(doc, list(doc.items), _branch_actor()))
		_cancel(_branch_actor(), doc)
		self.assertEqual(doc.status, svc.STATUS_CANCELLED)
		self.assertEqual(_entries(doc)[-1]["action"], svc.ACTION_CANCEL)
		self.assertEqual(_entries(doc)[-1]["side"], svc.SIDE_TO)

	def test_a_manager_still_answers_the_factory_side(self):
		doc = _dokki_received_from_factory()
		self.assertTrue(svc._can_respond(doc, _manager_actor()))
		_respond(_manager_actor(), doc, "reject", reason="Not sent")
		self.assertEqual(doc.status, svc.STATUS_REJECTED)
		self.assertEqual(_entries(doc)[-1]["side"], svc.SIDE_FROM)

	def test_a_manager_declares_for_a_branch_only_from_a_shift(self):
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			svc._declaring_source(_manager_actor(), DOKKI)
		# The factory side is unchanged.
		self.assertEqual(svc._declaring_source(_manager_actor(), FACTORY), (svc.SOURCE_FACTORY, None))

	def test_context_gives_a_manager_without_a_shift_no_branch_side(self):
		manager = svc._Actor(
			user="manager@jarz.test",
			roles=["Stock Manager"],
			sides=_sides(),
			assigned_profiles=["Dokki"],
			open_profiles=[],
			pos_profile="Dokki",
		)
		with patch.object(svc, "_build_actor", return_value=manager):
			ctx = svc.get_context("Dokki")
		self.assertEqual([s["kind"] for s in ctx["my_sides"]], ["factory"])
		self.assertTrue(ctx["can_manage"])
		self.assertFalse(ctx["can_switch_side"])
		self.assertIsNone(ctx["acting_as"])
		self.assertEqual(ctx["switch_options"], [])


class TestListAwaitingABranch(unittest.TestCase):
	def _list(self, actor, docs, on_shift=None):
		def fake_get_all(doctype, filters=None, **kw):
			if filters and filters.get("status") == svc.STATUS_PENDING:
				return docs
			return []

		items = {d.name: [dict(r.__dict__) for r in d.items] for d in docs}
		with (
			patch.object(svc, "_build_actor", return_value=actor),
			patch.object(svc.frappe, "get_all", side_effect=fake_get_all),
			patch.object(svc, "_load_items", return_value=items),
			patch.object(svc, "_pending_dispatch_sources", return_value=set()),
			patch.object(svc, "_user_names", return_value={}),
			patch.object(svc, "_has_carton_plan_column", return_value=False),
			patch.object(svc, "_has_actor_log_column", return_value=True),
			patch.object(svc, "_on_shift_by_warehouse", return_value=on_shift or {}) as lookup,
		):
			out = svc.list_handovers()
		self.lookup = lookup
		return out

	def _docs(self):
		return [
			_factory_sends_to_dokki(name="HND-1"),
			_pending("factory@jarz.test", svc.SIDE_FROM, to_wh=ZAMALEK, name="HND-2"),
			_dokki_received_from_factory(name="HND-3"),
		]

	def test_a_row_awaiting_a_branch_waits_for_them_for_a_manager(self):
		out = self._list(_manager_actor(), self._docs(), on_shift={DOKKI: ["Mona"]})
		self.assertEqual([r["name"] for r in out["waiting_for_me"]], ["HND-3"])
		them = {r["name"]: r for r in out["waiting_for_them"]}
		self.assertEqual(sorted(them), ["HND-1", "HND-2"])
		for row in them.values():
			# The manager never answers for the branch (withdrawing the factory's
			# own send stays possible: that acts for the factory side).
			self.assertFalse(row["can_respond"])
		self.assertEqual(them["HND-1"]["awaiting_on_shift"], ["Mona"])
		self.assertEqual(them["HND-2"]["awaiting_on_shift"], [])
		# The factory-side row names nobody on shift.
		self.assertEqual(out["waiting_for_me"][0]["awaiting_on_shift"], [])
		# One lookup for the whole list, not one per row.
		self.lookup.assert_called_once()

	def test_the_branch_shift_holder_gets_it_in_waiting_for_me(self):
		out = self._list(_branch_actor(), self._docs())
		self.assertIn("HND-1", [r["name"] for r in out["waiting_for_me"]])
		self.assertTrue(next(r for r in out["waiting_for_me"] if r["name"] == "HND-1")["can_respond"])

	def test_on_shift_names_come_from_one_query_grouped_by_branch(self):
		rows = [
			{"pos_profile": "Dokki", "user": "mona@jarz.test", "full_name": "Mona"},
			{"pos_profile": "Dokki", "user": "omar@jarz.test", "full_name": "Omar"},
			{"pos_profile": "Dokki", "user": "mona@jarz.test", "full_name": "Mona"},
			{"pos_profile": "Zamalek", "user": "Guest", "full_name": "Guest"},
			{"pos_profile": "Closed Branch", "user": "x@jarz.test", "full_name": "X"},
		]
		with patch.object(svc.frappe.db, "sql", return_value=rows) as sql:
			out = svc._on_shift_by_warehouse(_sides())
		sql.assert_called_once()
		self.assertEqual(out, {DOKKI: ["Mona", "Omar"]})


class TestOnePersonOneSide(unittest.TestCase):
	def test_rule_3_reads_the_actor_log(self):
		# both@ changed it for the factory earlier; now it awaits Dokki, where both@ is on shift.
		doc = _factory_sends_to_dokki(
			declared_by="x@jarz.test",
			last_proposed_by="factory@jarz.test",
			was_changed=1,
			actor_log=_log(
				("x@jarz.test", svc.SIDE_FROM, "declare", False),
				(BOTH, svc.SIDE_FROM, "change", False),
				("dokki@jarz.test", svc.SIDE_TO, "change", False),
				("factory@jarz.test", svc.SIDE_FROM, "change", False),
			),
		)
		both = _both_sides_actor()
		self.assertTrue(both.can_act_for(DOKKI))
		self.assertFalse(svc._can_respond(doc, both))
		with self.assertRaises(frappe.PermissionError) as ctx:
			_respond(both, doc, "confirm")
		self.assertIn("One person acts for one side only", str(ctx.exception))
		self.assertEqual(doc.status, svc.STATUS_PENDING)

	def test_rule_3_falls_back_to_the_declarer_for_an_empty_log(self):
		doc = _factory_sends_to_dokki(declared_by=BOTH, last_proposed_by="factory@jarz.test", was_changed=1)
		both = _both_sides_actor()
		self.assertFalse(svc._can_respond(doc, both))
		with self.assertRaises(frappe.PermissionError):
			_respond(both, doc, "reject")
		self.assertEqual(doc.status, svc.STATUS_PENDING)

	def test_rule_3_falls_back_to_the_latest_proposer_while_pending(self):
		doc = _dokki_received_from_factory(
			declared_by="dokki@jarz.test", last_proposed_by=BOTH, awaiting_side=svc.SIDE_FROM
		)
		self.assertEqual(svc._acted_sides(doc, BOTH), {svc.SIDE_TO})
		doc.status = svc.STATUS_CONFIRMED
		self.assertEqual(svc._acted_sides(doc, BOTH), set())

	def test_the_same_side_again_is_allowed(self):
		# both@ declared as Dokki; the factory changed it back to Dokki: both@ answers for Dokki.
		doc = _dokki_received_from_factory(
			declared_by=BOTH, last_proposed_by="factory@jarz.test", awaiting_side=svc.SIDE_TO, was_changed=1
		)
		self.assertTrue(svc._can_respond(doc, _both_sides_actor()))
		_respond(_both_sides_actor(), doc, "reject")
		self.assertEqual(doc.status, svc.STATUS_REJECTED)

	def test_the_latest_proposal_rule_stays(self):
		doc = _dokki_received_from_factory(declared_by="x@jarz.test", last_proposed_by=BOTH)
		with self.assertRaises(frappe.PermissionError):
			_respond(_both_sides_actor(), doc, "confirm")

	def test_every_one_to_one_action_is_logged(self):
		doc = _dokki_received_from_factory()
		_respond(base._factory_actor(), doc, "change", lines=[{"item_code": "JAR-L", "qty": 10}])
		entry = _entries(doc)[-1]
		self.assertEqual(
			(entry["user"], entry["side"], entry["action"], entry["at"], entry["as_test"]),
			("factory@jarz.test", svc.SIDE_FROM, svc.ACTION_CHANGE, "2026-12-02 12:00:00", False),
		)

	def test_a_new_handover_logs_its_declarer(self):
		built = {}

		class _Inserted:
			name = "HND-2026-00042"

			def __init__(self):
				self.flags = types.SimpleNamespace()

			def insert(self, ignore_permissions=False):
				pass

		def fake_get_doc(payload):
			built["payload"] = payload
			return _Inserted()

		with (
			patch.object(svc.frappe, "get_doc", side_effect=fake_get_doc),
			patch.object(svc, "_item_meta", side_effect=_item_meta),
			patch.object(svc, "_warehouse_company", return_value="JARZ"),
			patch.object(svc, "_enqueue_push"),
			patch.object(svc.frappe, "session", types.SimpleNamespace(user="manager@jarz.test")),
		):
			svc.create_manager_handover(FACTORY, DOKKI, [{"item_code": "JAR-L", "qty": 5}])
			manager_log = json.loads(built["payload"]["actor_log"])
			svc._insert_handover(
				from_warehouse=FACTORY,
				to_warehouse=DOKKI,
				declared_side=svc.SIDE_TO,
				source=svc.SOURCE_BRANCH,
				lines={"JAR-L": 3.0},
				user=TESTER,
				as_test=True,
			)
			test_log = json.loads(built["payload"]["actor_log"])
		self.assertEqual(
			[(e["user"], e["side"], e["action"], e["as_test"]) for e in manager_log],
			[("manager@jarz.test", svc.SIDE_FROM, svc.ACTION_DECLARE, False)],
		)
		self.assertEqual(
			[(e["user"], e["side"], e["action"], e["as_test"]) for e in test_log],
			[(TESTER, svc.SIDE_TO, svc.ACTION_DECLARE, True)],
		)


class TestSideTesterSwitch(unittest.TestCase):
	def test_act_as_without_the_role_is_refused(self):
		for act_as in (DOKKI, FACTORY, "Nowhere - J"):
			with self.assertRaises(frappe.PermissionError):
				svc._Actor(
					user="manager@jarz.test",
					roles=["Stock Manager"],
					sides=_sides(),
					assigned_profiles=[],
					open_profiles=[],
					act_as=act_as,
				)
		# "manager" (or nothing) is everyone's real roles.
		manager = svc._Actor(
			user="manager@jarz.test",
			roles=["Stock Manager"],
			sides=_sides(),
			assigned_profiles=[],
			open_profiles=[],
			act_as="manager",
		)
		self.assertTrue(manager.is_manager)
		self.assertFalse(manager.switched)

	def test_build_actor_passes_act_as_through(self):
		with (
			patch.object(svc.frappe, "session", types.SimpleNamespace(user="manager@jarz.test")),
			patch.object(svc.frappe, "get_roles", return_value=["Stock Manager"]),
			patch.object(svc, "_load_sides", return_value=_sides()),
			patch.object(svc, "get_user_pos_profiles", return_value=[]),
			patch.object(svc, "_open_shift_profiles", return_value=set()),
		):
			with self.assertRaises(frappe.PermissionError):
				svc._build_actor(None, act_as=DOKKI)
			self.assertFalse(svc._build_actor(None, act_as="manager").switched)

	def test_an_unknown_warehouse_is_a_clear_error(self):
		with self.assertRaises(frappe.ValidationError) as ctx:
			_tester(act_as="Nowhere - J")
		self.assertIn("Nowhere - J", str(ctx.exception))

	def test_act_as_a_branch_is_exactly_that_branch_on_shift(self):
		tester = _tester(act_as=DOKKI)
		self.assertTrue(tester.switched)
		self.assertFalse(tester.is_manager)
		self.assertFalse(tester.is_production)
		self.assertFalse(tester.can_direct)
		self.assertEqual(tester.pos_profile, "Dokki")
		self.assertEqual(tester.assigned_profiles, {"Dokki"})
		self.assertEqual(tester.open_profiles, {"Dokki"})
		self.assertEqual(tester.shift_warehouses, {DOKKI: "Dokki"})
		self.assertEqual(tester.my_scope(), {DOKKI})
		self.assertTrue(tester.can_act_for(DOKKI))
		self.assertFalse(tester.can_act_for(FACTORY))
		self.assertFalse(tester.can_act_for(ZAMALEK))
		# A profile of another branch is replaced by the switched branch's own.
		self.assertEqual(_tester(act_as=DOKKI, pos_profile="Zamalek").pos_profile, "Dokki")

	def test_act_as_the_factory_is_only_the_factory(self):
		tester = _tester(act_as=FACTORY)
		self.assertTrue(tester.is_production)
		self.assertFalse(tester.is_manager)
		self.assertFalse(tester.can_direct)
		self.assertIsNone(tester.pos_profile)
		self.assertEqual(tester.my_scope(), {FACTORY})
		self.assertTrue(tester.can_act_for(FACTORY))
		self.assertFalse(tester.can_act_for(DOKKI))

	def test_context_while_switched(self):
		with patch.object(svc, "_build_actor", return_value=_tester(act_as=DOKKI)):
			ctx = svc.get_context("Dokki", act_as=DOKKI)
		self.assertEqual(
			ctx["my_sides"],
			[{"warehouse": DOKKI, "label": "Dokki", "kind": "branch", "pos_profile": "Dokki"}],
		)
		self.assertFalse(ctx["can_manage"])
		self.assertFalse(ctx["can_match_transit"])
		self.assertFalse(ctx["can_post_direct"])
		self.assertTrue(ctx["can_switch_side"])
		self.assertEqual(ctx["acting_as"], {"key": DOKKI, "label": "Dokki", "kind": "branch"})
		self.assertEqual(
			[(o["key"], o["kind"]) for o in ctx["switch_options"]],
			[("manager", "manager"), (FACTORY, "factory"), (DOKKI, "branch"), (ZAMALEK, "branch")],
		)

		with patch.object(svc, "_build_actor", return_value=_tester(act_as=FACTORY)):
			ctx = svc.get_context("Dokki")
		self.assertEqual([s["warehouse"] for s in ctx["my_sides"]], [FACTORY])
		self.assertEqual(ctx["acting_as"]["kind"], "factory")

		with patch.object(svc, "_build_actor", return_value=_tester()):
			ctx = svc.get_context()
		self.assertIsNone(ctx["acting_as"])
		self.assertTrue(ctx["can_manage"])
		self.assertTrue(ctx["can_post_direct"])
		self.assertEqual(len(ctx["switch_options"]), 4)

	def test_a_tester_plays_both_sides_and_every_step_is_labelled(self):
		# The tester declared as the factory (under a switch), then answers as Dokki.
		doc = _factory_sends_to_dokki(
			declared_by=TESTER,
			last_proposed_by=TESTER,
			actor_log=_log((TESTER, svc.SIDE_FROM, "declare", True)),
		)
		# Unswitched, the same person is a manager: no branch side.
		self.assertFalse(svc._can_respond(doc, _tester()))
		as_dokki = _tester(act_as=DOKKI)
		self.assertTrue(svc._can_respond(doc, as_dokki))
		result = _respond(as_dokki, doc, "confirm")
		self.assertEqual(doc.status, svc.STATUS_CONFIRMED)
		self.assertEqual(
			[(e["side"], e["action"], e["as_test"]) for e in _entries(doc)],
			[(svc.SIDE_FROM, "declare", True), (svc.SIDE_TO, svc.ACTION_CONFIRM, True)],
		)
		self.assertEqual(
			[(a["user_name"], a["side_label"], a["action"]) for a in result["handover"]["test_actions"]],
			[(TESTER, "Factory", "declare"), (TESTER, "Dokki", svc.ACTION_CONFIRM)],
		)

	def test_a_tester_declares_as_test(self):
		case = base.TestStockHandoverDeclare("test_out_needs_no_counterpart")
		_result, captured, _push = case._declare(_tester(act_as=FACTORY), "out", my=FACTORY, other=None)
		self.assertTrue(captured["as_test"])
		self.assertEqual(captured["source"], svc.SOURCE_FACTORY)
		_result, captured, _push = case._declare(_branch_actor(), "in")
		self.assertFalse(captured["as_test"])

	def test_the_api_forwards_act_as_only_when_sent(self):
		with patch.object(handover_api.service, "respond", return_value={"ok": True}) as respond:
			handover_api.respond("HND-1", "confirm", act_as=DOKKI)
			handover_api.respond("HND-1", "confirm")
		self.assertEqual(respond.call_args_list[0].kwargs["act_as"], DOKKI)
		self.assertNotIn("act_as", respond.call_args_list[1].kwargs)
		with patch.object(handover_api.service, "list_handovers", return_value={}) as listing:
			handover_api.list_handovers(act_as=FACTORY)
		self.assertEqual(listing.call_args.kwargs["act_as"], FACTORY)


class TestBranchPushRecipients(unittest.TestCase):
	def test_a_branch_push_goes_to_whoever_is_on_shift(self):
		with (
			patch.object(
				svc.frappe, "get_all", return_value=["mona@jarz.test", "Guest", "dokki@jarz.test"]
			) as get_all,
			patch.object(svc, "get_users_for_pos_profiles", return_value=["staff@jarz.test"]) as assigned,
		):
			users = svc._side_recipients(DOKKI, _sides())
		self.assertEqual(users, ["dokki@jarz.test", "mona@jarz.test"])
		filters = get_all.call_args.kwargs["filters"]
		self.assertEqual(filters["pos_profile"], ["in", ["Dokki"]])
		self.assertEqual((filters["status"], filters["docstatus"]), ("Open", 1))
		assigned.assert_not_called()

	def test_with_nobody_on_shift_the_branch_staff_who_are_not_managers(self):
		with (
			patch.object(svc.frappe, "get_all", return_value=[]),
			patch.object(
				svc,
				"get_users_for_pos_profiles",
				return_value=["staff@jarz.test", "manager@jarz.test", "Guest"],
			),
			patch(
				"jarz_pos.api.notifications._get_users_with_roles", return_value=["manager@jarz.test"]
			) as roles,
		):
			users = svc._side_recipients(DOKKI, _sides())
		self.assertEqual(users, ["staff@jarz.test"])
		self.assertEqual(set(roles.call_args.args[0]), set(ROLES.STOCK_TRANSFER))

	def test_the_factory_side_is_unchanged(self):
		with patch(
			"jarz_pos.api.notifications._get_users_with_roles", return_value=["factory@jarz.test"]
		) as roles:
			self.assertEqual(svc._side_recipients(FACTORY, _sides()), ["factory@jarz.test"])
		self.assertEqual(set(roles.call_args.args[0]), set(ROLES.PRODUCTION_EXECUTE))


if __name__ == "__main__":
	unittest.main()
