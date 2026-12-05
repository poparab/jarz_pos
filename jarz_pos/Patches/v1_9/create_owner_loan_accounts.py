"""Owner loans: the two liability ledgers, the settings that point at them, the recorders.

The owner pays company purchases and expenses from his own pocket and is paid back
later (Feature: owner-loans). The company owes him that money, so it is a liability
on two plain ledgers, no account type and no party:

    Liability > Source of Funds (Liabilities)                     > Owner Loan - Long Term
    Liability > ... > Current Liabilities > Loans (Liabilities)    > Owner Loan - Short Term

Parents are found by ``account_name`` + company, never by a hard-coded ``- J``
suffix. Idempotent and create-only: an account that exists is reused, a settings
field that is already filled is left alone, and the recorder list is seeded only
while it is EMPTY (so a list the owner edited in Desk is never overwritten).

Values go in with ``frappe.db.set_single_value`` and direct child inserts rather
than a full save of the Single: a save validates every Link on Jarz POS Settings,
and one dangling account reference there has taken down unrelated seeders before.
"""

import frappe
from frappe.utils import now

SETTINGS = "Jarz POS Settings"
RECORDER_CHILD = "Jarz Weekly Count Approver"
RECORDERS_FIELD = "owner_loan_recorders"

#: ``(term, account_name, parent account_name, English label, Arabic label)``
ACCOUNTS = (
	(
		"short",
		"Owner Loan - Short Term",
		"Loans (Liabilities)",
		"Owner Loan - Short Term",
		"قرض المالك - قصير الأجل",
	),
	(
		"long",
		"Owner Loan - Long Term",
		"Source of Funds (Liabilities)",
		"Owner Loan - Long Term",
		"قرض المالك - طويل الأجل",
	),
)
SETTING_FIELDS = {"short": "owner_loan_short_term_account", "long": "owner_loan_long_term_account"}

LENDER_DEFAULTS = {"owner_loan_lender_name": "Abdelrahman", "owner_loan_lender_name_ar": "عبدالرحمن"}
LENDER_USER = "abdelrahmanmamdouh1996@gmail.com"
RECORDERS = (LENDER_USER, "reemkandil2021@gmail.com")


def execute():
	company = _company()
	if not company:
		print("create_owner_loan_accounts: no company, skipped")
		return
	for term, account_name, parent_name, label_en, label_ar in ACCOUNTS:
		account = _ensure_account(company, account_name, parent_name, label_en, label_ar)
		if account and not _stored(SETTING_FIELDS[term]):
			frappe.db.set_single_value(SETTINGS, SETTING_FIELDS[term], account)
	for field, value in LENDER_DEFAULTS.items():
		if not _stored(field):
			frappe.db.set_single_value(SETTINGS, field, value)
	if not _stored("owner_loan_lender_user") and frappe.db.exists("User", LENDER_USER):
		frappe.db.set_single_value(SETTINGS, "owner_loan_lender_user", LENDER_USER)
	_seed_recorders()


def _stored(field: str) -> str:
	"""The value currently stored for *field*; read raw because a Single has no column to read."""
	return str(frappe.db.get_single_value(SETTINGS, field) or "").strip()


def _company() -> str | None:
	company = frappe.db.get_single_value("Global Defaults", "default_company")
	if company:
		return company
	companies = frappe.get_all("Company", pluck="name", limit_page_length=2)
	return companies[0] if len(companies) == 1 else None


def _ensure_account(company: str, account_name: str, parent_name: str, label_en: str, label_ar: str):
	existing = frappe.db.get_value(
		"Account", {"company": company, "account_name": account_name, "is_group": 0}, "name"
	)
	if existing:
		name = existing
	else:
		parent = frappe.db.get_value(
			"Account", {"company": company, "account_name": parent_name, "is_group": 1}, "name"
		)
		if not parent:
			print(
				f"create_owner_loan_accounts: {company} has no '{parent_name}' group, {account_name} skipped"
			)
			return None
		doc = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": account_name,
				"company": company,
				"parent_account": parent,
				"is_group": 0,
				"root_type": "Liability",
				"report_type": "Balance Sheet",
				"account_type": "",
			}
		)
		doc.flags.ignore_permissions = True
		doc.insert()
		name = doc.name
		print(f"create_owner_loan_accounts: created {name} under {parent}")
	for column, value in zip(
		("custom_account_name_en", "custom_account_name_ar"), (label_en, label_ar), strict=True
	):
		if frappe.db.has_column("Account", column) and not frappe.db.get_value("Account", name, column):
			frappe.db.set_value("Account", name, column, value, update_modified=False)
	return name


def _seed_recorders() -> None:
	if frappe.db.count(RECORDER_CHILD, {"parent": SETTINGS, "parentfield": RECORDERS_FIELD}):
		return
	stamp = now()
	idx = 0
	for user in RECORDERS:
		if not frappe.db.exists("User", user):
			continue
		idx += 1
		child = frappe.get_doc(
			{
				"doctype": RECORDER_CHILD,
				"parent": SETTINGS,
				"parenttype": SETTINGS,
				"parentfield": RECORDERS_FIELD,
				"idx": idx,
				"user": user,
			}
		)
		child.name = frappe.generate_hash(length=10)
		child.owner = child.modified_by = "Administrator"
		child.creation = child.modified = stamp
		child.db_insert()
