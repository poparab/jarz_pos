"""Owner loans (feature owner-loans): money the owner pays from his own pocket.

Pure mocks: ``frappe`` is replaced in every module under test, so nothing here
touches a site. What is pinned, and why each matters:

* The recorder gate. Only the people listed on Jarz POS Settings (and
  Administrator) may record, see or settle owner loans. A System Manager / JARZ
  Manager who is not listed is refused on EVERY entry point, before anything is
  read or posted, and a lookup error refuses too (fail closed).
* The money rules: a repayment and a move can never take a term below zero, and
  the balance is read under a LOCK before it is checked (two simultaneous
  repayments must not both see the whole balance).
* Cancelling is limited to repayments, deposits and moves, and never leaves a
  term below zero; purchases and expenses are reversed from their own screens.
* The purchase flow: an owner-paid purchase is submitted UNPAID and then settled
  by a Journal Entry that references the invoice, in the same request; paying a
  credit purchase by owner posts a Journal Entry instead of a Payment Entry.
* ``create_expense`` / monthly expenses accept the owner-loan ledgers for a
  recorder only, and only a recorder is even offered them.
* The statement classifies every row (purchase / supplier payment / expense /
  repayment / deposit / move / other) and marks only the cancellable kinds.

The last class is the one real-database test (the accounting itself: the invoice
ends Paid with outstanding 0). It runs only when ``JARZ_REAL_DB_TESTS=1``, on a
migrated site, and rolls back.
"""

import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from jarz_pos.api import expenses
from jarz_pos.api import monthly_expenses as monthly
from jarz_pos.api import owner_loans as api
from jarz_pos.api import purchase as pu
from jarz_pos.services import owner_loans as svc

COMPANY = "Jarz"
SHORT = "Owner Loan - Short Term - J"
LONG = "Owner Loan - Long Term - J"
CASH = "Cash - J"
ABDEL = "abdel@example.com"
REEM = "reem@example.com"
MANAGER = "manager@example.com"  # JARZ Manager and System Manager, NOT a recorder
RECORDERS = (ABDEL, REEM)


class _Refused(Exception):
	def __init__(self, msg, exc=None):
		super().__init__(str(msg))
		self.exc = exc


def _throw(msg, exc=None, *args, **kwargs):
	raise _Refused(msg, exc)


class _PermissionError(Exception):
	pass


class _DoesNotExist(Exception):
	pass


class FakeLedger:
	"""A tiny stand-in for the database under the owner-loan accounts.

	``balances`` is what the company owes per account (credit - debit). Every
	locking statement is logged in ``log`` so a test can assert the lock came
	BEFORE the balance decision.
	"""

	def __init__(self, short=0.0, long=0.0):
		self.balances = {SHORT: short, LONG: long}
		self.log = []
		self.gl_rows = []
		self.gl_total = 0

	def sql(self, query, params=None, as_dict=False):
		text = " ".join(str(query).split())
		if "FROM `tabAccount`" in text and "FOR UPDATE" in text:
			self.log.append(("lock", params[0]))
			return [[params[0]]]
		if "SUM(credit)" in text:
			account = params[0]
			self.log.append(("read", account, "FOR UPDATE" in text))
			return [[self.balances.get(account, 0.0)]]
		if "COUNT(*)" in text:
			self.log.append(("count", params))
			return [[self.gl_total or len(self.gl_rows)]]
		if "SELECT posting_date" in text:
			self.log.append(("page", params))
			return list(self.gl_rows)
		raise AssertionError(f"unexpected SQL: {text}")


def _mock_frappe(user, roles=(), recorders=RECORDERS, ledger=None, settings=None):
	mock = MagicMock()
	mock.session.user = user
	mock.throw.side_effect = _throw
	mock.PermissionError = _PermissionError
	mock.DoesNotExistError = _DoesNotExist
	mock.get_roles.return_value = list(roles)
	mock.generate_hash.return_value = "abc123"
	values = {
		"owner_loan_short_term_account": SHORT,
		"owner_loan_long_term_account": LONG,
		"owner_loan_lender_name": "Abdelrahman",
		"owner_loan_lender_name_ar": "عبدالرحمن",
		"owner_loan_lender_user": ABDEL,
	}
	values.update(settings or {})
	mock.db.get_single_value.side_effect = lambda doctype, field, *a, **k: values.get(field)
	mock.get_all.side_effect = (
		lambda doctype, *a, **k: list(recorders) if doctype == svc.RECORDER_TABLE else []
	)
	if ledger is not None:
		mock.db.sql.side_effect = ledger.sql
	return mock


def _patch_frappe(stack, mock):
	"""Install *mock* as ``frappe`` in every module that decides something here."""
	for module in (svc, api, pu, expenses, monthly):
		stack.enter_context(patch.object(module, "frappe", mock))


# ---------------------------------------------------------------------------
# The recorder gate
# ---------------------------------------------------------------------------


class TestRecorderGate(unittest.TestCase):
	def _is(self, user, recorders=RECORDERS, roles=()):
		mock = _mock_frappe(user, roles=roles, recorders=recorders)
		with patch.object(svc, "frappe", mock):
			return svc.is_recorder()

	def test_a_listed_user_is_a_recorder(self):
		self.assertTrue(self._is(ABDEL))
		self.assertTrue(self._is(REEM))

	def test_the_match_ignores_case(self):
		self.assertTrue(self._is("Abdel@Example.com"))

	def test_administrator_is_a_recorder_without_any_lookup(self):
		mock = _mock_frappe("Administrator", recorders=())
		with patch.object(svc, "frappe", mock):
			self.assertTrue(svc.is_recorder())
		mock.get_all.assert_not_called()

	def test_a_system_manager_and_jarz_manager_who_is_not_listed_is_not(self):
		self.assertFalse(self._is(MANAGER, roles=("System Manager", "JARZ Manager", "Accounts Manager")))

	def test_guest_and_empty_are_not(self):
		self.assertFalse(self._is("Guest"))
		self.assertFalse(self._is(""))

	def test_an_empty_list_means_nobody_but_administrator(self):
		self.assertFalse(self._is(ABDEL, recorders=()))

	def test_a_lookup_error_refuses_instead_of_letting_the_user_through(self):
		mock = _mock_frappe(ABDEL)
		mock.get_all.side_effect = RuntimeError("db down")
		with patch.object(svc, "frappe", mock), self.assertRaises(RuntimeError):
			svc.is_recorder()

	def test_require_recorder_refuses_with_a_permission_error(self):
		mock = _mock_frappe(MANAGER, roles=("System Manager", "JARZ Manager"))
		with patch.object(svc, "frappe", mock), self.assertRaises(_Refused) as ctx:
			svc.require_recorder()
		self.assertIs(ctx.exception.exc, _PermissionError)


class TestOptionStrings(unittest.TestCase):
	def _term(self, option):
		with patch.object(svc, "frappe", _mock_frappe(ABDEL)):
			return svc.term_from_option(option)

	def test_the_two_spellings(self):
		self.assertEqual(self._term("owner_loan:short"), "short")
		self.assertEqual(self._term("owner_loan:long"), "long")
		self.assertEqual(self._term(" Owner_Loan:LONG "), "long")

	def test_every_other_option_is_not_an_owner_loan(self):
		for option in (None, "", "cash", "instapay", "Nasr City", "custody:EMP-1", "pos_profile"):
			self.assertIsNone(self._term(option), option)

	def test_a_lookalike_is_refused_not_read_as_a_pos_profile(self):
		with self.assertRaises(_Refused):
			self._term("owner_loan:medium")


