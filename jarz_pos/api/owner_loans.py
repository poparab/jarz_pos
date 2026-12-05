"""Owner loans (money the owner pays from his own pocket) endpoints.

URL prefix: ``/api/method/jarz_pos.api.owner_loans.<function>``

Purchases and expenses paid by the owner are posted by their own screens
(``api.purchase`` / ``api.expenses`` / ``api.monthly_expenses``). This module is
the owner-loans screen: balances, the statement, paying the owner back, the owner
putting money into the company, and moving a loan between short and long term.

Who: ONLY the recorders listed on Jarz POS Settings (and Administrator). Every
function here, reads included, calls :func:`owner_loans.require_recorder` first
and fails closed. The one exception is the overview, which answers a
non-recorder with ``{success: true, can_record: false}`` and nothing else, so the
app can simply hide the screen.
"""

from __future__ import annotations

import re
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from jarz_pos.api import expenses as _expenses
from jarz_pos.services import cash_custody
from jarz_pos.services import owner_loans as svc

STATEMENT_KINDS = {
	svc.KIND_PURCHASE: "purchase",
	svc.KIND_SUPPLIER_PAYMENT: "supplier_payment",
	svc.KIND_REPAYMENT: "repayment",
	svc.KIND_DEPOSIT: "deposit",
	svc.KIND_MOVE: "move",
}
CANCELLABLE = {STATEMENT_KINDS[k] for k in svc.CANCELLABLE_KINDS}

DEFAULT_PAGE = 50
MAX_PAGE = 200
RECENT = 20


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_amount(amount: Any) -> float:
	value = round(flt(amount), 2)
	if value <= 0:
		frappe.throw(_("Amount must be greater than zero."))
	return value


def _company() -> str:
	return _expenses._default_company()


def _term(value: Any) -> str:
	term = str(value or "").strip().lower()
	if term not in svc.TERMS:
		frappe.throw(_("Choose the short-term or the long-term owner loan."))
	return term


def _cash_sources(company: str) -> list[dict[str, Any]]:
	"""The manager cash / bank / mobile / POS-profile / custody list, minus the owner-loan accounts."""
	rows, _custody = _expenses.payment_sources_for_caller(company, True)
	loan_accounts = svc.owner_loan_accounts()
	return [
		r
		for r in rows
		if r.get("account") and r.get("category") != svc.SOURCE_CATEGORY and r["account"] not in loan_accounts
	]


def _allowed_cash_account(account: Any, company: str) -> str:
	"""*account* if it is one of ``cash_sources``; anything else is refused."""
	account = str(account or "").strip()
	if not account or account not in {r["account"] for r in _cash_sources(company)}:
		frappe.throw(
			_("You cannot use {0} here.").format(account or _("an empty account")), frappe.PermissionError
		)
	return svc.validate_counter_account(account, company)


def _result(journal_entry: str, company: str) -> dict[str, Any]:
	accounts = svc.term_accounts()
	return {
		"success": True,
		"journal_entry": journal_entry,
		"short_term_balance": round(flt(svc.owed(accounts["short"], company)), 2)
		if "short" in accounts
		else 0.0,
		"long_term_balance": round(flt(svc.owed(accounts["long"], company)), 2)
		if "long" in accounts
		else 0.0,
	}


# ---------------------------------------------------------------------------
# Statement
# ---------------------------------------------------------------------------


def _kinds(je_names: list[str]) -> dict[str, str]:
	"""``{journal_entry: kind}`` (purchase | supplier_payment | repayment | deposit | move | expense)."""
	if not je_names:
		return {}
	kinds: dict[str, str] = {}
	if svc._kind_field_exists():
		for row in frappe.get_all(
			"Journal Entry",
			filters={"name": ["in", je_names]},
			fields=["name", svc.KIND_FIELD],
			limit_page_length=0,
		):
			kind = STATEMENT_KINDS.get(row.get(svc.KIND_FIELD) or "")
			if kind:
				kinds[row["name"]] = kind
	expense_jes = frappe.get_all(
		"Jarz Expense Request",
		filters={"journal_entry": ["in", je_names]},
		pluck="journal_entry",
		limit_page_length=0,
	)
	for name in expense_jes or []:
		kinds.setdefault(name, "expense")
	return kinds


