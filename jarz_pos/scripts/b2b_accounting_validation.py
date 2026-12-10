"""Phase 4c — Real-data accounting validation harness for the B2B commercial-policy layer.

PURPOSE
-------
Standalone, runnable harness meant to be executed ON STAGING (a production-cloned DB)
to PROVE two things at once:

  1. The new B2B commercial-policy layer books accounting correctly for every
     non-Standard order purpose (B2B Supply, Employee, Sample - Courier,
     Sample - No Courier, Free Shipping Waiver).
  2. The ORIGINAL Standard order cycle is byte-for-byte unchanged (golden baseline
     captured in PART A is reproduced exactly in PART C).

It creates real submitted documents (Sales Invoices, Payment Entries, Journal
Entries, Courier Transactions, Delivery Notes) using the SAME service entry points
the live POS/Kanban flows use, asserts the accounting invariants, and then (by
default) cleans every document it created in dependency order.

This script does NOT modify any service/accounting code. It only orchestrates the
existing public service functions and inspects the resulting ledger.

USAGE
-----
    bench --site <site> execute jarz_pos.scripts.b2b_accounting_validation.run

    # keep the created documents for manual inspection:
    bench --site <site> execute jarz_pos.scripts.b2b_accounting_validation.run \
        --kwargs "{'cleanup': False}"

    # custom report path:
    bench --site <site> execute jarz_pos.scripts.b2b_accounting_validation.run \
        --kwargs "{'report_path': 'sites/my_report.md'}"

Returns a dict: {"passed": int, "failed": int, "report_path": str}.
"""

from __future__ import annotations

import json
import traceback
from dataclasses import dataclass, field

import frappe

from jarz_pos.services import delivery_handling as _delivery
from jarz_pos.services.invoice_creation import create_pos_invoice

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CUSTOMER_PREFIX = "_B2BVALID_"
TEST_TERRITORY = "_B2BVALID_Territory"
TEST_CUSTOMER_GROUP = "_B2BVALID_Group"
TEST_DELIVERY_INCOME = 50.0
TEST_DELIVERY_EXPENSE = 30.0
TOLERANCE = 0.01

# Purposes covered in PART B. Each maps to the expected behavioral invariants.
#   waived       -> shipping income tax row must be ABSENT
#   no_courier   -> courier assignment must RAISE; no Freight expense JE / CT
#   expense      -> a Freight->Creditors JE + Courier Transaction must exist on OFD
PURPOSE_MATRIX = [
	{
		"key": "b2b_supply",
		"order_purpose": "B2B Supply",
		"expect_no_courier": False,
		"expect_waived": False,
	},
	{
		"key": "employee",
		"order_purpose": "Employee",
		"expect_no_courier": True,
		"expect_waived": True,
	},
	{
		"key": "sample_courier",
		"order_purpose": "Sample - Courier",
		"expect_no_courier": False,
		"expect_waived": True,
	},
	{
		"key": "sample_no_courier",
		"order_purpose": "Sample - No Courier",
		"expect_no_courier": True,
		"expect_waived": True,
	},
	{
		"key": "free_shipping_waiver",
		"order_purpose": "Free Shipping Waiver",
		"expect_no_courier": False,
		"expect_waived": True,
	},
]

#: PART A/PART C case keys whose capture is produced by the courier settlement
#: path. Without a profile-matched courier those legs do not run at all, so the
#: golden diff would compare two identically-degraded captures — a pass that
#: proves nothing. Those diffs are SKIPPED instead (see ``run``).
COURIER_DEPENDENT_GOLDEN_CASES = {"paid_settle_now", "unpaid_settle_later"}


# ---------------------------------------------------------------------------
# Result tracking
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
	name: str
	passed: bool
	detail: str = ""
	#: A check that never ran because the ENVIRONMENT could not satisfy its
	#: precondition. Counted separately from passed/failed — see RunContext.skip.
	skipped: bool = False


@dataclass
class RunContext:
	"""Tracks created docs (for cleanup) and check results (for reporting)."""

	checks: list[CheckResult] = field(default_factory=list)
	invoices: list[str] = field(default_factory=list)
	payment_entries: list[str] = field(default_factory=list)
	journal_entries: list[str] = field(default_factory=list)
	courier_transactions: list[str] = field(default_factory=list)
	delivery_notes: list[str] = field(default_factory=list)
	customers: list[str] = field(default_factory=list)
	item_prices: list[str] = field(default_factory=list)
	stock_entries: list[str] = field(default_factory=list)
	# Per-section bookkeeping for the report
	baseline: dict = field(default_factory=dict)
	regression: dict = field(default_factory=dict)
	purpose_rows: list[dict] = field(default_factory=list)
	real_invoice_map: dict = field(default_factory=dict)

	def record(self, name: str, passed: bool, detail: str = "") -> CheckResult:
		cr = CheckResult(name=name, passed=passed, detail=detail)
		self.checks.append(cr)
		status = "PASS" if passed else "FAIL"
		print(f"   [{status}] {name}" + (f" :: {detail}" if detail else ""))
		return cr

	def skip(self, name: str, reason: str) -> CheckResult:
		"""Record a check that did NOT run because the environment cannot host it.

		WHY this exists: every harness used to write ``record(f"{case}.skipped",
		True, ...)`` for a missing courier / second cash account / warehouse /
		stock / Delivery Partner. That is a *pass* — so a site that could not
		exercise a single money path reported all-green having proven nothing.
		A missing precondition is a third state: never a pass, always visible.
		"""
		cr = CheckResult(name=name, passed=False, detail=reason, skipped=True)
		self.checks.append(cr)
		print(f"   [SKIP] {name}" + (f" :: {reason}" if reason else ""))
		return cr

	@property
	def passed(self) -> int:
		# Skipped checks are excluded from BOTH counters on purpose: an
		# assertion that did not run is neither proof nor a defect.
		return sum(1 for c in self.checks if c.passed and not c.skipped)

	@property
	def failed(self) -> int:
		return sum(1 for c in self.checks if not c.passed and not c.skipped)

	@property
	def skipped(self) -> int:
		return sum(1 for c in self.checks if c.skipped)

	@property
	def skipped_checks(self) -> list[CheckResult]:
		return [c for c in self.checks if c.skipped]

	def summary_checks(self) -> list[dict]:
		"""Every check as a JSON-safe dict, carrying the skip marker."""
		return [
			{"name": c.name, "passed": c.passed, "detail": c.detail, "skipped": c.skipped}
			for c in self.checks
		]

	def summary_skipped(self) -> list[dict]:
		"""The skipped checks only — surfaced alongside the ``skipped`` count."""
		return [{"name": c.name, "reason": c.detail} for c in self.skipped_checks]


# ---------------------------------------------------------------------------
# GL helpers (mirrors tests/test_gl_verification_case1.py::_assert_gl_balanced)
# ---------------------------------------------------------------------------


def assert_gl_balanced(voucher_type: str, voucher_no: str) -> tuple[bool, str]:
	"""Return (balanced, detail) for SUM(debit) vs SUM(credit) within TOLERANCE."""
	if not voucher_no:
		return False, "no voucher_no supplied"
	rows = frappe.db.sql(
		"""
        SELECT
            SUM(debit_in_account_currency)  AS total_debit,
            SUM(credit_in_account_currency) AS total_credit
        FROM `tabGL Entry`
        WHERE voucher_type = %s
          AND voucher_no   = %s
          AND is_cancelled = 0
        """,
		(voucher_type, voucher_no),
		as_dict=True,
	)
	if not rows or rows[0].get("total_debit") is None:
		return False, f"no GL entries found for {voucher_type} {voucher_no}"
	total_debit = float(rows[0].get("total_debit") or 0)
	total_credit = float(rows[0].get("total_credit") or 0)
	balanced = abs(total_debit - total_credit) <= TOLERANCE
	return balanced, f"DR={total_debit:.2f} CR={total_credit:.2f}"


def _explicit_zero_price_exists(item_code: str, price_list: str) -> bool:
	"""True when *item_code* is DELIBERATELY priced at zero in *price_list*.

	A real ``Item Price`` row (or a ``Jarz Price List Category Rate`` for the
	item's group) that says 0.00 is a decision someone made. NO row at all is a
	pricing miss - which is the failure mode the zero-total check exists for, so
	the two must never be conflated.
	"""
	if not item_code or not price_list:
		return False
	try:
		rate = frappe.db.get_value(
			"Item Price",
			{"item_code": item_code, "price_list": price_list, "selling": 1},
			"price_list_rate",
		)
		if rate is not None and abs(float(rate or 0)) <= TOLERANCE:
			return True
	except Exception:
		pass
	try:
		item_group = frappe.db.get_value("Item", item_code, "item_group")
		if item_group and frappe.db.exists("DocType", "Jarz Price List Category Rate"):
			rate = frappe.db.get_value(
				"Jarz Price List Category Rate",
				{"price_list": price_list, "item_group": item_group},
				"rate",
			)
			if rate is not None and abs(float(rate or 0)) <= TOLERANCE:
				return True
	except Exception:
		pass
	return False


