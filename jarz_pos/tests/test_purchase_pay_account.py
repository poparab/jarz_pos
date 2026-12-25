"""Paying a credit bill takes the money from the account the user chose.

``get_payment_entry`` prefers the bill's own mode of payment ("Cash") over the
``bank_account`` it is given, so the stand-in below returns the main cash
account no matter what was asked for, exactly as ERPNext does on this site.

Pure ``unittest`` with mocks -- no site.
"""

import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from jarz_pos.api import purchase as pu

CASH = "Cash - J"
BANK = "Bank Account - J"
DRAWER = "Nasr city - J"
TYPES = {CASH: "Cash", BANK: "Bank", DRAWER: "Cash"}


class TestPayPurchaseInvoiceAccount(unittest.TestCase):
	def _pay(self, account, mode, option):
		pi = MagicMock(docstatus=1, outstanding_amount=100.0, company="JARZ", status="Paid")
		pe = types.SimpleNamespace(
			name="PE-1",
			doctype="Payment Entry",
			paid_from=CASH,
			paid_from_account_type="Cash",
			paid_from_account_currency="EGP",
			posting_date="2026-12-25",
			reference_no=None,
			reference_date=None,
			flags=types.SimpleNamespace(),
		)
		booked = {}
		pe.insert = lambda: booked.update(vars(pe))
		pe.submit = lambda: None

		fake = MagicMock()
		fake.get_doc.return_value = pi
		fake.db.get_value.side_effect = lambda _dt, name, *_a, **_k: {
			"account_type": TYPES[name],
			"account_currency": "EGP",
		}
		module = "erpnext.accounts.doctype.payment_entry.payment_entry"
		parts = module.split(".")
		names = [".".join(parts[: i + 1]) for i in range(len(parts))]
		stubs = {name: types.ModuleType(name) for name in names}
		stubs[module].get_payment_entry = lambda *_a, **_k: pe
		with (
			patch.dict(sys.modules, stubs),
			patch.object(pu, "frappe", fake),
			patch.object(pu, "_ensure_manager_access"),
			patch.object(pu, "_resolve_payment_account", return_value=account),
			patch.object(pu, "_resolve_payment_mode", return_value=mode),
			patch.object(pu, "apply_ledger_posting_datetime"),
		):
			pu.pay_purchase_invoice("PI-1", payment_option=option)
		return booked

	def test_instapay_leaves_the_bank_with_a_reference(self):
		booked = self._pay(BANK, "InstaPay", "instapay")
		self.assertEqual(booked["paid_from"], BANK)
		self.assertEqual(booked["paid_from_account_type"], "Bank")
		self.assertEqual(booked["reference_no"], "InstaPay 2026-12-25")
		self.assertEqual(booked["reference_date"], "2026-12-25")

	def test_branch_drawer_is_not_swapped_for_main_cash(self):
		self.assertEqual(self._pay(DRAWER, "Cash", "Nasr city")["paid_from"], DRAWER)

	def test_plain_cash_is_unchanged_and_needs_no_reference(self):
		booked = self._pay(CASH, "Cash", "cash")
		self.assertEqual(booked["paid_from"], CASH)
		self.assertIsNone(booked["reference_no"])


if __name__ == "__main__":
	unittest.main()