def _suppliers(je_names: list[str]) -> dict[str, str]:
	"""``{journal_entry: "<supplier> (<invoice>)"}`` for purchase-type entries."""
	if not je_names:
		return {}
	rows = frappe.get_all(
		"Journal Entry Account",
		filters={"parent": ["in", je_names], "party": ["is", "set"], "parenttype": "Journal Entry"},
		fields=["parent", "party", "reference_name"],
		limit_page_length=0,
	)
	out: dict[str, str] = {}
	for row in rows or []:
		name = frappe.db.get_value("Supplier", row.get("party"), "supplier_name") or row.get("party")
		out.setdefault(
			row["parent"], f"{name} ({row['reference_name']})" if row.get("reference_name") else name
		)
	return out


def _clean_remarks(text: Any) -> str:
	"""A GL remark for display: no ``[JARZ-JE:...]`` tag and no ERPNext ``Note: `` prefix."""
	text = re.sub(r"(^|\n)Note:\s*", r"\1", cash_custody.strip_tag(text))
	return " - ".join(part.strip() for part in text.split("\n") if part.strip())


def _first_counter(against: str | None) -> str | None:
	for part in str(against or "").split(","):
		part = part.strip()
		if part:
			return part
	return None


def statement_rows(
	term: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	start: int = 0,
	limit: int = DEFAULT_PAGE,
) -> tuple[list[dict[str, Any]], int]:
	"""``(rows, total_count)``, newest first, live GL only. Caller has checked the recorder gate."""
	by_term = svc.term_accounts()
	wanted = [term] if term else list(by_term)
	accounts = [by_term[t] for t in wanted if t in by_term]
	if not accounts:
		return [], 0
	term_of = {account: t for t, account in by_term.items()}

	conditions = ["account IN %(accounts)s", "is_cancelled = 0"]
	params: dict[str, Any] = {"accounts": tuple(accounts)}
	if from_date:
		conditions.append("posting_date >= %(from_date)s")
		params["from_date"] = getdate(from_date)
	if to_date:
		conditions.append("posting_date <= %(to_date)s")
		params["to_date"] = getdate(to_date)
	where = " AND ".join(conditions)

	total = frappe.db.sql(f"SELECT COUNT(*) FROM `tabGL Entry` WHERE {where}", params)
	total_count = cint(total[0][0]) if total else 0
	params["start"] = max(cint(start), 0)
	params["limit"] = max(1, min(cint(limit) or DEFAULT_PAGE, MAX_PAGE))
	gl = (
		frappe.db.sql(
			f"""
			SELECT posting_date, voucher_type, voucher_no, account, debit, credit, remarks, against
			FROM `tabGL Entry`
			WHERE {where}
			ORDER BY posting_date DESC, creation DESC, name DESC
			LIMIT %(limit)s OFFSET %(start)s
			""",
			params,
			as_dict=True,
		)
		or []
	)

	je_names = cash_custody.unique(
		r.get("voucher_no") for r in gl if r.get("voucher_type") == "Journal Entry"
	)
	kinds = _kinds(je_names)
	supplier_text = _suppliers([n for n in je_names if kinds.get(n) in ("purchase", "supplier_payment")])
	counters = cash_custody.unique(_first_counter(r.get("against")) for r in gl)
	counter_labels = _expenses._account_label_map(counters) if counters else {}

	rows: list[dict[str, Any]] = []
	for r in gl:
		is_je = r.get("voucher_type") == "Journal Entry"
		kind = kinds.get(r.get("voucher_no")) if is_je else None
		kind = kind or "other"
		counter = _first_counter(r.get("against"))
		label = supplier_text.get(r.get("voucher_no")) or (
			(counter_labels.get(counter) or {}).get("label_en") if counter else None
		)
		rows.append(
			{
				"posting_date": str(r.get("posting_date")) if r.get("posting_date") else None,
				"voucher_type": r.get("voucher_type"),
				"voucher_no": r.get("voucher_no"),
				"term": term_of.get(r.get("account")),
				"kind": kind,
				"borrowed": round(flt(r.get("credit")), 2),
				"repaid": round(flt(r.get("debit")), 2),
				"remarks": _clean_remarks(r.get("remarks")),
				"counterpart_label": label or counter,
				"can_cancel": bool(is_je and kind in CANCELLABLE),
			}
		)
	return rows, total_count


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_owner_loan_overview() -> dict[str, Any]:
	"""Everything the owner-loans screen needs. A non-recorder gets ``can_record: false`` and nothing else."""
	if not svc.is_recorder():
		return {"success": True, "can_record": False}

	company = _company()
	lender_en, lender_ar = svc.lender_names()
	options = svc.payment_options(company)
	by_term = {o["term"]: o for o in options}

	def card(term: str) -> dict[str, Any]:
		option = by_term.get(term)
		return {
			"account": option["account"] if option else None,
			"balance": round(flt(option["balance"]), 2) if option else 0.0,
		}

	short, long_ = card("short"), card("long")
	recent, _total = statement_rows(limit=RECENT)
	return {
		"success": True,
		"can_record": True,
		"company": company,
		"lender_name_en": lender_en,
		"lender_name_ar": lender_ar,
		"short_term": short,
		"long_term": long_,
		"total": round(flt(short["balance"] + long_["balance"]), 2),
		"payment_options": options,
		"cash_sources": _cash_sources(company),
		"recent": recent,
	}