def zero_total_is_intentional(invoice_name: str) -> tuple[bool, str]:
	"""Decide whether a zero-total invoice is zero BY DESIGN or because pricing failed.

	The check this feeds exists to catch ONE thing: an invoice that totals zero
	because pricing silently resolved nothing (no Item Price, no category rate, a
	policy that quietly zeroed the rates). Everything below is an attempt to prove
	the zero was DELIBERATE; anything it cannot explain still fails.

	Legitimate shapes:

	1. An invoice-level 100% discount that zeroed a NON-ZERO gross
	   (``additional_discount_percentage`` >= 100, or ``discount_amount`` equal to
	   ``total``).
	2. Every plain row carries a 100% LINE discount over a real
	   ``price_list_rate``. This is how a Sample commercial policy zeroes an order:
	   ``services/invoice_creation.py:841-855`` stamps ``discount_percentage`` onto
	   each non-bundle row, and ERPNext's ``Sales Invoice.total`` is already NET of
	   line discounts - so the invoice-level fields BOTH read 0 and shape 1 can
	   never see it. Reading only those fields is what failed the two Sample
	   purposes on a run whose pricing was healthy.
	3. Every row prices off an explicit zero in the invoice's own price list (a
	   zero-rated sample item). An explicit 0.00 row is a decision; a missing row
	   is the bug.

	Returns ``(intentional, evidence)``.
	"""
	header = (
		frappe.db.get_value(
			"Sales Invoice",
			invoice_name,
			["total", "discount_amount", "additional_discount_percentage", "selling_price_list"],
			as_dict=True,
		)
		or {}
	)
	gross = float(header.get("total") or 0)
	discount = float(header.get("discount_amount") or 0)
	pct = float(header.get("additional_discount_percentage") or 0)
	price_list = str(header.get("selling_price_list") or "")

	if gross > TOLERANCE and (pct >= 100 - TOLERANCE or abs(discount - gross) <= TOLERANCE):
		return True, (
			f"invoice-level discount zeroed a non-zero gross: total={gross} "
			f"discount_amount={discount} additional_discount_percentage={pct}"
		)

	rows = (
		frappe.get_all(
			"Sales Invoice Item",
			filters={"parent": invoice_name, "parenttype": "Sales Invoice"},
			fields=[
				"idx",
				"item_code",
				"qty",
				"rate",
				"price_list_rate",
				"discount_percentage",
				"discount_amount",
				"amount",
			],
			order_by="idx asc",
			limit_page_length=200,
		)
		or []
	)
	if not rows:
		return False, "invoice carries NO item rows at all"

	explained: list[str] = []
	unexplained: list[str] = []
	for r in rows:
		code = str(r.get("item_code") or "")
		list_rate = float(r.get("price_list_rate") or 0)
		row_pct = float(r.get("discount_percentage") or 0)
		row_disc = float(r.get("discount_amount") or 0)
		tag = (
			f"#{r.get('idx')} {code} price_list_rate={list_rate} "
			f"discount_percentage={row_pct} discount_amount={row_disc} "
			f"amount={r.get('amount')}"
		)
		if list_rate > TOLERANCE and row_pct >= 100 - TOLERANCE:
			explained.append(f"{tag} -> 100% line discount over a real rate")
		elif list_rate > TOLERANCE and row_disc > TOLERANCE and abs(row_disc - list_rate) <= TOLERANCE:
			explained.append(f"{tag} -> line discount_amount cancels the rate")
		elif list_rate <= TOLERANCE and _explicit_zero_price_exists(code, price_list):
			explained.append(f"{tag} -> explicit 0.00 price in {price_list}")
		else:
			unexplained.append(tag)

	if unexplained:
		return False, (
			f"price_list={price_list!r}; rows with NO deliberate zero: {unexplained} "
			f"(explained: {explained}) - this is what a silent pricing failure looks like"
		)
	return True, f"price_list={price_list!r}; every row deliberately zeroed: {explained}"


def capture_invoice_accounting(invoice_name: str) -> dict:
	"""Capture a stable, comparable snapshot of all accounting tied to an invoice.

	Returns a dict that is JSON-serializable and order-independent so two captures
	of the equivalent flow can be compared for an exact match.
	"""
	inv = frappe.get_doc("Sales Invoice", invoice_name)

	# --- GL entries for the invoice itself, grouped by account (DR/CR sums) ---
	gl_rows = frappe.db.sql(
		"""
        SELECT account,
               ROUND(SUM(debit_in_account_currency), 2)  AS debit,
               ROUND(SUM(credit_in_account_currency), 2) AS credit
        FROM `tabGL Entry`
        WHERE voucher_type = 'Sales Invoice'
          AND voucher_no   = %s
          AND is_cancelled = 0
        GROUP BY account
        ORDER BY account
        """,
		(invoice_name,),
		as_dict=True,
	)
	si_gl = sorted(
		(
			{
				"account": r["account"],
				"debit": float(r["debit"] or 0),
				"credit": float(r["credit"] or 0),
			}
			for r in gl_rows
		),
		key=lambda r: r["account"],
	)

	# --- Linked Payment Entries (via reference rows) ---
	pe_parents = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": "Sales Invoice", "reference_name": invoice_name},
		pluck="parent",
	)
	pe_list = []
	for pe_name in sorted(set(pe_parents)):
		pe = frappe.db.get_value(
			"Payment Entry",
			pe_name,
			["name", "docstatus", "paid_from", "paid_to", "paid_amount"],
			as_dict=True,
		)
		if pe and pe.get("docstatus") == 1:
			pe_list.append(
				{
					"paid_from": pe.get("paid_from"),
					"paid_to": pe.get("paid_to"),
					"paid_amount": float(pe.get("paid_amount") or 0),
				}
			)
	pe_list.sort(key=lambda r: (r["paid_from"] or "", r["paid_to"] or "", r["paid_amount"]))

	# --- Journal Entries referencing this invoice (title heuristic + JE refs) ---
	je_names: set[str] = set()
	# 1) Title-based JEs created by the delivery_handling service (title embeds inv name).
	title_rows = frappe.get_all(
		"Journal Entry",
		filters={"docstatus": 1, "title": ["like", f"%{invoice_name}%"]},
		pluck="name",
	)
	je_names.update(title_rows)
	# 2) Any JE that references the SI in its account rows.
	ref_rows = frappe.get_all(
		"Journal Entry Account",
		filters={"reference_type": "Sales Invoice", "reference_name": invoice_name},
		pluck="parent",
	)
	for jn in ref_rows:
		if frappe.db.get_value("Journal Entry", jn, "docstatus") == 1:
			je_names.add(jn)

	je_list = []
	for je_name in sorted(je_names):
		lines = frappe.get_all(
			"Journal Entry Account",
			filters={"parent": je_name},
			fields=[
				"account",
				"debit_in_account_currency",
				"credit_in_account_currency",
				"party_type",
				"party",
			],
		)
		norm_lines = sorted(
			(
				{
					"account": l["account"],
					"debit": round(float(l["debit_in_account_currency"] or 0), 2),
					"credit": round(float(l["credit_in_account_currency"] or 0), 2),
					"party_type": l.get("party_type") or "",
					"party": l.get("party") or "",
				}
				for l in lines
			),
			key=lambda l: (l["account"], l["debit"], l["credit"], l["party"]),
		)
		balanced, gl_detail = assert_gl_balanced("Journal Entry", je_name)
		je_list.append(
			{"name": je_name, "lines": norm_lines, "gl_balanced": balanced, "gl_detail": gl_detail}
		)
	je_list.sort(key=lambda j: j["name"])

	# --- Courier Transactions ---
	ct_rows = frappe.get_all(
		"Courier Transaction",
		filters={"reference_invoice": invoice_name},
		fields=["name", "amount", "shipping_amount", "status", "party_type", "party"],
	)
	ct_list = sorted(
		(
			{
				"amount": float(r["amount"] or 0),
				"shipping_amount": float(r["shipping_amount"] or 0),
				"status": r.get("status") or "",
				"party_type": r.get("party_type") or "",
				"party": r.get("party") or "",
			}
			for r in ct_rows
		),
		key=lambda r: (r["amount"], r["shipping_amount"], r["status"], r["party"]),
	)

	# --- Shipping income tax rows present? ---
	shipping_income_rows = [
		{
			"description": (t.description or ""),
			"tax_amount": round(float(t.tax_amount or 0), 2),
		}
		for t in (inv.get("taxes") or [])
		if (t.get("description") or "").lower().startswith("shipping income")
	]

	return {
		"invoice": invoice_name,
		"grand_total": round(float(inv.grand_total or 0), 2),
		"outstanding_amount": round(float(inv.outstanding_amount or 0), 2),
		"custom_order_purpose": inv.get("custom_order_purpose") or "Standard",
		"custom_no_courier": int(inv.get("custom_no_courier") or 0),
		"custom_shipping_expense": round(float(inv.get("custom_shipping_expense") or 0), 2),
		"selling_price_list": inv.get("selling_price_list") or "",
		"remarks": inv.get("remarks") or "",
		"si_gl": si_gl,
		"payment_entries": pe_list,
		"journal_entries": je_list,
		"courier_transactions": ct_list,
		"shipping_income_rows": shipping_income_rows,
	}


def _comparable(capture: dict) -> dict:
	"""Strip invoice-specific identifiers so two flows can be compared structurally.

	We keep accounts/amounts/CT/outstanding but drop the concrete invoice name, JE
	names and free-text remarks (which embed the invoice name).
	"""
	je_lines = [j["lines"] for j in capture.get("journal_entries", [])]
	return {
		"grand_total": capture.get("grand_total"),
		"outstanding_amount": capture.get("outstanding_amount"),
		"custom_no_courier": capture.get("custom_no_courier"),
		"custom_shipping_expense": capture.get("custom_shipping_expense"),
		"si_gl": capture.get("si_gl"),
		"payment_entries": capture.get("payment_entries"),
		"journal_entry_lines": sorted(je_lines, key=lambda x: json.dumps(x, sort_keys=True)),
		"courier_transactions": capture.get("courier_transactions"),
		"shipping_income_rows": capture.get("shipping_income_rows"),
	}


# ---------------------------------------------------------------------------
# Environment fixtures (marked test data)
# ---------------------------------------------------------------------------


def _ensure_territory(company: str) -> str:
	"""Ensure a test territory with known delivery_income/expense exists."""
	cols = set(frappe.db.get_table_columns("Territory") or [])
	if not frappe.db.exists("Territory", TEST_TERRITORY):
		doc = frappe.new_doc("Territory")
		doc.territory_name = TEST_TERRITORY
		try:
			parent = frappe.db.get_value("Territory", {"is_group": 1}, "name")
			if parent:
				doc.parent_territory = parent
		except Exception:
			pass
		doc.insert(ignore_permissions=True)
	# Stamp income/expense onto whichever columns exist (defensive across customizations).
	updates = {}
	if "delivery_income" in cols:
		updates["delivery_income"] = TEST_DELIVERY_INCOME
	for f in ("custom_delivery_expense", "custom_shipping_expense", "delivery_expense"):
		if f in cols:
			updates[f] = TEST_DELIVERY_EXPENSE
			break
	if updates:
		frappe.db.set_value("Territory", TEST_TERRITORY, updates, update_modified=False)
	return TEST_TERRITORY


def _territory_shipping_expense(territory: str | None) -> float:
	"""The delivery expense CONFIGURED on a territory, across schema variants.

	Reads the same column ``_ensure_territory`` stamps, in the same order, so an
	expectation can be derived from configuration BEFORE the code under test
	runs — instead of from whatever that code happened to persist afterwards.
	"""
	if not territory:
		return 0.0
	cols = set(frappe.db.get_table_columns("Territory") or [])
	for f in ("custom_delivery_expense", "custom_shipping_expense", "delivery_expense"):
		if f in cols:
			return float(frappe.db.get_value("Territory", territory, f) or 0)
	return 0.0


def _ensure_customer_group() -> str:
	if not frappe.db.exists("Customer Group", TEST_CUSTOMER_GROUP):
		parent = frappe.db.get_value("Customer Group", {"is_group": 1}, "name") or "All Customer Groups"
		doc = frappe.new_doc("Customer Group")
		doc.customer_group_name = TEST_CUSTOMER_GROUP
		doc.parent_customer_group = parent
		doc.is_group = 0
		doc.insert(ignore_permissions=True)
	return TEST_CUSTOMER_GROUP