# ---------------------------------------------------------------------------
# API: every entry point refuses a non-recorder
# ---------------------------------------------------------------------------


class _ApiCase(unittest.TestCase):
	"""Run an endpoint as *user* against a fake ledger, recording what gets posted."""

	def call(
		self,
		fn,
		*args,
		user=ABDEL,
		roles=(),
		ledger=None,
		sources=None,
		existing=None,
		**kwargs,
	):
		ledger = ledger if ledger is not None else FakeLedger(short=500.0, long=300.0)
		self.ledger = ledger
		self.posted = []
		mock = _mock_frappe(user, roles=roles, ledger=ledger)
		mock.db.get_value.side_effect = self._get_value

		def post(company, kind, rows, human, posting_date=None, key=None):
			self.posted.append({"company": company, "kind": kind, "rows": rows, "human": human, "key": key})
			return SimpleNamespace(name=f"ACC-JV-{len(self.posted)}")

		if sources is None:
			sources = [
				{
					"id": CASH,
					"account": CASH,
					"label": "Cash",
					"label_en": "Cash",
					"label_ar": "كاش",
					"category": "cash",
					"balance": 10.0,
				},
				{
					"id": "Bank - J",
					"account": "Bank - J",
					"label": "Bank",
					"label_en": "Bank",
					"label_ar": "بنك",
					"category": "bank",
					"balance": 0.0,
				},
				{
					"id": SHORT,
					"account": SHORT,
					"label": "short",
					"label_en": "s",
					"label_ar": "s",
					"category": "owner_loan",
					"balance": 500.0,
				},
			]
		with ExitStack() as stack:
			_patch_frappe(stack, mock)
			stack.enter_context(patch.object(api._expenses, "_default_company", return_value=COMPANY))
			stack.enter_context(
				patch.object(api._expenses, "payment_sources_for_caller", return_value=(sources, None))
			)
			stack.enter_context(patch.object(svc, "post_journal_entry", side_effect=post))
			stack.enter_context(patch.object(svc, "tag_key", return_value=("repayment:abc", existing)))
			stack.enter_context(patch.object(api, "statement_rows", return_value=([], 0)))
			return fn(*args, **kwargs)

	@staticmethod
	def _get_value(doctype, name=None, fieldname=None, *a, **k):
		if doctype == "Account":
			return {"company": COMPANY, "is_group": 0}
		return None


class TestEveryEntryPointRefusesANonRecorder(_ApiCase):
	"""A System Manager / JARZ Manager who is not on the list gets nothing, anywhere."""

	ROLES = ("System Manager", "JARZ Manager", "Accounts Manager")

	def _refused(self, fn, *args, **kwargs):
		with self.assertRaises(_Refused) as ctx:
			self.call(fn, *args, user=MANAGER, roles=self.ROLES, **kwargs)
		self.assertIs(ctx.exception.exc, _PermissionError)
		self.assertEqual(self.posted, [], "nothing may be posted for a non-recorder")
		self.assertEqual(
			[entry for entry in self.ledger.log if entry[0] in ("lock", "read", "page")],
			[],
			"nothing may even be read for a non-recorder",
		)

	def test_statement(self):
		self._refused(api.get_owner_loan_statement)

	def test_repay(self):
		self._refused(api.repay_owner_loan, 10, "short", CASH)

	def test_deposit(self):
		self._refused(api.record_owner_deposit, 10, "short", CASH)

	def test_move(self):
		self._refused(api.move_owner_loan, 10, "short")

	def test_cancel(self):
		self._refused(api.cancel_owner_loan_entry, "ACC-JV-1", "mistake")

	def test_overview_tells_a_non_recorder_nothing_but_that_they_cannot(self):
		result = self.call(api.get_owner_loan_overview, user=MANAGER, roles=self.ROLES)
		self.assertEqual(result, {"success": True, "can_record": False})
		self.assertEqual(self.ledger.log, [])


# ---------------------------------------------------------------------------
# API: overview
# ---------------------------------------------------------------------------


class TestOverview(_ApiCase):
	def test_a_recorder_gets_balances_options_and_cash_sources_without_the_loan_accounts(self):
		sources = [
			{"id": CASH, "account": CASH, "label": "Cash", "category": "cash", "balance": 10.0},
			{
				"id": "Custody - Ali - J",
				"account": "Custody - Ali - J",
				"label": "c",
				"category": "custody",
				"balance": 5.0,
			},
			{"id": SHORT, "account": SHORT, "label": "s", "category": "owner_loan", "balance": 500.0},
			{"id": LONG, "account": LONG, "label": "l", "category": "owner_loan", "balance": 300.0},
		]
		result = self.call(
			api.get_owner_loan_overview, ledger=FakeLedger(short=500.0, long=300.0), sources=sources
		)
		self.assertTrue(result["success"] and result["can_record"])
		self.assertEqual(
			(result["company"], result["lender_name_en"], result["lender_name_ar"]),
			(COMPANY, "Abdelrahman", "عبدالرحمن"),
		)
		self.assertEqual(result["short_term"], {"account": SHORT, "balance": 500.0})
		self.assertEqual(result["long_term"], {"account": LONG, "balance": 300.0})
		self.assertEqual(result["total"], 800.0)
		self.assertEqual(
			[o["value"] for o in result["payment_options"]], ["owner_loan:short", "owner_loan:long"]
		)
		first = result["payment_options"][0]
		self.assertEqual((first["term"], first["account"], first["balance"]), ("short", SHORT, 500.0))
		self.assertIn("label_en", first)
		self.assertIn("label_ar", first)
		self.assertEqual([s["account"] for s in result["cash_sources"]], [CASH, "Custody - Ali - J"])
		self.assertEqual(result["recent"], [])


# ---------------------------------------------------------------------------
# API: repay / deposit / move
# ---------------------------------------------------------------------------


