"""POS customer creation never files a customer under the staff group.

Production 2026-12-05: a cashier filed 36 walk-in customers under "Employee" from the POS
form. The oldest became his staff customer (his staff orders billed as "Friday moataz") and
all of them dropped out of reorder follow-ups, which skip the Employee group.
"""

import unittest

from jarz_pos.api.customer import _resolve_customer_type_and_group


class ResolveCustomerTypeAndGroupTest(unittest.TestCase):
	def test_defaults_are_retail(self):
		self.assertEqual(_resolve_customer_type_and_group(None, None), ("Individual", "Individual"))
		self.assertEqual(_resolve_customer_type_and_group("", "  "), ("Individual", "Individual"))

	def test_business_groups_pass_through(self):
		for group in ("B2B", "Distributor", "Sample"):
			self.assertEqual(_resolve_customer_type_and_group("Company", group), ("Company", group))

	def test_staff_group_is_filed_as_retail(self):
		self.assertEqual(_resolve_customer_type_and_group("Company", "Employee"), ("Individual", "Individual"))
		self.assertEqual(_resolve_customer_type_and_group(None, " Employee "), ("Individual", "Individual"))

	def test_bad_type_is_refused(self):
		import frappe

		with self.assertRaises(frappe.ValidationError):
			_resolve_customer_type_and_group("Partner", "B2B")


if __name__ == "__main__":
	unittest.main()
