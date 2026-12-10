"""Tests for manager API endpoints.

This module tests manager dashboard and order management API endpoints.
"""

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


class _FakeInvoice:
	"""Minimal Sales Invoice stub for manager API tests."""

	def __init__(self, **data):
		self._data = dict(data)
		self.name = self._data["name"]

	def __getattr__(self, key):
		if key in self._data:
			return self._data[key]
		raise AttributeError(key)

	def get(self, key, default=None):
		return self._data.get(key, default)

	def reload(self):
		return None


#: What `courier_carry.get_carried_balances` returns for a quiet branch. The
#: shift monitor calls it through the service module's own `frappe`, so it is
#: stubbed rather than mocked — otherwise the monitor tests read live courier
#: rows off the site and assert against whatever happens to be outstanding.
_EMPTY_COURIER_OUTSTANDING = {
	"couriers": [],
	"total_net_balance": 0.0,
	"transaction_count": 0,
	"carried_count": 0,
	"oldest_days_outstanding": 0,
}


def _raise_frappe(message, exc=None, title=None):
	if exc and isinstance(exc, type) and issubclass(exc, Exception):
		raise exc(message)
	raise Exception(message)


class TestManagerAPI(unittest.TestCase):
	"""Test class for Manager API functionality."""

	def test_get_manager_dashboard_summary_structure(self):
		"""Test that get_manager_dashboard_summary returns correct structure."""
		from jarz_pos.api.manager import get_manager_dashboard_summary

		result = get_manager_dashboard_summary()

		# Verify response structure
		self.assertIsInstance(result, dict, "Should return a dictionary")
		self.assertTrue(result.get("success"), "Should return success=True")
		self.assertIn("branches", result, "Should include branches")
		self.assertIn("total_balance", result, "Should include total_balance")
		if result.get("branches"):
			self.assertIn("total_courier_balance", result)
			self.assertAlmostEqual(
				result["total_combined_balance"],
				result["total_balance"] + result["total_courier_balance"],
				places=2,
			)
			for branch in result["branches"]:
				self.assertIn("courier_balance", branch)

		# Verify branches structure
		self.assertIsInstance(result["branches"], list, "Branches should be a list")

		# If there are branches, verify their structure
		for branch in result["branches"]:
			self.assertIn("name", branch, "Branch should have name")
			self.assertIn("title", branch, "Branch should have title")
			self.assertIn("cash_account", branch, "Branch should have cash_account")
			self.assertIn("balance", branch, "Branch should have balance")

	def test_get_transfer_target_branches_returns_all_enabled_profiles_for_staff(self):
		"""Any staff should receive ALL enabled POS Profiles, regardless of their assignments.

		Transfer targets are intentionally not scoped to the user's POS Profile User
		links: staff must be able to push an order to any enabled branch. Source-side
		scoping is enforced separately in update_invoice_branch.
		"""
		from jarz_pos.api.manager import get_transfer_target_branches

		mock_frappe = MagicMock()
		mock_frappe.session.user = "staff@example.com"

		def _get_all(doctype, **kwargs):
			# The picker must query enabled profiles directly and ignore POS Profile User.
			if doctype == "POS Profile":
				self.assertEqual(kwargs.get("filters"), {"disabled": 0})
				return ["Dokki", "Nasr city", "Mohandessin"]
			if doctype == "POS Profile User":
				raise AssertionError("picker must not scope by POS Profile User linkage")
			return []

		mock_frappe.get_all.side_effect = _get_all

		with patch("jarz_pos.api.manager.frappe", mock_frappe):
			result = get_transfer_target_branches()

		self.assertEqual(
			result,
			{
				"success": True,
				"branches": [
					{"name": "Dokki", "title": "Dokki"},
					{"name": "Nasr city", "title": "Nasr city"},
					{"name": "Mohandessin", "title": "Mohandessin"},
				],
			},
		)

	def test_get_transfer_target_branches_returns_minimal_shape_for_admin_scope(self):
		"""Admin-scoped users should receive the same lightweight picker structure."""
		from jarz_pos.api.manager import get_transfer_target_branches

		mock_frappe = MagicMock()
		mock_frappe.session.user = "manager@example.com"

		def _get_all(doctype, **kwargs):
			if doctype == "Has Role":
				return [{"role": "System Manager"}]
			if doctype == "POS Profile":
				return ["Dokki", "Nasr city"]
			return []

		mock_frappe.get_all.side_effect = _get_all

		with patch("jarz_pos.api.manager.frappe", mock_frappe):
			result = get_transfer_target_branches()

		self.assertTrue(result.get("success"))
		self.assertEqual(
			result.get("branches"),
			[
				{"name": "Dokki", "title": "Dokki"},
				{"name": "Nasr city", "title": "Nasr city"},
			],
		)
		for branch in result["branches"]:
			self.assertEqual(set(branch.keys()), {"name", "title"})

	def test_get_transfer_target_branches_does_not_require_manager_dashboard_access(self):
		"""Transfer branch picker should work for any staff without the manager dashboard gate."""
		from jarz_pos.api.manager import get_transfer_target_branches

		mock_frappe = MagicMock()
		mock_frappe.session.user = "staff@example.com"
		mock_frappe.get_all.side_effect = (
			lambda doctype, **kwargs: ["Dokki"] if doctype == "POS Profile" else []
		)

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch(
				"jarz_pos.api.manager._ensure_manager_dashboard_access",
				side_effect=AssertionError("dashboard gate should not run"),
			),
		):
			result = get_transfer_target_branches()

		self.assertEqual(
			result,
			{"success": True, "branches": [{"name": "Dokki", "title": "Dokki"}]},
		)

	def _dashboard_with(self, profiles, desks):
		"""Run get_manager_dashboard_summary over ``profiles`` with ``desks`` as the desk rows.

		Every profile, the desk included, resolves to a cash account: since
		7bee5be the desk resolves to the company's regular ``Cash - J``, which is
		exactly why it must not reach the dashboard (feature factory-desk).
		"""
		from jarz_pos.api.manager import get_manager_dashboard_summary
		from jarz_pos.utils import branches as br

		accounts = {"Dokki": "Dokki Cash - J", "Nasr city": "Nasr city Cash - J", "Factory Desk": "Cash - J"}
		balances = {"Dokki Cash - J": 100.0, "Nasr city Cash - J": 50.0, "Cash - J": 250000.0}
		cash_lookups = []

		def _cash_account(profile, company):
			cash_lookups.append(profile)
			return accounts[profile]

		br.clear_cache()
		self.addCleanup(br.clear_cache)
		with (
			patch.object(br, "_read_desk_rows", return_value=dict(desks)),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=list(profiles)),
			patch("jarz_pos.api.manager.get_pos_cash_account", side_effect=_cash_account),
			patch(
				"jarz_pos.api.manager.get_balance_on",
				side_effect=lambda account, date, company: balances[account],
			),
			patch(
				"jarz_pos.services.courier_carry.get_carried_balances",
				return_value=dict(_EMPTY_COURIER_OUTSTANDING),
			),
			patch("jarz_pos.services.branch_cash_projection.project_today_cash", return_value={}),
		):
			result = get_manager_dashboard_summary(company="JARZ")
		return result, cash_lookups

	def test_get_manager_dashboard_summary_leaves_out_the_factory_desk(self):
		"""A manager who is a desk member must not see the company's whole cash as a desk row."""
		desk_on = {"Factory Desk": {"disabled": False, "warehouse": "Finished Goods - J"}}

		result, cash_lookups = self._dashboard_with(["Dokki", "Factory Desk", "Nasr city"], desk_on)

		self.assertTrue(result["success"])
		self.assertEqual(["Dokki", "Nasr city"], [row["name"] for row in result["branches"]])
		self.assertNotIn("Factory Desk", cash_lookups)
		self.assertAlmostEqual(150.0, result["total_balance"], places=2)
		self.assertAlmostEqual(150.0, result["total_combined_balance"], places=2)
		self.assertAlmostEqual(150.0, result["total_expected_end_of_day"], places=2)

	def test_get_manager_dashboard_summary_unchanged_without_a_desk(self):
		"""With no desk on the site every assigned branch is still listed and summed."""
		result, _ = self._dashboard_with(["Dokki", "Nasr city"], {})

		self.assertEqual(["Dokki", "Nasr city"], [row["name"] for row in result["branches"]])
		self.assertAlmostEqual(150.0, result["total_balance"], places=2)

	def test_get_manager_orders_structure(self):
		"""Test that get_manager_orders returns correct structure."""
		from jarz_pos.api.manager import get_manager_orders

		result = get_manager_orders()

		# Verify response structure
		self.assertIsInstance(result, dict, "Should return a dictionary")
		self.assertTrue(result.get("success"), "Should return success=True")
		self.assertIn("invoices", result, "Should include invoices")

		# Verify invoices structure
		self.assertIsInstance(result["invoices"], list, "Invoices should be a list")

	def test_get_manager_orders_limit(self):
		"""Test that get_manager_orders respects limit parameter."""
		from jarz_pos.api.manager import get_manager_orders

		# Test with small limit
		result = get_manager_orders(limit=5)

		# Should not exceed limit
		self.assertLessEqual(len(result["invoices"]), 5, "Should not exceed specified limit of 5")

	def test_get_manager_orders_invoice_structure(self):
		"""Test individual invoice structure in get_manager_orders."""
		from jarz_pos.api.manager import get_manager_orders

		result = get_manager_orders(limit=1)

		# If there are invoices, verify their structure
		if result["invoices"]:
			invoice = result["invoices"][0]
			self.assertIn("name", invoice, "Invoice should have name")
			self.assertIn("customer", invoice, "Invoice should have customer")
			self.assertIn("customer_name", invoice, "Invoice should have customer_name")
			self.assertIn("posting_date", invoice, "Invoice should have posting_date")
			self.assertIn("posting_time", invoice, "Invoice should have posting_time")
			self.assertIn("grand_total", invoice, "Invoice should have grand_total")
			self.assertIn("net_total", invoice, "Invoice should have net_total")
			self.assertIn("status", invoice, "Invoice should have status")
			self.assertIn("branch", invoice, "Invoice should have branch")

	def test_get_manager_states_structure(self):
		"""Test that get_manager_states returns correct structure."""
		from jarz_pos.api.manager import get_manager_states

		result = get_manager_states()

		# Verify response structure
		self.assertIsInstance(result, dict, "Should return a dictionary")
		self.assertTrue(result.get("success"), "Should return success=True")
		self.assertIn("states", result, "Should include states")

		# Verify states structure
		self.assertIsInstance(result["states"], list, "States should be a list")

	def test_get_invoice_amendment_eligibility_rejects_sales_partner_transactions(self):
		"""Amendment flow must stop once Sales Partner settlement artifacts exist."""
		from jarz_pos.api.manager import get_invoice_amendment_eligibility

		invoice = _FakeInvoice(
			name="INV-SPT-001",
			docstatus=1,
			is_return=0,
			custom_sales_invoice_state="In Progress",
		)

		mock_frappe = MagicMock()
		mock_frappe.get_all.side_effect = lambda doctype, **kwargs: {
			"Delivery Note Item": [],
			"Delivery Trip Invoice": [],
			"Courier Transaction": [],
			"Sales Partner Transactions": ["SPT-001"],
			"Journal Entry": [],
			"Journal Entry Account": [],
		}.get(doctype, [])
		mock_frappe.db.get_value.return_value = None

		with patch("jarz_pos.api.manager.frappe", mock_frappe):
			result = get_invoice_amendment_eligibility(invoice)

		self.assertFalse(result.get("can_amend"))
		self.assertEqual(result.get("amendment_block_code"), "sales_partner_transaction_exists")
		self.assertEqual(result.get("sales_partner_transactions"), ["SPT-001"])

	def test_get_invoice_amendment_eligibility_rejects_submitted_journal_entries(self):
		"""Amendment flow must stop once settlement Journal Entries exist.

		Updated for the row-shaped Journal Entry probe. Unlike every sibling
		blocker, `_find_submitted_journal_entries` does NOT pluck names: it asks
		for `fields=["name", <fieldname>]` and then narrows the deliberately
		broad SQL `LIKE` in Python through `_mentions_invoice`, so an amendment's
		JE (`INV-JE-001-1`) can no longer block its own source (`INV-JE-001`).
		This test used to return plucked strings, on which the row read raises
		`AttributeError` inside the finder's `except Exception: pass` — the
		blocker then reported "no journal entries" and the assertion failed
		against real, correct behaviour. The mock now returns the row dicts the
		query actually asks for, with a remark that genuinely mentions the
		invoice so the token match holds.
		"""
		from jarz_pos.api.manager import get_invoice_amendment_eligibility

		invoice = _FakeInvoice(
			name="INV-JE-001",
			docstatus=1,
			is_return=0,
			custom_sales_invoice_state="In Progress",
		)

		def _get_all(doctype, **kwargs):
			filters = kwargs.get("filters") or {}
			fields = kwargs.get("fields") or []
			# v16 overwrites `title` on validate, so the real hit arrives on
			# `user_remark`; the two are queried in separate passes.
			if doctype == "Journal Entry" and filters.get("docstatus") == 1 and "user_remark" in fields:
				return [{"name": "JE-001", "user_remark": "Shift settlement for INV-JE-001"}]
			return []

		mock_frappe = MagicMock()
		mock_frappe.get_all.side_effect = _get_all
		mock_frappe.db.get_value.return_value = None

		with patch("jarz_pos.api.manager.frappe", mock_frappe):
			result = get_invoice_amendment_eligibility(invoice)

		self.assertFalse(result.get("can_amend"))
		self.assertEqual(result.get("amendment_block_code"), "journal_entry_exists")
		self.assertEqual(result.get("journal_entries"), ["JE-001"])

	def test_submit_invoice_amendment_uses_queueable_job_path(self):
		"""Public amendment submit should execute the queueable job entrypoint with a stable request id."""
		from jarz_pos.api.manager import submit_invoice_amendment

		source_invoice = _FakeInvoice(
			name="INV-AMD-001",
			docstatus=1,
			is_return=0,
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			sales_partner=None,
			custom_payment_method="Cash",
		)

		mock_frappe = MagicMock()
		mock_frappe.session.user = "manager@example.com"
		mock_frappe.get_roles.return_value = ["JARZ Manager"]
		mock_frappe.get_doc.return_value = source_invoice
		mock_frappe.has_permission.return_value = True
		mock_frappe.enqueue.return_value = {"success": True, "request_id": "amd-INV-AMD-001-1234"}

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
			patch("jarz_pos.api.manager.get_invoice_amendment_eligibility", return_value={"can_amend": True}),
		):
			result = submit_invoice_amendment(invoice_id="INV-AMD-001", cart_json="[]")

		self.assertTrue(result.get("success"))
		self.assertTrue(mock_frappe.enqueue.called)
		self.assertEqual(
			mock_frappe.enqueue.call_args.args[0], "jarz_pos.api.manager._run_invoice_amendment_job"
		)
		self.assertEqual(mock_frappe.enqueue.call_args.kwargs["queue"], "short")
		self.assertTrue(mock_frappe.enqueue.call_args.kwargs["now"])
		self.assertTrue(mock_frappe.enqueue.call_args.kwargs["job_id"].startswith("amd-INV-AMD-001-"))

	def test_submit_invoice_amendment_normalizes_zero_shipping_override(self):
		"""Zero-shipping override should force suppression flags on the amendment job."""
		from jarz_pos.api.manager import submit_invoice_amendment

		source_invoice = _FakeInvoice(
			name="INV-AMD-ZERO-001",
			docstatus=1,
			is_return=0,
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			sales_partner=None,
			custom_payment_method="Cash",
		)

		mock_frappe = MagicMock()
		mock_frappe.session.user = "manager@example.com"
		mock_frappe.get_roles.return_value = ["JARZ Manager"]
		mock_frappe.get_doc.return_value = source_invoice
		mock_frappe.has_permission.return_value = True
		mock_frappe.enqueue.return_value = {"success": True, "request_id": "amd-INV-AMD-ZERO-001-1234"}

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
			patch("jarz_pos.api.manager.get_invoice_amendment_eligibility", return_value={"can_amend": True}),
		):
			result = submit_invoice_amendment(
				invoice_id="INV-AMD-ZERO-001",
				cart_json="[]",
				zero_shipping_override=1,
			)

		self.assertTrue(result.get("success"))
		self.assertTrue(mock_frappe.enqueue.called)
		self.assertTrue(mock_frappe.enqueue.call_args.kwargs["suppress_shipping_income"])
		self.assertTrue(mock_frappe.enqueue.call_args.kwargs["suppress_legacy_delivery_charges"])
		self.assertEqual(mock_frappe.enqueue.call_args.kwargs["zero_shipping_override"], 1)

	def test_submit_invoice_amendment_returns_existing_replacement_idempotently(self):
		"""Repeated submit requests should return the existing replacement invoice instead of reprocessing."""
		from jarz_pos.api.manager import submit_invoice_amendment

		source_invoice = _FakeInvoice(
			name="INV-AMD-002",
			docstatus=1,
			is_return=0,
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
		)
		replacement_invoice = _FakeInvoice(name="INV-AMD-002-1")

		mock_frappe = MagicMock()
		mock_frappe.session.user = "manager@example.com"
		mock_frappe.get_roles.return_value = ["JARZ Manager"]
		mock_frappe.has_permission.return_value = True
		mock_frappe.get_doc.side_effect = (
			lambda doctype, name: source_invoice if name == "INV-AMD-002" else replacement_invoice
		)

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value="INV-AMD-002-1"),
			patch("jarz_pos.api.manager.format_invoice_data", return_value={"name": "INV-AMD-002-1"}),
		):
			result = submit_invoice_amendment(invoice_id="INV-AMD-002", cart_json="[]")

		self.assertTrue(result.get("success"))
		self.assertTrue(result.get("already_processed"))
		self.assertEqual(result.get("replacement_invoice_id"), "INV-AMD-002-1")
		mock_frappe.enqueue.assert_not_called()

	def test_submit_invoice_amendment_allows_staff_with_assigned_pos_profile(self):
		"""Staff linked to the invoice POS Profile should be able to submit amendments."""
		from jarz_pos.api.manager import submit_invoice_amendment

		source_invoice = _FakeInvoice(
			name="INV-AMD-STAFF-001",
			docstatus=1,
			is_return=0,
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			sales_partner=None,
			custom_payment_method="Cash",
		)

		mock_frappe = MagicMock()
		mock_frappe.session.user = "staff@example.com"
		mock_frappe.get_roles.return_value = ["Sales User"]
		mock_frappe.get_doc.return_value = source_invoice
		mock_frappe.enqueue.return_value = {"success": True, "request_id": "amd-INV-AMD-STAFF-001-1234"}

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Dokki"]),
			patch("jarz_pos.api.manager.get_invoice_amendment_eligibility", return_value={"can_amend": True}),
		):
			result = submit_invoice_amendment(
				invoice_id="INV-AMD-STAFF-001",
				cart_json="[]",
				pos_profile_name="Dokki",
			)

		self.assertTrue(result.get("success"))
		mock_frappe.enqueue.assert_called_once()
		mock_frappe.has_permission.assert_not_called()

	def test_submit_invoice_amendment_rejects_staff_without_profile_access(self):
		"""Staff should not amend invoices outside their assigned POS Profiles.

		Patch target corrected, no behaviour change — the same refactor as
		`test_update_invoice_branch_rejects_unowned_source_invoice`. The branch
		guard lives in `jarz_pos.utils.access_control` and holds its own
		`frappe`, so patching `manager.frappe` left it inert; the call then ran
		on to `_find_existing_amendment_invoice`, which returned a truthy
		`MagicMock` from the auto-specced module, took the already-processed
		early return, and blew up formatting a stub invoice that has no `items`.
		The guard now runs for real and raises `BranchAccessError`, which is a
		`frappe.PermissionError` — NOT the builtin of the same name that this
		test used to assert on.
		"""
		from jarz_pos.api.manager import submit_invoice_amendment
		from jarz_pos.utils.access_control import BranchAccessError

		source_invoice = _FakeInvoice(
			name="INV-AMD-STAFF-002",
			docstatus=1,
			is_return=0,
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
		)

		mock_frappe = MagicMock()
		mock_frappe.session.user = "staff@example.com"
		mock_frappe.get_roles.return_value = ["Sales User"]
		mock_frappe.get_doc.return_value = source_invoice
		mock_frappe.throw.side_effect = _raise_frappe

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
			patch("jarz_pos.utils.access_control.is_unrestricted_user", return_value=False),
			patch("jarz_pos.utils.access_control.ensure_user_pos_profiles", return_value=["Nasr city"]),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Nasr city"]),
		):
			with self.assertRaises(BranchAccessError):
				submit_invoice_amendment(
					invoice_id="INV-AMD-STAFF-002",
					cart_json="[]",
					pos_profile_name="Dokki",
				)

		mock_frappe.enqueue.assert_not_called()

	def test_run_invoice_amendment_job_cancels_payment_entries_before_recreate(self):
		"""The amendment job should cancel linked payment entries before recreating the replacement invoice."""
		from jarz_pos.api.manager import _run_invoice_amendment_job

		source_invoice = _FakeInvoice(
			name="INV-AMD-003",
			docstatus=1,
			is_return=0,
			customer="CUST-003",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			custom_payment_method="Cash",
			woo_order_id=14500,
		)
		source_invoice.flags = SimpleNamespace(ignore_permissions=False, ignore_woo_outbound=False)
		source_invoice.cancel = MagicMock()
		source_invoice.add_comment = MagicMock()

		replacement_invoice = _FakeInvoice(name="INV-AMD-003-1")
		replacement_invoice.add_comment = MagicMock()

		payment_entry = MagicMock()
		payment_entry.name = "PE-001"
		payment_entry.get.side_effect = (
			lambda fieldname, default=None: 1 if fieldname == "docstatus" else default
		)
		payment_entry.cancel = MagicMock()
		payment_entry.flags = SimpleNamespace(ignore_permissions=False)

		meta = MagicMock()
		meta.get_field.return_value = None

		mock_frappe = MagicMock()
		mock_frappe.session.user = "manager@example.com"
		mock_frappe.local.site = "frontend"
		mock_frappe.get_doc.side_effect = lambda doctype, name: {
			("Sales Invoice", "INV-AMD-003"): source_invoice,
			("Sales Invoice", "INV-AMD-003-1"): replacement_invoice,
			("Payment Entry", "PE-001"): payment_entry,
		}[(doctype, name)]
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.get_meta.return_value = meta
		mock_frappe.parse_json.return_value = [{"item_code": "ITEM-001", "qty": 1, "rate": 10}]
		mock_frappe.db.savepoint = MagicMock()
		mock_frappe.db.rollback = MagicMock()
		mock_frappe.db.sql.return_value = [[1]]
		mock_frappe.db.set_value = MagicMock()

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
			patch("jarz_pos.api.manager.get_invoice_amendment_eligibility", return_value={"can_amend": True}),
			patch("jarz_pos.api.manager.assert_pos_profile_matches_territory", return_value=None),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-001"]),
			patch(
				"jarz_pos.api.manager._temporary_invoice_creation_form_context", return_value=nullcontext()
			),
			patch(
				"jarz_pos.api.manager._create_amendment_invoice",
				return_value={"invoice_name": "INV-AMD-003-1"},
			) as mock_create_invoice,
			patch("jarz_pos.api.manager.format_invoice_data", return_value={"name": "INV-AMD-003-1"}),
		):
			result = _run_invoice_amendment_job(
				invoice_id="INV-AMD-003",
				request_id="amd-INV-AMD-003-1234",
				cart_json='[{"item_code":"ITEM-001","qty":1,"rate":10}]',
			)

		self.assertTrue(result.get("success"))
		self.assertEqual(result.get("cancelled_payment_entries"), ["PE-001"])
		payment_entry.cancel.assert_called_once()
		source_invoice.cancel.assert_called_once()
		self.assertEqual(mock_create_invoice.call_args.kwargs["amended_from"], "INV-AMD-003")
		self.assertEqual(mock_create_invoice.call_args.kwargs["woo_order_id"], 14500)

	def test_update_invoice_branch_validation(self):
		"""Test that update_invoice_branch validates inputs."""
		from jarz_pos.api.manager import update_invoice_branch

		with patch("jarz_pos.api.manager._ensure_manager_dashboard_access"):
			# Test with empty invoice_id
			result = update_invoice_branch(invoice_id="", new_branch="Test Branch")

			# Should return error
			self.assertFalse(result.get("success"), "Should return success=False for empty invoice_id")
			self.assertIn("error", result, "Should include error message")

			# Test with empty new_branch
			result = update_invoice_branch(invoice_id="TEST-INV-001", new_branch="")

			# Should return error
			self.assertFalse(result.get("success"), "Should return success=False for empty new_branch")
			self.assertIn("error", result, "Should include error message")

	def test_update_invoice_branch_updates_custom_kanban_profile_only(self):
		"""Submitted invoice reassignment should move operational branch and stock rows together."""
		from jarz_pos.api.manager import update_invoice_branch

		item_row_1 = SimpleNamespace(name="SII-001", item_code="ITEM-001", warehouse="Stores - Dokki")
		item_row_2 = SimpleNamespace(name="SII-002", item_code="SERVICE-001", warehouse="")

		invoice = _FakeInvoice(
			name="INV-001",
			docstatus=1,
			is_pos=1,
			company="Jarz",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			status="Paid",
			customer="CUST-001",
			customer_name="Test Customer",
			grand_total=250.0,
			posting_date="2026-05-03",
			posting_time="12:00:00",
			items=[item_row_1, item_row_2],
		)
		invoice.add_comment = MagicMock()

		meta = MagicMock()
		meta.get_field.side_effect = (
			lambda fieldname: object()
			if fieldname
			in {
				"custom_kanban_profile",
				"set_warehouse",
				"custom_sales_invoice_state",
				"custom_acceptance_status",
				"custom_accepted_by",
				"custom_accepted_on",
			}
			else None
		)

		mock_frappe = MagicMock()
		mock_frappe.flags = SimpleNamespace(ignore_permissions=False, ignore_validate=False)
		mock_frappe.session.user = "manager@example.com"
		mock_frappe.get_roles.return_value = ["JARZ Manager"]
		mock_frappe.utils.now.return_value = "2026-05-03 12:30:00"
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.db.exists.side_effect = lambda doctype, name: True
		mock_frappe.get_all.return_value = []
		mock_frappe.db.get_value.side_effect = lambda doctype, name, field: {
			("POS Profile", "Nasr city", "disabled"): 0,
			("POS Profile", "Nasr city", "warehouse"): "Stores - Nasr city",
			("Warehouse", "Stores - Nasr city", "company"): "Jarz",
			("Item", "ITEM-001", "is_stock_item"): 1,
			("Item", "SERVICE-001", "is_stock_item"): 0,
		}.get((doctype, name, field))

		def _set_value(_doctype, _name, field, value, update_modified=True):
			if _doctype == "Sales Invoice":
				invoice._data[field] = value
			if _doctype == "Sales Invoice Item" and _name == "SII-001" and field == "warehouse":
				item_row_1.warehouse = value
			if _doctype == "Sales Invoice Item" and _name == "SII-002" and field == "warehouse":
				item_row_2.warehouse = value

		mock_frappe.db.set_value.side_effect = _set_value
		mock_frappe.get_doc.side_effect = (
			lambda doctype, name: invoice if doctype == "Sales Invoice" else MagicMock()
		)
		mock_frappe.get_meta.return_value = meta
		mock_frappe.has_permission.return_value = True

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Nasr city"]),
			patch("jarz_pos.api.manager.notify_invoice_reassignment") as mock_notify,
			patch("jarz_pos.api.manager.publish_to_branches") as mock_publish,
			patch("jarz_pos.api.manager._get_state_field_options", return_value=["Received", "In Progress"]),
		):
			result = update_invoice_branch(invoice_id="INV-001", new_branch="Nasr city")

		self.assertTrue(result.get("success"))
		self.assertEqual(invoice.get("pos_profile"), "Dokki")
		self.assertEqual(invoice.get("custom_kanban_profile"), "Nasr city")
		self.assertEqual(invoice.get("set_warehouse"), "Stores - Nasr city")
		self.assertEqual(invoice.get("custom_sales_invoice_state"), "Received")
		self.assertEqual(invoice.get("custom_acceptance_status"), "Pending")
		self.assertIsNone(invoice.get("custom_accepted_by"))
		self.assertIsNone(invoice.get("custom_accepted_on"))
		self.assertEqual(item_row_1.warehouse, "Stores - Nasr city")
		self.assertEqual(item_row_2.warehouse, "")
		self.assertNotIn("pos_profile", [call.args[2] for call in mock_frappe.db.set_value.call_args_list])
		self.assertEqual(result.get("target_warehouse"), "Stores - Nasr city")
		invoice.add_comment.assert_called_once()
		mock_notify.assert_called_once_with(invoice, "Nasr city")

		# The reassignment broadcast no longer calls frappe.publish_realtime
		# inline: it goes through utils.realtime.publish_to_branches, which
		# addresses the event at the users of the named branches instead of
		# every logged-in device. Both sides must be told — the losing branch
		# has to drop the card, the receiving branch has to draw it.
		events = [call.args[0] for call in mock_publish.call_args_list]
		self.assertEqual(events, ["jarz_pos_invoice_state_change", "kanban_update"])
		for call in mock_publish.call_args_list:
			self.assertEqual(call.args[2], ["Dokki", "Nasr city"])
		payload = mock_publish.call_args_list[0].args[1]
		self.assertEqual(payload["event"], "invoice_reassigned")
		self.assertEqual(payload["old_profile"], "Dokki")
		self.assertEqual(payload["new_profile"], "Nasr city")
		self.assertEqual(payload["pos_profile"], "Dokki")
		self.assertEqual(payload["kanban_profile"], "Nasr city")
		self.assertIsNone(payload["old_state_key"])
		self.assertEqual(payload["new_state_key"], "received")
		self.assertTrue(payload["force_refresh"])

	def test_update_invoice_branch_allows_staff_with_assigned_profiles(self):
		"""Staff assigned to both source and target POS Profiles should be able to transfer invoices."""
		from jarz_pos.api.manager import update_invoice_branch

		item_row = SimpleNamespace(name="SII-020", item_code="ITEM-001", warehouse="Stores - Dokki")
		invoice = _FakeInvoice(
			name="INV-STAFF-TRANSFER-001",
			docstatus=1,
			is_pos=1,
			company="Jarz",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			items=[item_row],
		)
		invoice.add_comment = MagicMock()

		meta = MagicMock()
		meta.get_field.side_effect = (
			lambda fieldname: object()
			if fieldname
			in {
				"custom_kanban_profile",
				"set_warehouse",
				"custom_sales_invoice_state",
				"custom_acceptance_status",
				"custom_accepted_by",
				"custom_accepted_on",
			}
			else None
		)

		mock_frappe = MagicMock()
		mock_frappe.flags = SimpleNamespace(ignore_permissions=False, ignore_validate=False)
		mock_frappe.session.user = "staff@example.com"
		mock_frappe.get_roles.return_value = ["Sales User"]
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.db.exists.side_effect = lambda doctype, name: True
		mock_frappe.get_all.return_value = []
		mock_frappe.db.get_value.side_effect = lambda doctype, name, field: {
			("POS Profile", "Nasr city", "disabled"): 0,
			("POS Profile", "Nasr city", "warehouse"): "Stores - Nasr city",
			("Warehouse", "Stores - Nasr city", "company"): "Jarz",
			("Item", "ITEM-001", "is_stock_item"): 1,
		}.get((doctype, name, field))

		def _set_value(_doctype, _name, field, value, update_modified=True):
			if _doctype == "Sales Invoice":
				invoice._data[field] = value
			if _doctype == "Sales Invoice Item" and _name == "SII-020" and field == "warehouse":
				item_row.warehouse = value

		mock_frappe.db.set_value.side_effect = _set_value
		mock_frappe.get_doc.side_effect = (
			lambda doctype, name: invoice if doctype == "Sales Invoice" else MagicMock()
		)
		mock_frappe.get_meta.return_value = meta

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Dokki", "Nasr city"]),
			patch("jarz_pos.api.manager.notify_invoice_reassignment"),
			patch("jarz_pos.api.manager._get_state_field_options", return_value=["Received", "In Progress"]),
		):
			result = update_invoice_branch(invoice_id="INV-STAFF-TRANSFER-001", new_branch="Nasr city")

		self.assertTrue(result.get("success"))
		self.assertEqual(invoice.get("custom_kanban_profile"), "Nasr city")
		self.assertEqual(item_row.warehouse, "Stores - Nasr city")
		mock_frappe.has_permission.assert_not_called()

	def test_update_invoice_branch_allows_transfer_to_unassigned_target(self):
		"""Staff may transfer an order they own to a target they are NOT assigned to.

		Source-side scoping is enforced (the invoice's current profile must be in the
		user's assigned profiles) but the target branch may be any enabled profile.
		"""
		from jarz_pos.api.manager import update_invoice_branch

		item_row = SimpleNamespace(name="SII-021", item_code="ITEM-001", warehouse="Stores - Dokki")
		invoice = _FakeInvoice(
			name="INV-STAFF-TRANSFER-002",
			docstatus=1,
			is_pos=1,
			company="Jarz",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			items=[item_row],
		)
		invoice.add_comment = MagicMock()

		meta = MagicMock()
		meta.get_field.side_effect = (
			lambda fieldname: object()
			if fieldname
			in {
				"custom_kanban_profile",
				"set_warehouse",
				"custom_sales_invoice_state",
				"custom_acceptance_status",
				"custom_accepted_by",
				"custom_accepted_on",
			}
			else None
		)

		mock_frappe = MagicMock()
		mock_frappe.flags = SimpleNamespace(ignore_permissions=False, ignore_validate=False)
		mock_frappe.session.user = "staff@example.com"
		mock_frappe.get_roles.return_value = ["Sales User"]
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.db.exists.side_effect = lambda doctype, name: True
		mock_frappe.get_all.return_value = []
		mock_frappe.db.get_value.side_effect = lambda doctype, name, field: {
			("POS Profile", "Nasr city", "disabled"): 0,
			("POS Profile", "Nasr city", "warehouse"): "Stores - Nasr city",
			("Warehouse", "Stores - Nasr city", "company"): "Jarz",
			("Item", "ITEM-001", "is_stock_item"): 1,
		}.get((doctype, name, field))

		def _set_value(_doctype, _name, field, value, update_modified=True):
			if _doctype == "Sales Invoice":
				invoice._data[field] = value
			if _doctype == "Sales Invoice Item" and _name == "SII-021" and field == "warehouse":
				item_row.warehouse = value

		mock_frappe.db.set_value.side_effect = _set_value
		mock_frappe.get_doc.side_effect = (
			lambda doctype, name: invoice if doctype == "Sales Invoice" else MagicMock()
		)
		mock_frappe.get_meta.return_value = meta

		# Staff is assigned ONLY to the source branch ("Dokki"), NOT to the target ("Nasr city").
		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._has_manager_dashboard_access", return_value=False),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Dokki"]),
			patch("jarz_pos.api.manager.notify_invoice_reassignment"),
			patch("jarz_pos.api.manager._get_state_field_options", return_value=["Received", "In Progress"]),
		):
			result = update_invoice_branch(invoice_id="INV-STAFF-TRANSFER-002", new_branch="Nasr city")

		self.assertTrue(result.get("success"))
		self.assertEqual(invoice.get("custom_kanban_profile"), "Nasr city")
		self.assertEqual(item_row.warehouse, "Stores - Nasr city")

	def test_update_invoice_branch_rejects_unowned_source_invoice(self):
		"""Staff cannot transfer an order whose source branch is not one of their assigned profiles.

		Patch target corrected, no behaviour change. Source-side scoping is no
		longer inline in `manager`: it delegates to
		`jarz_pos.utils.access_control.ensure_profile_scoped_invoice_access`,
		which holds its OWN `frappe` reference, so patching `manager.frappe`
		never made the guard throw. Execution ran on past the check and died
		later on `except frappe.ValidationError` — a `MagicMock` attribute is
		not an exception class — which the endpoint's outer handler turned into
		"catching classes that do not inherit from BaseException". The guard is
		driven here through its real module so the rejection is genuine, and it
		raises the real `BranchAccessError`.
		"""
		from jarz_pos.api.manager import update_invoice_branch

		invoice = _FakeInvoice(
			name="INV-STAFF-TRANSFER-003",
			docstatus=1,
			is_pos=1,
			company="Jarz",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			items=[SimpleNamespace(name="SII-022", item_code="ITEM-001", warehouse="Stores - Dokki")],
		)

		mock_frappe = MagicMock()
		mock_frappe.flags = SimpleNamespace(ignore_permissions=False, ignore_validate=False)
		mock_frappe.session.user = "staff@example.com"
		mock_frappe.get_roles.return_value = ["Sales User"]
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.db.exists.side_effect = lambda doctype, name: True
		mock_frappe.db.get_value.side_effect = (
			lambda doctype, name, field: 0
			if (doctype, name, field) == ("POS Profile", "Nasr city", "disabled")
			else None
		)
		mock_frappe.get_doc.side_effect = (
			lambda doctype, name: invoice if doctype == "Sales Invoice" else MagicMock()
		)
		mock_frappe.PermissionError = Exception
		mock_frappe.throw.side_effect = _raise_frappe

		# Staff is assigned to "Mohandessin" only; the invoice's source branch is "Dokki".
		# The guard runs for real inside utils.access_control, so it is steered by
		# its own inputs and raises the real BranchAccessError.
		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._has_manager_dashboard_access", return_value=False),
			patch("jarz_pos.utils.access_control.is_unrestricted_user", return_value=False),
			patch("jarz_pos.utils.access_control.ensure_user_pos_profiles", return_value=["Mohandessin"]),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Mohandessin"]),
		):
			result = update_invoice_branch(invoice_id="INV-STAFF-TRANSFER-003", new_branch="Nasr city")

		self.assertFalse(result.get("success"))
		self.assertIn("not permitted", result.get("error", "").lower())
		# Source scoping must block before any branch field is written.
		self.assertEqual(invoice.get("custom_kanban_profile"), "Dokki")

	def test_update_invoice_branch_rejects_disabled_target_profile(self):
		"""Disabled POS Profiles should fail with a specific validation error."""
		from jarz_pos.api.manager import update_invoice_branch

		mock_frappe = MagicMock()
		mock_frappe.flags = SimpleNamespace(ignore_permissions=False, ignore_validate=False)
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.db.exists.side_effect = lambda doctype, name: True
		mock_frappe.db.get_value.side_effect = (
			lambda doctype, name, field: 1
			if (doctype, name, field) == ("POS Profile", "Closed Branch", "disabled")
			else None
		)

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
		):
			result = update_invoice_branch(invoice_id="INV-001", new_branch="Closed Branch")

		self.assertFalse(result.get("success"))
		self.assertIn("disabled", result.get("error", "").lower())

	def test_update_invoice_branch_rejects_target_profile_without_warehouse(self):
		"""Transfer must fail when the target POS Profile cannot provide a warehouse."""
		from jarz_pos.api.manager import update_invoice_branch

		invoice = _FakeInvoice(
			name="INV-002",
			docstatus=1,
			is_pos=1,
			company="Jarz",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			items=[SimpleNamespace(name="SII-010", item_code="ITEM-001", warehouse="Stores - Dokki")],
		)

		meta = MagicMock()
		meta.get_field.side_effect = (
			lambda fieldname: object()
			if fieldname in {"custom_kanban_profile", "custom_sales_invoice_state"}
			else None
		)

		mock_frappe = MagicMock()
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.get_roles.return_value = ["JARZ Manager"]
		mock_frappe.db.exists.side_effect = lambda doctype, name: True
		mock_frappe.get_all.return_value = []
		mock_frappe.db.get_value.side_effect = lambda doctype, name, field: {
			("POS Profile", "Nasr city", "disabled"): 0,
			("POS Profile", "Nasr city", "warehouse"): None,
		}.get((doctype, name, field))
		mock_frappe.get_doc.return_value = invoice
		mock_frappe.get_meta.return_value = meta
		mock_frappe.has_permission.return_value = True
		mock_frappe.ValidationError = Exception

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Nasr city"]),
		):
			result = update_invoice_branch(invoice_id="INV-002", new_branch="Nasr city")

		self.assertFalse(result.get("success"))
		self.assertIn("warehouse", result.get("error", "").lower())

	def test_update_invoice_branch_rejects_existing_delivery_note(self):
		"""Transfer must stop once a submitted Delivery Note already exists."""
		from jarz_pos.api.manager import update_invoice_branch

		invoice = _FakeInvoice(
			name="INV-003",
			docstatus=1,
			is_pos=1,
			company="Jarz",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			items=[SimpleNamespace(name="SII-011", item_code="ITEM-001", warehouse="Stores - Dokki")],
		)

		meta = MagicMock()
		meta.get_field.side_effect = (
			lambda fieldname: object() if fieldname == "custom_kanban_profile" else None
		)

		mock_frappe = MagicMock()
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.get_roles.return_value = ["JARZ Manager"]
		mock_frappe.db.exists.side_effect = lambda doctype, name: True
		mock_frappe.get_all.return_value = ["DN-001"]
		mock_frappe.db.get_value.side_effect = lambda doctype, name, field: {
			("POS Profile", "Nasr city", "disabled"): 0,
		}.get((doctype, name, field))
		mock_frappe.get_doc.return_value = invoice
		mock_frappe.get_meta.return_value = meta
		mock_frappe.has_permission.return_value = True

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
			patch("jarz_pos.api.manager._current_user_allowed_profiles", return_value=["Nasr city"]),
		):
			result = update_invoice_branch(invoice_id="INV-003", new_branch="Nasr city")

		self.assertFalse(result.get("success"))
		self.assertIn("delivery note", result.get("error", "").lower())

	def test_get_invoice_warehouse_alignment_report_lists_misaligned_invoices(self):
		"""Admin report should surface submitted invoices whose stock rows still point to the old warehouse."""
		from jarz_pos.api.manager import get_invoice_warehouse_alignment_report

		mock_frappe = MagicMock()
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.get_roles.return_value = ["System Manager"]
		mock_frappe.has_permission.return_value = True

		# The report is set-based: one query for candidate invoices (profile,
		# warehouse and Delivery Note checks joined in), one for their stock rows.
		def _sql(query, params=None, as_dict=False, **kwargs):
			if "FROM `tabSales Invoice` si" in query:
				return [
					{
						"name": "INV-004",
						"company": "Jarz",
						"customer": "CUST-004",
						"posting_date": None,
						"grand_total": 0,
						"operational_profile": "Nasr city",
						"profile_found": "Nasr city",
						"profile_warehouse": "Stores - Nasr city",
						"warehouse_found": "Stores - Nasr city",
						"warehouse_company": "Jarz",
					}
				]
			if "FROM `tabSales Invoice Item` sii" in query:
				return [
					{
						"parent": "INV-004",
						"name": "SII-020",
						"item_code": "ITEM-001",
						"warehouse": "Stores - Dokki",
					}
				]
			return []

		mock_frappe.db.sql.side_effect = _sql

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
		):
			result = get_invoice_warehouse_alignment_report(limit=25)

		self.assertTrue(result.get("success"))
		self.assertEqual(result.get("count"), 1)
		self.assertEqual(result["invoices"][0]["invoice_id"], "INV-004")
		self.assertEqual(result["invoices"][0]["target_warehouse"], "Stores - Nasr city")
		self.assertEqual(result["invoices"][0]["mismatches"][0]["warehouse"], "Stores - Dokki")

	def test_repair_invoice_warehouse_alignment_apply_updates_eligible_invoice(self):
		"""Apply mode should repair eligible invoices that are still misaligned and have no Delivery Note."""
		from jarz_pos.api.manager import repair_invoice_warehouse_alignment

		item_row = SimpleNamespace(name="SII-021", item_code="ITEM-001", warehouse="Stores - Dokki")
		invoice = _FakeInvoice(
			name="INV-005",
			docstatus=1,
			is_pos=1,
			company="Jarz",
			customer="CUST-005",
			pos_profile="Dokki",
			custom_kanban_profile="Nasr city",
			items=[item_row],
		)
		invoice.add_comment = MagicMock()

		meta = MagicMock()
		meta.get_field.side_effect = lambda fieldname: object() if fieldname == "set_warehouse" else None

		mock_frappe = MagicMock()
		mock_frappe.logger.return_value = MagicMock()
		mock_frappe.get_roles.return_value = ["System Manager"]
		mock_frappe.has_permission.return_value = True
		mock_frappe.session.user = "manager@example.com"
		mock_frappe.ValidationError = Exception
		mock_frappe.db.exists.side_effect = lambda doctype, name: True

		def _get_all(doctype, **kwargs):
			if doctype == "Sales Invoice":
				return [{"name": "INV-005"}]
			if doctype == "Delivery Note Item":
				return []
			return []

		def _set_value(doctype, name, field, value, update_modified=True):
			if doctype == "Sales Invoice Item" and name == "SII-021" and field == "warehouse":
				item_row.warehouse = value
			if doctype == "Sales Invoice" and name == "INV-005" and field == "set_warehouse":
				invoice._data[field] = value

		# The alignment report feeding the repair is set-based (frappe.db.sql):
		# one query for candidate invoices, one for their stock rows.
		def _sql(query, params=None, as_dict=False, **kwargs):
			if "FROM `tabSales Invoice` si" in query:
				return [
					{
						"name": "INV-005",
						"company": "Jarz",
						"customer": "CUST-005",
						"posting_date": None,
						"grand_total": 0,
						"operational_profile": "Nasr city",
						"profile_found": "Nasr city",
						"profile_warehouse": "Stores - Nasr city",
						"warehouse_found": "Stores - Nasr city",
						"warehouse_company": "Jarz",
					}
				]
			if "FROM `tabSales Invoice Item` sii" in query:
				return [
					{
						"parent": "INV-005",
						"name": "SII-021",
						"item_code": "ITEM-001",
						"warehouse": "Stores - Dokki",
					}
				]
			return []

		mock_frappe.db.sql.side_effect = _sql
		mock_frappe.get_all.side_effect = _get_all
		mock_frappe.get_doc.side_effect = (
			lambda doctype, name: invoice if doctype == "Sales Invoice" else MagicMock()
		)
		mock_frappe.get_meta.return_value = meta
		mock_frappe.db.set_value.side_effect = _set_value
		mock_frappe.db.get_value.side_effect = lambda doctype, name, field: {
			("POS Profile", "Nasr city", "warehouse"): "Stores - Nasr city",
			("Warehouse", "Stores - Nasr city", "company"): "Jarz",
			("Item", "ITEM-001", "is_stock_item"): 1,
		}.get((doctype, name, field))

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
		):
			result = repair_invoice_warehouse_alignment(limit=25, apply_changes=1)

		self.assertTrue(result.get("success"))
		self.assertEqual(result.get("mode"), "apply")
		self.assertEqual(result.get("applied_count"), 1)
		self.assertEqual(item_row.warehouse, "Stores - Nasr city")
		self.assertEqual(invoice.get("set_warehouse"), "Stores - Nasr city")
		invoice.add_comment.assert_called_once()

	def test_update_cancelled_invoice_status_fields_rejects_non_cancelled_invoice(self):
		"""Only cancelled Sales Invoices should go through the correction endpoint."""
		from jarz_pos.api.manager import update_cancelled_invoice_status_fields

		invoice = _FakeInvoice(
			name="INV-OPEN-001",
			docstatus=1,
			custom_sales_invoice_state="In Progress",
			custom_acceptance_status="Pending",
		)

		mock_frappe = MagicMock()
		mock_frappe.get_doc.return_value = invoice
		mock_frappe.has_permission.return_value = True

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
		):
			result = update_cancelled_invoice_status_fields(
				invoice_id="INV-OPEN-001",
				sales_invoice_state="Cancelled",
			)

		self.assertFalse(result.get("success"))
		self.assertIn("cancelled", result.get("error", "").lower())

	def test_update_cancelled_invoice_status_fields_updates_state_and_acceptance(self):
		"""Managers can correct the Jarz workflow fields on cancelled invoices only."""
		from jarz_pos.api.manager import update_cancelled_invoice_status_fields

		invoice = _FakeInvoice(
			name="INV-CANCELLED-001",
			docstatus=2,
			custom_sales_invoice_state="Cancelled",
			sales_invoice_state="Cancelled",
			custom_acceptance_status="Pending",
			custom_accepted_by=None,
			custom_accepted_on=None,
		)
		invoice.add_comment = MagicMock()

		def _get_field(fieldname):
			if fieldname == "custom_sales_invoice_state":
				return SimpleNamespace(
					options="Received\nIn Progress\nOut for Delivery\nDelivered\nCancelled"
				)
			if fieldname == "sales_invoice_state":
				return SimpleNamespace(
					options="Received\nIn Progress\nOut for Delivery\nDelivered\nCancelled"
				)
			if fieldname == "custom_acceptance_status":
				return SimpleNamespace(options="Pending\nAccepted")
			if fieldname in {"custom_accepted_by", "custom_accepted_on"}:
				return object()
			return None

		meta = MagicMock()
		meta.get_field.side_effect = _get_field

		mock_frappe = MagicMock()
		mock_frappe.session.user = "manager@example.com"
		mock_frappe.utils.now_datetime.return_value = "2026-05-04 15:00:00"
		mock_frappe.get_doc.return_value = invoice
		mock_frappe.get_meta.return_value = meta
		mock_frappe.has_permission.return_value = True

		def _set_value(_doctype, _name, values, update_modified=True):
			invoice._data.update(values)

		mock_frappe.db.set_value.side_effect = _set_value

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._ensure_manager_dashboard_access"),
		):
			result = update_cancelled_invoice_status_fields(
				invoice_id="INV-CANCELLED-001",
				sales_invoice_state="In Progress",
				acceptance_status="Accepted",
			)

		self.assertTrue(result.get("success"))
		self.assertEqual(invoice.get("custom_sales_invoice_state"), "In Progress")
		self.assertEqual(invoice.get("sales_invoice_state"), "In Progress")
		self.assertEqual(invoice.get("custom_acceptance_status"), "Accepted")
		self.assertEqual(invoice.get("custom_accepted_by"), "manager@example.com")
		self.assertEqual(invoice.get("custom_accepted_on"), "2026-05-04 15:00:00")
		mock_frappe.db.set_value.assert_called_once()
		invoice.add_comment.assert_called_once()

	def test_get_pos_shift_monitor_admits_line_manager_tier(self):
		"""A line-manager-only user MAY open the shift monitor.

		Inverted from the original assertion, which pinned behaviour that has
		legitimately changed. `f3cd807` ("line manager gains Materials report +
		Shift Monitor, loses B2B") deliberately moved this gate onto
		`ROLES.ADMIN | ROLES.LINE_MANAGER_TIER`, mirroring
		`_has_manager_dashboard_access` exactly — the shift monitor is part of
		the manager dashboard surface, and a narrower gate on a screen the user
		can already open is just a dead button. The tier invariant from
		`constants.py` holds: whatever the line manager may do, the manager tier
		and Administrator may do too.
		"""
		from jarz_pos.api.manager import _ensure_shift_monitor_access, _has_shift_monitor_access

		for role in ("JARZ line manager", "jarz line manager", "JARZ Manager"):
			with self.subTest(role=role):
				mock_frappe = MagicMock()
				mock_frappe.get_roles.return_value = [role]
				mock_frappe.throw.side_effect = _raise_frappe

				with patch("jarz_pos.api.manager.frappe", mock_frappe):
					self.assertTrue(_has_shift_monitor_access())
					# Must not raise.
					_ensure_shift_monitor_access()
				mock_frappe.throw.assert_not_called()

	def test_get_pos_shift_monitor_denies_users_outside_the_manager_tier(self):
		"""A user holding none of the monitor roles is still refused.

		Replaces the line-manager denial case above: the gate did not disappear
		when the line manager was admitted, it only widened. `frappe.throw` is
		given the REAL `frappe.PermissionError` here — a bare `MagicMock`
		attribute is not an exception class, so the previous mock could never
		have raised the error it asserted on.
		"""
		import frappe as real_frappe

		from jarz_pos.api.manager import get_pos_shift_monitor

		mock_frappe = MagicMock()
		mock_frappe.get_roles.return_value = ["Sales User", "POS User"]
		mock_frappe.PermissionError = real_frappe.PermissionError
		mock_frappe.throw.side_effect = _raise_frappe

		with patch("jarz_pos.api.manager.frappe", mock_frappe):
			with self.assertRaises(real_frappe.PermissionError):
				get_pos_shift_monitor()

	def test_get_pos_shift_monitor_returns_open_and_closed_shift_rows(self):
		"""Shift monitor should aggregate open and closed rows with discrepancy totals.

		Two stale mocks fixed, no behaviour change.

		1. `_resolve_pos_profile_account` was patched with a positional
		   `side_effect` list that assumed Dokki resolved first. Rows are built
		   in the order the query returns them — `period_start_date desc`, so
		   the 09:00 Nasr city shift precedes the 08:00 Dokki one — and each row
		   was handed the *other* branch's cash account. The patch is now keyed
		   on the `pos_profile` argument, which is order-independent.
		2. `get_carried_balances` / `get_shift_carry_stats_bulk` live in
		   `jarz_pos.services.courier_carry` and hold their own `frappe`, so
		   patching `manager.frappe` never reached them and the assertion ran
		   against real courier rows from the live site. They are stubbed here
		   so the test is hermetic in CI.
		"""
		from jarz_pos.api.manager import get_pos_shift_monitor

		opening_closed = SimpleNamespace(
			name="POS-OPE-0001",
			user="opener@example.com",
			company="JARZ",
			pos_profile="Dokki",
			period_start_date="2026-06-05 08:00:00",
			balance_details=[SimpleNamespace(opening_amount=1000)],
		)
		closing = SimpleNamespace(
			name="POS-CLO-0001",
			owner="closer@example.com",
			period_end_date="2026-06-05 16:00:00",
			payment_reconciliation=[
				SimpleNamespace(expected_amount=1400, closing_amount=1450),
			],
		)
		opening_open = SimpleNamespace(
			name="POS-OPE-0002",
			user="second@example.com",
			company="JARZ",
			pos_profile="Nasr city",
			period_start_date="2026-06-05 09:00:00",
			balance_details=[SimpleNamespace(opening_amount=750)],
		)

		mock_frappe = MagicMock()
		mock_frappe.get_roles.return_value = ["JARZ Manager"]
		mock_frappe.throw.side_effect = _raise_frappe
		mock_frappe.get_all.return_value = [
			{"name": "POS-OPE-0002"},
			{"name": "POS-OPE-0001"},
		]

		def _get_doc(doctype, name):
			if doctype == "POS Opening Entry" and name == "POS-OPE-0001":
				return opening_closed
			if doctype == "POS Opening Entry" and name == "POS-OPE-0002":
				return opening_open
			if doctype == "POS Closing Entry" and name == "POS-CLO-0001":
				return closing
			raise AssertionError(f"Unexpected get_doc lookup: {doctype} {name}")

		def _db_get_value(doctype, name, fieldname, *args, **kwargs):
			if doctype == "POS Opening Entry" and name == "POS-OPE-0001" and fieldname == "pos_closing_entry":
				return "POS-CLO-0001"
			if doctype == "POS Opening Entry" and name == "POS-OPE-0002" and fieldname == "pos_closing_entry":
				return None
			if doctype == "POS Closing Entry":
				return None
			if doctype == "User" and name == "opener@example.com" and fieldname == "full_name":
				return "Omar Opener"
			if doctype == "User" and name == "second@example.com" and fieldname == "full_name":
				return "Nada Starter"
			if doctype == "User" and name == "closer@example.com" and fieldname == "full_name":
				return "Sara Closer"
			if (
				doctype == "Employee"
				and isinstance(name, dict)
				and name.get("user_id") == "opener@example.com"
			):
				return {"name": "EMP-OPEN", "employee_name": "Omar"}
			if (
				doctype == "Employee"
				and isinstance(name, dict)
				and name.get("user_id") == "second@example.com"
			):
				return {"name": "EMP-START", "employee_name": "Nada"}
			if (
				doctype == "Employee"
				and isinstance(name, dict)
				and name.get("user_id") == "closer@example.com"
			):
				return {"name": "EMP-CLOSE", "employee_name": "Sara"}
			if doctype == "Journal Entry" and isinstance(name, dict) and fieldname == "name":
				return "JE-SHIFT-0001"
			return None

		mock_frappe.get_doc.side_effect = _get_doc
		mock_frappe.db.get_value.side_effect = _db_get_value

		def _resolve_account(_company, profile, *_args, **_kwargs):
			return f"{profile} - J"

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch(
				"jarz_pos.api.manager._current_user_shift_monitor_profiles",
				return_value=["Dokki", "Nasr city"],
			),
			patch("jarz_pos.api.manager._get_all_active_pos_profiles", return_value=["Dokki", "Nasr city"]),
			patch(
				"jarz_pos.services.courier_carry.get_carried_balances",
				return_value=_EMPTY_COURIER_OUTSTANDING,
			),
			patch("jarz_pos.services.courier_carry.get_shift_carry_stats_bulk", return_value={}),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", side_effect=_resolve_account),
		):
			result = get_pos_shift_monitor(from_date="2026-06-05", to_date="2026-06-05")

		self.assertTrue(result.get("success"))
		self.assertEqual(result["summary"]["open_count"], 1)
		self.assertEqual(result["summary"]["closed_count"], 1)
		self.assertEqual(result["summary"]["discrepancy_count"], 1)
		self.assertEqual(result["summary"]["discrepancy_total"], 50.0)
		self.assertEqual(len(result["shifts"]), 2)

		closed_row = next(row for row in result["shifts"] if row["opening_entry"] == "POS-OPE-0001")
		self.assertEqual(closed_row["shift_status"], "closed")
		self.assertEqual(closed_row["closing_entry"], "POS-CLO-0001")
		self.assertEqual(closed_row["opened_by_full_name"], "Omar Opener")
		self.assertEqual(closed_row["closed_by_full_name"], "Sara Closer")
		self.assertEqual(closed_row["cash_account"], "Dokki - J")
		self.assertEqual(closed_row["opening_amount"], 1000.0)
		self.assertEqual(closed_row["expected_closing_amount"], 1400.0)
		self.assertEqual(closed_row["actual_closing_amount"], 1450.0)
		self.assertEqual(closed_row["difference_amount"], 50.0)
		self.assertEqual(closed_row["difference_kind"], "surplus")
		self.assertEqual(closed_row["journal_entry"], "JE-SHIFT-0001")

		open_row = next(row for row in result["shifts"] if row["opening_entry"] == "POS-OPE-0002")
		self.assertEqual(open_row["shift_status"], "open")
		self.assertIsNone(open_row["closing_entry"])
		self.assertIsNone(open_row["closed_at"])
		self.assertEqual(open_row["cash_account"], "Nasr city - J")

	def test_get_pos_shift_monitor_applies_closed_status_filter(self):
		"""Closed filter should exclude open shifts from the response.

		Mock repaired, no behaviour change. `_shift_monitor_user_details` also
		resolves the Employee behind each user, and that call passes a FILTER
		DICT as the `name` argument (`{"user_id": ...}`) with a field LIST. The
		old lambda folded every call into a `(doctype, name, fieldname)` tuple
		key, which raises `TypeError: unhashable type` the moment a dict arrives
		— the test errored before it could assert anything. The stub now keys on
		the string lookups and answers the dict-filtered Employee reads
		separately. `courier_carry` is stubbed for the same hermeticity reason as
		the sibling test above.
		"""
		from jarz_pos.api.manager import get_pos_shift_monitor

		opening = SimpleNamespace(
			name="POS-OPE-0001",
			user="opener@example.com",
			company="JARZ",
			pos_profile="Dokki",
			period_start_date="2026-06-05 08:00:00",
			balance_details=[SimpleNamespace(opening_amount=1000)],
		)
		closing = SimpleNamespace(
			name="POS-CLO-0001",
			owner="closer@example.com",
			period_end_date="2026-06-05 16:00:00",
			payment_reconciliation=[SimpleNamespace(expected_amount=1200, closing_amount=1200)],
		)

		mock_frappe = MagicMock()
		mock_frappe.get_roles.return_value = ["System Manager"]
		mock_frappe.throw.side_effect = _raise_frappe
		mock_frappe.get_all.return_value = [{"name": "POS-OPE-0001"}]
		mock_frappe.get_doc.side_effect = (
			lambda doctype, name: opening if doctype == "POS Opening Entry" else closing
		)

		def _db_get_value(doctype, name, fieldname, *args, **kwargs):
			# Employee is looked up by filter dict, not by name — an unhashable
			# key, so it has to be handled before the tuple lookup below.
			if isinstance(name, dict):
				if doctype == "Employee":
					return {
						"opener@example.com": {"name": "EMP-OPEN", "employee_name": "Omar"},
						"closer@example.com": {"name": "EMP-CLOSE", "employee_name": "Sara"},
					}.get(name.get("user_id"))
				return None
			return {
				("POS Opening Entry", "POS-OPE-0001", "pos_closing_entry"): "POS-CLO-0001",
				("User", "opener@example.com", "full_name"): "Omar Opener",
				("User", "closer@example.com", "full_name"): "Sara Closer",
			}.get((doctype, name, fieldname))

		mock_frappe.db.get_value.side_effect = _db_get_value

		with (
			patch("jarz_pos.api.manager.frappe", mock_frappe),
			patch("jarz_pos.api.manager._current_user_shift_monitor_profiles", return_value=["Dokki"]),
			patch("jarz_pos.api.manager._get_all_active_pos_profiles", return_value=["Dokki"]),
			patch(
				"jarz_pos.services.courier_carry.get_carried_balances",
				return_value=_EMPTY_COURIER_OUTSTANDING,
			),
			patch("jarz_pos.services.courier_carry.get_shift_carry_stats_bulk", return_value={}),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
		):
			result = get_pos_shift_monitor(status="closed")

		self.assertEqual(len(result["shifts"]), 1)
		self.assertEqual(result["shifts"][0]["shift_status"], "closed")
		self.assertEqual(result["summary"]["open_count"], 0)
		self.assertEqual(result["summary"]["closed_count"], 1)


