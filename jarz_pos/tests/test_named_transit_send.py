"""Tests for the named transit send (owner decision 2026-12-03).

A sender may NAME the destination of a transit send (``intended_to_warehouse``). The
destination then confirms it with an exact receipt and it posts with no manager; a
mismatch stays a pool receipt, and the destination can say "not ours". Fully mocked like
``test_transit_match``: no row, no DocType and no Stock Entry is created.
"""

import contextlib
import json
import types
import unittest
from datetime import datetime
from unittest.mock import patch

import frappe

from jarz_pos.api import transfer as transfer_api
from jarz_pos.services import stock_handover as svc
from jarz_pos.tests.test_api_stock_handover import (
	DOKKI,
	ZAMALEK,
	_branch_actor,
	_item_meta,
	_manager_actor,
	_pending,
	_receipt,
)
from jarz_pos.tests.test_transit_match import HELIOPOLIS, TRANSIT, _tsend

_NOW_PATCH = patch.object(svc, "_now", return_value=datetime(2026, 12, 3, 12, 0, 0))


def setUpModule():
	_NOW_PATCH.start()


def tearDownModule():
	_NOW_PATCH.stop()


def _named_send(intended=ZAMALEK, qty=10.0, **extra):
	"""Dokki's transit send naming *intended* (default Zamalek)."""
	return _tsend(qty=qty, intended_to_warehouse=intended, **extra)


def _zamalek(user="zamalek@jarz.test"):
	return _branch_actor(user=user, profile="Zamalek")


class _SE:
	def __init__(self, name="MAT-STE-2026-00099"):
		self.name = name
		self.items = []
		self.flags = types.SimpleNamespace()

	def append(self, key, row):
		self.items.append(row)


class _Record:
	def __init__(self, payload, sink):
		self.payload = payload
		self.flags = types.SimpleNamespace()
		self._sink = sink

	def insert(self, ignore_permissions=False):
		self._sink.append(self.payload)


# ---------------------------------------------------------------------------
# 1. A named send
# ---------------------------------------------------------------------------


class TestNamedDeclare(unittest.TestCase):
	def _declare(self, counterpart, actor=None, column=True):
		actor = actor or _branch_actor()
		captured = {}

		def fake_insert(**kwargs):
			captured.update(kwargs)
			return _pending(
				kwargs["user"],
				kwargs["declared_side"],
				from_wh=kwargs["from_warehouse"],
				to_wh=None,
				qty=next(iter(kwargs["lines"].values())),
				kind=svc.DOC_KIND_DISPATCH,
				awaiting_side=svc.SIDE_MANAGER,
				intended_to_warehouse=kwargs.get("intended_to"),
			)

		with (
			patch.object(svc, "_build_actor", return_value=actor),
			patch.object(svc, "_has_intended_column", return_value=column),
			patch.object(svc, "_dispatch_item_codes", return_value={"JAR-L"}),
			patch.object(svc, "_insert_handover", side_effect=fake_insert),
			patch.object(svc, "_pending_dispatch_sources", return_value=set()),
			patch.object(svc, "_enqueue_push") as push,
			patch.object(svc, "_notify_transit_managers") as managers,
			patch.object(svc, "_user_names", return_value={}),
			patch.object(svc, "_warehouse_company", return_value="JARZ"),
			patch.object(svc, "_resolve_transit_warehouse", return_value=TRANSIT),
			patch.object(svc, "_post_transit_entry", return_value="MAT-STE-T1") as post,
		):
			try:
				result = svc.declare(
					DOKKI, counterpart, "out", [{"item_code": "JAR-L", "qty": 10}], pos_profile="Dokki"
				)
			finally:
				self.captured, self.push, self.managers, self.post = captured, push, managers, post
		return result

	def test_a_named_send_stores_the_destination_and_still_posts_to_transit(self):
		result = self._declare(ZAMALEK)
		self.assertEqual(self.captured["intended_to"], ZAMALEK)
		# A transit send keeps NO To warehouse: the destination lives in its own field.
		self.assertIsNone(self.captured["to_warehouse"])
		self.assertEqual(self.captured["kind"], svc.DOC_KIND_DISPATCH)
		self.post.assert_called_once()
		handover = result["handover"]
		self.assertEqual(handover["transit_entry"], "MAT-STE-T1")
		self.assertIsNone(handover["to_warehouse"])
		self.assertEqual(handover["intended_to"], ZAMALEK)
		self.assertEqual(handover["intended_to_label"], "Zamalek")
		self.assertFalse(result["auto_matched"])

	def test_a_named_send_tells_the_destination_and_still_the_managers(self):
		self._declare(ZAMALEK)
		events = [c.args[1] for c in self.push.call_args_list]
		self.assertEqual(events, [svc.EVENT_NAMED_SEND])
		self.managers.assert_called_once()

	def test_a_blank_destination_is_exactly_todays_send(self):
		for blank in (None, "", "  "):
			result = self._declare(blank)
			self.assertIsNone(self.captured["intended_to"])
			self.assertIsNone(result["handover"]["intended_to"])
			self.assertEqual([c.args[1] for c in self.push.call_args_list], [])
			self.managers.assert_called_once()
			self.post.assert_called_once()

	def test_the_destination_must_be_a_known_side_other_than_the_sender(self):
		with self.assertRaises(frappe.ValidationError):
			self._declare(DOKKI)
		with self.assertRaises(frappe.ValidationError):
			self._declare("Mars - J")
		self.post.assert_not_called()

	def test_a_named_send_waits_for_the_migrate(self):
		with self.assertRaises(frappe.ValidationError):
			self._declare(ZAMALEK, column=False)
		self.post.assert_not_called()