class TestRepay(_ApiCase):
	def test_repay_posts_dr_loan_cr_cash_and_returns_the_new_balances(self):
		result = self.call(api.repay_owner_loan, 200, "short", CASH, remarks="from the safe")
		(post,) = self.posted
		self.assertEqual(post["kind"], svc.KIND_REPAYMENT)
		self.assertEqual(
			post["rows"],
			[
				{"account": SHORT, "debit_in_account_currency": 200.0, "credit_in_account_currency": 0},
				{"account": CASH, "debit_in_account_currency": 0, "credit_in_account_currency": 200.0},
			],
		)
		self.assertIn("from the safe", post["human"])
		self.assertTrue(result["success"])
		self.assertEqual(result["journal_entry"], "ACC-JV-1")
		self.assertIn("short_term_balance", result)
		self.assertIn("long_term_balance", result)

	def test_the_balance_is_read_under_a_lock_before_it_is_decided_on(self):
		self.call(api.repay_owner_loan, 200, "short", CASH)
		decision = [e for e in self.ledger.log if e[0] in ("lock", "read") and e[1] == SHORT]
		self.assertEqual(decision[0], ("lock", SHORT))
		self.assertEqual(decision[1], ("read", SHORT, True), "must be a LOCKING read, not a snapshot read")

	def test_repaying_more_than_the_term_owes_is_refused_and_posts_nothing(self):
		with self.assertRaises(_Refused) as ctx:
			self.call(api.repay_owner_loan, 500.01, "short", CASH)
		self.assertIn("500.00", str(ctx.exception))
		self.assertEqual(self.posted, [])

	def test_repaying_exactly_the_balance_is_fine(self):
		self.call(api.repay_owner_loan, 500, "short", CASH)
		self.assertEqual(len(self.posted), 1)

	def test_the_other_term_has_its_own_balance(self):
		with self.assertRaises(_Refused):
			self.call(api.repay_owner_loan, 400, "long", CASH)  # long owes only 300
		self.assertEqual(self.posted, [])

	def test_the_account_must_be_one_of_the_cash_sources(self):
		with self.assertRaises(_Refused) as ctx:
			self.call(api.repay_owner_loan, 10, "short", "Sales - J")
		self.assertIs(ctx.exception.exc, _PermissionError)
		self.assertEqual(self.posted, [])

	def test_an_owner_loan_account_is_not_a_cash_source(self):
		with self.assertRaises(_Refused):
			self.call(api.repay_owner_loan, 10, "short", SHORT)
		self.assertEqual(self.posted, [])

	def test_bad_amount_and_bad_term(self):
		for amount in (0, -5, "abc", None):
			with self.assertRaises(_Refused):
				self.call(api.repay_owner_loan, amount, "short", CASH)
		with self.assertRaises(_Refused):
			self.call(api.repay_owner_loan, 10, "medium", CASH)
		self.assertEqual(self.posted, [])

	def test_a_retry_with_the_same_key_returns_the_first_entry_and_posts_nothing(self):
		result = self.call(
			api.repay_owner_loan, 200, "short", CASH, idempotency_key="k1", existing="ACC-JV-9"
		)
		self.assertEqual(result["journal_entry"], "ACC-JV-9")
		self.assertEqual(self.posted, [])

	def test_a_retry_is_answered_even_though_the_balance_is_now_too_small(self):
		# the first call already took the money: the retry must return it, not refuse
		result = self.call(
			api.repay_owner_loan,
			500,
			"short",
			CASH,
			idempotency_key="k1",
			existing="ACC-JV-9",
			ledger=FakeLedger(short=0.0, long=0.0),
		)
		self.assertEqual(result["journal_entry"], "ACC-JV-9")

	def test_a_future_date_is_refused(self):
		with patch.object(svc, "today", return_value="2026-12-05"), self.assertRaises(_Refused):
			self.call(api.repay_owner_loan, 10, "short", CASH, posting_date="2026-12-06")
		self.assertEqual(self.posted, [])


class TestDeposit(_ApiCase):
	def test_deposit_posts_dr_cash_cr_loan(self):
		result = self.call(api.record_owner_deposit, 250, "long", CASH)
		(post,) = self.posted
		self.assertEqual(post["kind"], svc.KIND_DEPOSIT)
		self.assertEqual(
			post["rows"],
			[
				{"account": CASH, "debit_in_account_currency": 250.0, "credit_in_account_currency": 0},
				{"account": LONG, "debit_in_account_currency": 0, "credit_in_account_currency": 250.0},
			],
		)
		self.assertEqual(result["journal_entry"], "ACC-JV-1")

	def test_a_deposit_needs_no_existing_balance(self):
		self.call(api.record_owner_deposit, 250, "short", CASH, ledger=FakeLedger(short=0.0, long=0.0))
		self.assertEqual(len(self.posted), 1)

	def test_the_receiving_account_must_be_a_cash_source(self):
		with self.assertRaises(_Refused):
			self.call(api.record_owner_deposit, 10, "short", "Sales - J")
		self.assertEqual(self.posted, [])


class TestMove(_ApiCase):
	def test_move_posts_dr_from_cr_to(self):
		self.call(api.move_owner_loan, 100, "short")
		(post,) = self.posted
		self.assertEqual(post["kind"], svc.KIND_MOVE)
		self.assertEqual(
			post["rows"],
			[
				{"account": SHORT, "debit_in_account_currency": 100.0, "credit_in_account_currency": 0},
				{"account": LONG, "debit_in_account_currency": 0, "credit_in_account_currency": 100.0},
			],
		)

	def test_long_to_short(self):
		self.call(api.move_owner_loan, 100, "long")
		self.assertEqual(self.posted[0]["rows"][0]["account"], LONG)

	def test_moving_more_than_the_from_term_owes_is_refused(self):
		with self.assertRaises(_Refused):
			self.call(api.move_owner_loan, 300.01, "long")
		self.assertEqual(self.posted, [])
		with self.assertRaises(_Refused):
			self.call(api.move_owner_loan, 500.01, "short")
		self.assertEqual(self.posted, [])

	def test_moving_the_whole_balance_is_fine(self):
		self.call(api.move_owner_loan, 300, "long")
		self.assertEqual(len(self.posted), 1)

	def test_both_terms_are_locked_in_a_fixed_order_before_the_decision(self):
		self.call(api.move_owner_loan, 100, "short")
		locks = [e[1] for e in self.ledger.log if e[0] == "lock"]
		self.assertEqual(locks, sorted(locks))
		self.assertEqual(set(locks), {SHORT, LONG})
		self.call(api.move_owner_loan, 100, "long")
		self.assertEqual([e[1] for e in self.ledger.log if e[0] == "lock"], sorted(locks))


# ---------------------------------------------------------------------------
# API: cancel
# ---------------------------------------------------------------------------


class _FakeJE:
	def __init__(self, name, kind, accounts, docstatus=1):
		self.name = name
		self.docstatus = docstatus
		self.company = COMPANY
		self._kind = kind
		self.accounts = [
			{"account": a, "debit_in_account_currency": d, "credit_in_account_currency": c}
			for a, d, c in accounts
		]
		self.flags = SimpleNamespace(ignore_permissions=False)
		self.cancel = MagicMock()
		self.add_comment = MagicMock()

	def get(self, key, default=None):
		if key == svc.KIND_FIELD:
			return self._kind
		if key == "accounts":
			return [SimpleNamespace(get=row.get, **row) for row in self.accounts]
		return default