class TestEmployeeOrderAmendmentPayment(unittest.TestCase):
	"""An amended Employee order keeps the money shape it was taken with.

	The job cancels the source's Payment Entries before recreating it, so a counter-paid
	(cash) Employee order would otherwise come back as salary debt while its cash stays
	in the drawer. The evidence must be read BEFORE that cancel, and it must be money in
	a ledger — never ``custom_payment_method``, which shipped clients stamp ``Cash`` on
	credit Employee orders.
	"""

	@staticmethod
	def _source(**overrides):
		data = dict(
			name="INV-EMP-AMD-001",
			docstatus=1,
			is_return=0,
			customer="STAFF-Mona",
			pos_profile="Nasr City",
			custom_kanban_profile="Nasr City",
			custom_sales_invoice_state="Recieved",
			custom_payment_method="Cash",
			custom_order_purpose="Employee",
			custom_commercial_policy="Employee Order",
			woo_order_id=None,
			grand_total=150.0,
		)
		data.update(overrides)
		source = _FakeInvoice(**data)
		source.flags = SimpleNamespace(ignore_permissions=False, ignore_woo_outbound=False)
		source.cancel = MagicMock()
		return source

	@staticmethod
	def _frappe(pe_rows=None, account=None, trace=None, allocations=None):
		"""``allocations`` are the Payment Entry Reference rows on the source.

		Omitted, every PE row is taken to allocate the full 150 to the source.
		"""
		mf = MagicMock()
		mf.session.user = "manager@example.com"
		mf.local.site = "frontend"
		mf.logger.return_value = MagicMock()
		mf.parse_json.return_value = [{"item_code": "JAR-M", "qty": 1, "rate": 150}]
		mf.db.sql.return_value = [[1]]
		mf.get_meta.return_value.get_field.return_value = None

		def _get_all(doctype, *args, **kwargs):
			if trace is not None:
				trace.append(f"get_all:{doctype}")
			if doctype == "Payment Entry Reference":
				if allocations is not None:
					return list(allocations)
				return [{"parent": row.get("name"), "allocated_amount": 150.0} for row in (pe_rows or [])]
			# An employee order is on no delivery trip and carries no partner fee
			# row; answering those lookups with Payment Entry rows would hand the
			# amendment job's trip/partner carry a fake trip and a fake fee row.
			if doctype in {"Delivery Trip Invoice", "Sales Partner Transactions"}:
				return []
			return list(pe_rows or [])

		mf.get_all.side_effect = _get_all
		mf.db.get_value.side_effect = lambda *args, **kwargs: account
		return mf

	# -- the resolver -----------------------------------------------------------

	def test_an_explicit_request_wins_without_reading_the_ledger(self):
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		with patch("jarz_pos.api.manager._find_submitted_payment_entries") as find_pes:
			self.assertEqual(_resolve_amendment_employee_payment(self._source(), "cash"), "cash")
			self.assertEqual(_resolve_amendment_employee_payment(self._source(), "credit"), "credit")
		find_pes.assert_not_called()

	def test_a_till_receipt_on_an_employee_order_derives_cash(self):
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		mf = self._frappe(
			pe_rows=[{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": None}],
			account={"account_type": "Cash", "parent_account": "Cash In Hand - J"},
		)
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1"]),
		):
			self.assertEqual(_resolve_amendment_employee_payment(self._source(), None), "cash")

		pe_calls = [c for c in mf.get_all.call_args_list if c.args[0] == "Payment Entry"]
		filters = pe_calls[0].kwargs["filters"]
		self.assertEqual(filters["payment_type"], "Receive")
		self.assertEqual(filters["party_type"], "Customer")
		self.assertEqual(filters["party"], "STAFF-Mona")
		self.assertEqual(filters["docstatus"], 1)

	def test_the_employee_cash_reference_derives_cash(self):
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		mf = self._frappe(
			pe_rows=[{"name": "PE-1", "paid_to": "Unknown - J", "reference_no": "EMP-CASH-INV-EMP-AMD-001"}],
			account={},
		)
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1"]),
		):
			self.assertEqual(_resolve_amendment_employee_payment(self._source(), None), "cash")

	def test_a_cash_label_without_a_payment_is_still_credit(self):
		"""The shipped-dialog case: stamped Cash, never paid."""
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		mf = self._frappe(pe_rows=[])
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=[]),
		):
			self.assertIsNone(
				_resolve_amendment_employee_payment(self._source(custom_payment_method="Cash"), None)
			)

	def test_a_bank_receipt_is_not_counter_cash(self):
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		mf = self._frappe(
			pe_rows=[{"name": "PE-1", "paid_to": "Bank Account - J", "reference_no": "IPY-123"}],
			account={"account_type": "Bank", "parent_account": "Bank Accounts - J"},
		)
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1"]),
		):
			self.assertIsNone(_resolve_amendment_employee_payment(self._source(), None))

	def test_a_non_employee_order_never_derives_cash(self):
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		with patch("jarz_pos.api.manager._find_submitted_payment_entries") as find_pes:
			self.assertIsNone(
				_resolve_amendment_employee_payment(self._source(custom_order_purpose="B2B Supply"), None)
			)
		find_pes.assert_not_called()

	# -- partial till receipts ----------------------------------------------------

	_TILL_ACCOUNT = {"account_type": "Cash", "parent_account": "Cash In Hand - J"}

	def test_a_partial_till_receipt_is_refused_not_guessed(self):
		"""300 EGP credit order, 100 later taken at the counter: neither cash nor credit."""
		from jarz_pos.api.manager import (
			EmployeePaymentUnresolvedError,
			_resolve_amendment_employee_payment,
		)

		mf = self._frappe(
			pe_rows=[{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": "ACC-PAY-1"}],
			account=self._TILL_ACCOUNT,
			allocations=[{"parent": "PE-1", "allocated_amount": 100.0}],
		)
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1"]),
		):
			with self.assertRaises(EmployeePaymentUnresolvedError) as ctx:
				_resolve_amendment_employee_payment(self._source(grand_total=300.0), None)

		self.assertIn("100.00", str(ctx.exception))
		self.assertIn("300.00", str(ctx.exception))

	def test_several_till_receipts_that_cover_the_total_derive_cash(self):
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		mf = self._frappe(
			pe_rows=[
				{"name": "PE-1", "paid_to": "Unknown - J", "reference_no": "EMP-CASH-INV-EMP-AMD-001"},
				{"name": "PE-2", "paid_to": "Nasr City - J", "reference_no": "ACC-PAY-2"},
			],
			account=self._TILL_ACCOUNT,
			allocations=[
				{"parent": "PE-1", "allocated_amount": 100.0},
				{"parent": "PE-2", "allocated_amount": 200.0},
			],
		)
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1", "PE-2"]),
		):
			self.assertEqual(
				_resolve_amendment_employee_payment(self._source(grand_total=300.0), None), "cash"
			)

	def test_coverage_tolerance_is_half_a_piastre(self):
		from jarz_pos.api.manager import (
			EmployeePaymentUnresolvedError,
			_resolve_amendment_employee_payment,
		)

		def _resolve(allocated):
			mf = self._frappe(
				pe_rows=[{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": None}],
				account=self._TILL_ACCOUNT,
				allocations=[{"parent": "PE-1", "allocated_amount": allocated}],
			)
			with (
				patch("jarz_pos.api.manager.frappe", mf),
				patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1"]),
			):
				return _resolve_amendment_employee_payment(self._source(grand_total=300.0), None)

		self.assertEqual(_resolve(299.996), "cash")
		with self.assertRaises(EmployeePaymentUnresolvedError):
			_resolve(299.99)

	def test_a_rounded_invoice_paid_to_its_rounded_total_derives_cash(self):
		from jarz_pos.api.manager import _resolve_amendment_employee_payment

		mf = self._frappe(
			pe_rows=[{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": None}],
			account=self._TILL_ACCOUNT,
			allocations=[{"parent": "PE-1", "allocated_amount": 300.0}],
		)
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1"]),
		):
			self.assertEqual(
				_resolve_amendment_employee_payment(
					self._source(grand_total=300.25, rounded_total=300.0), None
				),
				"cash",
			)

	def test_only_till_receipts_count_toward_coverage(self):
		"""A bank receipt for the rest does not make the till side whole."""
		from jarz_pos.api.manager import (
			EmployeePaymentUnresolvedError,
			_resolve_amendment_employee_payment,
		)

		accounts = {
			"Nasr City - J": self._TILL_ACCOUNT,
			"Bank Account - J": {"account_type": "Bank", "parent_account": "Bank Accounts - J"},
		}
		mf = self._frappe(
			pe_rows=[
				{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": None},
				{"name": "PE-2", "paid_to": "Bank Account - J", "reference_no": "IPY-9"},
			],
			allocations=[{"parent": "PE-1", "allocated_amount": 100.0}],
		)
		mf.db.get_value.side_effect = lambda doctype, name, *a, **k: accounts.get(name)
		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_submitted_payment_entries", return_value=["PE-1", "PE-2"]),
		):
			with self.assertRaises(EmployeePaymentUnresolvedError):
				_resolve_amendment_employee_payment(self._source(grand_total=300.0), None)

		ref_calls = [c for c in mf.get_all.call_args_list if c.args[0] == "Payment Entry Reference"]
		self.assertEqual(len(ref_calls), 1)
		ref_filters = ref_calls[0].kwargs["filters"]
		self.assertEqual(ref_filters["parent"], ["in", ["PE-1"]])
		self.assertEqual(ref_filters["reference_name"], "INV-EMP-AMD-001")

	# -- the job ----------------------------------------------------------------

	def _run_job(self, source, mf, *, find_pes=None, trace=None, **job_kwargs):
		from jarz_pos.api.manager import _run_invoice_amendment_job

		payment_entry = MagicMock()
		payment_entry.name = "PE-1"
		payment_entry.get.side_effect = (
			lambda fieldname, default=None: 1 if fieldname == "docstatus" else default
		)
		payment_entry.flags = SimpleNamespace(ignore_permissions=False)
		payment_entry.cancel.side_effect = lambda: trace.append("cancel_pe") if trace is not None else None

		mf.get_doc.side_effect = lambda doctype, name: {
			("Sales Invoice", source.name): source,
			("Payment Entry", "PE-1"): payment_entry,
		}[(doctype, name)]
		creation = MagicMock(return_value={"invoice_name": "INV-EMP-AMD-001-1"})

		with (
			patch("jarz_pos.api.manager.frappe", mf),
			patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
			patch("jarz_pos.api.manager.get_invoice_amendment_eligibility", return_value={"can_amend": True}),
			patch("jarz_pos.api.manager.assert_pos_profile_matches_territory", return_value=None),
			patch("jarz_pos.api.manager.resolve_order_territory", return_value=None),
			patch("jarz_pos.api.manager._resolve_amendment_delivery_income", return_value=None),
			patch("jarz_pos.api.manager._resolve_amendment_price_list", return_value=None),
			patch(
				"jarz_pos.api.manager._find_submitted_payment_entries",
				find_pes or MagicMock(return_value=["PE-1"]),
			),
			patch("jarz_pos.api.manager._find_active_custom_shipping_requests", return_value=[]),
			patch(
				"jarz_pos.api.manager._temporary_invoice_creation_form_context", return_value=nullcontext()
			),
			patch("jarz_pos.api.manager._create_amendment_invoice", creation),
			patch("jarz_pos.api.manager._mark_source_invoice_as_amended"),
			patch("jarz_pos.api.manager._add_invoice_audit_comment"),
			patch("jarz_pos.api.manager._carry_over_invoice_notes"),
			patch("jarz_pos.api.manager._build_invoice_amendment_response", return_value={"success": True}),
		):
			result = _run_invoice_amendment_job(
				invoice_id=source.name,
				request_id="amd-emp-1",
				cart_json='[{"item_code":"JAR-M","qty":1,"rate":150}]',
				**job_kwargs,
			)
		return result, creation, source

	def test_job_recreates_a_till_paid_employee_order_as_cash(self):
		trace = []
		mf = self._frappe(
			pe_rows=[
				{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": "EMP-CASH-INV-EMP-AMD-001"}
			],
			account={"account_type": "Cash", "parent_account": "Cash In Hand - J"},
			trace=trace,
		)
		result, creation, source = self._run_job(self._source(), mf, trace=trace)

		self.assertTrue(result.get("success"), result)
		self.assertEqual(creation.call_args.kwargs["employee_payment"], "cash")
		# 10th positional argument of create_pos_invoice is payment_method.
		self.assertEqual(creation.call_args.args[9], "Cash")
		# The evidence was read BEFORE the Payment Entry was cancelled.
		self.assertIn("cancel_pe", trace)
		self.assertLess(trace.index("get_all:Payment Entry"), trace.index("cancel_pe"))
		source.cancel.assert_called_once()

	def test_job_keeps_a_credit_employee_order_on_credit(self):
		mf = self._frappe(pe_rows=[])
		result, creation, _ = self._run_job(self._source(), mf, find_pes=MagicMock(return_value=[]))

		self.assertTrue(result.get("success"), result)
		self.assertIsNone(creation.call_args.kwargs["employee_payment"])
		# The source label is replayed untouched, exactly as before.
		self.assertEqual(creation.call_args.args[9], "Cash")

	def test_job_forwards_an_explicit_choice(self):
		mf = self._frappe(pe_rows=[])
		result, creation, _ = self._run_job(
			self._source(custom_payment_method="Credit"),
			mf,
			find_pes=MagicMock(return_value=[]),
			employee_payment="cash",
		)

		self.assertTrue(result.get("success"), result)
		self.assertEqual(creation.call_args.kwargs["employee_payment"], "cash")
		# A stale source label must not contradict the cash choice.
		self.assertEqual(creation.call_args.args[9], "Cash")

	def test_job_refuses_when_the_evidence_cannot_be_read(self):
		mf = self._frappe()
		result, creation, source = self._run_job(
			self._source(),
			mf,
			find_pes=MagicMock(side_effect=RuntimeError("db gone")),
		)

		self.assertFalse(result.get("success"))
		self.assertEqual(result.get("amendment_block_code"), "employee_payment_unresolved")
		creation.assert_not_called()
		source.cancel.assert_not_called()

	def test_job_refuses_a_partly_till_paid_employee_order(self):
		trace = []
		mf = self._frappe(
			pe_rows=[{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": "ACC-PAY-1"}],
			account={"account_type": "Cash", "parent_account": "Cash In Hand - J"},
			allocations=[{"parent": "PE-1", "allocated_amount": 100.0}],
			trace=trace,
		)
		result, creation, source = self._run_job(self._source(grand_total=300.0), mf, trace=trace)

		self.assertFalse(result.get("success"))
		self.assertEqual(result.get("amendment_block_code"), "employee_payment_unresolved")
		self.assertIn("partly paid", result.get("error"))
		creation.assert_not_called()
		source.cancel.assert_not_called()
		self.assertNotIn("cancel_pe", trace)

	# -- the client's payment_method on an Employee source ------------------------

	@staticmethod
	def _ignored_method_warnings(mf):
		return [
			c
			for c in mf.logger.return_value.warning.call_args_list
			if c.args and "amendment_employee_payment_method" in str(c.args[0])
		]

	def test_job_ignores_the_client_method_on_a_cash_employee_order(self):
		mf = self._frappe(
			pe_rows=[
				{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": "EMP-CASH-INV-EMP-AMD-001"}
			],
			account={"account_type": "Cash", "parent_account": "Cash In Hand - J"},
		)
		result, creation, _ = self._run_job(self._source(), mf, payment_method="Instapay")

		self.assertTrue(result.get("success"), result)
		self.assertEqual(creation.call_args.kwargs["employee_payment"], "cash")
		self.assertEqual(creation.call_args.args[9], "Cash")
		self.assertEqual(len(self._ignored_method_warnings(mf)), 1)

	def test_job_never_sends_credit_for_a_credit_employee_order(self):
		"""``Credit`` would drag a salary debt through the B2B credit-terms gate."""
		mf = self._frappe(pe_rows=[])
		result, creation, _ = self._run_job(
			self._source(custom_payment_method="Cash"),
			mf,
			find_pes=MagicMock(return_value=[]),
			payment_method="Credit",
		)

		self.assertTrue(result.get("success"), result)
		self.assertIsNone(creation.call_args.kwargs["employee_payment"])
		# The source's shipped-dialog Cash label, not the client's Credit.
		self.assertEqual(creation.call_args.args[9], "Cash")
		self.assertEqual(len(self._ignored_method_warnings(mf)), 1)

	def test_job_drops_a_non_cash_source_label_on_a_credit_employee_order(self):
		for source_label, client_method in (("Credit", None), ("Instapay", "Instapay"), ("", "Credit")):
			with self.subTest(source_label=source_label, client_method=client_method):
				mf = self._frappe(pe_rows=[])
				result, creation, _ = self._run_job(
					self._source(custom_payment_method=source_label),
					mf,
					find_pes=MagicMock(return_value=[]),
					payment_method=client_method,
				)

				self.assertTrue(result.get("success"), result)
				self.assertIsNone(creation.call_args.kwargs["employee_payment"])
				self.assertIsNone(creation.call_args.args[9])
				self.assertEqual(len(self._ignored_method_warnings(mf)), 1 if client_method else 0)

	def test_job_logs_nothing_when_the_client_method_already_agrees(self):
		mf = self._frappe(
			pe_rows=[
				{"name": "PE-1", "paid_to": "Nasr City - J", "reference_no": "EMP-CASH-INV-EMP-AMD-001"}
			],
			account={"account_type": "Cash", "parent_account": "Cash In Hand - J"},
		)
		result, creation, _ = self._run_job(self._source(), mf, payment_method="Cash")

		self.assertTrue(result.get("success"), result)
		self.assertEqual(creation.call_args.args[9], "Cash")
		self.assertEqual(self._ignored_method_warnings(mf), [])

	def test_job_still_takes_the_client_method_for_a_non_employee_order(self):
		mf = self._frappe(pe_rows=[])
		result, creation, _ = self._run_job(
			self._source(custom_order_purpose="", custom_payment_method="Cash"),
			mf,
			find_pes=MagicMock(return_value=[]),
			payment_method="Instapay",
		)

		self.assertTrue(result.get("success"), result)
		self.assertEqual(creation.call_args.args[9], "Instapay")
		self.assertEqual(self._ignored_method_warnings(mf), [])

	def test_submit_forwards_employee_payment_and_changes_the_job_id(self):
		from jarz_pos.api.manager import submit_invoice_amendment

		def _submit(**kwargs):
			source = self._source()
			mf = self._frappe()
			mf.get_doc.side_effect = None
			mf.get_doc.return_value = source
			mf.enqueue.return_value = {"success": True}
			mf.utils.flt.side_effect = lambda value=0, precision=None: float(value or 0)
			mf.parse_json.side_effect = lambda value: value
			with (
				patch("jarz_pos.api.manager.frappe", mf),
				patch("jarz_pos.api.manager._ensure_profile_scoped_invoice_access"),
				patch("jarz_pos.api.manager._find_existing_amendment_invoice", return_value=None),
				patch(
					"jarz_pos.api.manager.get_invoice_amendment_eligibility", return_value={"can_amend": True}
				),
			):
				submit_invoice_amendment(
					invoice_id=source.name,
					cart_json='[{"item_code":"JAR-M","qty":1,"rate":150}]',
					**kwargs,
				)
			return mf.enqueue.call_args.kwargs

		without = _submit()
		with_cash = _submit(employee_payment="cash")

		self.assertIsNone(without["employee_payment"])
		self.assertEqual(with_cash["employee_payment"], "cash")
		self.assertNotEqual(without["job_id"], with_cash["job_id"])
