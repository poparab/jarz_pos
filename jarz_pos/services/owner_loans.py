"""Owner loans: company costs the owner pays from his own pocket.

The owner often pays a purchase or an expense himself (no cash in the safe, the
money is in the bank) and takes the money back later. The company then owes him
that money, so it is a LIABILITY, kept on two plain ledger accounts that Jarz
POS Settings points at:

* short term - he wants it back as soon as there is cash;
* long term  - he will take it back some day.

Balance owed = credit - debit on the account, shown as a positive number.

Who may touch it: the **recorders**, a short list on Jarz POS Settings
(``owner_loan_recorders``) plus ``Administrator``. Not System Manager, not JARZ
Manager: the whole point is that two named people record these. Every read and
write checks :func:`require_recorder` on the SERVER and fails closed.

The one rule the ledger cannot give us for free is that a repayment, a move
between terms and the cancelling of a deposit never take a term below zero. Like
cash custody, the check locks the account row and then reads the balance with a
LOCKING read: MariaDB runs REPEATABLE READ, and a plain SELECT after a
FOR UPDATE still answers from the snapshot taken before the concurrent writer
committed, which is exactly how two simultaneous repayments would each see the
whole balance.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

from jarz_pos.utils.posting_datetime import apply_ledger_posting_datetime

SETTINGS = "Jarz POS Settings"

#: Recorders live in a child table that already exists (it only has a ``user``
#: column that matters), reused the way ``owner_alert_recipients`` reuses it.
RECORDER_TABLE = "Jarz Weekly Count Approver"
RECORDERS_FIELD = "owner_loan_recorders"

LENDER_USER_FIELD = "owner_loan_lender_user"
LENDER_NAME_FIELD = "owner_loan_lender_name"
LENDER_NAME_AR_FIELD = "owner_loan_lender_name_ar"
DEFAULT_LENDER_EN = "Abdelrahman"
DEFAULT_LENDER_AR = "عبدالرحمن"

TERMS = ("short", "long")
TERM_FIELDS = {
	"short": "owner_loan_short_term_account",
	"long": "owner_loan_long_term_account",
}

#: ``payment_option`` strings, one spelling everywhere (backend, app, assistant).
OPTION_PREFIX = "owner_loan:"
OPTIONS = {"owner_loan:short": "short", "owner_loan:long": "long"}

#: ``Jarz Expense Request.payment_source_type`` value for these.
PAYMENT_SOURCE_TYPE = "Owner Loan"
#: ``category`` the expense screens, the assistant and the app key on.
SOURCE_CATEGORY = "owner_loan"

#: ``custom_jarz_owner_loan_kind`` values (Select on Journal Entry).
KIND_PURCHASE = "Purchase"
KIND_SUPPLIER_PAYMENT = "Supplier Payment"
KIND_REPAYMENT = "Repayment"
KIND_DEPOSIT = "Deposit"
KIND_MOVE = "Move"
KIND_FIELD = "custom_jarz_owner_loan_kind"

#: Only these may be cancelled from the owner-loans screen; a purchase or an
#: expense is reversed through its own document.
CANCELLABLE_KINDS = (KIND_REPAYMENT, KIND_DEPOSIT, KIND_MOVE)

#: Journal Entry dedup tag type (``[JARZ-JE:OWNER_LOAN:<key>]``).
TAG_TYPE = "OWNER_LOAN"

EPSILON = 0.005


# ---------------------------------------------------------------------------
# Who may record
# ---------------------------------------------------------------------------


def recorders() -> set[str]:
	"""Lower-cased user ids listed as recorders. Raises on a database error."""
	rows = frappe.get_all(
		RECORDER_TABLE,
		filters={"parent": SETTINGS, "parenttype": SETTINGS, "parentfield": RECORDERS_FIELD},
		pluck="user",
		limit_page_length=0,
	)
	return {str(user).strip().lower() for user in rows or [] if user}


def is_recorder(user: str | None = None) -> bool:
	"""True for a listed recorder or ``Administrator``. Nobody else, by any role.

	Fails closed: a missing / ``Guest`` user is not a recorder, and a lookup
	error propagates (the caller is refused with a server error rather than let
	through).
	"""
	user = str(user or frappe.session.user or "").strip()
	if not user or user == "Guest":
		return False
	if user == "Administrator":
		return True
	return user.lower() in recorders()


def require_recorder(user: str | None = None) -> None:
	if not is_recorder(user):
		frappe.throw(_("Only the owner-loan recorders can do this."), frappe.PermissionError)


# ---------------------------------------------------------------------------
# Settings, accounts, labels
# ---------------------------------------------------------------------------


def _setting(fieldname: str) -> str:
	return str(frappe.db.get_single_value(SETTINGS, fieldname) or "").strip()


def lender_names() -> tuple[str, str]:
	"""``(english, arabic)`` lender name; the defaults when the Single has none yet."""
	en = _setting(LENDER_NAME_FIELD) or DEFAULT_LENDER_EN
	ar = _setting(LENDER_NAME_AR_FIELD) or DEFAULT_LENDER_AR
	return en, ar


def is_lender(user: str | None = None) -> bool:
	"""Whether *user* is the lender himself (for the assistant's "from my pocket").

	The explicit ``owner_loan_lender_user`` wins; otherwise the user's full name
	is compared with the lender name. Never an access decision.
	"""
	user = str(user or frappe.session.user or "").strip()
	if not user or user == "Guest":
		return False
	configured = _setting(LENDER_USER_FIELD)
	if configured:
		return configured.lower() == user.lower()
	full_name = str(frappe.db.get_value("User", user, "full_name") or "").casefold()
	if not full_name:
		return False
	return any(name.casefold() in full_name for name in lender_names() if name)


def term_account(term: str) -> str:
	"""The ledger account for *term*; throws while it is not configured."""
	if term not in TERM_FIELDS:
		frappe.throw(_("Choose the short-term or the long-term owner loan."))
	account = _setting(TERM_FIELDS[term])
	if not account:
		frappe.throw(
			_("The {0} owner-loan account is not set in Jarz POS Settings.").format(
				_("short-term") if term == "short" else _("long-term")
			)
		)
	return account


def term_accounts() -> dict[str, str]:
	"""``{term: account}`` for the terms that are configured."""
	out: dict[str, str] = {}
	for term, field in TERM_FIELDS.items():
		account = _setting(field)
		if account:
			out[term] = account
	return out


def owner_loan_accounts() -> dict[str, str]:
	"""``{account: term}`` for every configured owner-loan account."""
	return {account: term for term, account in term_accounts().items()}


def is_owner_loan_account(account: str | None) -> bool:
	return bool(account) and str(account).strip() in owner_loan_accounts()


def term_of_account(account: str | None) -> str | None:
	return owner_loan_accounts().get(str(account or "").strip())


def term_from_option(option: Any) -> str | None:
	"""``"short"`` / ``"long"`` for ``owner_loan:short|long``; None for any other option.

	A string that LOOKS like an owner-loan option but is not one of the two
	spellings is refused rather than passed on to be read as a POS profile name.
	"""
	text = str(option or "").strip().lower()
	if not text.startswith(OPTION_PREFIX):
		return None
	term = OPTIONS.get(text)
	if not term:
		frappe.throw(_("Unknown owner-loan option: {0}").format(text))
	return term


def option_for(term: str) -> str:
	return f"{OPTION_PREFIX}{term}"


def term_labels(term: str, lender_en: str | None = None, lender_ar: str | None = None) -> dict[str, str]:
	if lender_en is None or lender_ar is None:
		lender_en, lender_ar = lender_names()
	if term == "short":
		return {
			"label_en": f"Paid by {lender_en} (short-term loan)",
			"label_ar": f"مدفوع من {lender_ar} (قرض قصير الأجل)",
		}
	return {
		"label_en": f"Paid by {lender_en} (long-term loan)",
		"label_ar": f"مدفوع من {lender_ar} (قرض طويل الأجل)",
	}


# ---------------------------------------------------------------------------
# Balance
# ---------------------------------------------------------------------------


def owed(account: str, company: str | None = None, for_update: bool = False) -> float:
	"""What the company owes the owner on *account*: credit minus debit, live GL only.

	``for_update=True`` is for callers that DECIDE something about money from
	the answer: it locks the Account row (so two writers on the same term
	serialise) and reads the sum with ``FOR UPDATE`` too, because only a locking
	read sees what the writer ahead of us committed.
	"""
	if not account:
		return 0.0
	conditions = "account = %s AND is_cancelled = 0"
	params: list[Any] = [account]
	if company:
		conditions += " AND company = %s"
		params.append(company)
	suffix = ""
	if for_update:
		frappe.db.sql("SELECT name FROM `tabAccount` WHERE name = %s FOR UPDATE", (account,))
		suffix = " FOR UPDATE"
	rows = frappe.db.sql(
		f"SELECT COALESCE(SUM(credit), 0) - COALESCE(SUM(debit), 0) FROM `tabGL Entry` WHERE {conditions}{suffix}",
		tuple(params),
	)
	return flt(rows[0][0]) if rows else 0.0


def balances(company: str | None = None) -> dict[str, float]:
	"""``{term: owed}`` for the configured terms (plain read, for display)."""
	return {term: owed(account, company) for term, account in term_accounts().items()}


def require_cover(term: str, balance: float, amount: float) -> None:
	"""Refuse when *term* owes only *balance* and *amount* is more."""
	if flt(amount) - flt(balance) > EPSILON:
		frappe.throw(
			_("The {0} owner loan stands at {1}; {2} is more than the company owes on it.").format(
				_("short-term") if term == "short" else _("long-term"),
				f"{flt(balance):,.2f}",
				f"{flt(amount):,.2f}",
			)
		)


def ensure_can_cover(term: str, amount: float, company: str | None = None) -> float:
	"""Lock *term* and refuse when it owes less than *amount*. Returns the balance read."""
	balance = owed(term_account(term), company, for_update=True)
	require_cover(term, balance, amount)
	return balance


def payment_options(company: str | None = None) -> list[dict[str, Any]]:
	"""The two "paid by the owner" options, as the apps and the assistant show them."""
	lender_en, lender_ar = lender_names()
	out: list[dict[str, Any]] = []
	for term, account in term_accounts().items():
		labels = term_labels(term, lender_en, lender_ar)
		out.append(
			{
				"value": option_for(term),
				"term": term,
				"account": account,
				"label_en": labels["label_en"],
				"label_ar": labels["label_ar"],
				"balance": round(flt(owed(account, company)), 2),
			}
		)
	return out


def source_accounts(company: str | None = None) -> list[dict[str, Any]]:
	"""Payment-source rows (``category`` owner_loan) for the expense screens; balance = amount owed."""
	rows = []
	for option in payment_options(company):
		rows.append(
			{
				"account": option["account"],
				"term": option["term"],
				"label": option["label_en"],
				"label_en": option["label_en"],
				"label_ar": option["label_ar"],
				"category": SOURCE_CATEGORY,
				"balance": option["balance"],
			}
		)
	return rows


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------


def _kind_field_exists() -> bool:
	try:
		return bool(frappe.get_meta("Journal Entry").get_field(KIND_FIELD))
	except Exception:
		return False


def checked_posting_date(posting_date: str | None) -> str | None:
	"""``None`` for "now", else the value, never in the future."""
	value = str(posting_date or "").strip()
	if not value:
		return None
	if getdate(value.split(" ")[0]) > getdate(today()):
		frappe.throw(_("An owner-loan entry cannot be dated in the future."))
	return value


def validate_counter_account(account: str | None, company: str | None) -> str:
	"""A ledger of *company* that is not itself an owner-loan account."""
	account = str(account or "").strip()
	if not account:
		frappe.throw(_("Account is required."))
	if is_owner_loan_account(account):
		frappe.throw(_("Choose a cash or bank account, not an owner-loan account."))
	row = frappe.db.get_value("Account", account, ["company", "is_group"], as_dict=True)
	if not row:
		frappe.throw(_("Account not found: {0}").format(account))
	if row.get("is_group"):
		frappe.throw(_("Account must be a ledger (not group): {0}").format(account))
	if company and row.get("company") != company:
		frappe.throw(_("Account {0} belongs to {1}, not {2}.").format(account, row.get("company"), company))
	return account


def tag_key(kind: str, idempotency_key: str | None, company: str) -> tuple[str, str | None]:
	"""``(key, existing_je)``: the dedup key for this posting and the entry it already made, if any."""
	from jarz_pos.services.delivery_handling import _find_je_by_tag, _je_dedup_tag

	slug = kind.lower().replace(" ", "_")
	idem = str(idempotency_key or "").strip()
	if not idem:
		return f"{slug}:{frappe.generate_hash(length=10)}", None
	key = f"{slug}:{idem}"
	return key, _find_je_by_tag(company, _je_dedup_tag(key, TAG_TYPE))


def post_journal_entry(
	company: str,
	kind: str,
	rows: list[dict[str, Any]],
	human: str,
	posting_date: str | None = None,
	key: str | None = None,
):
	"""Insert and submit one owner-loan Journal Entry.

	*rows* are ``{account, debit_in_account_currency | credit_in_account_currency,
	party_type?, party?, reference_type?, reference_name?}``. The entry carries the
	kind in ``custom_jarz_owner_loan_kind`` and a provenance tag, so the statement
	and the cancel guard classify it from what THIS code stamped, never from free
	text. Any failure propagates: the caller's request rolls back as a whole.
	"""
	from jarz_pos.services.delivery_handling import _strip_je_tag_lookalikes, _tag_journal_entry

	if not _kind_field_exists():
		frappe.throw(
			_(
				"Owner loans are not ready on this site yet: the Journal Entry field is missing (run bench migrate)."
			)
		)
	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.company = company
	je.posting_date = today()
	# Optional "YYYY-MM-DD HH:MM:SS"; the time lands on custom_jarz_posting_time.
	apply_ledger_posting_datetime(je, checked_posting_date(posting_date))
	je.set(KIND_FIELD, kind)
	_tag_journal_entry(
		je,
		key or f"{kind.lower().replace(' ', '_')}:{frappe.generate_hash(length=10)}",
		TAG_TYPE,
		_strip_je_tag_lookalikes(human) or human,
	)
	for row in rows:
		je.append("accounts", dict(row))
	je.flags.ignore_permissions = True
	je.insert()
	je.submit()
	return je


def settle_purchase_invoice(
	pi,
	term: str,
	amount: float,
	posting_date: str | None = None,
	kind: str = KIND_PURCHASE,
):
	"""Pay *amount* of a submitted Purchase Invoice with the owner's money.

	Dr the invoice's payable account (party Supplier, referencing the invoice) /
	Cr the owner-loan account. The reference is what makes the invoice read Paid
	and fall to outstanding 0; it is the same shape ERPNext's own "Make Journal
	Entry" against a purchase invoice writes.
	"""
	require_recorder()
	amount = round(flt(amount), 2)
	if amount <= 0:
		frappe.throw(_("Amount must be greater than zero."))
	account = term_account(term)
	lender_en, _ar = lender_names()
	term_text = "short-term" if term == "short" else "long-term"
	supplier_name = frappe.db.get_value("Supplier", pi.supplier, "supplier_name") or pi.supplier
	if kind == KIND_PURCHASE:
		human = f"Purchase {pi.name} from {supplier_name} paid by {lender_en} from his own pocket ({term_text} loan)"
	else:
		human = f"Payment to {supplier_name} for {pi.name} made by {lender_en} from his own pocket ({term_text} loan)"
	return post_journal_entry(
		pi.company,
		kind,
		[
			{
				"account": pi.credit_to,
				"party_type": "Supplier",
				"party": pi.supplier,
				"reference_type": "Purchase Invoice",
				"reference_name": pi.name,
				"debit_in_account_currency": amount,
				"credit_in_account_currency": 0,
			},
			{"account": account, "debit_in_account_currency": 0, "credit_in_account_currency": amount},
		],
		human,
		posting_date,
		key=f"{kind.lower().replace(' ', '_')}:{pi.name}:{frappe.generate_hash(length=8)}",
	)


def journal_entry_for_invoice(pi_name: str) -> str | None:
	"""The owner-loan Journal Entry that paid *pi_name* (idempotent retries), if any."""
	rows = frappe.get_all(
		"Journal Entry Account",
		filters={
			"reference_type": "Purchase Invoice",
			"reference_name": pi_name,
			"parenttype": "Journal Entry",
		},
		pluck="parent",
		limit_page_length=0,
	)
	for name in rows or []:
		row = frappe.db.get_value("Journal Entry", name, ["docstatus", KIND_FIELD], as_dict=True)
		if (
			row
			and row.get("docstatus") == 1
			and row.get(KIND_FIELD) in (KIND_PURCHASE, KIND_SUPPLIER_PAYMENT)
		):
			return name
	return None
