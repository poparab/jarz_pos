"""Amendment right before Out for Delivery: carry a Delivery Trip and a partner fee row.

Owner request 2026-12-05: staff must be able to swap a flavour when the order is
already on a (not yet dispatched) Delivery Trip, or is an online-paid
sales-partner order. Pure mock tests in the style of
``test_amendment_shipping_request`` (the siteless caveat in the
``siteless-harness-masks-failures`` note applies: these prove the wiring and the
order of operations, not the database behaviour).
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _make_invoice(name="ACC-SINV-TEST-800", state="In Progress", **extra):
	inv = SimpleNamespace(
		name=name,
		docstatus=1,
		grand_total=500.0,
		is_return=0,
		custom_sales_invoice_state=state,
		custom_delivery_trip=None,
		customer="Mohamed",
		items=[],
	)
	inv.__dict__.update(extra)
	inv.get = lambda key, default=None: inv.__dict__.get(key, default)
	return inv


def _frappe(*, trip_status="Created", get_all=None):
	"""A frappe double whose DB answers: trip status, plus per-doctype get_all rows."""
	mf = MagicMock()
	mf._ = lambda x: x
	rows = get_all or {}
	mf.get_all.side_effect = lambda doctype, **kw: rows.get(doctype, [])
	mf.db.get_value.side_effect = lambda doctype, name=None, field=None, *a, **kw: (
		trip_status if doctype == "Delivery Trip" else None
	)
	return mf


def _eligibility(inv, mf):
	from jarz_pos.api.manager import get_invoice_amendment_eligibility

	with (
		patch("jarz_pos.api.manager.frappe", mf),
		patch("jarz_pos.api.manager.evaluate_amendment_payment_migration", return_value={"can_migrate": True}),
	):
		return get_invoice_amendment_eligibility(inv)


class TestEligibility(unittest.TestCase):
	def test_order_on_a_created_trip_is_amendable(self):
		inv = _make_invoice(custom_delivery_trip="TRIP-1")
		out = _eligibility(inv, _frappe(trip_status="Created"))
		self.assertTrue(out["can_amend"], out)

	def test_order_on_a_dispatched_trip_is_still_refused(self):
		inv = _make_invoice(custom_delivery_trip="TRIP-1")
		out = _eligibility(inv, _frappe(trip_status="Out for Delivery"))
		self.assertFalse(out["can_amend"])
		self.assertEqual(out["amendment_block_code"], "delivery_trip_exists")

	def test_trip_still_blocks_every_other_caller(self):
		from jarz_pos.api.manager import get_invoice_hard_mutation_blocker

		inv = _make_invoice(custom_delivery_trip="TRIP-1")
		with patch("jarz_pos.api.manager.frappe", _frappe(trip_status="Created")):
			out = get_invoice_hard_mutation_blocker(inv, ignore_unsettled_partner_transactions=True)
		self.assertEqual(out["mutation_block_code"], "delivery_trip_exists")

	def test_unsettled_partner_row_does_not_block_amendment(self):
		inv = _make_invoice()
		mf = _frappe()

		def _get_all(doctype, **kw):
			if doctype == "Sales Partner Transactions":
				# settled_only narrows the filter; an Unsettled-only invoice has none.
				return ["SPT-1"] if kw.get("filters", {}).get("status") != "Settled" else []
			return []

		mf.get_all.side_effect = _get_all
		self.assertTrue(_eligibility(inv, mf)["can_amend"])

	def test_settled_partner_row_still_blocks(self):
		inv = _make_invoice()
		mf = _frappe()
		mf.get_all.side_effect = lambda doctype, **kw: (
			["SPT-1"] if doctype == "Sales Partner Transactions" else []
		)
		out = _eligibility(inv, mf)
		self.assertFalse(out["can_amend"])
		self.assertEqual(out["amendment_block_code"], "sales_partner_transaction_exists")

	def test_courier_transaction_still_blocks(self):
		inv = _make_invoice(custom_delivery_trip="TRIP-1")
		mf = _frappe()
		mf.get_all.side_effect = lambda doctype, **kw: (["CT-1"] if doctype == "Courier Transaction" else [])
		out = _eligibility(inv, mf)
		self.assertFalse(out["can_amend"])
		self.assertEqual(out["amendment_block_code"], "courier_transaction_exists")

	def test_before_cancel_guard_still_refuses_an_order_on_a_trip(self):
		from jarz_pos.events import sales_invoice as events

		class _Refused(Exception):
			pass

		ev_frappe = MagicMock()
		ev_frappe._ = lambda x: x
		ev_frappe.throw.side_effect = _Refused
		inv = _make_invoice(custom_delivery_trip="TRIP-1")
		with (
			patch("jarz_pos.api.manager.frappe", _frappe(trip_status="Created")),
			patch.object(events, "frappe", ev_frappe),
		):
			with self.assertRaises(_Refused):
				events.block_cancel_if_dispatched(inv)


class TestDetachDeliveryTrip(unittest.TestCase):
	def test_unlinks_db_row_and_in_memory_doc(self):
		from jarz_pos.api.manager import _detach_delivery_trip

		inv = _make_invoice(custom_delivery_trip="TRIP-1", custom_courier_party_type="Employee",
			custom_courier_party="EMP-1", custom_delivery_partner="DP-1")
		mf = _frappe(
			get_all={"Delivery Trip Invoice": [{"name": "row1", "idx": 2, "shipping_expense": 40.0}]}
		)
		with patch("jarz_pos.api.manager.frappe", mf):
			carry = _detach_delivery_trip(inv.name, inv)

		self.assertEqual(carry["trip"], "TRIP-1")
		self.assertEqual(carry["idx"], 2)
		self.assertEqual(carry["courier_party"], "EMP-1")
		self.assertIsNone(inv.custom_delivery_trip, "cancel() writes the loaded value back")
		mf.db.delete.assert_called_once()
		mf.db.set_value.assert_called_with(
			"Sales Invoice", inv.name, "custom_delivery_trip", None, update_modified=False
		)

	def test_no_trip_touches_nothing(self):
		from jarz_pos.api.manager import _detach_delivery_trip

		inv = _make_invoice()
		mf = _frappe()
		with patch("jarz_pos.api.manager.frappe", mf):
			self.assertIsNone(_detach_delivery_trip(inv.name, inv))
		mf.db.delete.assert_not_called()

	def test_a_trip_that_left_aborts(self):
		from jarz_pos.api.manager import _detach_delivery_trip

		class _Abort(Exception):
			pass

		inv = _make_invoice(custom_delivery_trip="TRIP-1")
		mf = _frappe(trip_status="Out for Delivery")
		mf.throw.side_effect = _Abort
		with patch("jarz_pos.api.manager.frappe", mf):
			with self.assertRaises(_Abort):
				_detach_delivery_trip(inv.name, inv)
		mf.db.delete.assert_not_called()


class TestAttachDeliveryTrip(unittest.TestCase):
	def _run(self, trip_status="Created"):
		from jarz_pos.api.manager import _attach_delivery_trip

		trip = MagicMock()
		trip.get.side_effect = lambda k, d=None: {"status": trip_status, "invoices": []}.get(k, d)
		replacement = _make_invoice(
			name="ACC-SINV-TEST-800-1",
			customer_name="Mohamed",
			territory="Nasr City",
			custom_sub_territory="Zone 1",
			grand_total=560.0,
			custom_shipping_expense=45.0,
		)
		mf = MagicMock()
		mf._ = lambda x: x
		mf.throw.side_effect = RuntimeError("abort")
		mf.get_doc.side_effect = lambda doctype, name: trip if doctype == "Delivery Trip" else replacement
		update = MagicMock()
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.services.delivery_handling.update_submitted_sales_invoice_fields", update),
		):
			out = _attach_delivery_trip(
				replacement_invoice_name=replacement.name,
				trip_carry={
					"trip": "TRIP-1",
					"idx": None,
					"shipping_expense": 40.0,
					"courier_party_type": "Employee",
					"courier_party": "EMP-1",
					"delivery_partner": "DP-1",
				},
				logger=MagicMock(),
			)
		return out, trip, update

	def test_repoints_row_with_fresh_copies_and_stamps_courier(self):
		out, trip, update = self._run()
		self.assertEqual(out["trip"], "TRIP-1")
		args = trip.append.call_args.args
		self.assertEqual(args[0], "invoices")
		self.assertEqual(args[1]["invoice"], "ACC-SINV-TEST-800-1")
		self.assertEqual(args[1]["grand_total"], 560.0)
		self.assertEqual(args[1]["shipping_expense"], 45.0)
		trip.save.assert_called_once()
		fields = update.call_args.args[1]
		self.assertEqual(fields["custom_delivery_trip"], "TRIP-1")
		self.assertEqual(fields["custom_courier_party"], "EMP-1")
		self.assertEqual(fields["custom_delivery_partner"], "DP-1")

	def test_trip_that_left_meanwhile_aborts_without_saving(self):
		with self.assertRaises(RuntimeError):
			self._run(trip_status="Out for Delivery")


class TestPartnerRowCarry(unittest.TestCase):
	def test_detach_clears_reference_on_unsettled_rows_only(self):
		from jarz_pos.api.manager import _detach_unsettled_partner_transactions

		mf = MagicMock()
		mf.get_all.return_value = [{"name": "SPT-1", "sales_partner": "Talabat", "payment_mode": "Online"}]
		with patch("jarz_pos.api.manager.frappe", mf):
			rows = _detach_unsettled_partner_transactions("ACC-SINV-TEST-800")
		self.assertEqual([r["name"] for r in rows], ["SPT-1"])
		self.assertEqual(mf.get_all.call_args.kwargs["filters"]["status"], "Unsettled")
		mf.db.set_value.assert_called_once_with(
			"Sales Partner Transactions", "SPT-1", "reference_invoice", None, update_modified=False
		)

	def _attach(self, partner="Talabat", stray=None, extra_rows=None):
		from jarz_pos.api.manager import _attach_unsettled_partner_transactions

		replacement = _make_invoice(
			name="ACC-SINV-TEST-800-1", grand_total=560.0, sales_partner=partner, pos_profile="Nasr city"
		)
		mf = MagicMock()
		mf.get_doc.return_value = replacement
		mf.get_all.return_value = stray or []
		fees = {"total_fees": 114.0, "base_fees": 100.0, "vat": 14.0, "commission_rate": 20.0, "online_rate": 0.0}
		rows = [{"name": "SPT-1", "payment_mode": "Online"}] + (extra_rows or [])
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.services.delivery_handling._compute_sales_partner_fees", return_value=fees) as cf,
		):
			out = _attach_unsettled_partner_transactions(
				source_invoice_name="ACC-SINV-TEST-800",
				replacement_invoice_name=replacement.name,
				partner_rows=rows,
				logger=MagicMock(),
			)
		return out, mf, cf

	def test_one_row_repointed_with_replacement_amount_fees_and_token(self):
		out, mf, cf = self._attach()
		self.assertEqual(out["partner_transactions"], ["SPT-1"])
		cf.assert_called_once()
		self.assertTrue(cf.call_args.kwargs["online"])
		values = mf.db.set_value.call_args.args[2]
		self.assertEqual(mf.db.set_value.call_args.args[1], "SPT-1")
		self.assertEqual(values["reference_invoice"], "ACC-SINV-TEST-800-1")
		self.assertEqual(values["amount"], 560.0)
		self.assertEqual(values["partner_fees"], 114.0)
		self.assertEqual(values["base_fee"], 100.0)
		self.assertEqual(values["vat_amount"], 14.0)
		self.assertEqual(values["idempotency_token"], "ACC-SINV-TEST-800-1::sales_partner_paid")
		mf.delete_doc.assert_not_called()

	def test_a_duplicate_row_on_the_replacement_is_deleted(self):
		_, mf, _ = self._attach(stray=["SPT-DUP"])
		deleted = [c.args[1] for c in mf.delete_doc.call_args_list]
		self.assertEqual(deleted, ["SPT-DUP"])

	def test_extra_source_rows_are_deleted_so_only_one_survives(self):
		_, mf, _ = self._attach(extra_rows=[{"name": "SPT-2", "payment_mode": "Online"}])
		self.assertIn("SPT-2", [c.args[1] for c in mf.delete_doc.call_args_list])

	def test_partner_removed_by_the_edit_drops_the_row(self):
		out, mf, _ = self._attach(partner=None)
		self.assertEqual(out["partner_transactions"], [])
		self.assertIn("SPT-1", [c.args[1] for c in mf.delete_doc.call_args_list])


class TestJobOrder(unittest.TestCase):
	"""Detach BEFORE the cancel, attach AFTER the replacement; failure rolls back."""

	def _run(self, trip=True, partner=True, attach_trip_error=None, payment_rows=True):
		events = []

		class FakeInvoice:
			name = "ACC-SINV-TEST-800"
			docstatus = 1
			grand_total = 500.0
			is_return = 0
			custom_sales_invoice_state = "In Progress"
			custom_kanban_profile = "Nasr city"
			pos_profile = "Nasr city"
			customer = "Mohamed"
			territory = "Nasr City"
			sales_partner = "Talabat"
			woo_order_id = None
			items = []
			flags = SimpleNamespace(ignore_permissions=False, ignore_woo_outbound=False)

			def get(self, key, default=None):
				return getattr(self, key, default)

			def cancel(self):
				events.append("cancel_source")

			def reload(self):
				pass

		def _detach_trip(invoice_name, source):
			events.append("detach_trip")
			return {"trip": "TRIP-1"} if trip else None

		def _attach_trip(**kwargs):
			events.append(("attach_trip", kwargs["replacement_invoice_name"]))
			if attach_trip_error:
				raise attach_trip_error
			return {"trip": "TRIP-1"}

		def _detach_partner(invoice_name):
			events.append("detach_partner")
			return [{"name": "SPT-1", "payment_mode": "Online"}] if partner else []

		def _attach_partner(**kwargs):
			events.append(("attach_partner", kwargs["replacement_invoice_name"]))
			return {"partner_transactions": ["SPT-1"]}

		create_calls = []

		def _create(*args, **kwargs):
			events.append("create_replacement")
			create_calls.append(args)
			return {"invoice_name": "ACC-SINV-TEST-800-1"}

		pe_shape = {"payment_type": "Receive", "paid_amount": 500.0, "paid_to": "Talabat AR - J"}
		mf = MagicMock()
		mf._ = lambda x: x
		mf.parse_json.side_effect = json.loads
		mf.db.sql.return_value = [[1]]
		mf.session.user = "test@example.com"
		mf.local.site = "frontend"
		mf.logger.return_value = MagicMock()
		mf.db.get_value.return_value = "In Progress"
		pe_doc = MagicMock()
		pe_doc.get.side_effect = lambda k, d=None: {"docstatus": 1}.get(k, d)
		pe_doc.name = "PE-1"

		def _get_doc(doctype, name=None):
			return pe_doc if doctype == "Payment Entry" else FakeInvoice()

		mf.get_doc.side_effect = _get_doc
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._create_amendment_invoice", side_effect=_create),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
			patch("jarz_pos.api.manager.get_invoice_amendment_eligibility", return_value={"can_amend": True}),
			patch(
				"jarz_pos.api.manager._find_submitted_payment_entries",
				return_value=["PE-1"] if payment_rows else [],
			),
			patch("jarz_pos.api.manager._capture_payment_entry_shape", return_value=pe_shape),
			patch(
				"jarz_pos.api.manager._rebook_amendment_payment",
				return_value={"payment_entries": ["PE-2"], "allocated": 500.0, "unallocated": 0.0,
					"outstanding_before": 500.0},
			),
			patch("jarz_pos.api.manager._prepaid_amendment_payment_method", return_value=None),
			patch("jarz_pos.api.manager._carry_over_payment_receipts", return_value=None),
			patch("jarz_pos.api.manager.assert_pos_profile_matches_territory", return_value=None),
			patch("jarz_pos.api.manager._mark_source_invoice_as_amended", return_value=None),
			patch("jarz_pos.api.manager._add_invoice_audit_comment", return_value=None),
			patch("jarz_pos.api.manager._carry_over_invoice_notes", return_value=None),
			patch("jarz_pos.api.manager._build_invoice_amendment_response", return_value={"success": True}),
			patch("jarz_pos.api.manager._temporary_invoice_creation_form_context", MagicMock()),
			patch("jarz_pos.api.manager._resolve_amendment_delivery_income", return_value=None),
			patch("jarz_pos.api.manager._detach_custom_shipping_requests", return_value=[]),
			patch("jarz_pos.api.manager._detach_delivery_trip", side_effect=_detach_trip),
			patch("jarz_pos.api.manager._attach_delivery_trip", side_effect=_attach_trip),
			patch("jarz_pos.api.manager._detach_unsettled_partner_transactions", side_effect=_detach_partner),
			patch("jarz_pos.api.manager._attach_unsettled_partner_transactions", side_effect=_attach_partner),
		):
			from jarz_pos.api.manager import _run_invoice_amendment_job

			result = _run_invoice_amendment_job(
				invoice_id="ACC-SINV-TEST-800",
				request_id="test-req-trip",
				cart_json=json.dumps([{"item_code": "X", "rate": 250, "qty": 2}]),
				pos_profile_name="Nasr city",
				payment_type="online",
			)
		return result, events, create_calls, mf

	def test_trip_and_partner_row_move_in_the_right_order(self):
		result, events, _, _ = self._run()
		self.assertTrue(result.get("success"), result)
		self.assertLess(events.index("detach_trip"), events.index("cancel_source"))
		self.assertLess(events.index("detach_partner"), events.index("cancel_source"))
		created = events.index("create_replacement")
		self.assertGreater(events.index(("attach_partner", "ACC-SINV-TEST-800-1")), created)
		self.assertGreater(events.index(("attach_trip", "ACC-SINV-TEST-800-1")), created)

	def test_replacement_is_created_without_payment_type_when_a_row_is_carried(self):
		"""'online' here would book a second partner Payment Entry and a second fee row."""
		_, _, create_calls, _ = self._run()
		args = create_calls[0]
		self.assertNotIn("online", args)
		self.assertIn(None, args)

	def test_payment_type_untouched_without_a_partner_row(self):
		_, _, create_calls, _ = self._run(partner=False)
		self.assertIn("online", create_calls[0])

	def test_partner_row_not_carried_when_no_payment_was_captured(self):
		_, events, create_calls, _ = self._run(payment_rows=False)
		self.assertNotIn("detach_partner", events)
		self.assertIn("online", create_calls[0])

	def test_failed_trip_attach_rolls_the_whole_amendment_back(self):
		result, _, _, mf = self._run(attach_trip_error=RuntimeError("trip left"))
		self.assertFalse(result.get("success"))
		self.assertTrue(
			any(c.kwargs.get("save_point") for c in mf.db.rollback.call_args_list),
			"the savepoint must be rolled back so the trip row and partner row return to the source",
		)


if __name__ == "__main__":
	unittest.main()