@frappe.whitelist()
def get_owner_loan_statement(
	term: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	start: Any = 0,
	limit: Any = DEFAULT_PAGE,
) -> dict[str, Any]:
	"""Ledger rows, newest first, for one term or both. ``total_count`` covers the whole window."""
	svc.require_recorder()
	term = _term(term) if str(term or "").strip() else None
	rows, total = statement_rows(term, from_date, to_date, cint(start), cint(limit))
	return {"success": True, "rows": rows, "total_count": total}


@frappe.whitelist()
def repay_owner_loan(
	amount: Any,
	term: str,
	paying_account: str,
	posting_date: str | None = None,
	remarks: str | None = None,
	idempotency_key: str | None = None,
) -> dict[str, Any]:
	"""Pay the owner back: Dr owner loan (term) / Cr cash-or-bank. Refused beyond the term's balance."""
	svc.require_recorder()
	value = _parse_amount(amount)
	term = _term(term)
	company = _company()
	account = _allowed_cash_account(paying_account, company)
	posting_date = svc.checked_posting_date(posting_date)
	loan_account = svc.term_account(term)

	# Lock the term BEFORE the retry check and the balance check, so a second tap
	# waits here and then sees the first one's entry (and its smaller balance).
	balance = svc.owed(loan_account, company, for_update=True)
	key, existing = svc.tag_key(svc.KIND_REPAYMENT, idempotency_key, company)
	if existing:
		return _result(existing, company)
	svc.require_cover(term, balance, value)

	lender_en, _ar = svc.lender_names()
	human = _human(f"Repayment to {lender_en} ({_term_text(term)} loan)", remarks)
	je = svc.post_journal_entry(
		company,
		svc.KIND_REPAYMENT,
		[
			{"account": loan_account, "debit_in_account_currency": value, "credit_in_account_currency": 0},
			{"account": account, "debit_in_account_currency": 0, "credit_in_account_currency": value},
		],
		human,
		posting_date,
		key=key,
	)
	return _result(je.name, company)


@frappe.whitelist()
def record_owner_deposit(
	amount: Any,
	term: str,
	receiving_account: str,
	posting_date: str | None = None,
	remarks: str | None = None,
	idempotency_key: str | None = None,
) -> dict[str, Any]:
	"""The owner puts money into a company account: Dr cash-or-bank / Cr owner loan (term)."""
	svc.require_recorder()
	value = _parse_amount(amount)
	term = _term(term)
	company = _company()
	account = _allowed_cash_account(receiving_account, company)
	posting_date = svc.checked_posting_date(posting_date)
	loan_account = svc.term_account(term)

	key, existing = svc.tag_key(svc.KIND_DEPOSIT, idempotency_key, company)
	if existing:
		return _result(existing, company)

	lender_en, _ar = svc.lender_names()
	human = _human(f"{lender_en} put money into the company ({_term_text(term)} loan)", remarks)
	je = svc.post_journal_entry(
		company,
		svc.KIND_DEPOSIT,
		[
			{"account": account, "debit_in_account_currency": value, "credit_in_account_currency": 0},
			{"account": loan_account, "debit_in_account_currency": 0, "credit_in_account_currency": value},
		],
		human,
		posting_date,
		key=key,
	)
	return _result(je.name, company)