# ---------------------------------------------------------------------------
# 2. The destination confirms
# ---------------------------------------------------------------------------


class TestDestinationConfirms(unittest.TestCase):
	def _receive(
		self,
		send,
		qty=10.0,
		actor=None,
		answers_send="HND-S1",
		open_sends=None,
		post_side_effect=None,
		dead=(),
	):
		actor = actor or _zamalek()
		by_name = {send.name: send}
		se = _SE()
		records = []
		locks = []

		def fake_insert(**kwargs):
			return _receipt(
				kwargs["user"],
				kwargs["to_warehouse"],
				from_wh=kwargs["from_warehouse"],
				qty=qty,
				name="HND-R1",
			)

		def fake_lock(name):
			locks.append(name)
			if name not in by_name:
				raise frappe.DoesNotExistError(name)
			return by_name[name]

		def fake_get_all(doctype, **kw):
			return open_sends if open_sends is not None else []

		patches = {
			"build_actor": patch.object(svc, "_build_actor", return_value=actor),
			"column": patch.object(svc, "_has_intended_column", return_value=True),
			"allowed": patch.object(svc, "_allowed_item_codes", return_value={"JAR-L"}),
			"insert": patch.object(svc, "_insert_handover", side_effect=fake_insert),
			"lock": patch.object(svc, "_lock", side_effect=fake_lock),
			"live": patch.object(
				svc, "_live_transit_entries", side_effect=lambda names: set(names) - set(dead)
			),
			"sources": patch.object(svc, "_transit_sources", return_value={DOKKI}),
			"dispatch_sources": patch.object(svc, "_pending_dispatch_sources", return_value={DOKKI}),
			"meta": patch.object(svc, "_item_meta", side_effect=_item_meta),
			"log": patch.object(svc, "_safe_log"),
			"names": patch.object(svc, "_user_names", return_value={}),
			"push": patch.object(svc, "_enqueue_push"),
			"managers": patch.object(svc, "_notify_transit_managers"),
			"balanced": patch.object(svc, "_maybe_push_balanced"),
			"closed": patch.object(svc, "_after_dispatch_closed"),
			"get_all": patch.object(svc.frappe, "get_all", side_effect=fake_get_all),
			"build": patch.object(transfer_api, "_build_material_transfer", return_value=se),
			"post": patch.object(
				transfer_api, "_insert_and_submit_stock_entry", side_effect=post_side_effect
			),
			"savepoint": patch.object(svc.frappe.db, "savepoint"),
			"rollback": patch.object(svc.frappe.db, "rollback"),
			"get_doc": patch.object(
				svc.frappe, "get_doc", side_effect=lambda payload: _Record(payload, records)
			),
		}
		with contextlib.ExitStack() as stack:
			m = {key: stack.enter_context(p) for key, p in patches.items()}
			try:
				result = svc.declare(
					ZAMALEK,
					DOKKI,
					"in",
					[{"item_code": "JAR-L", "qty": qty}],
					pos_profile="Zamalek",
					answers_send=answers_send,
				)
			finally:
				self.se, self.build, self.post, self.push = se, m["build"], m["post"], m["push"]
				self.managers, self.closed_cb, self.records, self.locks = (
					m["managers"],
					m["closed"],
					records,
					locks,
				)
		return result

	def test_an_exact_receipt_posts_transit_to_receiver_with_no_manager(self):
		send = _named_send()
		result = self._receive(send)

		self.assertTrue(result["auto_matched"])
		self.assertEqual(result["send"], "HND-S1")
		self.assertEqual(result["stock_entry"], self.se.name)
		self.assertEqual(result["handover"]["status"], svc.STATUS_CONFIRMED)
		# ONE Material Transfer: transit -> the receiver.
		self.build.assert_called_once()
		self.assertEqual(
			self.build.call_args.args[:3], (TRANSIT, ZAMALEK, [{"item_code": "JAR-L", "qty": 10.0}])
		)
		self.post.assert_called_once()
		# Matched quantities are recorded exactly as a manager approval records them.
		self.assertEqual(send.status, svc.STATUS_CONFIRMED)
		self.assertEqual(send.items[0].matched_qty, 10.0)
		self.assertEqual(svc._line_remaining(send.items[0]), 0.0)
		self.assertEqual(send.confirmed_by, "zamalek@jarz.test")
		self.assertEqual(len(self.records), 1)
		self.assertEqual(self.records[0]["dispatch"], "HND-S1")
		self.assertEqual(self.records[0]["qty"], 10.0)
		self.assertEqual(self.records[0]["target_warehouse"], ZAMALEK)
		self.assertEqual(self.records[0]["approved_by"], "zamalek@jarz.test")
		# No manager anywhere: nobody is asked to match, the sender is told.
		self.managers.assert_not_called()
		self.assertEqual([c.args[1] for c in self.push.call_args_list], [svc.EVENT_NAMED_CONFIRMED])
		self.closed_cb.assert_called_once()
		self.assertEqual(self.locks, ["HND-S1"])

	def test_the_trail_says_the_destination_confirmed_a_named_send(self):
		send = _named_send()
		self._receive(send)
		log = json.loads(send.actor_log)
		self.assertEqual(log[-1]["action"], svc.ACTION_CONFIRM_NAMED)
		self.assertEqual(log[-1]["user"], "zamalek@jarz.test")
		self.assertEqual(log[-1]["side"], svc.SIDE_TO)

	def test_the_receipt_note_marks_a_destination_confirmation(self):
		send = _named_send()
		result = self._receive(send)
		self.assertIn("named send", result["handover"]["match_note"])
		self.assertIn("no manager", result["handover"]["match_note"])
		self.assertTrue(result["handover"]["match_note"].startswith(svc._TRANSIT_NOTE_PREFIX))

	def test_a_quantity_mismatch_stays_a_pool_receipt(self):
		send = _named_send()
		result = self._receive(send, qty=8.0)
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "quantity_mismatch")
		self.assertEqual(result["handover"]["status"], svc.STATUS_PENDING)
		self.build.assert_not_called()
		self.assertEqual(send.status, svc.STATUS_PENDING)
		self.assertEqual(send.items[0].matched_qty if hasattr(send.items[0], "matched_qty") else 0, 0)
		# Today's path: a manager approves it on the transit board.
		self.managers.assert_called_once()

	def test_a_different_item_set_does_not_match(self):
		send = _named_send()
		send.items.append(type(send.items[0])(**{**send.items[0].__dict__, "item_code": "JAR-M", "qty": 2.0}))
		result = self._receive(send)
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "quantity_mismatch")

	def test_a_send_naming_another_warehouse_does_not_match(self):
		send = _named_send(intended=HELIOPOLIS)
		result = self._receive(send)
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "not_named_to_you")
		self.build.assert_not_called()

	def test_an_unnamed_send_does_not_match(self):
		result = self._receive(_tsend())
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "not_named_to_you")

	def test_the_senders_own_person_cannot_confirm_it(self):
		send = _named_send()
		actor = _branch_actor(user="dokki@jarz.test", profile="Zamalek")
		result = self._receive(send, actor=actor)
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "same_person")
		self.build.assert_not_called()

	def test_a_send_that_already_moved_does_not_match(self):
		send = _named_send()
		send.items[0].matched_qty = 2.0
		result = self._receive(send, qty=8.0)
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "already_moved")
		self.build.assert_not_called()

	def test_a_send_no_longer_pending_does_not_match(self):
		send = _named_send(status=svc.STATUS_CANCELLED)
		result = self._receive(send)
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "not_pending")

	def test_a_cancelled_transit_entry_does_not_match(self):
		send = _named_send()
		result = self._receive(send, dead=("MAT-STE-T1",))
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "transit_cancelled")

	def test_an_unknown_send_name_is_just_a_pool_receipt(self):
		result = self._receive(_named_send(), answers_send="HND-NOPE")
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["handover"]["status"], svc.STATUS_PENDING)

	def test_a_transfer_that_cannot_post_leaves_a_pool_receipt(self):
		send = _named_send()
		result = self._receive(send, post_side_effect=frappe.ValidationError("no stock"))
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["auto_match_reason"], "transfer_not_posted")
		self.assertEqual(result["handover"]["status"], svc.STATUS_PENDING)
		self.assertEqual(send.status, svc.STATUS_PENDING)
		self.assertEqual(self.records, [])

	def test_without_answers_send_the_only_open_send_naming_me_matches(self):
		send = _named_send()
		result = self._receive(
			send, answers_send=None, open_sends=[{"name": "HND-S1", "intended_to_warehouse": ZAMALEK}]
		)
		self.assertTrue(result["auto_matched"])
		self.assertEqual(send.status, svc.STATUS_CONFIRMED)

	def test_without_answers_send_two_open_sends_never_guess(self):
		send = _named_send()
		result = self._receive(
			send,
			answers_send=None,
			open_sends=[
				{"name": "HND-S1", "intended_to_warehouse": ZAMALEK},
				{"name": "HND-S2", "intended_to_warehouse": None},
			],
		)
		self.assertFalse(result["auto_matched"])
		self.assertEqual(result["handover"]["status"], svc.STATUS_PENDING)
		self.build.assert_not_called()

	def test_without_answers_send_a_send_naming_someone_else_never_matches(self):
		send = _named_send(intended=HELIOPOLIS)
		result = self._receive(
			send, answers_send=None, open_sends=[{"name": "HND-S1", "intended_to_warehouse": HELIOPOLIS}]
		)
		self.assertFalse(result["auto_matched"])
		self.assertNotIn("auto_match_reason", result)

	def test_a_manager_approval_still_works_through_the_shared_posting(self):
		# approve_receipt posts through the same helpers; the manager path keeps its checks.
		send = _named_send()
		rcpt = _receipt("zamalek@jarz.test", ZAMALEK, from_wh=DOKKI, qty=6.0, name="HND-R9")
		by_name = {send.name: send, rcpt.name: rcpt}
		se, records = _SE(), []
		with (
			patch.object(svc, "_build_actor", return_value=_manager_actor()),
			patch.object(svc, "_lock", side_effect=lambda n: by_name[n]),
			patch.object(svc, "_transit_sources", return_value={DOKKI}),
			patch.object(svc, "_live_transit_entries", side_effect=lambda names: set(names)),
			patch.object(svc, "_item_meta", side_effect=_item_meta),
			patch.object(svc, "_safe_log"),
			patch.object(svc, "_enqueue_push"),
			patch.object(svc, "_after_dispatch_closed"),
			patch.object(transfer_api, "_build_material_transfer", return_value=se),
			patch.object(transfer_api, "_insert_and_submit_stock_entry"),
			patch.object(svc.frappe.db, "savepoint"),
			patch.object(svc.frappe.db, "rollback"),
			patch.object(svc.frappe.db, "get_value", return_value=3),
			patch.object(svc.frappe, "get_doc", side_effect=lambda payload: _Record(payload, records)),
		):
			result = svc.approve_receipt(
				"HND-R9",
				[{"item_code": "JAR-L", "dispatch": "HND-S1", "source_warehouse": DOKKI, "qty": 6}],
			)
		self.assertEqual(result["receipt"], "HND-R9")
		self.assertEqual(rcpt.status, svc.STATUS_CONFIRMED)
		self.assertEqual(send.items[0].matched_qty, 6.0)
		self.assertNotIn("named send", rcpt.match_note)
		self.assertEqual(len(records), 1)