def _ensure_customer(ctx: RunContext, suffix: str, territory: str, group: str) -> str:
	name = f"{CUSTOMER_PREFIX}{suffix}"
	if not frappe.db.exists("Customer", name):
		doc = frappe.new_doc("Customer")
		doc.customer_name = name
		doc.customer_type = "Company"
		doc.customer_group = group
		doc.territory = territory
		doc.insert(ignore_permissions=True)
		ctx.customers.append(doc.name)
		# Address with the test territory so shipping income resolves.
		try:
			addr = frappe.new_doc("Address")
			addr.address_title = name
			addr.address_type = "Shipping"
			addr.address_line1 = "Test Address Line 1"
			addr.city = TEST_TERRITORY
			addr.country = (
				frappe.db.get_value("Company", frappe.defaults.get_global_default("company"), "country")
				or "Egypt"
			)
			addr.append("links", {"link_doctype": "Customer", "link_name": name})
			addr.insert(ignore_permissions=True)
		except Exception as e:
			print(f"   (address create skipped for {name}: {e})")
	else:
		# Keep group/territory aligned each run.
		frappe.db.set_value(
			"Customer", name, {"customer_group": group, "territory": territory}, update_modified=False
		)
		if name not in ctx.customers:
			ctx.customers.append(name)
	return name


def _pick_pos_profile() -> str:
	# Never the Factory Desk: PARTS A-D are branch scenarios (PART E is the desk's).
	from jarz_pos.utils.branches import prefer_branch

	name = prefer_branch(frappe.db.get_value("POS Profile", {"disabled": 0}, "name"))
	if not name:
		frappe.throw("No enabled POS Profile found — cannot run validation harness")
	return name


def _pick_sellable_items(pos_profile: str, count: int = 2) -> list[str]:
	"""Pick a couple of enabled, sellable items priced on the POS profile's own list.

	WHY: this used to accept any item with a selling Item Price on ANY list. On
	staging it picked 'Tiramisu Small', priced only on the B2B list, and
	create_pos_invoice refuses an item the invoice's price list does not price — so
	every harness using this picker crashed at its first Standard invoice. Requiring
	a positive rate on the profile's list is what create_pos_invoice itself checks.
	Policy-purpose cases (B2B/Employee/Sample) still work: _ensure_item_prices seeds
	those lists for whatever is picked here.
	"""
	price_list = frappe.db.get_value("POS Profile", pos_profile, "selling_price_list") or "Standard Selling"
	picked = [
		r[0]
		for r in frappe.db.sql(
			"""SELECT ip.item_code FROM `tabItem Price` ip
               JOIN `tabItem` i ON i.name = ip.item_code
               WHERE ip.price_list = %s AND ip.selling = 1 AND ip.price_list_rate > 0
                 AND i.disabled = 0 AND i.is_sales_item = 1 AND i.has_variants = 0
               GROUP BY ip.item_code
               ORDER BY MAX(i.is_stock_item) DESC, MAX(i.modified) DESC
               LIMIT %s""",
			(price_list, count),
		)
	]
	if not picked:
		frappe.throw(
			f"No enabled sales item has a positive selling price on {price_list!r} "
			f"(POS Profile {pos_profile}) — cannot run validation harness"
		)
	return picked


def _item_rate(item_code: str, price_list: str | None) -> float:
	rate = None
	if price_list:
		rate = frappe.db.get_value(
			"Item Price", {"item_code": item_code, "price_list": price_list, "selling": 1}, "price_list_rate"
		)
	if rate in (None, ""):
		rate = frappe.db.get_value("Item Price", {"item_code": item_code, "selling": 1}, "price_list_rate")
	return float(rate or 100.0)


def _pick_courier_party(pos_profile: str | None = None) -> tuple[str, str] | tuple[None, None]:
	"""Pick an Employee/Supplier courier whose branch matches the POS profile.

	On real (staging) data couriers are bound to a POS profile via their ``branch``.
	If none matches, return (None, None) so courier/settlement steps are SKIPPED
	gracefully rather than failing on a profile mismatch (e.g. on a dev box whose
	couriers belong to other branches).
	"""
	try:
		from jarz_pos.utils.courier_visibility import resolve_courier_branch
	except Exception:
		resolve_courier_branch = None  # type: ignore

	def _matches(pt: str, p: str) -> bool:
		if not pos_profile or resolve_courier_branch is None:
			return True
		try:
			branch = resolve_courier_branch(pt, p)
		except Exception:
			return True
		# An empty branch is NOT "unrestricted" — ``ensure_courier_in_branch``
		# throws "Courier {0} has no branch and cannot be assigned." on exactly
		# that case, so a branchless party picked here fails at dispatch instead
		# of skipping. Mirror the server rule: the branch must be set AND equal.
		return bool(branch) and branch == pos_profile

	for pt, doctype, flt in (
		("Employee", "Employee", {"status": "Active"}),
		("Employee", "Employee", {}),
		("Supplier", "Supplier", {}),
	):
		for name in frappe.get_all(doctype, filters=flt, pluck="name", limit=50):
			if _matches(pt, name):
				return pt, name
	return None, None


def _ensure_item_prices(ctx: RunContext, items: list[str]) -> None:
	"""Seed temp selling Item Prices for the test items in the policy price lists so
	policy invoices can be created before real rates are entered (and on schemas where
	the empty-price-list fallback queries a removed column). Tracked for cleanup."""
	for pl in ("B2B Selling", "Employee", "Sample"):
		if not frappe.db.exists("Price List", pl):
			continue
		for code in items:
			if frappe.db.exists("Item Price", {"item_code": code, "price_list": pl}):
				continue
			try:
				ip = frappe.new_doc("Item Price")
				ip.item_code = code
				ip.price_list = pl
				ip.selling = 1
				ip.price_list_rate = 100.0
				ip.insert(ignore_permissions=True)
				ctx.item_prices.append(ip.name)
			except Exception as e:
				# WHY: this used to print() only. A run whose fixture prices never
				# seeded produced zero-total invoices, and every downstream money
				# assertion then measured nothing — invisibly, because a print is
				# not a check. A broken fixture is a failed run, not a footnote.
				ctx.record(f"fixture: Item Price seeded {code}@{pl}", False, str(e))


def _ensure_stock(ctx: RunContext, items: list[str], pos_profile: str) -> None:
	"""Seed stock for stock-maintained test items so the out-for-delivery Delivery Note
	auto-creation succeeds and the courier/freight-expense path can be validated.
	Best-effort; tracked for cleanup."""
	warehouse = frappe.db.get_value("POS Profile", pos_profile, "warehouse")
	if not warehouse:
		company = frappe.db.get_value("POS Profile", pos_profile, "company")
		warehouse = frappe.db.get_value(
			"Warehouse", {"company": company, "is_group": 0, "disabled": 0}, "name"
		)
	if not warehouse:
		# WHY: a bare ``return`` made the whole seeding step a silent no-op, so
		# every stock-dependent case downstream ran against an empty warehouse
		# and still reported green.
		ctx.skip(
			"fixture: stock seeded for the test items",
			f"POS Profile {pos_profile} resolves no warehouse — nothing could be seeded",
		)
		return
	stock_items = [c for c in items if frappe.db.get_value("Item", c, "is_stock_item")]
	if not stock_items:
		# Non-stock fixture items are a legitimate environment shape, but the
		# stock-movement assertions downstream cannot mean anything on them.
		ctx.skip(
			"fixture: stock seeded for the test items",
			f"none of {items} is a stock item — stock-movement assertions cannot run",
		)
		return
	for code in stock_items:
		try:
			se = frappe.new_doc("Stock Entry")
			se.stock_entry_type = "Material Receipt"
			se.append("items", {"item_code": code, "qty": 100, "t_warehouse": warehouse, "basic_rate": 50})
			se.flags.ignore_permissions = True
			se.insert(ignore_permissions=True)
			se.submit()
			ctx.stock_entries.append(se.name)
		except Exception as e:
			# WHY: printed, never recorded. Without stock the Delivery Note
			# auto-creation fails and the courier/freight path is never
			# exercised — the run was reporting on cases that could not happen.
			ctx.record(f"fixture: stock seeded {code}@{warehouse}", False, str(e))


def _delivery_notes_for_invoice(invoice_name: str) -> set:
	"""Find Delivery Notes linked to an invoice, version-safe.

	Delivery Note has no stable ``remarks`` column across ERPNext versions, so resolve
	via the child ``Delivery Note Item.against_sales_invoice`` link first.
	"""
	try:
		rows = frappe.get_all(
			"Delivery Note Item",
			filters={"against_sales_invoice": invoice_name},
			pluck="parent",
		)
		if rows:
			return set(rows)
	except Exception:
		pass
	try:
		if frappe.db.has_column("Delivery Note", "remarks"):
			return set(
				frappe.get_all(
					"Delivery Note",
					filters={"remarks": ["like", f"%{invoice_name}%"]},
					pluck="name",
				)
			)
	except Exception:
		pass
	return set()


# ---------------------------------------------------------------------------
# Invoice creation + lifecycle drivers
# ---------------------------------------------------------------------------


def _create_invoice(
	ctx: RunContext,
	*,
	customer: str,
	pos_profile: str,
	items: list[str],
	order_purpose: str | None = None,
	commercial_policy: str | None = None,
	policy_reason: str | None = None,
	pickup: bool = False,
) -> str:
	price_list = frappe.db.get_value("POS Profile", pos_profile, "selling_price_list")
	cart = [{"item_code": code, "qty": 1, "rate": _item_rate(code, price_list)} for code in items]
	result = create_pos_invoice(
		cart_json=json.dumps(cart),
		customer_name=customer,
		pos_profile_name=pos_profile,
		pickup=pickup,
		order_purpose=order_purpose,
		commercial_policy=commercial_policy,
		policy_reason=policy_reason,
	)
	if isinstance(result, dict):
		# create_pos_invoice returns the document under "invoice_name" (with "invoice_id"
		# as an alias); "name" is not a top-level key.
		inv_name = result.get("invoice_name") or result.get("invoice_id") or result.get("name")
	else:
		inv_name = getattr(result, "name", None)
	if not inv_name:
		frappe.throw(f"Invoice creation returned no name: {result!r}")
	ctx.invoices.append(inv_name)
	# Defensive: flag the doc so the (independent) woo outbound hook stays inert.
	try:
		frappe.db.set_value("Sales Invoice", inv_name, "modified", frappe.utils.now(), update_modified=False)
	except Exception:
		pass
	return inv_name