class TestCancel(_ApiCase):
	def _cancel(self, je, reason="mistake", ledger=None, **kwargs):
		ledger = ledger if ledger is not None else FakeLedger(short=500.0, long=300.0)
		self.ledger = ledger
		mock = _mock_frappe(ABDEL, ledger=ledger)
		mock.db.exists.return_value = True
		mock.get_doc.return_value = je
		with ExitStack() as stack:
			_patch_frappe(stack, mock)
			stack.enter_context(patch.object(api._expenses, "_default_company", return_value=COMPANY))
			stack.enter_context(patch.object(svc, "_kind_field_exists", return_value=True))
			return api.cancel_owner_loan_entry(je.name, reason, **kwargs)

	def test_a_repayment_can_be_cancelled_and_the_reason_is_kept(self):
		je = _FakeJE("ACC-JV-1", svc.KIND_REPAYMENT, [(SHORT, 100, 0), (CASH, 0, 100)])
		result = self._cancel(je, "wrong account")
		je.cancel.assert_called_once()
		self.assertIn("wrong account", je.add_comment.call_args.args[1])
		self.assertTrue(result["success"])

	def test_a_move_can_be_cancelled_when_the_to_term_still_covers_it(self):
		je = _FakeJE("ACC-JV-2", svc.KIND_MOVE, [(SHORT, 100, 0), (LONG, 0, 100)])
		self._cancel(je)
		je.cancel.assert_called_once()

	def test_a_purchase_is_refused(self):
		je = _FakeJE("ACC-JV-3", svc.KIND_PURCHASE, [("Creditors - J", 100, 0), (SHORT, 0, 100)])
		with self.assertRaises(_Refused) as ctx:
			self._cancel(je)
		self.assertIn("own screen", str(ctx.exception))
		je.cancel.assert_not_called()

	def test_a_supplier_payment_is_refused(self):
		je = _FakeJE("ACC-JV-4", svc.KIND_SUPPLIER_PAYMENT, [("Creditors - J", 30, 0), (LONG, 0, 30)])
		with self.assertRaises(_Refused):
			self._cancel(je)
		je.cancel.assert_not_called()

	def test_an_expense_entry_is_refused(self):
		# an expense JE carries no owner-loan kind at all
		je = _FakeJE("ACC-JV-5", None, [("Rent - J", 75, 0), (LONG, 0, 75)])
		with self.assertRaises(_Refused):
			self._cancel(je)
		je.cancel.assert_not_called()

	def test_a_deposit_whose_cancel_would_leave_the_term_negative_is_refused(self):
		je = _FakeJE("ACC-JV-6", svc.KIND_DEPOSIT, [(CASH, 400, 0), (SHORT, 0, 400)])
		with self.assertRaises(_Refused) as ctx:
			self._cancel(je, ledger=FakeLedger(short=100.0, long=0.0))  # 100 left of the 400
		self.assertIn("below zero", str(ctx.exception))
		je.cancel.assert_not_called()

	def test_a_deposit_can_be_cancelled_while_the_balance_covers_it(self):
		je = _FakeJE("ACC-JV-7", svc.KIND_DEPOSIT, [(CASH, 400, 0), (SHORT, 0, 400)])
		self._cancel(je, ledger=FakeLedger(short=400.0, long=0.0))
		je.cancel.assert_called_once()

	def test_a_move_whose_to_term_has_been_spent_is_refused(self):
		je = _FakeJE("ACC-JV-8", svc.KIND_MOVE, [(SHORT, 100, 0), (LONG, 0, 100)])
		with self.assertRaises(_Refused):
			self._cancel(je, ledger=FakeLedger(short=900.0, long=40.0))
		je.cancel.assert_not_called()

	def test_the_balance_is_checked_under_a_lock(self):
		je = _FakeJE("ACC-JV-9", svc.KIND_DEPOSIT, [(CASH, 400, 0), (SHORT, 0, 400)])
		self._cancel(je, ledger=FakeLedger(short=900.0, long=0.0))
		self.assertEqual(self.ledger.log[:2], [("lock", SHORT), ("read", SHORT, True)])

	def test_a_reason_is_required(self):
		je = _FakeJE("ACC-JV-10", svc.KIND_REPAYMENT, [(SHORT, 100, 0), (CASH, 0, 100)])
		with self.assertRaises(_Refused):
			self._cancel(je, "  ")
		je.cancel.assert_not_called()

	def test_a_draft_or_already_cancelled_entry_is_refused(self):
		je = _FakeJE("ACC-JV-11", svc.KIND_REPAYMENT, [(SHORT, 100, 0), (CASH, 0, 100)], docstatus=2)
		with self.assertRaises(_Refused):
			self._cancel(je)
		je.cancel.assert_not_called()


# ---------------------------------------------------------------------------
# API: the statement
# ---------------------------------------------------------------------------


class TestStatement(unittest.TestCase):
	def _rows(self, gl, kinds=None, expense_jes=(), parties=(), term=None, total=0, **kwargs):
		ledger = FakeLedger()
		ledger.gl_rows = gl
		ledger.gl_total = total
		mock = _mock_frappe(ABDEL, ledger=ledger)
		kinds = kinds or {}

		def get_all(doctype, *a, **k):
			if doctype == svc.RECORDER_TABLE:
				return list(RECORDERS)
			if doctype == "Journal Entry":
				return [{"name": name, svc.KIND_FIELD: kind} for name, kind in kinds.items()]
			if doctype == "Jarz Expense Request":
				return list(expense_jes)
			if doctype == "Journal Entry Account":
				return list(parties)
			return []

		mock.get_all.side_effect = get_all
		mock.db.get_value.side_effect = (
			lambda doctype, name=None, *a, **k: "Milkana" if doctype == "Supplier" else None
		)
		self.ledger = ledger
		with ExitStack() as stack:
			_patch_frappe(stack, mock)
			stack.enter_context(patch.object(svc, "_kind_field_exists", return_value=True))
			stack.enter_context(
				patch.object(
					api._expenses,
					"_account_label_map",
					side_effect=lambda accounts: {a: {"label_en": f"label of {a}"} for a in accounts},
				)
			)
			return api.get_owner_loan_statement(term=term, **kwargs)

	@staticmethod
	def _gl(voucher, account, debit=0.0, credit=0.0, vtype="Journal Entry", remarks="", against=CASH):
		return {
			"posting_date": "2026-12-05",
			"voucher_type": vtype,
			"voucher_no": voucher,
			"account": account,
			"debit": debit,
			"credit": credit,
			"remarks": remarks,
			"against": against,
		}

	def test_every_kind_is_classified_and_only_three_can_be_cancelled(self):
		gl = [
			self._gl("JV-P", SHORT, credit=100, against="Creditors - J"),
			self._gl("JV-S", LONG, credit=30, against="Creditors - J"),
			self._gl("JV-E", LONG, credit=75, against="Rent - J"),
			self._gl("JV-R", SHORT, debit=400),
			self._gl("JV-D", SHORT, credit=1000),
			self._gl("JV-M", LONG, credit=100, against=SHORT),
			self._gl("JV-O", SHORT, credit=5, against="Other - J"),
			self._gl("PE-1", SHORT, debit=1, vtype="Payment Entry"),
		]
		kinds = {
			"JV-P": "Purchase",
			"JV-S": "Supplier Payment",
			"JV-R": "Repayment",
			"JV-D": "Deposit",
			"JV-M": "Move",
			"JV-E": "",
			"JV-O": "",
		}
		result = self._rows(gl, kinds, expense_jes=["JV-E"])
		by_voucher = {r["voucher_no"]: r for r in result["rows"]}
		self.assertEqual(
			{v: r["kind"] for v, r in by_voucher.items()},
			{
				"JV-P": "purchase",
				"JV-S": "supplier_payment",
				"JV-E": "expense",
				"JV-R": "repayment",
				"JV-D": "deposit",
				"JV-M": "move",
				"JV-O": "other",
				"PE-1": "other",
			},
		)
		self.assertEqual(
			sorted(v for v, r in by_voucher.items() if r["can_cancel"]), ["JV-D", "JV-M", "JV-R"]
		)

	def test_borrowed_is_the_credit_and_repaid_is_the_debit_and_the_term_is_named(self):
		gl = [self._gl("JV-R", SHORT, debit=400), self._gl("JV-D", LONG, credit=250)]
		result = self._rows(gl, {"JV-R": "Repayment", "JV-D": "Deposit"})
		repay, deposit = result["rows"]
		self.assertEqual((repay["term"], repay["repaid"], repay["borrowed"]), ("short", 400.0, 0.0))
		self.assertEqual((deposit["term"], deposit["repaid"], deposit["borrowed"]), ("long", 0.0, 250.0))
		self.assertEqual(
			set(repay),
			{
				"posting_date",
				"voucher_type",
				"voucher_no",
				"term",
				"kind",
				"borrowed",
				"repaid",
				"remarks",
				"counterpart_label",
				"can_cancel",
			},
		)

	def test_a_purchase_row_names_the_supplier_and_the_invoice(self):
		gl = [self._gl("JV-P", SHORT, credit=100, against="Creditors - J")]
		parties = [{"parent": "JV-P", "party": "SUP-1", "reference_name": "PINV-1"}]
		result = self._rows(gl, {"JV-P": "Purchase"}, parties=parties)
		self.assertEqual(result["rows"][0]["counterpart_label"], "Milkana (PINV-1)")

	def test_the_counterpart_is_the_other_accounts_label(self):
		result = self._rows([self._gl("JV-R", SHORT, debit=400, against=CASH)], {"JV-R": "Repayment"})
		self.assertEqual(result["rows"][0]["counterpart_label"], f"label of {CASH}")

	def test_remarks_lose_the_tag_and_the_erpnext_note_prefix(self):
		gl = [
			self._gl(
				"JV-R",
				SHORT,
				debit=400,
				remarks="Note: Repayment to Abdelrahman [JARZ-JE:OWNER_LOAN:repayment:abc]",
			)
		]
		result = self._rows(gl, {"JV-R": "Repayment"})
		self.assertEqual(result["rows"][0]["remarks"], "Repayment to Abdelrahman")

	def test_the_term_filter_reads_only_that_terms_account(self):
		self._rows([], term="long")
		count_params = next(e for e in self.ledger.log if e[0] == "count")[1]
		self.assertEqual(count_params["accounts"], (LONG,))
		self._rows([])
		count_params = next(e for e in self.ledger.log if e[0] == "count")[1]
		self.assertEqual(set(count_params["accounts"]), {SHORT, LONG})

	def test_paging_is_passed_through_and_capped(self):
		self._rows([], start=20, limit=10000)
		page = next(e for e in self.ledger.log if e[0] == "page")[1]
		self.assertEqual((page["start"], page["limit"]), (20, api.MAX_PAGE))

	def test_a_bad_term_is_refused(self):
		with self.assertRaises(_Refused):
			self._rows([], term="medium")

	def test_total_count_covers_the_window_not_the_page(self):
		result = self._rows([self._gl("JV-R", SHORT, debit=1)], {"JV-R": "Repayment"}, total=77)
		self.assertEqual(result["total_count"], 77)
		self.assertEqual(len(result["rows"]), 1)