# ---------------------------------------------------------------------------
# 3. "Not ours"
# ---------------------------------------------------------------------------


class TestDeclineNamedSend(unittest.TestCase):
	def _decline(self, send, actor, reason=None):
		with (
			patch.object(svc, "_build_actor", return_value=actor),
			patch.object(svc, "_lock", return_value=send),
			patch.object(svc, "_enqueue_push") as push,
			patch.object(svc, "_user_names", return_value={}),
			patch.object(svc, "_pending_dispatch_sources", return_value=set()),
		):
			try:
				return svc.decline_named_send(send.name, reason=reason)
			finally:
				self.push = push

	def test_the_named_destination_clears_the_name_and_nothing_posts(self):
		send = _named_send()
		with patch.object(transfer_api, "_insert_and_submit_stock_entry") as post:
			result = self._decline(send, _zamalek(), reason="not for us")
		post.assert_not_called()
		self.assertIsNone(send.intended_to_warehouse)
		self.assertEqual(send.status, svc.STATUS_PENDING)
		# Still an ordinary transit send the managers match.
		self.assertTrue(svc._is_transit_send(send))
		self.assertIsNone(result["handover"]["intended_to"])
		self.assertEqual(send.saved, 1)
		self.assertIn("Not ours", send.match_note)
		self.assertIn("not for us", send.match_note)
		log = json.loads(send.actor_log)
		self.assertEqual(log[-1]["action"], svc.ACTION_DECLINE_NAMED)
		self.assertEqual(log[-1]["side"], svc.SIDE_TO)
		self.assertEqual([c.args[1] for c in self.push.call_args_list], [svc.EVENT_NAMED_DECLINED])

	def test_the_sender_cannot_decline(self):
		send = _named_send()
		with self.assertRaises(frappe.PermissionError):
			self._decline(send, _branch_actor())
		self.assertEqual(send.intended_to_warehouse, ZAMALEK)

	def test_a_manager_cannot_decline(self):
		send = _named_send()
		with self.assertRaises(frappe.PermissionError):
			self._decline(send, _manager_actor())
		self.assertEqual(send.intended_to_warehouse, ZAMALEK)

	def test_another_branch_cannot_decline(self):
		send = _named_send()
		with self.assertRaises(frappe.PermissionError):
			self._decline(send, _branch_actor(user="heli@jarz.test", profile="Dokki"))
		self.assertEqual(send.intended_to_warehouse, ZAMALEK)

	def test_the_senders_own_person_at_the_destination_cannot_decline(self):
		send = _named_send()
		with self.assertRaises(frappe.PermissionError):
			self._decline(send, _branch_actor(user="dokki@jarz.test", profile="Zamalek"))
		self.assertEqual(send.intended_to_warehouse, ZAMALEK)

	def test_an_unnamed_send_has_nothing_to_decline(self):
		with self.assertRaises(frappe.ValidationError):
			self._decline(_tsend(), _zamalek())

	def test_a_closed_send_has_nothing_to_decline(self):
		with self.assertRaises(frappe.ValidationError):
			self._decline(_named_send(status=svc.STATUS_CONFIRMED), _zamalek())