def _pay_invoice_full_cash(ctx: RunContext, invoice_name: str, pos_profile: str) -> str | None:
	"""Mark invoice fully paid in cash via a Payment Entry to the POS cash account."""
	inv = frappe.get_doc("Sales Invoice", invoice_name)
	company = inv.company
	outstanding = float(frappe.db.get_value("Sales Invoice", invoice_name, "outstanding_amount") or 0)
	if outstanding <= TOLERANCE:
		return None
	cash_acc = _delivery.get_pos_cash_account(pos_profile, company)
	receivable_acc = getattr(inv, "debit_to", None) or frappe.db.get_value(
		"Company", company, "default_receivable_account"
	)
	pe = frappe.new_doc("Payment Entry")
	pe.payment_type = "Receive"
	pe.company = company
	pe.posting_date = frappe.utils.nowdate()
	pe.mode_of_payment = "Cash"
	pe.party_type = "Customer"
	pe.party = inv.customer
	pe.paid_from = receivable_acc
	pe.paid_to = cash_acc
	pe.paid_amount = outstanding
	pe.received_amount = outstanding
	pe.append(
		"references",
		{
			"reference_doctype": "Sales Invoice",
			"reference_name": invoice_name,
			"allocated_amount": outstanding,
		},
	)
	pe.flags.ignore_permissions = True
	pe.insert(ignore_permissions=True)
	pe.submit()
	ctx.payment_entries.append(pe.name)
	return pe.name


# ---------------------------------------------------------------------------
# Cleanup tracking — snapshot docs before/after a driver so we capture every doc
# ---------------------------------------------------------------------------


def _snapshot_related(invoice_name: str) -> dict:
	return {
		"je": set(
			frappe.get_all("Journal Entry", filters={"title": ["like", f"%{invoice_name}%"]}, pluck="name")
		),
		"ct": set(
			frappe.get_all("Courier Transaction", filters={"reference_invoice": invoice_name}, pluck="name")
		),
		"dn": _delivery_notes_for_invoice(invoice_name),
		"pe": set(
			frappe.get_all(
				"Payment Entry Reference",
				filters={"reference_doctype": "Sales Invoice", "reference_name": invoice_name},
				pluck="parent",
			)
		),
	}


def _absorb_related(ctx: RunContext, invoice_name: str) -> None:
	"""Record all docs currently linked to the invoice for later cleanup."""
	snap = _snapshot_related(invoice_name)
	for name in snap["je"]:
		if name not in ctx.journal_entries:
			ctx.journal_entries.append(name)
	for name in snap["ct"]:
		if name not in ctx.courier_transactions:
			ctx.courier_transactions.append(name)
	for name in snap["dn"]:
		if name not in ctx.delivery_notes:
			ctx.delivery_notes.append(name)
	for name in snap["pe"]:
		if name not in ctx.payment_entries:
			ctx.payment_entries.append(name)


# ---------------------------------------------------------------------------
# PART A / PART C — Standard golden cases
# ---------------------------------------------------------------------------


def _run_standard_cases(ctx: RunContext, env: dict, section: str) -> dict:
	"""Drive the representative ORIGINAL (Standard) cases and capture accounting.

	section is 'baseline' (PART A) or 'regression' (PART C).
	Returns {case_key: capture_dict}.
	"""
	captures: dict = {}
	pos_profile = env["pos_profile"]
	items = env["items"]
	party_type, party = env["party_type"], env["party"]

	# --- Case 1: Paid + settle now ---
	try:
		inv = _create_invoice(
			ctx,
			customer=env["customer_std"],
			pos_profile=pos_profile,
			items=items,
			order_purpose="Standard",
		)
		ctx.real_invoice_map[f"{section}:paid_settle_now"] = inv
		_pay_invoice_full_cash(ctx, inv, pos_profile)
		if party_type:
			_delivery.handle_out_for_delivery_paid(
				invoice_name=inv,
				courier=party or "courier",
				settlement="cash_now",
				pos_profile=pos_profile,
				party_type=party_type,
				party=party,
			)
		else:
			# WHY: this leg used to vanish silently. PART A and PART C then both
			# captured a create+pay-only invoice, the golden diff compared two
			# identically-degraded captures and passed — proving nothing about
			# the settlement path it is named after.
			ctx.skip(
				f"{section}: Standard paid+settle-now settlement leg",
				"no profile-matched courier — handle_out_for_delivery_paid never ran, "
				"so this section's capture excludes the whole settlement path",
			)
		_absorb_related(ctx, inv)
		cap = capture_invoice_accounting(inv)
		captures["paid_settle_now"] = cap
		bal, det = assert_gl_balanced("Sales Invoice", inv)
		ctx.record(f"{section}: Standard paid+settle-now SI GL balanced", bal, det)
	except Exception as e:
		ctx.record(f"{section}: Standard paid+settle-now", False, f"exception: {e}")
		print(traceback.format_exc())

	# --- Case 2: Unpaid + courier outstanding + settle later ---
	try:
		inv = _create_invoice(
			ctx,
			customer=env["customer_std"],
			pos_profile=pos_profile,
			items=items,
			order_purpose="Standard",
		)
		ctx.real_invoice_map[f"{section}:unpaid_settle_later"] = inv
		if party_type:
			_delivery.mark_courier_outstanding(
				invoice_name=inv, courier=party, party_type=party_type, party=party
			)
			_absorb_related(ctx, inv)
			_delivery.settle_single_invoice_paid(
				invoice_name=inv, pos_profile=pos_profile, party_type=party_type, party=party
			)
		else:
			# WHY: same false pass as Case 1 — with no courier the invoice is
			# merely created, and "unpaid+settle-later" captures neither the
			# Courier Outstanding move nor the settlement.
			ctx.skip(
				f"{section}: Standard unpaid+settle-later settlement leg",
				"no profile-matched courier — mark_courier_outstanding and "
				"settle_single_invoice_paid never ran",
			)
		_absorb_related(ctx, inv)
		cap = capture_invoice_accounting(inv)
		captures["unpaid_settle_later"] = cap
		bal, det = assert_gl_balanced("Sales Invoice", inv)
		ctx.record(f"{section}: Standard unpaid+settle-later SI GL balanced", bal, det)
	except Exception as e:
		ctx.record(f"{section}: Standard unpaid+settle-later", False, f"exception: {e}")
		print(traceback.format_exc())

	# --- Case 3: Pickup (courier assignment must raise) ---
	try:
		inv = _create_invoice(
			ctx,
			customer=env["customer_std"],
			pos_profile=pos_profile,
			items=items,
			order_purpose="Standard",
			pickup=True,
		)
		ctx.real_invoice_map[f"{section}:pickup"] = inv
		raised = False
		try:
			_delivery.mark_courier_outstanding(
				invoice_name=inv, courier=party, party_type=party_type, party=party
			)
		except Exception:
			raised = True
		_absorb_related(ctx, inv)
		cap = capture_invoice_accounting(inv)
		captures["pickup"] = cap
		ctx.record(
			f"{section}: Standard pickup rejects courier assignment",
			raised,
			"mark_courier_outstanding raised" if raised else "did NOT raise",
		)
	except Exception as e:
		ctx.record(f"{section}: Standard pickup", False, f"exception: {e}")
		print(traceback.format_exc())

	return captures


# ---------------------------------------------------------------------------
# PART B — per-purpose invariants
# ---------------------------------------------------------------------------