# ---------------------------------------------------------------------------
# Purchases
# ---------------------------------------------------------------------------


class _PurchaseInvoiceDoc:
	"""The doc ``frappe.new_doc`` returns, seeded the way this site hands it over: pre-set to paid."""

	def __init__(self):
		self.is_paid = 1
		self.mode_of_payment = "cash"
		self.cash_bank_account = None
		self.items = []
		self.taxes = []
		self.name = "ACC-PINV-0001"
		self.status = "Unpaid"
		self.outstanding_amount = 114.0
		self.company = COMPANY
		self.supplier = "SUP-1"
		self.credit_to = "Creditors - J"
		self.docstatus = 0
		self.events = []

	def get(self, fieldname, default=None):
		return getattr(self, fieldname, default)

	def append(self, table, row):
		entry = MagicMock(**row)
		entry.get = row.get
		getattr(self, table).append(entry)
		return entry

	def insert(self, *args, **kwargs):
		self.events.append("insert")

	def submit(self):
		self.events.append("submit")
		self.docstatus = 1

	def reload(self):
		self.events.append("reload")


class _PurchaseCase(unittest.TestCase):
	def setUp(self):
		self.doc = _PurchaseInvoiceDoc()
		self.mock = _mock_frappe(ABDEL, roles=["Purchase Manager"])
		self.mock.new_doc.return_value = self.doc
		self.mock.get_doc.return_value = self.doc
		self.mock.defaults.get_user_default.return_value = COMPANY
		self.mock.db.get_single_value.side_effect = lambda doctype, field, *a, **k: {
			"owner_loan_short_term_account": SHORT,
			"owner_loan_long_term_account": LONG,
		}.get(field, 0)
		self.mock.db.get_value.return_value = "Kg"
		self.mock.db.exists.return_value = False
		self.settle = MagicMock(side_effect=self._settle)
		self.settled = []
		stack = ExitStack()
		self.addCleanup(stack.close)
		stack.enter_context(patch.object(pu, "frappe", self.mock))
		stack.enter_context(patch.object(svc, "frappe", self.mock))
		stack.enter_context(patch.object(pu, "resolve_purchase_warehouse", return_value="Store - J"))
		stack.enter_context(patch.object(pu, "_get_default_cash_account", return_value=CASH))
		stack.enter_context(patch.object(pu, "_get_mop_account_account", return_value=None))
		stack.enter_context(patch.object(svc, "settle_purchase_invoice", self.settle))

	def _settle(self, pi, term, amount, posting_date=None, kind=svc.KIND_PURCHASE):
		# what the Journal Entry against the invoice does to it
		self.settled.append({"invoice": pi.name, "term": term, "amount": amount, "kind": kind})
		pi.outstanding_amount = round(pi.outstanding_amount - amount, 2)
		pi.status = "Paid" if pi.outstanding_amount <= 0 else "Partly Paid"
		pi.events.append("settled")
		return SimpleNamespace(name="ACC-JV-1")

	def _create(self, **kwargs):
		return pu.create_purchase_invoice(
			supplier="SUP-1",
			items=[{"item_code": "RM-Sugar", "qty": 1, "rate": 10, "item_tax_template": ""}],
			**kwargs,
		)


class TestPurchasePaidByOwner(_PurchaseCase):
	def test_the_invoice_is_submitted_unpaid_then_settled_by_a_journal_entry(self):
		result = self._create(is_paid=1, payment_option="owner_loan:short")
		self.assertEqual(self.doc.is_paid, 0, "no direct payment on the invoice")
		self.assertIsNone(self.doc.cash_bank_account)
		self.assertIsNone(self.doc.mode_of_payment)
		self.assertLess(self.doc.events.index("submit"), self.doc.events.index("settled"))
		self.assertEqual(
			self.settled,
			[{"invoice": "ACC-PINV-0001", "term": "short", "amount": 114.0, "kind": svc.KIND_PURCHASE}],
		)

	def test_the_invoice_ends_paid_with_nothing_outstanding_and_the_entry_is_returned(self):
		result = self._create(is_paid=1, payment_option="owner_loan:long")
		self.assertEqual(result["status"], "Paid")
		self.assertEqual(result["outstanding_amount"], 0.0)
		self.assertEqual(result["journal_entry"], "ACC-JV-1")
		self.assertIsNone(result["payment_entry"])
		self.assertEqual(self.settled[0]["term"], "long")

	def test_a_plain_purchase_still_reports_no_journal_entry(self):
		result = self._create(is_paid=1, payment_option="cash")
		self.assertIsNone(result["journal_entry"])
		self.assertEqual(self.doc.is_paid, 1)
		self.assertEqual(self.doc.cash_bank_account, CASH)
		self.settle.assert_not_called()

	def test_an_unpaid_purchase_ignores_the_option(self):
		result = self._create(is_paid=0, payment_option="owner_loan:short")
		self.assertIsNone(result["journal_entry"])
		self.settle.assert_not_called()

	def test_a_failing_journal_entry_fails_the_whole_call(self):
		self.settle.side_effect = RuntimeError("journal entry refused")
		with self.assertRaises(RuntimeError):
			self._create(is_paid=1, payment_option="owner_loan:short")

	def test_a_retry_with_the_same_key_returns_the_first_invoice_and_its_entry(self):
		self.mock.db.get_value.return_value = {
			"name": "ACC-PINV-0001",
			"status": "Paid",
			"outstanding_amount": 0.0,
		}
		with patch.object(svc, "journal_entry_for_invoice", return_value="ACC-JV-1"):
			result = self._create(is_paid=1, payment_option="owner_loan:short", idempotency_key="k")
		self.assertTrue(result["deduplicated"])
		self.assertEqual(result["journal_entry"], "ACC-JV-1")
		self.mock.new_doc.assert_not_called()
		self.settle.assert_not_called()

	def test_the_expected_total_refusal_still_comes_before_any_settlement(self):
		self.doc.grand_total = 114.0
		with self.assertRaises(_Refused):
			self._create(is_paid=1, payment_option="owner_loan:short", expected_total=500)
		self.settle.assert_not_called()


