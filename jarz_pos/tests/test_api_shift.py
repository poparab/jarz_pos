import unittest
from unittest.mock import MagicMock, patch


def _raise_frappe(message, exc=None, title=None):
	if exc and isinstance(exc, type) and issubclass(exc, Exception):
		raise exc(message)
	raise Exception(message)


def _make_mock_frappe():
	mock_frappe = MagicMock()
	mock_frappe.throw.side_effect = _raise_frappe
	mock_frappe.session.user = "staff@example.com"
	mock_frappe.message_log = []
	return mock_frappe


class TestShiftAPI(unittest.TestCase):
	def test_normalize_opening_balances_accepts_json_string(self):
		from jarz_pos.api.shift import _normalize_opening_balances_payload

		payload = '[{"opening_amount":1250.5,"mode_of_payment":"Cash"}]'
		result = _normalize_opening_balances_payload(payload)

		self.assertEqual(len(result), 1)
		self.assertEqual(result[0]["mode_of_payment"], "Cash")
		self.assertEqual(result[0]["opening_amount"], 1250.5)

	def test_required_cash_count_rejects_missing_value(self):
		from jarz_pos.api.shift import _get_required_cash_count

		mock_frappe = _make_mock_frappe()

		with patch("jarz_pos.api.shift.frappe", mock_frappe):
			with self.assertRaises(Exception):
				_get_required_cash_count(
					{"mode_of_payment": "Cash"},
					"opening_amount",
					"Opening cash count",
				)

	def test_required_cash_count_accepts_explicit_zero(self):
		from jarz_pos.api.shift import _get_required_cash_count

		amount = _get_required_cash_count(
			{"mode_of_payment": "Cash", "opening_amount": "0.00"},
			"opening_amount",
			"Opening cash count",
		)

		self.assertEqual(amount, 0)

	def test_normalize_closing_balances_accepts_json_string(self):
		from jarz_pos.api.shift import _normalize_closing_balances_payload

		payload = '[{"closing_amount":25876.66,"mode_of_payment":"Cash"}]'
		result = _normalize_closing_balances_payload(payload)

		self.assertEqual(len(result), 1)
		self.assertEqual(result[0]["mode_of_payment"], "Cash")
		self.assertEqual(result[0]["closing_amount"], 25876.66)

	def test_normalize_closing_balances_rejects_invalid_string(self):
		from jarz_pos.api.shift import _normalize_closing_balances_payload

		mock_frappe = _make_mock_frappe()

		with patch("jarz_pos.api.shift.frappe", mock_frappe):
			with self.assertRaises(Exception):
				_normalize_closing_balances_payload("not-json")

	def test_get_shift_payment_methods_hides_system_amounts(self):
		from jarz_pos.api.shift import get_shift_payment_methods

		mock_frappe = _make_mock_frappe()
		mock_frappe.get_doc.return_value = MagicMock(company="JARZ", branch="Dokki")

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift._assert_user_has_profile_access"),
			patch("jarz_pos.api.shift._get_profile_primary_mode_of_payment", return_value="Cash"),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._ensure_mode_of_payment_account"),
		):
			result = get_shift_payment_methods("Dokki")

		self.assertEqual(len(result), 1)
		self.assertEqual(result[0]["mode_of_payment"], "Cash")
		self.assertEqual(result[0]["amounts_hidden"], 1)
		self.assertNotIn("current_balance", result[0])
		self.assertNotIn("default_amount", result[0])
		self.assertNotIn("suggested_opening_amount", result[0])

	def test_ensure_mode_of_payment_account_never_overwrites(self):
		"""One company-wide row, three tills: opening a shift must not repoint it."""
		from jarz_pos.api.shift import _ensure_mode_of_payment_account

		mock_frappe = _make_mock_frappe()
		mock_frappe.db.exists.return_value = "row-1"

		with patch("jarz_pos.api.shift.frappe", mock_frappe):
			_ensure_mode_of_payment_account("Cash", "JARZ", "Nasr city - J")

		mock_frappe.db.set_value.assert_not_called()
		mock_frappe.get_doc.assert_not_called()

	def test_ensure_mode_of_payment_account_creates_when_missing(self):
		"""Still seeds a row when none exists, which is what avoids the 417."""
		from jarz_pos.api.shift import _ensure_mode_of_payment_account

		mock_frappe = _make_mock_frappe()
		mock_frappe.db.exists.return_value = None

		with patch("jarz_pos.api.shift.frappe", mock_frappe):
			_ensure_mode_of_payment_account("Cash", "JARZ", "Dokki - J")

		mock_frappe.get_doc.assert_called_once()
		self.assertEqual(mock_frappe.get_doc.call_args[0][0]["default_account"], "Dokki - J")
		mock_frappe.db.set_value.assert_not_called()

	def test_start_shift_requires_explicit_opening_amount(self):
		from jarz_pos.api.shift import start_shift

		mock_frappe = _make_mock_frappe()
		mock_frappe.db.get_value.return_value = "JARZ"
		mock_frappe.new_doc.return_value = MagicMock(
			balance_details=[],
			append=MagicMock(),
			insert=MagicMock(),
			submit=MagicMock(),
			add_comment=MagicMock(),
			name="POS-OPE-2026-00001",
		)

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift._assert_user_has_profile_access"),
			patch("jarz_pos.api.shift._get_latest_opening_entry", return_value=None),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._ensure_mode_of_payment_account"),
			patch("jarz_pos.api.shift._get_account_balance", return_value=1250.0),
		):
			with self.assertRaises(Exception):
				start_shift(
					"Dokki",
					[{"mode_of_payment": "Cash", "account": "Dokki - J"}],
				)

	def test_get_shift_summary_hides_pre_submit_amounts(self):
		from jarz_pos.api.shift import get_shift_summary

		mock_frappe = _make_mock_frappe()
		opening = MagicMock()
		opening.user = "staff@example.com"
		opening.name = "POS-OPE-2026-00001"
		opening.status = "Open"
		opening.company = "JARZ"
		opening.pos_profile = "Dokki"
		opening.period_start_date = "2026-05-27 08:00:00"
		opening.period_end_date = None
		mock_frappe.get_doc.return_value = opening

		closing_draft = MagicMock()
		closing_draft.total_quantity = 4
		closing_draft.payment_reconciliation = [
			MagicMock(mode_of_payment="Cash", opening_amount=500),
		]

		# The courier block is built in the carry service off its own frappe
		# handle; an empty sweep is what "nothing is out with a courier" looks
		# like, and it keeps the real builder in the path.
		carry_frappe = _make_mock_frappe()
		carry_frappe.db.sql.return_value = []

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.services.courier_carry.frappe", carry_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing_draft),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch(
				"jarz_pos.api.shift._get_shift_account_movements",
				return_value=[
					{
						"voucher_type": "Sales Invoice",
						"voucher_no": "ACC-SINV-0001",
						"debit": 500,
						"credit": 0,
					}
				],
			),
		):
			result = get_shift_summary("POS-OPE-2026-00001")

		self.assertEqual(result["amounts_hidden"], 1)
		self.assertEqual(result["variance_visible"], 0)
		self.assertEqual(result["invoice_count"], 1)
		self.assertNotIn("account_balance", result)
		self.assertNotIn("total_sales", result)
		self.assertNotIn("total_outflows", result)
		self.assertNotIn("net_movement", result)
		self.assertNotIn("account_movements", result)
		self.assertNotIn("grand_total", result)
		self.assertNotIn("net_total", result)
		self.assertIn("courier_close_block", result)
		self.assertFalse(result["courier_close_block"]["blocked"])
		self.assertEqual(result["payment_reconciliation"], [{"mode_of_payment": "Cash"}])

	def test_get_shift_summary_falls_back_to_opening_balance_details_when_draft_rows_are_blank(self):
		from jarz_pos.api.shift import get_shift_summary

		mock_frappe = _make_mock_frappe()
		opening = MagicMock()
		opening.user = "staff@example.com"
		opening.name = "POS-OPE-2026-00001"
		opening.status = "Open"
		opening.company = "JARZ"
		opening.pos_profile = "Dokki"
		opening.period_start_date = "2026-05-27 08:00:00"
		opening.period_end_date = None
		opening.balance_details = [
			MagicMock(mode_of_payment="Cash", opening_amount=500),
		]
		mock_frappe.get_doc.return_value = opening

		closing_draft = MagicMock()
		closing_draft.total_quantity = 0
		closing_draft.payment_reconciliation = [
			MagicMock(mode_of_payment="", opening_amount=0),
		]

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing_draft),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_shift_account_movements", return_value=[]),
			patch(
				"jarz_pos.api.shift._get_shift_courier_close_block",
				return_value={
					"blocked": False,
					"pos_profile": "Dokki",
					"transaction_count": 0,
					"invoice_count": 0,
					"party_count": 0,
					"net_balance": 0.0,
					"parties": [],
				},
			),
		):
			result = get_shift_summary("POS-OPE-2026-00001")

		self.assertEqual(result["payment_reconciliation"], [{"mode_of_payment": "Cash"}])

	def test_get_shift_summary_throws_when_no_payment_mode_is_available(self):
		from jarz_pos.api.shift import get_shift_summary

		mock_frappe = _make_mock_frappe()
		opening = MagicMock()
		opening.user = "staff@example.com"
		opening.name = "POS-OPE-2026-00001"
		opening.status = "Open"
		opening.company = "JARZ"
		opening.pos_profile = "Dokki"
		opening.period_start_date = "2026-05-27 08:00:00"
		opening.period_end_date = None
		opening.balance_details = []
		mock_frappe.get_doc.return_value = opening

		closing_draft = MagicMock()
		closing_draft.total_quantity = 0
		closing_draft.payment_reconciliation = []

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing_draft),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_shift_account_movements", return_value=[]),
			patch(
				"jarz_pos.api.shift._get_shift_courier_close_block",
				return_value={
					"blocked": False,
					"pos_profile": "Dokki",
					"transaction_count": 0,
					"invoice_count": 0,
					"party_count": 0,
					"net_balance": 0.0,
					"parties": [],
				},
			),
		):
			with self.assertRaises(Exception) as ctx:
				get_shift_summary("POS-OPE-2026-00001")

		self.assertIn("No payment method is available to close shift POS-OPE-2026-00001", str(ctx.exception))

	def test_end_shift_requires_explicit_closing_amount(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _make_mock_frappe()
		opening = MagicMock()
		opening.user = "staff@example.com"
		opening.status = "Open"
		opening.docstatus = 1
		opening.company = "JARZ"
		opening.pos_profile = "Dokki"
		opening.name = "POS-OPE-2026-00001"
		mock_frappe.get_doc.return_value = opening

		closing = MagicMock()
		closing.payment_reconciliation = [MagicMock(mode_of_payment="Cash")]

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_account_balance", return_value=25876.66),
		):
			with self.assertRaises(Exception):
				end_shift(
					"POS-OPE-2026-00001",
					[{"mode_of_payment": "Cash"}],
				)

		closing.insert.assert_not_called()

	def test_end_shift_normalizes_string_payload_before_processing(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _make_mock_frappe()
		opening = MagicMock()
		opening.user = "staff@example.com"
		opening.status = "Open"
		opening.docstatus = 1
		opening.company = "JARZ"
		opening.pos_profile = "Dokki"
		opening.name = "POS-OPE-2026-00001"
		mock_frappe.get_doc.return_value = opening

		closing = MagicMock()
		closing.payment_reconciliation = [MagicMock(mode_of_payment="Cash", opening_amount=500)]
		closing.name = "POS-CLO-2026-00001"
		closing.status = "Closed"
		closing.net_total = 0
		closing.total_quantity = 0

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_account_balance", return_value=25876.66),
			patch("jarz_pos.api.shift._get_shift_account_movements", return_value=[]),
			patch("jarz_pos.api.shift._throw_if_shift_has_unsettled_courier_transactions"),
			patch(
				"jarz_pos.api.shift.shift_close_gates.collect_close_blockers",
				return_value={"enabled": True, "blocked": False, "total": 0, "categories": []},
			),
		):
			result = end_shift(
				"POS-OPE-2026-00001",
				'[{"closing_amount":25876.66,"mode_of_payment":"Cash"}]',
			)

		self.assertEqual(closing.payment_reconciliation[0].closing_amount, 25876.66)
		self.assertEqual(closing.payment_reconciliation[0].expected_amount, 25876.66)
		closing.insert.assert_called_once_with(ignore_permissions=True)
		closing.submit.assert_called_once_with()
		self.assertEqual(result["closing_entry"], "POS-CLO-2026-00001")
		self.assertEqual(result["amounts_hidden"], 0)
		self.assertEqual(result["variance_visible"], 1)
		self.assertEqual(result["payment_reconciliation"][0]["difference"], 0)

	def test_end_shift_falls_back_to_opening_balance_details_when_closing_rows_are_missing(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _make_mock_frappe()
		opening = MagicMock()
		opening.user = "staff@example.com"
		opening.status = "Open"
		opening.docstatus = 1
		opening.company = "JARZ"
		opening.pos_profile = "Dokki"
		opening.name = "POS-OPE-2026-00001"
		opening.balance_details = [
			MagicMock(mode_of_payment="Cash", opening_amount=500),
		]
		mock_frappe.get_doc.return_value = opening

		closing = MagicMock()
		closing.payment_reconciliation = []
		closing.name = "POS-CLO-2026-00001"
		closing.status = "Closed"
		closing.net_total = 0
		closing.total_quantity = 0

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_account_balance", return_value=25876.66),
			patch("jarz_pos.api.shift._get_shift_account_movements", return_value=[]),
			patch("jarz_pos.api.shift._throw_if_shift_has_unsettled_courier_transactions"),
			patch(
				"jarz_pos.api.shift.shift_close_gates.collect_close_blockers",
				return_value={"enabled": True, "blocked": False, "total": 0, "categories": []},
			),
		):
			result = end_shift(
				"POS-OPE-2026-00001",
				[{"closing_amount": 25876.66, "mode_of_payment": "Cash"}],
			)

		self.assertEqual(len(closing.payment_reconciliation), 1)
		self.assertEqual(closing.payment_reconciliation[0].mode_of_payment, "Cash")
		self.assertEqual(closing.payment_reconciliation[0].opening_amount, 500)
		self.assertEqual(closing.payment_reconciliation[0].expected_amount, 25876.66)
		self.assertEqual(closing.payment_reconciliation[0].closing_amount, 25876.66)
		closing.insert.assert_called_once_with(ignore_permissions=True)
		closing.submit.assert_called_once_with()
		self.assertEqual(result["payment_reconciliation"][0]["mode_of_payment"], "Cash")

	def test_get_shift_courier_close_block_uses_effective_profile_and_counts_rows(self):
		from jarz_pos.api.shift import _get_shift_courier_close_block

		mock_frappe = _make_mock_frappe()
		mock_frappe.db.has_column.return_value = True
		mock_frappe.db.sql.return_value = [
			{
				"courier_transaction": "CT-0001",
				"reference_invoice": "ACC-SINV-0001",
				"amount": 120,
				"shipping_amount": 30,
				"party_type": "Employee",
				"party": "HR-EMP-0001",
			},
			{
				"courier_transaction": "CT-0002",
				"reference_invoice": "ACC-SINV-0001",
				"amount": 80,
				"shipping_amount": 10,
				"party_type": "Employee",
				"party": "HR-EMP-0001",
			},
		]

		def _db_get_value(doctype, name, fieldname):
			if doctype == "Employee":
				return "Ali Courier"
			return None

		mock_frappe.db.get_value.side_effect = _db_get_value

		# The builder moved into the carry service; the shift module now delegates,
		# so the mock has to land where the query is actually issued.
		with patch("jarz_pos.services.courier_carry.frappe", mock_frappe):
			result = _get_shift_courier_close_block("Nasr city")

		query = mock_frappe.db.sql.call_args.args[0]
		self.assertIn("COALESCE(NULLIF(si.custom_kanban_profile, ''), si.pos_profile)", query)
		self.assertTrue(result["blocked"])
		self.assertEqual(result["transaction_count"], 2)
		self.assertEqual(result["invoice_count"], 1)
		self.assertEqual(result["party_count"], 1)
		self.assertEqual(result["net_balance"], 160)
		self.assertEqual(result["parties"][0]["display_name"], "Ali Courier")
		# Per-transaction rows are what the closing checklist ticks.
		self.assertTrue(result["requires_acknowledgement"])
		self.assertEqual(
			[row["courier_transaction"] for row in result["transactions"]],
			["CT-0001", "CT-0002"],
		)
		self.assertEqual(result["transactions"][0]["net_balance"], 90)

	def test_acknowledgement_passes_when_every_transaction_is_confirmed(self):
		from jarz_pos.api.shift import _assert_courier_acknowledgement

		mock_frappe = _make_mock_frappe()
		block = {
			"transactions": [
				{"courier_transaction": "CT-0001", "reference_invoice": "ACC-SINV-0001"},
				{"courier_transaction": "CT-0002", "reference_invoice": "ACC-SINV-0002"},
			]
		}

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift._get_shift_courier_close_block", return_value=block),
		):
			result = _assert_courier_acknowledgement("Dokki", ["CT-0001", "CT-0002"])

		self.assertIs(result, block)
		mock_frappe.throw.assert_not_called()

	def test_acknowledgement_rejects_a_transaction_the_closer_skipped(self):
		from jarz_pos.api.shift import _assert_courier_acknowledgement

		mock_frappe = _make_mock_frappe()
		block = {
			"transactions": [
				{"courier_transaction": "CT-0001", "reference_invoice": "ACC-SINV-0001"},
				{"courier_transaction": "CT-0002", "reference_invoice": "ACC-SINV-0002"},
			]
		}

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift._get_shift_courier_close_block", return_value=block),
		):
			with self.assertRaises(Exception):
				_assert_courier_acknowledgement("Dokki", ["CT-0001"])

	def test_acknowledgement_catches_a_transaction_created_mid_close(self):
		"""The set is compared against the database, not against what was shown.

		A dispatch that happens while the closing screen is open would otherwise be
		carried without anybody confirming it.
		"""
		from jarz_pos.api.shift import _assert_courier_acknowledgement

		mock_frappe = _make_mock_frappe()
		block = {
			"transactions": [
				{"courier_transaction": "CT-0001", "reference_invoice": "ACC-SINV-0001"},
				{"courier_transaction": "CT-9999", "reference_invoice": "ACC-SINV-9999"},
			]
		}

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift._get_shift_courier_close_block", return_value=block),
		):
			with self.assertRaises(Exception):
				_assert_courier_acknowledgement("Dokki", ["CT-0001"])

	def test_end_shift_blocks_when_unsettled_courier_transactions_exist(self):
		from jarz_pos.api.shift import end_shift

		mock_frappe = _make_mock_frappe()
		opening = MagicMock()
		opening.user = "staff@example.com"
		opening.status = "Open"
		opening.docstatus = 1
		opening.company = "JARZ"
		opening.pos_profile = "Dokki"
		opening.name = "POS-OPE-2026-00001"
		mock_frappe.get_doc.return_value = opening

		closing = MagicMock()
		closing.payment_reconciliation = [MagicMock(mode_of_payment="Cash", opening_amount=500)]

		with (
			patch("jarz_pos.api.shift.frappe", mock_frappe),
			patch("jarz_pos.api.shift.make_closing_entry_from_opening", return_value=closing),
			patch(
				"jarz_pos.api.shift._get_shift_courier_close_block",
				return_value={
					"blocked": True,
					"transaction_count": 2,
					"party_count": 1,
					"invoice_count": 1,
				},
			),
			patch("jarz_pos.api.shift._resolve_pos_profile_account", return_value="Dokki - J"),
			patch("jarz_pos.api.shift._get_account_balance", return_value=25876.66),
		):
			with self.assertRaises(Exception):
				end_shift(
					"POS-OPE-2026-00001",
					[{"closing_amount": 25876.66, "mode_of_payment": "Cash"}],
				)

		closing.insert.assert_not_called()
		closing.submit.assert_not_called()