def _run_purpose_case(ctx: RunContext, env: dict, spec: dict) -> None:
	pos_profile = env["pos_profile"]
	items = env["items"]
	party_type, party = env["party_type"], env["party"]
	purpose = spec["order_purpose"]
	key = spec["key"]
	expect_no_courier = spec["expect_no_courier"]
	expect_waived = spec["expect_waived"]

	row = {
		"purpose": purpose,
		"invoice": None,
		"shipping_income_absent": None,
		"freight_je_present": None,
		"courier_txn_present": None,
		"no_courier_raises": None,
		"si_gl_balanced": None,
		"pe_je_gl_balanced": None,
		"price_list_ok": None,
		"remark_ok": None,
		"result": "PASS",
	}

	def _mark(ok: bool):
		if not ok:
			row["result"] = "FAIL"

	try:
		# A commercial policy may not exist for the purpose on this DB; if creation
		# raises (no enabled policy / not permitted), record as a soft skip-fail with detail.
		try:
			inv = _create_invoice(
				ctx,
				customer=env["customer_b2b"],
				pos_profile=pos_profile,
				items=items,
				order_purpose=purpose,
				policy_reason="Phase 4c validation harness",
			)
		except Exception as ce:
			ctx.record(
				f"PART B [{purpose}]: invoice creation", False, f"could not create policy invoice: {ce}"
			)
			row["result"] = "FAIL"
			row["invoice"] = f"creation failed: {ce}"
			ctx.purpose_rows.append(row)
			return

		row["invoice"] = inv
		ctx.real_invoice_map[f"purpose:{key}"] = inv
		cap_after_create = capture_invoice_accounting(inv)

		# Invariant: order purpose snapshot + [ORDER PURPOSE] remark + price list
		purpose_ok = cap_after_create["custom_order_purpose"] == purpose
		ctx.record(
			f"PART B [{purpose}]: custom_order_purpose stamped",
			purpose_ok,
			cap_after_create["custom_order_purpose"],
		)
		_mark(purpose_ok)

		remark_ok = f"[ORDER PURPOSE] {purpose}" in (cap_after_create["remarks"] or "")
		row["remark_ok"] = remark_ok
		ctx.record(f"PART B [{purpose}]: [ORDER PURPOSE] remark present", remark_ok)
		_mark(remark_ok)

		price_list_ok = bool(cap_after_create["selling_price_list"])
		row["price_list_ok"] = price_list_ok
		ctx.record(
			f"PART B [{purpose}]: selling_price_list resolved",
			price_list_ok,
			cap_after_create["selling_price_list"],
		)
		_mark(price_list_ok)

		# Invariant: shipping-income tax row absent when waived
		si_rows = cap_after_create["shipping_income_rows"]
		if expect_waived:
			absent = len(si_rows) == 0
			row["shipping_income_absent"] = absent
			ctx.record(
				f"PART B [{purpose}]: shipping-income tax row ABSENT (waived)", absent, f"rows={si_rows}"
			)
			_mark(absent)
		else:
			row["shipping_income_absent"] = "n/a"

		# Invariant: no_courier flag matches expectation
		nc_ok = bool(cap_after_create["custom_no_courier"]) == expect_no_courier
		ctx.record(
			f"PART B [{purpose}]: custom_no_courier == {expect_no_courier}",
			nc_ok,
			f"value={cap_after_create['custom_no_courier']}",
		)
		_mark(nc_ok)

		# SI GL must balance. A zeroed sample posts a zero-total invoice with no GL
		# entries - that is correct. The ORIGINAL code accepted ANY zero-total
		# invoice as "trivially balanced" without looking at it, so an invoice that
		# totalled zero BECAUSE pricing silently failed passed the accounting check.
		# The first tightening then looked ONLY at the INVOICE-level discount
		# fields, which a Sample commercial policy never touches: it stamps a 100%
		# discount on each LINE (services/invoice_creation.py:841-855), and ERPNext
		# reports ``total`` already net of line discounts, so gross/discount/pct all
		# read 0 for a perfectly deliberate zero - which is why both Sample purposes
		# failed on a run whose pricing was healthy. zero_total_is_intentional
		# inspects the ROWS instead, and still fails an invoice whose zero nobody
		# chose (no price, no discount, no explicit 0.00 rate).
		si_grand_total = float(frappe.db.get_value("Sales Invoice", inv, "grand_total") or 0)
		if abs(si_grand_total) <= TOLERANCE:
			intentional, evidence = zero_total_is_intentional(inv)
			live_gl = frappe.db.count(
				"GL Entry",
				{"voucher_type": "Sales Invoice", "voucher_no": inv, "is_cancelled": 0},
			)
			if live_gl == 0:
				gl_ok, gl_detail = True, "no GL rows (nothing to post at zero)"
			else:
				gl_ok, gl_detail = assert_gl_balanced("Sales Invoice", inv)
			ok = intentional and gl_ok
			row["si_gl_balanced"] = ok
			ctx.record(
				f"PART B [{purpose}]: SI GL balanced",
				ok,
				f"zero-total invoice: intentional={intentional} :: {evidence} :: "
				f"live_gl_rows={live_gl} {gl_detail}",
			)
			_mark(ok)
		else:
			si_bal, si_det = assert_gl_balanced("Sales Invoice", inv)
			row["si_gl_balanced"] = si_bal
			ctx.record(f"PART B [{purpose}]: SI GL balanced", si_bal, si_det)
			_mark(si_bal)

		if expect_no_courier:
			# Courier assignment must RAISE; expense=0; no Freight JE / CT.
			raised = False
			try:
				_delivery.mark_courier_outstanding(
					invoice_name=inv, courier=party, party_type=party_type, party=party
				)
			except Exception:
				raised = True
			_absorb_related(ctx, inv)
			row["no_courier_raises"] = raised
			ctx.record(
				f"PART B [{purpose}]: mark_courier_outstanding RAISES",
				raised,
				"raised" if raised else "did NOT raise",
			)
			_mark(raised)

			cap = capture_invoice_accounting(inv)
			freight_present = _has_freight_je(cap)
			row["freight_je_present"] = freight_present
			ctx.record(
				f"PART B [{purpose}]: NO Freight expense JE (expense=0)",
				not freight_present,
				f"freight_je_present={freight_present}",
			)
			_mark(not freight_present)

			ct_present = len(cap["courier_transactions"]) > 0
			row["courier_txn_present"] = ct_present
			ctx.record(
				f"PART B [{purpose}]: NO Courier Transaction",
				not ct_present,
				f"ct_count={len(cap['courier_transactions'])}",
			)
			_mark(not ct_present)
		else:
			# Courier purpose: drive pay + out-for-delivery (cash_now). The freight
			# expense JE is booked at SETTLEMENT (handle_out_for_delivery_paid), NOT at
			# mark_courier_outstanding, so we must drive the full paid settlement to
			# validate the "shipping expense as usual" guarantee.
			_pay_invoice_full_cash(ctx, inv, pos_profile)

			# The expected freight expense is resolved from the TERRITORY, BEFORE
			# the dispatch under test runs.
			# WHY: the old code read ``custom_shipping_expense`` off the capture
			# taken AFTER dispatch and, whenever it was 0, took an unconditional
			# ``True`` branch. So the one failure mode that matters — dispatch not
			# persisting the expense — made the harness exempt itself from the
			# assertion written to catch it.
			invoice_territory = frappe.db.get_value("Sales Invoice", inv, "territory") or env.get("territory")
			expected_expense = _territory_shipping_expense(invoice_territory)

			ofd_je = None
			ofd_ran = False
			if party_type:
				try:
					ofd_res = _delivery.handle_out_for_delivery_paid(
						invoice_name=inv,
						courier=party or "courier",
						settlement="cash_now",
						pos_profile=pos_profile,
						party_type=party_type,
						party=party,
					)
					if isinstance(ofd_res, dict):
						ofd_je = ofd_res.get("journal_entry")
					ofd_ran = True
				except Exception as oe:
					ctx.record(
						f"PART B [{purpose}]: out-for-delivery (paid)", False, f"raised unexpectedly: {oe}"
					)
					_mark(False)
			else:
				# WHY: with no courier the dispatch never happened, yet the freight
				# and Courier Transaction assertions below still ran against a
				# never-dispatched invoice.
				ctx.skip(
					f"PART B [{purpose}]: out-for-delivery (paid)",
					"no profile-matched courier — handle_out_for_delivery_paid never ran, so "
					"every settlement assertion for this purpose is skipped, not passed",
				)
			_absorb_related(ctx, inv)
			if ofd_je and ofd_je not in ctx.journal_entries:
				ctx.journal_entries.append(ofd_je)  # ensure cleanup (title heuristic misses it)
			cap = capture_invoice_accounting(inv)

			resolved_expense = float(cap.get("custom_shipping_expense") or 0)
			# The settlement JE returned by the handler is authoritative; the capture's
			# title heuristic does not always find it.
			freight_present = _je_debits_freight(ofd_je) or _has_freight_je(cap)
			row["freight_je_present"] = freight_present
			if not ofd_ran:
				ctx.skip(
					f"PART B [{purpose}]: Freight expense JE present (expense>0)",
					"dispatch did not run in this environment — nothing could book freight",
				)
			elif expected_expense > TOLERANCE:
				# Real assertion: a courier purpose whose territory configures an
				# expense MUST book a Freight expense JE (the "shipping expense as
				# usual" guarantee) AND persist that expense on the invoice.
				ctx.record(
					f"PART B [{purpose}]: Freight expense JE present (expense>0)",
					freight_present,
					f"territory {invoice_territory!r} expense={expected_expense} "
					f"persisted custom_shipping_expense={resolved_expense} "
					f"freight_je_present={freight_present}",
				)
				_mark(freight_present)
				expense_persisted = abs(resolved_expense - expected_expense) <= TOLERANCE
				ctx.record(
					f"PART B [{purpose}]: shipping expense persisted from the territory",
					expense_persisted,
					f"expected {expected_expense} from territory {invoice_territory!r}, "
					f"invoice carries {resolved_expense} "
					f"(new check; previously folded into the unconditional-True branch of "
					f"'Freight expense JE (no territory expense in this env)')",
				)
				_mark(expense_persisted)
			else:
				# The territory genuinely configures no delivery expense here (e.g. a
				# dev box without the jarz Territory expense field): the assertion has
				# no ground truth to test against, so it is SKIPPED, not passed.
				ctx.skip(
					f"PART B [{purpose}]: Freight expense JE present (expense>0)",
					f"territory {invoice_territory!r} configures no delivery expense "
					f"(alias of the former check "
					f"'PART B [{purpose}]: Freight expense JE (no territory expense in this env)', "
					f"which recorded an unconditional PASS)",
				)

			ct_present = len(cap["courier_transactions"]) > 0
			row["courier_txn_present"] = ct_present
			if ofd_ran:
				ctx.record(
					f"PART B [{purpose}]: Courier Transaction present (courier)",
					ct_present,
					f"ct_count={len(cap['courier_transactions'])}",
				)
				_mark(ct_present)
			else:
				ctx.skip(
					f"PART B [{purpose}]: Courier Transaction present (courier)",
					"dispatch did not run in this environment — no CT could be created",
				)

			# PE / JE GL balanced
			all_bal = True
			detail_bits = []
			for pe in frappe.get_all(
				"Payment Entry Reference",
				filters={"reference_doctype": "Sales Invoice", "reference_name": inv},
				pluck="parent",
			):
				if frappe.db.get_value("Payment Entry", pe, "docstatus") == 1:
					b, d = assert_gl_balanced("Payment Entry", pe)
					all_bal = all_bal and b
					detail_bits.append(f"PE {pe}:{d}")
			for je in cap["journal_entries"]:
				all_bal = all_bal and je["gl_balanced"]
				detail_bits.append(f"JE {je['name']}:{je['gl_detail']}")
			row["pe_je_gl_balanced"] = all_bal
			ctx.record(
				f"PART B [{purpose}]: PE/JE GL balanced", all_bal, "; ".join(detail_bits) or "no PE/JE"
			)
			_mark(all_bal)

		ctx.purpose_rows.append(row)
	except Exception as e:
		row["result"] = "FAIL"
		row["invoice"] = row["invoice"] or f"exception: {e}"
		ctx.record(f"PART B [{purpose}]: unhandled exception", False, str(e))
		ctx.purpose_rows.append(row)
		print(traceback.format_exc())


# ---------------------------------------------------------------------------
# PART D — Ship from factory (feature factory-fulfilment, 2026-12-10)
# ---------------------------------------------------------------------------

FACTORY_TYPED_DELIVERY_INCOME = 200.0