class TestPurchaseRefusesANonRecorder(_PurchaseCase):
	def setUp(self):
		super().setUp()
		self.mock.session.user = MANAGER
		self.mock.get_roles.return_value = ["Purchase Manager", "JARZ Manager", "System Manager"]

	def test_create_is_refused_before_anything_is_created(self):
		for option in ("owner_loan:short", "owner_loan:long"):
			with self.assertRaises(_Refused) as ctx:
				self._create(is_paid=1, payment_option=option)
			self.assertIs(ctx.exception.exc, _PermissionError)
		self.mock.new_doc.assert_not_called()
		self.settle.assert_not_called()

	def test_create_is_refused_even_when_not_marked_paid(self):
		with self.assertRaises(_Refused):
			self._create(is_paid=0, payment_option="owner_loan:short")
		self.mock.new_doc.assert_not_called()

	def test_pay_is_refused_before_the_invoice_is_read(self):
		with self.assertRaises(_Refused) as ctx:
			pu.pay_purchase_invoice("ACC-PINV-0001", payment_option="owner_loan:short", amount=10)
		self.assertIs(ctx.exception.exc, _PermissionError)
		self.mock.get_doc.assert_not_called()
		self.settle.assert_not_called()

	def test_a_plain_option_is_not_affected(self):
		self._create(is_paid=1, payment_option="cash")
		self.settle.assert_not_called()


class TestPayOutstandingByOwner(_PurchaseCase):
	def setUp(self):
		super().setUp()
		self.doc.docstatus = 1
		self.doc.outstanding_amount = 100.0

	def test_the_owner_pays_part_of_a_credit_purchase_with_a_journal_entry(self):
		result = pu.pay_purchase_invoice("ACC-PINV-0001", payment_option="owner_loan:long", amount=30)
		self.assertEqual(
			self.settled,
			[{"invoice": "ACC-PINV-0001", "term": "long", "amount": 30.0, "kind": svc.KIND_SUPPLIER_PAYMENT}],
		)
		self.assertIsNone(result["payment_entry"])
		self.assertEqual(result["journal_entry"], "ACC-JV-1")
		self.assertEqual((result["status"], result["outstanding_amount"]), ("Partly Paid", 70.0))

	def test_no_amount_pays_the_whole_outstanding(self):
		pu.pay_purchase_invoice("ACC-PINV-0001", payment_option="owner_loan:short")
		self.assertEqual(self.settled[0]["amount"], 100.0)

	def test_more_than_the_outstanding_is_refused(self):
		with self.assertRaises(_Refused):
			pu.pay_purchase_invoice("ACC-PINV-0001", payment_option="owner_loan:short", amount=100.01)
		self.settle.assert_not_called()

	def test_the_invoice_is_locked_before_its_outstanding_is_read(self):
		pu.pay_purchase_invoice("ACC-PINV-0001", payment_option="owner_loan:short", amount=10)
		call = self.mock.db.get_value.call_args_list[0]
		self.assertEqual(call.args[:3], ("Purchase Invoice", "ACC-PINV-0001", "name"))
		self.assertTrue(call.kwargs.get("for_update"))

	def test_a_payment_entry_is_never_made_for_it(self):
		with patch.dict(
			"sys.modules", {"erpnext.accounts.doctype.payment_entry.payment_entry": MagicMock()}
		) as _:
			pu.pay_purchase_invoice("ACC-PINV-0001", payment_option="owner_loan:short", amount=10)
		self.mock.new_doc.assert_not_called()

	def test_an_owner_option_can_never_fall_through_to_cash(self):
		with self.assertRaises(_Refused):
			pu._resolve_payment_account("owner_loan:short", COMPANY)


class TestSettlementEntry(unittest.TestCase):
	"""The Journal Entry itself: Dr the payable (referencing the invoice) / Cr the owner-loan account."""

	def _settle(self, term="short", amount=114.0, kind=svc.KIND_PURCHASE, user=ABDEL):
		mock = _mock_frappe(user)
		mock.db.get_value.side_effect = lambda doctype, name=None, field=None, *a, **k: (
			"Milkana" if doctype == "Supplier" else None
		)
		captured = {}

		def post(company, kind_, rows, human, posting_date=None, key=None):
			captured.update(company=company, kind=kind_, rows=rows, human=human, key=key)
			return SimpleNamespace(name="ACC-JV-1")

		pi = SimpleNamespace(name="PINV-1", company=COMPANY, supplier="SUP-1", credit_to="Creditors - J")
		with patch.object(svc, "frappe", mock), patch.object(svc, "post_journal_entry", side_effect=post):
			svc.settle_purchase_invoice(pi, term, amount, None, kind)
		return captured

	def test_the_entry_references_the_invoice_and_the_supplier(self):
		got = self._settle()
		debit, credit = got["rows"]
		self.assertEqual(debit["account"], "Creditors - J")
		self.assertEqual((debit["party_type"], debit["party"]), ("Supplier", "SUP-1"))
		self.assertEqual((debit["reference_type"], debit["reference_name"]), ("Purchase Invoice", "PINV-1"))
		self.assertEqual(
			(debit["debit_in_account_currency"], debit["credit_in_account_currency"]), (114.0, 0)
		)
		self.assertEqual(
			credit, {"account": SHORT, "debit_in_account_currency": 0, "credit_in_account_currency": 114.0}
		)
		self.assertEqual(got["kind"], svc.KIND_PURCHASE)
		self.assertEqual(got["company"], COMPANY)

	def test_the_remark_says_in_plain_words_who_paid(self):
		self.assertIn("paid by Abdelrahman from his own pocket", self._settle()["human"])
		self.assertIn("short-term", self._settle(term="short")["human"])
		self.assertIn("long-term", self._settle(term="long")["human"])

	def test_a_supplier_payment_is_stamped_as_one(self):
		self.assertEqual(self._settle(kind=svc.KIND_SUPPLIER_PAYMENT)["kind"], svc.KIND_SUPPLIER_PAYMENT)

	def test_the_long_term_account_is_credited_for_long(self):
		self.assertEqual(self._settle(term="long")["rows"][1]["account"], LONG)

	def test_a_non_recorder_cannot_reach_it_directly(self):
		with self.assertRaises(_Refused):
			self._settle(user=MANAGER)

	def test_zero_is_refused(self):
		with self.assertRaises(_Refused):
			self._settle(amount=0)