# ---------------------------------------------------------------------------
# 4. What the lists show
# ---------------------------------------------------------------------------


class TestNamedSendListing(unittest.TestCase):
	def _row(self, send, actor):
		with (
			patch.object(svc, "_user_names", return_value={}),
			patch.object(svc, "_pending_dispatch_sources", return_value={DOKKI}),
		):
			return svc._serialize_doc(send, actor)

	def test_the_destination_sees_an_incoming_named_send_it_can_confirm_or_decline(self):
		row = self._row(_named_send(), _zamalek())
		self.assertEqual(row["intended_to"], ZAMALEK)
		self.assertEqual(row["intended_to_label"], "Zamalek")
		self.assertTrue(row["incoming_named_send"])
		self.assertTrue(row["can_confirm_named"])
		self.assertTrue(row["can_decline_named"])
		self.assertEqual(row["items"][0]["remaining"], 10.0)

	def test_remaining_quantities_follow_what_already_moved(self):
		send = _named_send()
		send.items[0].matched_qty = 4.0
		row = self._row(send, _zamalek())
		self.assertEqual(row["items"][0]["remaining"], 6.0)
		self.assertTrue(row["incoming_named_send"])
		self.assertFalse(row["can_confirm_named"])
		self.assertTrue(row["can_decline_named"])

	def test_the_sender_sees_the_route_but_cannot_answer_it(self):
		row = self._row(_named_send(), _branch_actor())
		self.assertEqual(row["intended_to_label"], "Zamalek")
		self.assertEqual(row["from_label"], "Dokki")
		self.assertFalse(row["incoming_named_send"])
		self.assertFalse(row["can_confirm_named"])
		self.assertFalse(row["can_decline_named"])

	def test_a_manager_sees_the_route_but_is_not_a_branch(self):
		row = self._row(_named_send(), _manager_actor())
		self.assertEqual(row["intended_to"], ZAMALEK)
		self.assertFalse(row["incoming_named_send"])
		self.assertFalse(row["can_confirm_named"])

	def test_an_unnamed_send_has_no_destination(self):
		row = self._row(_tsend(), _zamalek())
		self.assertIsNone(row["intended_to"])
		self.assertIsNone(row["intended_to_label"])
		self.assertFalse(row["incoming_named_send"])

	def test_the_senders_person_at_the_destination_cannot_confirm(self):
		row = self._row(_named_send(), _branch_actor(user="dokki@jarz.test", profile="Zamalek"))
		self.assertTrue(row["incoming_named_send"])
		self.assertFalse(row["can_confirm_named"])
		self.assertFalse(row["can_decline_named"])

	def test_list_handovers_puts_it_in_the_destinations_waiting_for_me(self):
		send = _named_send()
		items = {send.name: [dict(r.__dict__) for r in send.items]}

		def fake_get_all(doctype, filters=None, or_filters=None, **kw):
			if filters and filters.get("status") == svc.STATUS_PENDING:
				self.or_filters = or_filters
				return [send]
			return []

		with (
			patch.object(svc, "_build_actor", return_value=_zamalek()),
			patch.object(svc, "_has_intended_column", return_value=True),
			patch.object(svc.frappe, "get_all", side_effect=fake_get_all),
			patch.object(svc, "_load_items", return_value=items),
			patch.object(svc, "_pending_dispatch_sources", return_value={DOKKI}),
			patch.object(svc, "_user_names", return_value={}),
		):
			out = svc.list_handovers(my_warehouse=ZAMALEK, pos_profile="Zamalek")
		self.assertIn([svc.DOCTYPE, "intended_to_warehouse", "in", [ZAMALEK]], self.or_filters)
		self.assertEqual([r["name"] for r in out["waiting_for_me"]], ["HND-S1"])
		row = out["waiting_for_me"][0]
		self.assertTrue(row["incoming_named_send"])
		self.assertTrue(row["can_confirm_named"])

	def test_the_manager_board_still_lists_a_named_send_with_its_route(self):
		send = {
			"name": "HND-S1",
			"status": svc.STATUS_PENDING,
			"kind": svc.DOC_KIND_DISPATCH,
			"from_warehouse": DOKKI,
			"intended_to_warehouse": ZAMALEK,
			"declared_by": "dokki@jarz.test",
			"declared_at": "2026-12-03 08:00:00",
			"transit_entry": "MAT-STE-T1",
			"transit_warehouse": TRANSIT,
			"modified": "2026-12-03 08:00:00",
		}
		items = {"HND-S1": [{"item_code": "JAR-L", "item_name": "Large Jar", "stock_uom": "Nos", "qty": 10}]}
		with (
			patch.object(svc, "_build_actor", return_value=_manager_actor()),
			patch.object(svc, "_load_transit_pool", return_value=([send], [])),
			patch.object(svc, "_load_transit_items", return_value=items),
			patch.object(svc, "_user_names", return_value={}),
			patch.object(svc, "_transit_affinity", return_value={}),
		):
			board = svc.get_transit_board()
		self.assertEqual(len(board["sends"]), 1)
		self.assertEqual(board["sends"][0]["intended_to"], ZAMALEK)
		self.assertEqual(board["sends"][0]["intended_to_label"], "Zamalek")
		self.assertTrue(board["sends"][0]["can_act"])


class TestNamedSendCancel(unittest.TestCase):
	def test_its_declarer_can_still_cancel_a_named_send(self):
		send = _named_send()
		with (
			patch.object(svc, "_build_actor", return_value=_branch_actor()),
			patch.object(svc, "_lock_with_group", return_value=(send, True)),
			patch.object(svc, "_cancel_stock_entry") as cancel_se,
			patch.object(svc, "_after_dispatch_closed"),
			patch.object(svc, "_pending_dispatch_sources", return_value=set()),
			patch.object(svc, "_user_names", return_value={}),
			patch.object(svc, "_safe_log"),
			patch.object(svc.frappe.db, "savepoint"),
			patch.object(svc.frappe.db, "rollback"),
		):
			svc.cancel(send.name)
		cancel_se.assert_called_once_with("MAT-STE-T1")
		self.assertEqual(send.status, svc.STATUS_CANCELLED)