def _run_factory_case(ctx: RunContext, env: dict) -> None:
	"""A B2B Supply order shipped from the factory store, on a branch profile.

	Proves on the real stack what the mocks in tests/test_factory_fulfilment.py
	cannot: the Delivery Note posts its Stock Ledger Entries on the factory store
	and NOTHING on the branch, every voucher balances, a typed delivery income of
	200 is billed despite the B2B Supply policy's Zero (and the >= 999 promotion),
	and the courier expense still follows the territory.
	"""
	from jarz_pos.services import factory_fulfilment as _factory

	section = "PART D [factory]"
	pos_profile = env["pos_profile"]
	items = env["items"]
	party_type, party = env["party_type"], env["party"]

	factory = _factory.get_factory_warehouse()
	company = frappe.db.get_value("POS Profile", pos_profile, "company")
	problem = _factory.warehouse_problem(factory, company)
	if problem:
		ctx.skip(f"{section}: scenario", f"factory store not usable here: {problem}")
		return
	branch_warehouse = frappe.db.get_value("POS Profile", pos_profile, "warehouse")
	if branch_warehouse == factory:
		ctx.skip(f"{section}: scenario", f"POS Profile {pos_profile} draws from the factory store itself")
		return

	# Factory stock for the stock items, so the hard OFD refusal does not fire.
	stock_items = [c for c in items if frappe.db.get_value("Item", c, "is_stock_item")]
	for code in stock_items:
		try:
			se = frappe.new_doc("Stock Entry")
			se.stock_entry_type = "Material Receipt"
			se.company = company
			se.append("items", {"item_code": code, "qty": 100, "t_warehouse": factory, "basic_rate": 50})
			se.flags.ignore_permissions = True
			se.insert(ignore_permissions=True)
			se.submit()
			ctx.stock_entries.append(se.name)
		except Exception as e:
			ctx.record(f"{section}: fixture factory stock {code}@{factory}", False, str(e))

	try:
		price_list = frappe.db.get_value("POS Profile", pos_profile, "selling_price_list")
		cart = [{"item_code": code, "qty": 1, "rate": _item_rate(code, price_list)} for code in items]
		result = create_pos_invoice(
			cart_json=json.dumps(cart),
			customer_name=env["customer_b2b"],
			pos_profile_name=pos_profile,
			order_purpose="B2B Supply",
			policy_reason="factory-fulfilment validation harness",
			custom_delivery_income=FACTORY_TYPED_DELIVERY_INCOME,
			fulfil_from_factory=True,
		)
		inv = (result or {}).get("invoice_name") or (result or {}).get("invoice_id") or (result or {}).get("name")
		if not inv:
			ctx.record(f"{section}: invoice creation", False, f"no name returned: {result!r}")
			return
		ctx.invoices.append(inv)
	except Exception as e:
		ctx.record(f"{section}: invoice creation", False, f"{type(e).__name__}: {e}")
		print(traceback.format_exc())
		return

	try:
		si = frappe.get_doc("Sales Invoice", inv)
		ctx.record(
			f"{section}: custom_fulfilment_warehouse stamped",
			si.get("custom_fulfilment_warehouse") == factory,
			f"{si.get('custom_fulfilment_warehouse')!r}",
		)
		line_whs = sorted({str(r.warehouse or "") for r in si.items})
		ctx.record(f"{section}: every line on the factory store", line_whs == [factory], f"lines={line_whs}")
		ctx.record(
			f"{section}: board stays on the branch",
			(si.get("custom_kanban_profile") or si.get("pos_profile")) == pos_profile,
			f"kanban={si.get('custom_kanban_profile')} profile={si.get('pos_profile')}",
		)

		cap = capture_invoice_accounting(inv)
		ship_rows = cap["shipping_income_rows"]
		ship_total = round(sum(r["tax_amount"] for r in ship_rows), 2)
		ctx.record(
			f"{section}: typed delivery income {FACTORY_TYPED_DELIVERY_INCOME:g} billed over the policy Zero",
			len(ship_rows) == 1 and abs(ship_total - FACTORY_TYPED_DELIVERY_INCOME) <= TOLERANCE,
			f"rows={ship_rows}",
		)
		si_bal, si_det = assert_gl_balanced("Sales Invoice", inv)
		ctx.record(f"{section}: SI GL balanced", si_bal, si_det)

		_pay_invoice_full_cash(ctx, inv, pos_profile)
		invoice_territory = frappe.db.get_value("Sales Invoice", inv, "territory") or env.get("territory")
		expected_expense = _territory_shipping_expense(invoice_territory)

		if not party_type:
			_absorb_related(ctx, inv)
			ctx.skip(
				f"{section}: out-for-delivery (paid)",
				"no profile-matched courier — dispatch, stock and freight assertions skipped, not passed",
			)
			return

		ofd_je = None
		try:
			ofd_res = _delivery.handle_out_for_delivery_paid(
				invoice_name=inv,
				courier=party or "courier",
				settlement="cash_now",
				pos_profile=pos_profile,
				party_type=party_type,
				party=party,
			)
			if isinstance(ofd_res, dict):
				ofd_je = ofd_res.get("journal_entry")
		except Exception as oe:
			ctx.record(f"{section}: out-for-delivery (paid)", False, f"raised: {oe}")
			_absorb_related(ctx, inv)
			return
		_absorb_related(ctx, inv)
		if ofd_je and ofd_je not in ctx.journal_entries:
			ctx.journal_entries.append(ofd_je)

		dns = sorted(_delivery_notes_for_invoice(inv))
		ctx.record(f"{section}: Delivery Note created", bool(dns), f"{dns}")
		sle_rows = (
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_type": "Delivery Note", "voucher_no": ["in", dns], "is_cancelled": 0},
				fields=["warehouse", "item_code", "actual_qty"],
				limit_page_length=0,
			)
			if dns
			else []
		)
		sle_whs = sorted({r["warehouse"] for r in sle_rows})
		if stock_items:
			ctx.record(
				f"{section}: every SLE on the factory store",
				bool(sle_rows) and sle_whs == [factory],
				f"warehouses={sle_whs}",
			)
			ctx.record(
				f"{section}: nothing on the branch warehouse {branch_warehouse}",
				not any(r["warehouse"] == branch_warehouse for r in sle_rows),
				f"rows={sle_rows}",
			)
		else:
			ctx.skip(f"{section}: every SLE on the factory store", "no stock item in the fixture cart")
		for dn in dns:
			dn_bal, dn_det = assert_gl_balanced("Delivery Note", dn)
			live_gl = frappe.db.count("GL Entry", {"voucher_type": "Delivery Note", "voucher_no": dn, "is_cancelled": 0})
			ctx.record(
				f"{section}: DN {dn} GL balanced",
				dn_bal or live_gl == 0,
				dn_det if live_gl else "no GL rows (perpetual inventory off)",
			)

		cap = capture_invoice_accounting(inv)
		freight_present = _je_debits_freight(ofd_je) or _has_freight_je(cap)
		resolved_expense = float(cap.get("custom_shipping_expense") or 0)
		if expected_expense > TOLERANCE:
			ctx.record(
				f"{section}: courier freight booked per territory",
				freight_present and abs(resolved_expense - expected_expense) <= TOLERANCE,
				f"territory {invoice_territory!r} expense={expected_expense} persisted={resolved_expense} "
				f"freight_je_present={freight_present}",
			)
		else:
			ctx.skip(
				f"{section}: courier freight booked per territory",
				f"territory {invoice_territory!r} configures no delivery expense",
			)
		all_bal = all(je["gl_balanced"] for je in cap["journal_entries"])
		ctx.record(f"{section}: JE GL balanced", all_bal, f"{[je['name'] for je in cap['journal_entries']]}")

		_check_factory_label_movement(ctx, section, inv, env["customer_b2b"], factory)
	except Exception as e:
		ctx.record(f"{section}: unhandled exception", False, str(e))
		print(traceback.format_exc())


# ---------------------------------------------------------------------------
# PART E — Factory Desk (feature factory-desk, 2026-12-10)
# ---------------------------------------------------------------------------


def _run_factory_desk_case(ctx: RunContext, env: dict) -> None:
	"""A B2B Supply order booked ON the Factory Desk profile, end to end.

	Proves on the real stack what tests/test_factory_desk.py mocks: the desk
	stamps the factory store by itself (no switch sent), its Delivery Note posts
	Stock Ledger Entries on the factory store and NOTHING on any branch
	warehouse, cash collected for it lands in the company's regular cash
	account (the desk has no till of its own), every
	voucher balances, no territory exception is filed, and the desk is absent
	from the weekly-count scope, the stock-handover sides and the move-order
	targets. A desk that is still switched off is enabled for the run and put
	back exactly as found.
	"""
	from jarz_pos.utils import branches as _branches

	section = "PART E [factory desk]"
	desk = _branches.any_desk_profile()
	if not desk:
		ctx.skip(f"{section}: scenario", "no Factory Desk profile here (factory store unset, or setup not run)")
		return
	was_disabled = int(frappe.db.get_value("POS Profile", desk, "disabled") or 0)
	if was_disabled:
		frappe.db.set_value("POS Profile", desk, "disabled", 0, update_modified=False)
		_branches.clear_cache()
	try:
		_factory_desk_body(ctx, env, section, desk)
	except Exception as e:
		ctx.record(f"{section}: unhandled exception", False, str(e))
		print(traceback.format_exc())
	finally:
		if was_disabled:
			frappe.db.set_value("POS Profile", desk, "disabled", 1, update_modified=False)
			_branches.clear_cache()