class TestPostJournalEntry(unittest.TestCase):
	def test_the_entry_carries_the_kind_and_a_tag_and_is_submitted(self):
		je = MagicMock()
		je.flags = SimpleNamespace(ignore_permissions=False)
		mock = _mock_frappe(ABDEL)
		mock.new_doc.return_value = je
		with (
			patch.object(svc, "frappe", mock),
			patch.object(svc, "_kind_field_exists", return_value=True),
			patch.object(svc, "apply_ledger_posting_datetime") as apply_dt,
			patch.object(svc, "today", return_value="2026-12-05"),
			patch("jarz_pos.services.delivery_handling._tag_journal_entry") as tag,
		):
			out = svc.post_journal_entry(
				COMPANY,
				svc.KIND_DEPOSIT,
				[
					{"account": CASH, "debit_in_account_currency": 5},
					{"account": SHORT, "credit_in_account_currency": 5},
				],
				"Abdelrahman put money into the company",
				"2026-12-04 10:30:00",
				key="deposit:k",
			)
		self.assertIs(out, je)
		je.set.assert_any_call(svc.KIND_FIELD, svc.KIND_DEPOSIT)
		apply_dt.assert_called_once_with(je, "2026-12-04 10:30:00")
		self.assertEqual(tag.call_args.args[1:3], ("deposit:k", svc.TAG_TYPE))
		self.assertEqual(je.append.call_count, 2)
		je.insert.assert_called_once()
		je.submit.assert_called_once()

	def test_a_site_without_the_field_refuses_instead_of_posting_an_unclassifiable_entry(self):
		mock = _mock_frappe(ABDEL)
		with patch.object(svc, "frappe", mock), patch.object(svc, "_kind_field_exists", return_value=False):
			with self.assertRaises(_Refused):
				svc.post_journal_entry(COMPANY, svc.KIND_DEPOSIT, [], "x")
		mock.new_doc.assert_not_called()


# ---------------------------------------------------------------------------
# Expenses and monthly expenses
# ---------------------------------------------------------------------------


class _FakeExpenseDoc:
	def __init__(self):
		self.flags = SimpleNamespace(ignore_permissions=False)
		self.insert = MagicMock()
		self.submit = MagicMock()
		self.reload = MagicMock()

	def as_dict(self):
		return {"name": "JEXP-00001"}


class TestExpenseSources(unittest.TestCase):
	def _sources(self, user, recorder_rows=True):
		mock = _mock_frappe(user)
		with ExitStack() as stack:
			_patch_frappe(stack, mock)
			stack.enter_context(patch.object(expenses, "_manager_pos_profiles", return_value=[]))
			stack.enter_context(patch.object(expenses, "_current_user_pos_profile_names", return_value=[]))
			stack.enter_context(patch.object(expenses, "_cashlike_accounts", return_value=[]))
			stack.enter_context(patch.object(expenses, "_own_custody_holder", return_value=None))
			stack.enter_context(patch.object(expenses, "_account_label_map", return_value={}))
			stack.enter_context(patch.object(expenses, "_balance_on", return_value=0))
			stack.enter_context(
				patch.object(
					svc,
					"owed",
					side_effect=lambda account, company=None, for_update=False: {SHORT: 500.0, LONG: 300.0}[
						account
					],
				)
			)
			rows, _custody = expenses.payment_sources_for_caller(COMPANY, True)
		return rows

	def test_a_recorder_is_offered_the_two_loan_accounts_with_what_is_owed(self):
		rows = [r for r in self._sources(ABDEL) if r["category"] == "owner_loan"]
		self.assertEqual({r["account"]: r["balance"] for r in rows}, {SHORT: 500.0, LONG: 300.0})
		self.assertTrue(all(r["label_en"] and r["label_ar"] for r in rows))

	def test_a_manager_who_is_not_a_recorder_is_not_offered_them(self):
		self.assertEqual([r for r in self._sources(MANAGER) if r["category"] == "owner_loan"], [])


class TestCreateExpenseByOwner(unittest.TestCase):
	def _create(self, user, is_manager=True, **payload):
		mock = _mock_frappe(user, roles=("JARZ Manager",) if is_manager else ())
		mock.db.get_value.return_value = "Owner Loan - Long Term"
		captured = {}
		fake = _FakeExpenseDoc()

		def get_doc(doc_dict):
			captured.update(doc_dict)
			return fake

		mock.get_doc.side_effect = get_doc
		custody = MagicMock()
		custody.custody_accounts.return_value = {}
		with ExitStack() as stack:
			_patch_frappe(stack, mock)
			stack.enter_context(patch.object(expenses, "cash_custody", custody))
			stack.enter_context(patch.object(expenses, "_is_manager", return_value=is_manager))
			stack.enter_context(patch.object(expenses, "_default_company", return_value=COMPANY))
			stack.enter_context(
				patch.object(expenses, "_serialize_expense", return_value={"name": "JEXP-00001"})
			)
			stack.enter_context(patch.object(expenses, "now_datetime", return_value="2026-12-05 10:00:00"))
			data = {"amount": 75, "reason_account": "Transport - J", "expense_date": "2026-12-05"}
			data.update(payload)
			result = expenses.create_expense(**data)
		return result, captured, fake

	def test_a_recorder_manager_pays_from_the_owner_loan_account(self):
		result, captured, fake = self._create(ABDEL, paying_account=LONG)
		self.assertTrue(result["success"])
		self.assertEqual(captured["paying_account"], LONG)
		self.assertEqual(captured["payment_source_type"], "Owner Loan")
		self.assertEqual(captured["requires_approval"], 0)
		fake.submit.assert_called_once()

	def test_the_client_cannot_name_another_type_for_it(self):
		_result, captured, _doc = self._create(ABDEL, paying_account=SHORT, payment_source_type="Account")
		self.assertEqual(captured["payment_source_type"], "Owner Loan")

	def test_a_manager_who_is_not_a_recorder_is_refused_and_nothing_is_filed(self):
		with self.assertRaises(_Refused) as ctx:
			self._create(MANAGER, paying_account=LONG)
		self.assertIs(ctx.exception.exc, _PermissionError)

	def test_a_non_manager_who_is_not_a_recorder_is_refused_too(self):
		with self.assertRaises(_Refused) as ctx:
			self._create(MANAGER, is_manager=False, paying_account=SHORT)
		self.assertIs(ctx.exception.exc, _PermissionError)

	def test_a_recorder_who_is_not_a_manager_files_it_for_approval(self):
		_result, captured, fake = self._create(REEM, is_manager=False, paying_account=SHORT)
		self.assertEqual(captured["payment_source_type"], "Owner Loan")
		self.assertEqual(captured["requires_approval"], 1)
		fake.submit.assert_not_called()