@frappe.whitelist()
def move_owner_loan(
	amount: Any,
	from_term: str,
	posting_date: str | None = None,
	remarks: str | None = None,
	idempotency_key: str | None = None,
) -> dict[str, Any]:
	"""Move a loan to the other term: Dr owner loan (from) / Cr owner loan (to). Refused beyond the from-term balance."""
	svc.require_recorder()
	value = _parse_amount(amount)
	from_term = _term(from_term)
	to_term = "long" if from_term == "short" else "short"
	company = _company()
	posting_date = svc.checked_posting_date(posting_date)
	from_account = svc.term_account(from_term)
	to_account = svc.term_account(to_term)

	# Both terms locked, always in the same order, so two moves in opposite
	# directions cannot deadlock.
	balances = {}
	for account in sorted({from_account, to_account}):
		balances[account] = svc.owed(account, company, for_update=True)
	key, existing = svc.tag_key(svc.KIND_MOVE, idempotency_key, company)
	if existing:
		return _result(existing, company)
	svc.require_cover(from_term, balances[from_account], value)

	lender_en, _ar = svc.lender_names()
	human = _human(
		f"{lender_en}'s loan moved from {_term_text(from_term)} to {_term_text(to_term)}",
		remarks,
	)
	je = svc.post_journal_entry(
		company,
		svc.KIND_MOVE,
		[
			{"account": from_account, "debit_in_account_currency": value, "credit_in_account_currency": 0},
			{"account": to_account, "debit_in_account_currency": 0, "credit_in_account_currency": value},
		],
		human,
		posting_date,
		key=key,
	)
	return _result(je.name, company)


@frappe.whitelist()
def cancel_owner_loan_entry(journal_entry: str, reason: str) -> dict[str, Any]:
	"""Cancel a Repayment / Deposit / Move. Purchases and expenses are reversed through their own screens."""
	svc.require_recorder()
	name = str(journal_entry or "").strip()
	reason = str(reason or "").strip()
	if not name:
		frappe.throw(_("Journal Entry is required."))
	if not reason:
		frappe.throw(_("Write the reason for cancelling."))
	if not frappe.db.exists("Journal Entry", name):
		frappe.throw(_("Journal Entry {0} not found.").format(name), frappe.DoesNotExistError)

	je = frappe.get_doc("Journal Entry", name)
	kind = je.get(svc.KIND_FIELD) if svc._kind_field_exists() else None
	if kind not in svc.CANCELLABLE_KINDS:
		frappe.throw(
			_(
				"{0} is not a repayment, deposit or move. A purchase or an expense is reversed from its own screen."
			).format(name)
		)
	if je.docstatus != 1:
		frappe.throw(_("{0} is not a submitted entry.").format(name))

	# What cancelling takes back: the net CREDIT this entry put on each owner-loan
	# account leaves it. Lock them (sorted) first, then check none would go below zero.
	loan_accounts = svc.owner_loan_accounts()
	net: dict[str, float] = {}
	for row in je.get("accounts") or []:
		account = row.get("account")
		if account in loan_accounts:
			net[account] = (
				net.get(account, 0.0)
				+ flt(row.get("credit_in_account_currency"))
				- flt(row.get("debit_in_account_currency"))
			)
	for account in sorted(net):
		balance = svc.owed(account, je.company, for_update=True)
		if balance - net[account] < -svc.EPSILON:
			frappe.throw(
				_("Cancelling {0} would leave the {1} owner loan below zero ({2}).").format(
					name,
					_("short-term") if loan_accounts[account] == "short" else _("long-term"),
					f"{balance - net[account]:,.2f}",
				)
			)

	from jarz_pos.services.delivery_handling import _strip_je_tag_lookalikes

	je.flags.ignore_permissions = True
	je.cancel()
	je.add_comment("Comment", _("Cancelled from owner loans: {0}").format(_strip_je_tag_lookalikes(reason)))
	return _result(name, je.company)


# ---------------------------------------------------------------------------
# Wording
# ---------------------------------------------------------------------------


def _term_text(term: str) -> str:
	return "short-term" if term == "short" else "long-term"


def _human(prefix: str, remark: str | None) -> str:
	remark = str(remark or "").strip()
	return f"{prefix}: {remark}" if remark else prefix