def _factory_desk_body(ctx: RunContext, env: dict, section: str, desk: str) -> None:
	from jarz_pos.api import branch_weekly_count as _bwc
	from jarz_pos.api import manager as _manager
	from jarz_pos.services import factory_desk as _desk
	from jarz_pos.services import factory_fulfilment as _factory
	from jarz_pos.services import stock_handover as _handover
	from jarz_pos.utils import branches as _branches

	company = frappe.db.get_value("POS Profile", desk, "company")
	factory = _factory.get_factory_warehouse()
	problem = _factory.warehouse_problem(factory, company)
	if problem:
		ctx.skip(f"{section}: scenario", f"factory store not usable here: {problem}")
		return

	# The desk is never a branch.
	sides = _handover._load_sides()
	ctx.record(
		f"{section}: desk absent from the stock-handover sides",
		desk not in sides.profile_warehouse and not sides.is_branch(factory),
		f"branch sides={sorted(sides.profile_warehouse)}",
	)
	scope = _bwc.count_scope(frappe.session.user)
	ctx.record(f"{section}: desk absent from the weekly-count scope", desk not in scope, f"scope={scope}")
	targets = [b["name"] for b in _manager.get_transfer_target_branches().get("branches") or []]
	ctx.record(f"{section}: desk absent from move-order targets", desk not in targets, f"targets={targets}")
	refusal = _desk.desk_move_refusal((desk,), targets[0] if targets else None)
	ctx.record(f"{section}: moving a desk order off the desk is refused", bool(refusal), f"{refusal!r}")

	# The desk has no till of its own (owner, 2026-12-10): its cash is the regular cash.
	from jarz_pos.utils.account_utils import get_regular_cash_account

	till = get_regular_cash_account(company)
	desk_leaf = frappe.db.get_value(
		"Account",
		{"company": company, "account_name": _desk.DESK_TILL_NAME, "is_group": 0, "disabled": 0},
		"name",
	)
	ctx.record(f"{section}: no 'Factory Desk' cash account", not desk_leaf, f"leaf={desk_leaf}")

	items = env["items"]
	stock_items = [c for c in items if frappe.db.get_value("Item", c, "is_stock_item")]
	for code in stock_items:
		try:
			se = frappe.new_doc("Stock Entry")
			se.stock_entry_type = "Material Receipt"
			se.company = company
			se.append("items", {"item_code": code, "qty": 10, "t_warehouse": factory, "basic_rate": 50})
			se.flags.ignore_permissions = True
			se.insert(ignore_permissions=True)
			se.submit()
			ctx.stock_entries.append(se.name)
		except Exception as e:
			ctx.record(f"{section}: fixture factory stock {code}@{factory}", False, str(e))

	price_list = frappe.db.get_value("POS Profile", desk, "selling_price_list")
	cart = [{"item_code": code, "qty": 1, "rate": _item_rate(code, price_list)} for code in items]
	delivery_day = frappe.utils.add_days(frappe.utils.nowdate(), 1)
	# The window the endpoint gives a date-only desk order (10:00-22:00); the end
	# travels in form_dict exactly as api.invoices.create_pos_invoice puts it there.
	day_start, day_end = _desk.date_only_window(delivery_day)
	form = frappe.local.form_dict if getattr(frappe.local, "form_dict", None) is not None else None
	had_end = form.get("delivery_end_datetime") if form is not None else None
	try:
		if form is not None:
			form["delivery_end_datetime"] = day_end
		result = create_pos_invoice(
			cart_json=json.dumps(cart),
			customer_name=env["customer_b2b"],
			pos_profile_name=desk,
			order_purpose="B2B Supply",
			policy_reason="factory-desk validation harness",
			required_delivery_datetime=day_start,
		)
		inv = (result or {}).get("invoice_name") or (result or {}).get("invoice_id") or (result or {}).get("name")
		if not inv:
			ctx.record(f"{section}: invoice creation", False, f"no name returned: {result!r}")
			return
		ctx.invoices.append(inv)
	except Exception as e:
		ctx.record(f"{section}: invoice creation", False, f"{type(e).__name__}: {e}")
		print(traceback.format_exc())
		return
	finally:
		if form is not None:
			if had_end is None:
				form.pop("delivery_end_datetime", None)
			else:
				form["delivery_end_datetime"] = had_end

	si = frappe.get_doc("Sales Invoice", inv)
	ctx.record(
		f"{section}: date-only window stored as 10:00 for 12 h",
		str(si.get("custom_delivery_time_from") or "").zfill(8)[:8] == _desk.DESK_DAY_START
		and int(float(si.get("custom_delivery_duration") or 0)) == _desk.DESK_DAY_SECONDS,
		f"from={si.get('custom_delivery_time_from')} duration={si.get('custom_delivery_duration')}",
	)
	ctx.record(
		f"{section}: factory store stamped without the switch",
		si.get("custom_fulfilment_warehouse") == factory,
		f"{si.get('custom_fulfilment_warehouse')!r}",
	)
	line_whs = sorted({str(r.warehouse or "") for r in si.items})
	ctx.record(f"{section}: every line on the factory store", line_whs == [factory], f"lines={line_whs}")
	ctx.record(
		f"{section}: the card is the desk's",
		(si.get("custom_kanban_profile") or si.get("pos_profile")) == desk and si.get("pos_profile") == desk,
		f"kanban={si.get('custom_kanban_profile')} profile={si.get('pos_profile')}",
	)
	ctx.record(
		f"{section}: delivery date stored as given",
		str(si.get("custom_delivery_date") or "")[:10] == str(delivery_day)[:10],
		f"custom_delivery_date={si.get('custom_delivery_date')}",
	)
	if frappe.db.exists("DocType", "Jarz Territory Exception"):
		filed = frappe.get_all("Jarz Territory Exception", filters={"sales_invoice": inv}, pluck="name")
		ctx.record(f"{section}: no territory exception filed", not filed, f"rows={filed}")
	si_bal, si_det = assert_gl_balanced("Sales Invoice", inv)
	ctx.record(f"{section}: SI GL balanced", si_bal, si_det)

	# Cash collected for a desk order lands in the regular cash account.
	pe = _pay_invoice_full_cash(ctx, inv, desk)
	if pe:
		paid_to = frappe.db.get_value("Payment Entry", pe, "paid_to")
		ctx.record(f"{section}: cash lands in the regular cash account", paid_to == till, f"paid_to={paid_to} expected={till}")
		pe_bal, pe_det = assert_gl_balanced("Payment Entry", pe)
		ctx.record(f"{section}: PE GL balanced", pe_bal, pe_det)
	else:
		ctx.skip(f"{section}: cash lands in the regular cash account", "invoice had nothing outstanding")

	# Stock leaves the factory (the Delivery Note every dispatch route creates).
	dn_res = _delivery.ensure_delivery_note_for_invoice(inv)
	_absorb_related(ctx, inv)
	if (dn_res or {}).get("error"):
		ctx.record(f"{section}: Delivery Note created", False, str(dn_res.get("error")))
		return
	dns = sorted(_delivery_notes_for_invoice(inv))
	for dn in dns:
		if dn not in ctx.delivery_notes:
			ctx.delivery_notes.append(dn)
	ctx.record(f"{section}: Delivery Note created", bool(dns), f"{dns}")
	sle_rows = (
		frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Delivery Note", "voucher_no": ["in", dns], "is_cancelled": 0},
			fields=["warehouse", "item_code", "actual_qty"],
			limit_page_length=0,
		)
		if dns
		else []
	)
	branch_whs = {
		w
		for w in (
			frappe.db.get_value("POS Profile", p, "warehouse") for p in _branches.branch_profiles(enabled_only=False)
		)
		if w and w != factory
	}
	if stock_items:
		ctx.record(
			f"{section}: every SLE on the factory store",
			bool(sle_rows) and sorted({r["warehouse"] for r in sle_rows}) == [factory],
			f"warehouses={sorted({r['warehouse'] for r in sle_rows})}",
		)
		ctx.record(
			f"{section}: nothing on any branch warehouse",
			not any(r["warehouse"] in branch_whs for r in sle_rows),
			f"branch warehouses={sorted(branch_whs)}",
		)
	else:
		ctx.skip(f"{section}: every SLE on the factory store", "no stock item in the fixture cart")
	for dn in dns:
		dn_bal, dn_det = assert_gl_balanced("Delivery Note", dn)
		live_gl = frappe.db.count("GL Entry", {"voucher_type": "Delivery Note", "voucher_no": dn, "is_cancelled": 0})
		ctx.record(
			f"{section}: DN {dn} GL balanced",
			dn_bal or live_gl == 0,
			dn_det if live_gl else "no GL rows (perpetual inventory off)",
		)


def _check_factory_label_movement(ctx: RunContext, section: str, inv: str, customer: str, factory: str) -> None:
	"""A factory line consumes the customer's label stored AT the factory, when one exists."""
	from jarz_pos.services import label_stock as _ls

	if not frappe.db.exists("DocType", _ls.LABEL_DOCTYPE) or not frappe.db.exists("DocType", _ls.MOVEMENT_DOCTYPE):
		ctx.skip(f"{section}: label consumed at the factory", "label DocTypes not installed")
		return
	factory_labels = set(
		frappe.get_all(
			_ls.LABEL_DOCTYPE,
			filters={"customer": customer, "storage_location": factory, "enabled": 1},
			pluck="name",
		)
	)
	if not factory_labels:
		ctx.skip(
			f"{section}: label consumed at the factory",
			f"customer {customer} has no label stored at {factory}",
		)
		return
	moved = set(
		frappe.get_all(
			_ls.MOVEMENT_DOCTYPE,
			filters={"reference_doctype": "Sales Invoice", "reference_name": inv},
			pluck="label",
		)
	)
	ctx.record(
		f"{section}: label consumed at the factory",
		bool(moved & factory_labels),
		f"moved={sorted(moved)} factory_labels={sorted(factory_labels)}",
	)


def _has_freight_je(cap: dict) -> bool:
	"""True if any captured JE debits a Freight/Forwarding expense account."""
	for je in cap.get("journal_entries", []):
		for line in je.get("lines", []):
			acct = (line.get("account") or "").lower()
			if line.get("debit", 0) > 0 and ("freight" in acct or "forwarding" in acct):
				return True
	return False


def _je_debits_freight(je_name: str | None) -> bool:
	"""True if a specific Journal Entry debits a Freight/Forwarding account.

	The settlement JE created by handle_out_for_delivery_paid is not always discoverable
	via the invoice-name title heuristic, so we check the JE the handler returns directly.
	"""
	if not je_name:
		return False
	try:
		for a in frappe.get_all(
			"Journal Entry Account",
			filters={"parent": je_name},
			fields=["account", "debit_in_account_currency"],
		):
			acct = (a.get("account") or "").lower()
			if float(a.get("debit_in_account_currency") or 0) > 0 and (
				"freight" in acct or "forwarding" in acct
			):
				return True
	except Exception:
		pass
	return False


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


