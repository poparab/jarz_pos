"""Retire the Factory Desk till (feature factory-desk, owner 2026-12-10).

Owner: the desk "doesn't have its own cash account". All its payments go where
every other order's do: cash to the company's regular cash account, InstaPay and
wallets to their usual accounts (``account_utils._get_cash_account`` now
resolves the desk there). This patch removes what the first desk release made:

1. The "Factory Desk" cash leaf under Cash In Hand. Deleted when it was never
   used (no GL rows); if something still links to it the delete is refused and
   it is disabled instead. A leaf that DID take postings is left alone and
   logged: its balance must be moved by a cash transfer first, never hidden.
2. The ``Jarz Till Count`` DocType (its code is removed), when it holds no rows.

Idempotent: a site that never had the till does nothing.
"""

import frappe

TILL_NAME = "Factory Desk"
TILL_COUNT_DOCTYPE = "Jarz Till Count"


def execute():
	for account in frappe.get_all(
		"Account",
		filters={"account_name": TILL_NAME, "is_group": 0, "account_type": "Cash"},
		pluck="name",
	):
		_retire_account(account)
	_retire_till_count_doctype()


def _retire_account(account: str) -> None:
	gl_rows = frappe.db.count("GL Entry", {"account": account})
	if gl_rows:
		frappe.log_error(
			f"{account} has {gl_rows} GL rows: move its balance by cash transfer, then disable it.",
			"retire_factory_desk_till: till kept",
		)
		return
	frappe.db.savepoint("retire_desk_till")
	try:
		frappe.delete_doc("Account", account, ignore_permissions=True)
		print(f"retire_factory_desk_till: deleted {account}")
	except Exception:
		# Undo only the failed delete, never the rest of the migrate.
		frappe.db.rollback(save_point="retire_desk_till")
		frappe.db.set_value("Account", account, "disabled", 1)
		print(f"retire_factory_desk_till: {account} is still linked; disabled it instead")


def _retire_till_count_doctype() -> None:
	if not frappe.db.exists("DocType", TILL_COUNT_DOCTYPE):
		return
	rows = frappe.db.count(TILL_COUNT_DOCTYPE) if frappe.db.table_exists(TILL_COUNT_DOCTYPE) else 0
	if rows:
		frappe.log_error(
			f"{TILL_COUNT_DOCTYPE} holds {rows} rows; DocType kept.",
			"retire_factory_desk_till: till counts kept",
		)
		return
	frappe.delete_doc("DocType", TILL_COUNT_DOCTYPE, ignore_permissions=True, ignore_missing=True)
	print(f"retire_factory_desk_till: deleted DocType {TILL_COUNT_DOCTYPE}")
