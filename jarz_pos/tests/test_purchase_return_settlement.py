"""Which invoice a purchase return (debit note) is settled against.

ERPNext books the cash-refund row of an ``is_paid`` return against
``return_against`` regardless of ``update_outstanding_for_self``, while the
debit-note row honours that flag (default 1). Returning a paid-at-purchase
invoice therefore left the original "Overdue" for its full amount while the
supplier ledger was 0 (Milkana-2026-00015, Dec 2026). ``return_purchase_invoice``
now clears the flag where settling against the source is right.

Also pins ``create_supplier``: its own manager gate decides, not the Supplier
DocPerm, which role profiles keep stripping from purchasing managers.

Pure ``unittest`` with mocks: no site.
"""

import unittest
from unittest.mock import MagicMock, patch

from jarz_pos.api import purchase as pu


class _Ret:
	def __init__(self, is_paid, grand_total):
		self.is_paid = is_paid
		self.grand_total = grand_total
		self.update_outstanding_for_self = 1
		self.totals_calculated = False

	def get(self, field, default=None):
		return getattr(self, field, default)

	def calculate_taxes_and_totals(self):
		self.totals_calculated = True


class _Source:
	def __init__(self, outstanding):
		self.outstanding_amount = outstanding

	def get(self, field, default=None):
		return getattr(self, field, default)


class TestSettleReturnAgainstSource(unittest.TestCase):
	def test_cash_paid_return_settles_against_source(self):
		# The Milkana case: paid at purchase, source outstanding 0.
		ret = _Ret(is_paid=1, grand_total=-5506.2)
		pu._settle_return_against_source(ret, _Source(0))
		self.assertEqual(ret.update_outstanding_for_self, 0)

	def test_unpaid_credit_purchase_return_reduces_what_is_owed(self):
		ret = _Ret(is_paid=0, grand_total=-1200)
		pu._settle_return_against_source(ret, _Source(31733))
		self.assertTrue(ret.totals_calculated)
		self.assertEqual(ret.update_outstanding_for_self, 0)

	def test_return_of_settled_credit_invoice_keeps_own_balance(self):
		# Already paid by Payment Entry: the debit note is a supplier credit.
		ret = _Ret(is_paid=0, grand_total=-1200)
		pu._settle_return_against_source(ret, _Source(0))
		self.assertEqual(ret.update_outstanding_for_self, 1)

	def test_return_larger_than_remaining_balance_keeps_own_balance(self):
		ret = _Ret(is_paid=0, grand_total=-1200)
		pu._settle_return_against_source(ret, _Source(500))
		self.assertEqual(ret.update_outstanding_for_self, 1)


class TestCreateSupplierSkipsDocPerm(unittest.TestCase):
	def test_supplier_and_contact_insert_ignore_permissions(self):
		supplier = MagicMock()
		supplier.name = "New Vendor"
		supplier.flags = MagicMock()
		contact = MagicMock()
		contact.flags = MagicMock()
		docs = {"Supplier": supplier, "Contact": contact}
		db = MagicMock()
		db.get_value.return_value = None
		db.get_single_value.return_value = "Raw Material"

		with (
			patch.object(pu, "_ensure_manager_access"),
			patch.object(pu.frappe, "new_doc", side_effect=lambda dt: docs[dt]),
			patch.object(pu.frappe, "db", db, create=True),
		):
			pu.create_supplier("New Vendor", phone="0100")

		self.assertTrue(supplier.flags.ignore_permissions)
		supplier.insert.assert_called_once()
		self.assertTrue(contact.flags.ignore_permissions)
		contact.insert.assert_called_once()

	def test_gate_still_applies(self):
		with patch.object(pu, "_ensure_manager_access", side_effect=PermissionError("no")):
			with self.assertRaises(PermissionError):
				pu.create_supplier("New Vendor")


if __name__ == "__main__":
	unittest.main()