def _cleanup(ctx: RunContext) -> None:
	"""Cancel + delete every doc created by this run, in dependency order."""
	print("\nCLEANUP: removing documents created by this run...")

	def _cancel_delete(doctype: str, name: str):
		try:
			doc = frappe.get_doc(doctype, name)
			doc.flags.ignore_permissions = True
			try:
				doc.flags.ignore_woo_outbound = True
			except Exception:
				pass
			if int(getattr(doc, "docstatus", 0) or 0) == 1:
				try:
					doc.flags.ignore_links = True
					doc.cancel()
				except Exception as ce:
					print(f"   cancel failed {doctype} {name}: {ce}")
			frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
			print(f"   deleted {doctype} {name}")
		except frappe.DoesNotExistError:
			pass
		except Exception as e:
			print(f"   could not delete {doctype} {name}: {e}")

	# Order: CT -> JE -> PE -> DN -> SI (dependencies on the invoice last).
	for name in dict.fromkeys(ctx.courier_transactions):
		try:
			frappe.delete_doc(
				"Courier Transaction", name, force=True, ignore_permissions=True, delete_permanently=True
			)
			print(f"   deleted Courier Transaction {name}")
		except Exception as e:
			print(f"   could not delete Courier Transaction {name}: {e}")
	for name in dict.fromkeys(ctx.journal_entries):
		_cancel_delete("Journal Entry", name)
	for name in dict.fromkeys(ctx.payment_entries):
		_cancel_delete("Payment Entry", name)
	for name in dict.fromkeys(ctx.delivery_notes):
		_cancel_delete("Delivery Note", name)
	for name in dict.fromkeys(ctx.invoices):
		_cancel_delete("Sales Invoice", name)
	# Stock entries last: DNs (cancelled above) restore consumed stock first.
	for name in dict.fromkeys(ctx.stock_entries):
		_cancel_delete("Stock Entry", name)
	for name in dict.fromkeys(ctx.item_prices):
		try:
			frappe.delete_doc(
				"Item Price", name, force=True, ignore_permissions=True, delete_permanently=True
			)
			print(f"   deleted Item Price {name}")
		except Exception as e:
			print(f"   could not delete Item Price {name}: {e}")

	frappe.db.commit()


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _emit_report(ctx: RunContext, report_path: str, baseline_diff_ok: bool, diff_detail: str) -> None:
	lines: list[str] = []
	lines.append("# Phase 4c — B2B Accounting Validation Report")
	lines.append("")
	lines.append(f"- Site: `{frappe.local.site}`")
	lines.append(f"- Generated: {frappe.utils.now()}")
	lines.append(f"- Total checks: {len(ctx.checks)}")
	lines.append(f"- Passed: **{ctx.passed}**")
	lines.append(f"- Failed: **{ctx.failed}**")
	# Skipped is a first-class third state: an assertion that could not run in
	# this environment. Never folded into passed.
	lines.append(f"- Skipped: **{ctx.skipped}**")
	lines.append(f"- Overall: **{'PASS' if ctx.failed == 0 else 'FAIL'}**")
	lines.append("")

	if ctx.skipped:
		lines.append("## Skipped Checks (did NOT run — not evidence of anything)")
		lines.append("")
		lines.append("| Check | Reason |")
		lines.append("|---|---|")
		for c in ctx.skipped_checks:
			lines.append(f"| {c.name} | {c.detail} |")
		lines.append("")

	# Golden baseline diff
	lines.append("## Golden Baseline Regression (PART A vs PART C)")
	lines.append("")
	lines.append(f"Result: **{'IDENTICAL (PASS)' if baseline_diff_ok else 'DIVERGED (FAIL)'}**")
	if diff_detail:
		lines.append("")
		lines.append("```")
		lines.append(diff_detail)
		lines.append("```")
	lines.append("")

	# Per-purpose table
	lines.append("## PART B — Per Order Purpose")
	lines.append("")
	lines.append(
		"| Purpose | Invoice | Shipping income absent | Freight JE | Courier Txn | No-courier raises | SI GL | PE/JE GL | Price list | Remark | Result |"
	)
	lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
	for r in ctx.purpose_rows:
		lines.append(
			"| {purpose} | {invoice} | {sia} | {fje} | {ct} | {ncr} | {sigl} | {pejegl} | {pl} | {rm} | {res} |".format(
				purpose=r["purpose"],
				invoice=r["invoice"],
				sia=r["shipping_income_absent"],
				fje=r["freight_je_present"],
				ct=r["courier_txn_present"],
				ncr=r["no_courier_raises"],
				sigl=r["si_gl_balanced"],
				pejegl=r["pe_je_gl_balanced"],
				pl=r["price_list_ok"],
				rm=r["remark_ok"],
				res=r["result"],
			)
		)
	lines.append("")

	# Real invoice numbers used
	lines.append("## Real Invoices Used")
	lines.append("")
	lines.append("| Case | Invoice |")
	lines.append("|---|---|")
	for k, v in ctx.real_invoice_map.items():
		lines.append(f"| {k} | {v} |")
	lines.append("")

	# Full check log
	lines.append("## All Checks")
	lines.append("")
	lines.append("| # | Check | Result | Detail |")
	lines.append("|---|---|---|---|")
	for i, c in enumerate(ctx.checks, 1):
		status = "SKIP" if c.skipped else ("PASS" if c.passed else "FAIL")
		lines.append(f"| {i} | {c.name} | {status} | {c.detail} |")
	lines.append("")

	content = "\n".join(lines)
	try:
		import os

		abspath = report_path
		if not os.path.isabs(abspath):
			abspath = (
				frappe.get_site_path("..", "..", report_path)
				if report_path.startswith("sites/")
				else frappe.get_site_path(report_path)
			)
		os.makedirs(os.path.dirname(abspath), exist_ok=True)
		# nosemgrep: frappe-security-file-traversal -- operator-run validation script, report path is the operator's own argument, not whitelisted
		with open(abspath, "w", encoding="utf-8") as fh:
			fh.write(content)
		print(f"\nReport written: {abspath}")
	except Exception as e:
		print(f"\nCould not write report to {report_path}: {e}")
		print(content)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run(cleanup: bool = True, report_path: str | None = None) -> dict:
	"""Run the full Phase 4c real-data accounting validation harness.

	Args:
	    cleanup: when True (default), cancel + delete every document created.
	    report_path: Markdown report destination. Default
	        ``sites/b2b_accounting_validation_report.md``.

	Returns:
	    {"passed": int, "failed": int, "skipped": int, "skipped_checks": list,
	     "checks": list, "report_path": str}

	    ``skipped`` counts assertions that did NOT run because this environment
	    could not host them (no courier, no second cash account, no stock...).
	    They are never folded into ``passed``.
	"""
	if isinstance(cleanup, str):
		cleanup = cleanup.strip().lower() not in {"0", "false", "no"}
	report_path = report_path or "sites/b2b_accounting_validation_report.md"

	# Keep side-effecting integrations inert for the duration of the run.
	try:
		frappe.flags.in_test = True
	except Exception:
		pass
	try:
		frappe.flags.ignore_woo_outbound = True
	except Exception:
		pass

	ctx = RunContext()
	baseline_diff_ok = True
	diff_detail = ""

	print("\n" + "=" * 90)
	print("PHASE 4c — B2B ACCOUNTING VALIDATION HARNESS")
	print("=" * 90)

	try:
		company = frappe.defaults.get_global_default("company") or frappe.db.get_single_value(
			"Global Defaults", "default_company"
		)
		pos_profile = _pick_pos_profile()
		items = _pick_sellable_items(pos_profile, count=2)
		_ensure_item_prices(ctx, items)
		_ensure_stock(ctx, items, pos_profile)
		territory = _ensure_territory(company)
		group = _ensure_customer_group()
		customer_std = _ensure_customer(ctx, "STD", territory, group)
		customer_b2b = _ensure_customer(ctx, "B2B", territory, group)
		party_type, party = _pick_courier_party(pos_profile)
		frappe.db.commit()

		env = {
			"company": company,
			"pos_profile": pos_profile,
			"items": items,
			"territory": territory,
			"customer_std": customer_std,
			"customer_b2b": customer_b2b,
			"party_type": party_type,
			"party": party,
		}

		print(f"\nEnvironment: company={company} pos_profile={pos_profile} items={items}")
		print(f"             territory={territory} courier={party_type}/{party}")
		# WHY: this check only ever fired when a courier was NOT available, and
		# recorded passed=True — a check literally named "courier available"
		# scoring a PASS precisely when there was none. Record the real answer in
		# both directions, and make the absent case a visible SKIP.
		_courier_check = (
			"Environment: profile-matched courier available (settlement checks skipped if absent)"
		)
		if party_type:
			ctx.record(_courier_check, True, f"{party_type}/{party}")
		else:
			ctx.skip(
				_courier_check,
				"no profile-matched Employee/Supplier — every settlement-path assertion "
				"below is SKIPPED, not passed",
			)

		# PART A — golden baseline (Standard cycle)
		print("\n--- PART A: golden baseline (Standard cycle) ---")
		ctx.baseline = _run_standard_cases(ctx, env, "baseline")
		frappe.db.commit()

		# PART B — per purpose
		print("\n--- PART B: per order purpose ---")
		for spec in PURPOSE_MATRIX:
			_run_purpose_case(ctx, env, spec)
		frappe.db.commit()

		# PART C — regression (Standard cycle again, must match PART A)
		print("\n--- PART C: regression (Standard cycle reproduced) ---")
		ctx.regression = _run_standard_cases(ctx, env, "regression")
		frappe.db.commit()

		# PART D — ship from factory (after PART C so it cannot disturb the golden diff)
		print("\n--- PART D: ship from factory (B2B Supply, typed delivery income) ---")
		_run_factory_case(ctx, env)
		frappe.db.commit()

		# PART E — Factory Desk (after PART D; never touches the golden diff)
		print("\n--- PART E: Factory Desk (desk order, factory stock, regular cash) ---")
		_run_factory_desk_case(ctx, env)
		frappe.db.commit()

		# Compare baseline vs regression structurally.
		print("\n--- Comparing golden baseline (A) vs regression (C) ---")
		diff_lines: list[str] = []
		for case_key in sorted(set(ctx.baseline) | set(ctx.regression)):
			base_cap = ctx.baseline.get(case_key)
			reg_cap = ctx.regression.get(case_key)
			if not base_cap or not reg_cap:
				baseline_diff_ok = False
				diff_lines.append(
					f"[{case_key}] missing capture (baseline={bool(base_cap)} regression={bool(reg_cap)})"
				)
				continue
			b_cmp = _comparable(base_cap)
			r_cmp = _comparable(reg_cap)
			identical = b_cmp == r_cmp
			if not identical:
				baseline_diff_ok = False
				diff_lines.append(f"[{case_key}] DIVERGED")
				diff_lines.append(f"  baseline:   {json.dumps(b_cmp, sort_keys=True)}")
				diff_lines.append(f"  regression: {json.dumps(r_cmp, sort_keys=True)}")
			check_name = f"Regression: Standard '{case_key}' accounting identical to baseline"
			if case_key in COURIER_DEPENDENT_GOLDEN_CASES and not party_type:
				# WHY: with no courier the settlement leg is absent from BOTH
				# captures, so this compared two identically-degraded snapshots
				# and passed — a green golden diff over a flow that never ran.
				ctx.skip(
					check_name,
					f"no profile-matched courier: PART A and PART C both skipped the "
					f"settlement leg, so this diff compares two identically-degraded "
					f"captures (raw diff: {'identical' if identical else 'DIVERGED'})",
				)
			else:
				ctx.record(
					check_name,
					identical,
					"identical" if identical else "DIVERGED — see report",
				)
		diff_detail = "\n".join(diff_lines)

	except Exception as e:
		ctx.record("Harness top-level execution", False, f"fatal: {e}")
		print(traceback.format_exc())
	finally:
		if cleanup:
			try:
				_cleanup(ctx)
			except Exception as e:
				# WHY: a swallowed cleanup leaves this run's submitted fixtures
				# live in the ledger while the summary still reports its counts.
				# The report is emitted after this block, so record it as a real
				# failure rather than only printing it.
				ctx.record("cleanup.completed", False, f"{type(e).__name__}: {e}")
				print(traceback.format_exc())
		else:
			print("\nCleanup skipped (cleanup=False). Created documents retained.")

	_emit_report(ctx, report_path, baseline_diff_ok, diff_detail)

	print("\n" + "=" * 90)
	print(
		f"SUMMARY: passed={ctx.passed} failed={ctx.failed} skipped={ctx.skipped} "
		f"baseline_regression={'PASS' if baseline_diff_ok else 'FAIL'}"
	)
	print("=" * 90 + "\n")

	# ``skipped`` is returned so a caller can tell "nothing was proven here" from
	# "everything passed" — the two used to be indistinguishable.
	return {
		"passed": ctx.passed,
		"failed": ctx.failed,
		"skipped": ctx.skipped,
		"skipped_checks": ctx.summary_skipped(),
		"checks": ctx.summary_checks(),
		"report_path": report_path,
	}