class TestMonthlyExpensesByOwner(unittest.TestCase):
	def _resolve(self, user, account=LONG, cashlike=("Cash - J",)):
		mock = _mock_frappe(user, roles=("JARZ Manager",))
		mock.db.get_value.side_effect = lambda doctype, name=None, fields=None, *a, **k: (
			{"name": name, "is_group": 0, "company": COMPANY, "account_name": name.split(" - ")[0]}
			if doctype == "Account"
			else None
		)
		with ExitStack() as stack:
			_patch_frappe(stack, mock)
			stack.enter_context(
				patch.object(
					monthly, "_cashlike_accounts", return_value=[SimpleNamespace(account=a) for a in cashlike]
				)
			)
			return monthly._resolve_paying_account(account, COMPANY)

	def test_a_recorder_may_pay_from_an_owner_loan_account(self):
		self.assertEqual(self._resolve(ABDEL, LONG), LONG)
		self.assertEqual(self._resolve(REEM, SHORT), SHORT)

	def test_a_manager_who_is_not_a_recorder_is_refused(self):
		with self.assertRaises(_Refused) as ctx:
			self._resolve(MANAGER, LONG)
		self.assertIs(ctx.exception.exc, _PermissionError)

	def test_other_accounts_are_still_refused_for_everyone(self):
		for user in (ABDEL, MANAGER):
			with self.assertRaises(_Refused):
				self._resolve(user, "Sales - J")

	def test_ordinary_cash_accounts_still_pass_without_any_owner_loan_lookup(self):
		self.assertEqual(self._resolve(MANAGER, "Cash - J"), "Cash - J")

	def test_the_expense_request_is_typed_owner_loan(self):
		mock = _mock_frappe(ABDEL)
		with patch.object(monthly, "owner_loans", svc), patch.object(svc, "frappe", mock):
			self.assertEqual(monthly._payment_source_type(LONG), "Owner Loan")
			self.assertEqual(monthly._payment_source_type("Cash - J"), "Account")

	def test_the_type_label_falls_back_softly(self):
		broken = MagicMock()
		broken.is_owner_loan_account.side_effect = RuntimeError("db down")
		with patch.object(monthly, "owner_loans", broken):
			self.assertEqual(monthly._payment_source_type(LONG), "Account")


class TestPatch(unittest.TestCase):
	def test_the_patch_is_registered(self):
		path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "patches.txt")
		with open(path, encoding="utf-8") as handle:
			lines = [line.strip() for line in handle if line.strip() and not line.startswith("#")]
		self.assertIn("jarz_pos.Patches.v1_9.create_owner_loan_accounts", lines)
		self.assertEqual(len(lines), len(set(lines)), "a patch listed twice runs once and hides a typo")

	def test_the_kind_field_is_seeded_before_migrate_and_its_first_option_is_blank(self):
		from jarz_pos import hooks
		from jarz_pos.utils import cleanup

		self.assertIn(
			"jarz_pos.utils.cleanup.ensure_journal_entry_owner_loan_kind_field", hooks.before_migrate
		)
		# Frappe gives a new doc the FIRST option of a Select: it must not be "Purchase"
		self.assertTrue(cleanup.OWNER_LOAN_KINDS.startswith("\n"))
		self.assertEqual(
			cleanup.OWNER_LOAN_KINDS.strip().split("\n"),
			[
				svc.KIND_PURCHASE,
				svc.KIND_SUPPLIER_PAYMENT,
				svc.KIND_REPAYMENT,
				svc.KIND_DEPOSIT,
				svc.KIND_MOVE,
			],
		)
		self.assertEqual(cleanup.OWNER_LOAN_KIND_FIELD, svc.KIND_FIELD)

	def test_the_settings_fields_and_the_new_select_option_exist(self):
		import json

		root = os.path.dirname(os.path.dirname(__file__))
		with open(
			os.path.join(root, "doctype", "jarz_pos_settings", "jarz_pos_settings.json"), encoding="utf-8"
		) as h:
			settings = json.load(h)
		fields = {f["fieldname"]: f for f in settings["fields"]}
		for name in (
			"owner_loan_lender_name",
			"owner_loan_lender_name_ar",
			"owner_loan_short_term_account",
			"owner_loan_long_term_account",
			"owner_loan_recorders",
		):
			self.assertIn(name, fields)
			self.assertIn(name, settings["field_order"])
		self.assertEqual(fields["owner_loan_recorders"]["options"], "Jarz Weekly Count Approver")
		self.assertEqual(fields["owner_loan_lender_name"]["default"], "Abdelrahman")
		with open(
			os.path.join(root, "doctype", "jarz_expense_request", "jarz_expense_request.json"),
			encoding="utf-8",
		) as h:
			request = json.load(h)
		source_type = next(f for f in request["fields"] if f["fieldname"] == "payment_source_type")
		self.assertIn("Owner Loan", source_type["options"].split("\n"))


# ---------------------------------------------------------------------------
# The accounting itself, against a real database
# ---------------------------------------------------------------------------


@unittest.skipUnless(
	os.environ.get("JARZ_REAL_DB_TESTS") == "1",
	"real-database test: set JARZ_REAL_DB_TESTS=1 on a migrated site (it rolls back)",
)
class TestOwnerLoanAccountingRealDb(unittest.TestCase):
	"""A purchase paid by the owner ends Paid, outstanding 0, and the entry references the invoice."""

	def setUp(self):
		import frappe

		self.frappe = frappe
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		if not frappe.db.has_column("Journal Entry", svc.KIND_FIELD):
			self.skipTest("Journal Entry has no custom_jarz_owner_loan_kind: run bench migrate first")
		if not svc.term_accounts():
			from jarz_pos.Patches.v1_9 import create_owner_loan_accounts

			create_owner_loan_accounts.execute()
		recorders = sorted(svc.recorders())
		if not recorders:
			self.skipTest("no owner-loan recorder is configured")
		self.recorder = recorders[0]
		self.supplier = frappe.get_all("Supplier", pluck="name", limit=1)
		self.item = frappe.db.sql(
			"select name from tabItem where is_purchase_item=1 and is_stock_item=1 and disabled=0 limit 1"
		)
		if not (self.supplier and self.item):
			self.skipTest("the site has no supplier or purchasable stock item")

	def test_purchase_paid_by_owner_is_paid_with_outstanding_zero(self):
		frappe = self.frappe
		frappe.set_user(self.recorder)
		before = svc.owed(svc.term_account("short"))
		result = pu.create_purchase_invoice(
			supplier=self.supplier[0],
			is_paid=1,
			payment_option="owner_loan:short",
			items=[{"item_code": self.item[0][0], "qty": 2, "rate": 50}],
		)
		pi = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(pi.status, "Paid")
		self.assertEqual(float(pi.outstanding_amount), 0.0)
		self.assertEqual(pi.is_paid, 0)
		je = frappe.get_doc("Journal Entry", result["journal_entry"])
		self.assertEqual(je.docstatus, 1)
		self.assertEqual(je.get(svc.KIND_FIELD), svc.KIND_PURCHASE)
		debit = next(r for r in je.accounts if r.reference_type == "Purchase Invoice")
		self.assertEqual(debit.reference_name, pi.name)
		self.assertEqual(debit.party, pi.supplier)
		self.assertAlmostEqual(svc.owed(svc.term_account("short")) - before, float(pi.grand_total), places=2)

	def test_paying_a_credit_purchase_by_owner_in_two_parts(self):
		frappe = self.frappe
		frappe.set_user(self.recorder)
		result = pu.create_purchase_invoice(
			supplier=self.supplier[0], is_paid=0, items=[{"item_code": self.item[0][0], "qty": 4, "rate": 25}]
		)
		name = result["purchase_invoice"]
		total = float(result["outstanding_amount"])
		first = pu.pay_purchase_invoice(name, payment_option="owner_loan:long", amount=30)
		self.assertEqual(first["status"], "Partly Paid")
		with self.assertRaises(Exception):
			pu.pay_purchase_invoice(name, payment_option="owner_loan:long", amount=total)
		second = pu.pay_purchase_invoice(name, payment_option="owner_loan:long", amount=total - 30)
		self.assertEqual((second["status"], float(second["outstanding_amount"])), ("Paid", 0.0))

	def test_a_plain_journal_entry_gets_no_kind(self):
		"""Frappe defaults a Select to its first option: no other Journal Entry may become a 'Purchase'."""
		frappe = self.frappe
		je = frappe.new_doc("Journal Entry")
		self.assertFalse(je.get(svc.KIND_FIELD))
