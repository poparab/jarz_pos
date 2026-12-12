"""Jarz Staff app, module B: employee self-service (``jarz_pos.api.staff``).

Runs against a real site (``bench --site ... run-tests --module
jarz_pos.tests.test_staff_self_service``) because the rules under test are
Frappe's and HRMS's own: Employee links, Shift Assignments, the Jarz Roster Day
Off writer, Employee Advance inserts and the DocPerm-less Jarz doctypes. A mock
would pass by construction. Every test rolls back; pushes are captured, never
sent.

What this pins:

* **Identity.** Every endpoint answers for the session user's own Active
  Employee. A login with no Employee gets ``NO_EMPLOYEE`` everywhere.
* **Schedule.** Only my own days, day-off wins over the shift, 62-day cap.
* **Tasks.** An assignee can see and move their card (To Do / In Progress /
  In Review, never Done), cannot see anybody else's, and a cashier is now
  assignable.
* **Advances.** An employee files a DRAFT with no paying account; approval needs
  one (``PAYING_ACCOUNT_REQUIRED``); a manager's own filing path is unchanged.
* **Day off.** Request -> overlap/past/kind rules -> approval writes one
  ``Jarz Roster Day Off`` per day, atomically (``ROSTER_REFUSED`` leaves none).
* **Approvals.** Approver-only, never self-approval, never twice.
"""

import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, nowdate

from jarz_pos.api import employee_advances as ea
from jarz_pos.api import staff as staff_api
from jarz_pos.services import roster as roster_service
from jarz_pos.services import staff_self_service as svc
from jarz_pos.services import task_board as tb

CASHIER = "stf.cashier@jarz.test"
OTHER = "stf.other@jarz.test"
MANAGER = "stf.manager@jarz.test"
LINE = "stf.line@jarz.test"
NOBODY = "stf.nobody@jarz.test"
SHIFT_TYPE = "_Test Staff Shift"
LOCATION = "_Test Staff Location"


def _user(email, roles):
	if frappe.db.exists("User", email):
		frappe.delete_doc("User", email, force=True, ignore_permissions=True)
	doc = frappe.new_doc("User")
	doc.email = email
	doc.first_name = email.split("@")[0]
	doc.send_welcome_email = 0
	doc.user_type = "System User"
	for role in roles:
		doc.append("roles", {"role": role})
	# No password: no test logs in as these users (they act through frappe.set_user), and
	# hashing one is deliberately slow.
	doc.insert(ignore_permissions=True)
	return doc


def _prime_employee_series():
	"""Lift the Employee naming counter above the highest existing name.

	A site cloned from production can carry a ``tabSeries`` counter that sits
	below its own newest Employee, so the next insert collides on the primary
	key. Raised inside the test transaction, so it rolls back with it.
	"""
	row = frappe.db.sql(
		"SELECT MAX(CAST(SUBSTRING_INDEX(name, '-', -1) AS UNSIGNED)) FROM `tabEmployee` "
		"WHERE name LIKE 'HR-EMP-%%'"
	)
	top = int((row and row[0][0]) or 0)
	if top and frappe.db.exists("Series", "HR-EMP-"):
		frappe.db.sql(
			"UPDATE `tabSeries` SET current = %s WHERE name = 'HR-EMP-' AND current < %s", (top, top)
		)


def _employee(first_name, user, company):
	_prime_employee_series()
	# CI runs against the shared staging site: if an earlier run's fixture ever got
	# committed, free its user_id (inside this test's transaction) instead of colliding.
	for stale in frappe.get_all("Employee", filters={"user_id": user}, pluck="name"):
		frappe.db.set_value("Employee", stale, "user_id", None, update_modified=False)
	doc = frappe.new_doc("Employee")
	doc.first_name = first_name
	doc.gender = frappe.db.get_value("Gender", {}, "name") or "Male"
	doc.date_of_birth = "1995-01-01"
	doc.date_of_joining = "2020-01-01"
	doc.company = company
	doc.status = "Active"
	doc.user_id = user
	doc.flags.ignore_mandatory = True
	doc.insert(ignore_permissions=True)
	return doc.name


FIXTURES_SAVEPOINT = "stf_fixtures"


def _rollback_to_fixtures():
	"""Undo one test's writes, keeping the class's users and employees.

	``frappe.db.rollback(save_point=...)`` only rolls the rows back, so run the same
	callbacks a full rollback runs: nothing a test queued for commit may leak into the next.
	"""
	frappe.db.before_commit.reset()
	frappe.db.after_commit.reset()
	frappe.db.before_rollback.run()
	frappe.db.rollback(save_point=FIXTURES_SAVEPOINT)
	frappe.db.after_rollback.run()


class StaffCase(unittest.TestCase):
	"""The 5 users and 3 employees are built once per class, inside the open transaction,
	and every test rolls back to a savepoint taken right after them: each test still starts
	from the same rows, and nothing is ever committed. Building them per test cost ~2.9 s
	a test (an Employee insert re-saves its User), about 130 of this module's 150 s."""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		frappe.flags.in_test = True
		# Runs even when setUpClass raises halfway, so no fixture outlives the class.
		cls.addClassCleanup(frappe.clear_cache)
		cls.addClassCleanup(frappe.db.rollback)
		cls.company = frappe.db.get_value("Company", {}, "name")
		if not cls.company:
			raise unittest.SkipTest("site has no Company")
		cls.before_fixtures()
		_user(CASHIER, ["POS User"])
		_user(OTHER, ["POS User"])
		_user(MANAGER, ["JARZ Manager", "POS User"])
		_user(LINE, ["JARZ line manager", "POS User"])
		_user(NOBODY, ["POS User"])
		cls.emp = _employee("StfCashier", CASHIER, cls.company)
		cls.emp_other = _employee("StfOther", OTHER, cls.company)
		cls.emp_mgr = _employee("StfManager", MANAGER, cls.company)
		frappe.db.savepoint(FIXTURES_SAVEPOINT)
		frappe.clear_cache()
		tb.clear_cache()

	@classmethod
	def before_fixtures(cls):
		"""Hook for a class-level skip that must fire before any fixture is written."""

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.flags.in_test = True
		# unittest skips tearDown when setUp raises (a subclass skipTest included); cleanups
		# still run, so a skipped or failed setUp's writes never reach the next test.
		self.addCleanup(_rollback_to_fixtures)
		self.pushes = []
		patcher = patch.object(svc, "_push", side_effect=lambda *a, **k: self.pushes.append((a, k)))
		patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		_rollback_to_fixtures()
		frappe.clear_cache()
		tb.clear_cache()

	def as_user(self, user):
		frappe.set_user(user)
		tb.clear_cache()


class TestIdentity(StaffCase):
	def test_every_endpoint_refuses_a_login_without_an_employee(self):
		self.as_user(NOBODY)
		for result in (
			staff_api.get_my_schedule(nowdate(), nowdate()),
			staff_api.get_my_tasks(),
			staff_api.get_my_task("x"),
			staff_api.set_my_task_status("x", "In Progress"),
			staff_api.add_my_task_entry("x", "hi"),
			staff_api.request_advance(100, "rent"),
			staff_api.get_my_advances(),
			staff_api.cancel_my_advance_request("x"),
			staff_api.request_day_off(add_days(nowdate(), 3), add_days(nowdate(), 3), "Vacation", None),
			staff_api.get_my_requests(),
			staff_api.cancel_request("Jarz Day Off Request", "x"),
		):
			self.assertFalse(result["ok"])
			self.assertEqual(result["code"], "NO_EMPLOYEE")

	def test_bootstrap_for_linked_and_unlinked(self):
		self.as_user(CASHIER)
		boot = staff_api.get_staff_bootstrap()
		self.assertTrue(boot["ok"])
		self.assertTrue(boot["linked"])
		self.assertEqual(boot["employee"], self.emp)
		self.assertFalse(boot["is_approver"])
		self.assertTrue(boot["features"]["tasks"])
		self.as_user(MANAGER)
		self.assertTrue(staff_api.get_staff_bootstrap()["is_approver"])
		self.as_user(LINE)
		self.assertTrue(staff_api.get_staff_bootstrap()["is_line_manager"])
		self.as_user(NOBODY)
		boot = staff_api.get_staff_bootstrap()
		self.assertTrue(boot["ok"])
		self.assertFalse(boot["linked"])
		self.assertIsNone(boot["employee"])
		self.assertEqual(boot["code"], "NO_EMPLOYEE")

	def test_resigned_employee_is_not_resolved(self):
		frappe.db.set_value("Employee", self.emp, "status", "Left")
		self.as_user(CASHIER)
		self.assertEqual(staff_api.get_my_tasks()["code"], "NO_EMPLOYEE")


class TestSchedule(StaffCase):
	def setUp(self):
		super().setUp()
		if not roster_service.hrms_available():
			self.skipTest("HRMS not installed")
		if not frappe.db.exists("Shift Type", SHIFT_TYPE):
			frappe.get_doc(
				{
					"doctype": "Shift Type",
					"name": SHIFT_TYPE,
					"start_time": "12:30:00",
					"end_time": "21:30:00",
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Shift Location", LOCATION):
			frappe.get_doc(
				{
					"doctype": "Shift Location",
					"location_name": LOCATION,
					"latitude": 30.0,
					"longitude": 31.0,
					"checkin_radius": 100,
				}
			).insert(ignore_permissions=True)
		self.day = getdate(add_days(nowdate(), 10))

	def test_my_days_only_and_day_off_wins(self):
		roster_service.set_shift_for_day(self.emp, self.day, SHIFT_TYPE, LOCATION)
		roster_service.set_shift_for_day(self.emp_other, add_days(self.day, 1), SHIFT_TYPE, LOCATION)
		roster_service.set_shift_for_day(self.emp, add_days(self.day, 2), SHIFT_TYPE, LOCATION)
		roster_service.set_day_off(self.emp, add_days(self.day, 2), off_type="Sick")

		self.as_user(CASHIER)
		res = staff_api.get_my_schedule(str(self.day), str(add_days(self.day, 3)))
		self.assertTrue(res["ok"])
		by_date = {d["date"]: d for d in res["days"]}
		self.assertEqual(len(res["days"]), 4)
		first = by_date[str(self.day)]
		self.assertEqual(first["kind"], "shift")
		self.assertEqual(first["shift_type"], SHIFT_TYPE)
		self.assertEqual(first["start"], "12:30")
		self.assertEqual(first["end"], "21:30")
		self.assertEqual(first["branch"], LOCATION)
		# the colleague's shift is not mine
		self.assertEqual(by_date[str(add_days(self.day, 1))]["kind"], "none")
		off = by_date[str(add_days(self.day, 2))]
		self.assertEqual(off["kind"], "day_off")
		self.assertEqual(off["day_off_kind"], "Sick")

	def test_cross_midnight_shift_is_hhmm_and_midnight_is_kept(self):
		name = "_Test Staff Night Shift"
		if not frappe.db.exists("Shift Type", name):
			frappe.get_doc(
				{"doctype": "Shift Type", "name": name, "start_time": "16:00:00", "end_time": "00:00:00"}
			).insert(ignore_permissions=True)
		roster_service.set_shift_for_day(self.emp, self.day, name, LOCATION)
		self.as_user(CASHIER)
		day = {d["date"]: d for d in staff_api.get_my_schedule(str(self.day), str(self.day))["days"]}[
			str(self.day)
		]
		self.assertEqual((day["start"], day["end"]), ("16:00", "00:00"))

	def test_range_rules(self):
		self.as_user(CASHIER)
		self.assertEqual(staff_api.get_my_schedule("nope", nowdate())["code"], "BAD_DATE")
		self.assertEqual(staff_api.get_my_schedule(nowdate(), add_days(nowdate(), -1))["code"], "BAD_RANGE")
		self.assertEqual(
			staff_api.get_my_schedule(nowdate(), add_days(nowdate(), 62))["code"], "RANGE_TOO_LARGE"
		)
		ok = staff_api.get_my_schedule(nowdate(), add_days(nowdate(), 61))
		self.assertTrue(ok["ok"])
		self.assertEqual(len(ok["days"]), 62)


class TestTasks(StaffCase):
	def _task(self, assigned_to, created_by=MANAGER, subtasks=None, **extra):
		doc = frappe.get_doc(
			{
				"doctype": "Jarz Task",
				"title": "Mop the floor",
				"assigned_to": assigned_to,
				"created_by": created_by,
				"status": "To Do",
				"subtasks": subtasks or [],
				**extra,
			}
		).insert(ignore_permissions=True)
		return doc.name

	def test_cashier_is_assignable_but_unknown_user_is_not(self):
		self.assertTrue(tb.is_assignable(CASHIER))
		self.assertFalse(tb.is_assignable("nobody.at.all@jarz.test"))
		# no Employee behind the login -> still not assignable
		self.assertFalse(tb.is_assignable(NOBODY))
		# a board user stays assignable
		self.assertTrue(tb.is_assignable(LINE))
		frappe.db.set_value("Employee", self.emp, "status", "Left")
		tb.clear_cache()
		self.assertFalse(tb.is_assignable(CASHIER))

	def test_staff_cannot_use_board_endpoints_or_create(self):
		from jarz_pos.api import tasks as tasks_api

		self.as_user(CASHIER)
		with self.assertRaises(frappe.PermissionError):
			tasks_api.create_task(title="x", assigned_to=CASHIER)
		with self.assertRaises(frappe.PermissionError):
			tasks_api.get_board()

	def test_list_shows_only_my_cards_and_transitions_are_limited(self):
		mine = self._task(CASHIER)
		theirs = self._task(OTHER)
		self.as_user(CASHIER)
		res = staff_api.get_my_tasks()
		names = [t["name"] for t in res["tasks"]]
		self.assertIn(mine, names)
		self.assertNotIn(theirs, names)
		card = next(t for t in res["tasks"] if t["name"] == mine)
		self.assertEqual(card["allowed_transitions"], ["In Progress", "In Review"])
		self.assertEqual(staff_api.get_my_tasks("Done")["tasks"], [])
		self.assertEqual(staff_api.get_my_tasks("Bogus")["code"], "BAD_STATUS")

	def test_targets_that_need_a_reason_are_not_offered(self):
		name = self._task(CASHIER)
		self.as_user(CASHIER)
		with patch.object(tb, "needs_reason_for", return_value=["In Review"]):
			card = next(t for t in staff_api.get_my_tasks()["tasks"] if t["name"] == name)
		self.assertEqual(card["allowed_transitions"], ["In Progress"])

	def test_task_push_also_reaches_the_staff_app_devices(self):
		from jarz_pos.api import notifications as n
		from jarz_pos.services import staff_push

		name = self._task(CASHIER)
		with (
			patch.object(n, "outbound_alerts_suppressed", return_value=False),
			patch.object(n, "_publish_to_recipients"),
			patch.object(n, "_get_token_targets_for_users", return_value=([], {})),
			patch.object(n, "_get_vapid_subscriptions_for_users", return_value=[]),
			patch.object(
				staff_push, "deliver_staff_push", return_value={"ok": True, "success_count": 1}
			) as deliver,
		):
			res = n.send_task_notification(name, "assigned", [CASHIER], MANAGER)
		deliver.assert_called_once()
		args, kwargs = deliver.call_args
		self.assertEqual(args[0], [CASHIER])
		self.assertEqual(args[3]["kind"], "task")
		self.assertEqual(args[3]["route"], f"/tasks/{name}")
		self.assertEqual(kwargs["apps"], ("staff",))
		self.assertEqual(res["success_count"], 1)

	def test_checklist_push_also_reaches_the_staff_app_devices(self):
		from jarz_pos.api import notifications as n
		from jarz_pos.services import staff_push

		with (
			patch.object(n, "outbound_alerts_suppressed", return_value=False),
			patch.object(n, "_get_token_targets_for_users", return_value=([], {})),
			patch.object(n, "_get_vapid_subscriptions_for_users", return_value=[]),
			patch.object(
				staff_push, "deliver_staff_push", return_value={"ok": True, "success_count": 1}
			) as deliver,
		):
			res = n.send_checklist_notification("digest", "Dokki", [CASHIER], "T", "B")
		args, kwargs = deliver.call_args
		self.assertEqual((args[3]["kind"], args[3]["route"]), ("checklist", "/checklists"))
		self.assertEqual(kwargs["apps"], ("staff",))
		self.assertEqual(res["success_count"], 1)

	def test_status_moves(self):
		name = self._task(CASHIER)
		self.as_user(CASHIER)
		res = staff_api.set_my_task_status(name, "In Progress")
		self.assertTrue(res["ok"])
		self.assertEqual(res["task"]["status"], "In Progress")
		self.assertEqual(res["my_transitions"], ["To Do", "In Review"])
		self.assertTrue(staff_api.set_my_task_status(name, "To Do")["ok"])
		self.assertTrue(staff_api.set_my_task_status(name, "In Review")["ok"])
		# in review: it is the creator's turn, not mine
		self.assertEqual(staff_api.set_my_task_status(name, "In Progress")["code"], "TRANSITION_NOT_ALLOWED")
		self.assertEqual(staff_api.set_my_task_status(name, "Done")["code"], "TRANSITION_NOT_ALLOWED")

	def test_done_is_refused_even_when_i_created_my_own_card(self):
		name = self._task(CASHIER, created_by=CASHIER)
		self.as_user(CASHIER)
		self.assertEqual(staff_api.set_my_task_status(name, "Done")["code"], "TRANSITION_NOT_ALLOWED")
		self.assertTrue(staff_api.set_my_task_status(name, "In Review")["ok"])

	def test_open_subtask_blocks_submit(self):
		name = self._task(
			CASHIER, subtasks=[{"title": "step one", "created_by": MANAGER, "assigned_to": CASHIER}]
		)
		self.as_user(CASHIER)
		res = staff_api.set_my_task_status(name, "In Review")
		self.assertFalse(res["ok"])
		self.assertEqual(res["code"], "OPEN_SUBTASKS")

	def test_someone_elses_task_reads_as_not_found(self):
		name = self._task(OTHER)
		self.as_user(CASHIER)
		for res in (
			staff_api.get_my_task(name),
			staff_api.set_my_task_status(name, "In Progress"),
			staff_api.add_my_task_entry(name, "hi"),
		):
			self.assertEqual(res["code"], "NOT_FOUND")
		self.assertEqual(staff_api.get_my_task("TASK-DOES-NOT-EXIST")["code"], "NOT_FOUND")

	def test_get_task_and_add_entry(self):
		name = self._task(CASHIER)
		self.as_user(CASHIER)
		detail = staff_api.get_my_task(name)
		self.assertTrue(detail["ok"])
		self.assertEqual(detail["task"]["name"], name)
		self.assertEqual(detail["my_transitions"], ["In Progress", "In Review"])
		self.assertEqual(staff_api.add_my_task_entry(name, "   ")["code"], "TEXT_REQUIRED")
		res = staff_api.add_my_task_entry(name, "Done half of it")
		self.assertTrue(res["ok"])
		entry = next(e for e in res["entries"] if e["name"] == res["entry"])
		self.assertEqual(entry["content"], "Done half of it")
		self.assertEqual(entry["author"], CASHIER)

	def test_board_context_lists_staff_users_for_managers(self):
		from jarz_pos.api import tasks as tasks_api

		self.as_user(MANAGER)
		ctx = tasks_api.get_board_context()
		self.assertIn(CASHIER, [u["user"] for u in ctx["staff_users"]])
		self.assertNotIn(CASHIER, [u["user"] for u in ctx["users"]])


class TestAdvances(StaffCase):
	def _request(self, amount=500, reason="rent"):
		self.as_user(CASHIER)
		return staff_api.request_advance(amount, reason)

	def _have_advance_setup(self):
		if not ea._advance_has_field(ea.F_PAYING_ACCOUNT):
			self.skipTest("Employee Advance custom fields not migrated on this site")

	def test_request_creates_a_draft_without_paying_account(self):
		self._have_advance_setup()
		res = self._request(500, "rent")
		self.assertTrue(res["ok"], res)
		name = res["request"]["name"]
		row = frappe.db.get_value(
			"Employee Advance",
			name,
			["employee", "docstatus", "advance_amount", ea.F_PAYING_ACCOUNT, ea.F_REQUESTED_BY],
			as_dict=True,
		)
		self.assertEqual(row.employee, self.emp)
		self.assertEqual(row.docstatus, 0)
		self.assertEqual(row.advance_amount, 500)
		self.assertFalse(row.get(ea.F_PAYING_ACCOUNT))
		self.assertEqual(row.get(ea.F_REQUESTED_BY), CASHIER)
		self.assertEqual(self.pushes[-1][1]["kind"], "advance_request")
		self.assertEqual(self.pushes[-1][1]["route"], "/approvals")

	def test_rules(self):
		self._have_advance_setup()
		self.as_user(CASHIER)
		self.assertEqual(staff_api.request_advance(0, "x")["code"], "BAD_AMOUNT")
		self.assertEqual(staff_api.request_advance("abc", "x")["code"], "BAD_AMOUNT")
		self.assertEqual(staff_api.request_advance(100, "  ")["code"], "REASON_REQUIRED")
		self.assertEqual(staff_api.request_advance(100, "x", "1999-01")["code"], "INVALID_SALARY_MONTH")
		self.assertTrue(staff_api.request_advance(100, "x")["ok"])
		self.assertEqual(staff_api.request_advance(100, "again")["code"], "ALREADY_PENDING")

	def test_my_advances_cancel_and_isolation(self):
		self._have_advance_setup()
		name = self._request()["request"]["name"]
		res = staff_api.get_my_advances()
		self.assertEqual([a["name"] for a in res["advances"]], [name])
		self.assertEqual(res["advances"][0]["status"], "Pending")
		self.assertTrue(res["advances"][0]["can_cancel"])
		# someone else cannot cancel it, and sees nothing of it
		self.as_user(OTHER)
		self.assertEqual(staff_api.cancel_my_advance_request(name)["code"], "NOT_FOUND")
		self.assertEqual(staff_api.get_my_advances()["advances"], [])
		self.as_user(CASHIER)
		self.assertTrue(staff_api.cancel_my_advance_request(name)["ok"])
		self.assertFalse(frappe.db.exists("Employee Advance", name))
		self.assertEqual(staff_api.cancel_my_advance_request(name)["code"], "NOT_FOUND")

	def test_manager_filed_draft_cannot_be_cancelled_by_employee(self):
		self._have_advance_setup()
		name = self._request()["request"]["name"]
		frappe.db.set_value("Employee Advance", name, ea.F_REQUESTED_BY, MANAGER)
		self.as_user(CASHIER)
		self.assertEqual(staff_api.cancel_my_advance_request(name)["code"], "NOT_OWN_REQUEST")

	def test_approval_needs_a_paying_account(self):
		self._have_advance_setup()
		name = self._request()["request"]["name"]
		self.as_user(MANAGER)
		pending = staff_api.get_pending_requests()
		item = next(r for r in pending["requests"] if r["name"] == name)
		self.assertTrue(item["needs_paying_account"])
		self.assertTrue(item["filed_by_employee"])
		res = staff_api.decide_request("Employee Advance", name, 1)
		self.assertFalse(res["ok"])
		self.assertEqual(res["code"], "PAYING_ACCOUNT_REQUIRED")
		self.assertEqual(frappe.db.get_value("Employee Advance", name, "docstatus"), 0)

	def test_bad_paying_account_is_refused_and_leaves_the_draft(self):
		self._have_advance_setup()
		name = self._request()["request"]["name"]
		self.as_user(MANAGER)
		res = staff_api.decide_request("Employee Advance", name, 1, None, "No Such Account - X")
		self.assertEqual(res["code"], "ADVANCE_REFUSED")
		self.assertEqual(frappe.db.get_value("Employee Advance", name, "docstatus"), 0)
		self.assertFalse(frappe.db.get_value("Employee Advance", name, ea.F_PAYING_ACCOUNT))

	def test_refused_approval_discards_the_commit_callbacks_it_queued(self):
		self._have_advance_setup()
		name = self._request()["request"]["name"]
		kept, dropped = object(), object()
		frappe.db.after_commit.add(lambda: kept)
		before = len(frappe.db.after_commit._functions)

		def approve(*_a, **_k):
			frappe.db.after_commit.add(lambda: dropped)
			frappe.throw("Payment Entry refused")

		self.as_user(MANAGER)
		try:
			with patch.object(ea, "approve_employee_advance", side_effect=approve):
				res = staff_api.decide_request("Employee Advance", name, 1, None, "Cash - X")
			self.assertEqual(res["code"], "ADVANCE_REFUSED")
			self.assertEqual(len(frappe.db.after_commit._functions), before)
		finally:
			frappe.db.after_commit.reset()

	def test_approval_with_account_pays_through_the_existing_path(self):
		self._have_advance_setup()
		name = self._request(250, "rent")["request"]["name"]
		self.as_user(MANAGER)
		accounts = staff_api.get_paying_accounts()
		self.assertTrue(accounts["ok"])
		if not accounts["accounts"]:
			self.skipTest("site has no paying accounts")
		account = accounts["accounts"][0]["account"]
		res = staff_api.decide_request("Employee Advance", name, True, None, account)
		self.assertTrue(res["ok"], res)
		self.assertEqual(res["status"], "Paid")
		self.assertTrue(res["payment_entry"])
		row = frappe.db.get_value(
			"Employee Advance", name, ["docstatus", ea.F_PAYING_ACCOUNT, ea.F_APPROVED_BY], as_dict=True
		)
		self.assertEqual(row.docstatus, 1)
		self.assertEqual(row.get(ea.F_PAYING_ACCOUNT), account)
		self.assertEqual(row.get(ea.F_APPROVED_BY), MANAGER)
		self.assertEqual(self.pushes[-1][1]["kind"], "advance_approved")
		self.assertEqual(self.pushes[-1][0][0], [CASHIER])
		# and the employee now sees it as paid
		self.as_user(CASHIER)
		mine = staff_api.get_my_advances()["advances"][0]
		self.assertEqual(mine["status"], "Paid")
		self.assertEqual(mine["amount"], 250)

	def test_reject_removes_the_draft_and_tells_the_employee(self):
		self._have_advance_setup()
		name = self._request()["request"]["name"]
		self.as_user(MANAGER)
		res = staff_api.decide_request("Employee Advance", name, False, "not this month")
		self.assertTrue(res["ok"])
		self.assertEqual(res["status"], "Rejected")
		self.assertFalse(frappe.db.exists("Employee Advance", name))
		self.assertEqual(self.pushes[-1][1]["kind"], "advance_rejected")

	def test_manager_flow_still_requires_paying_account(self):
		"""create_employee_advance_request is unchanged for managers."""
		self._have_advance_setup()
		self.as_user(MANAGER)
		with self.assertRaises(frappe.ValidationError):
			ea.create_employee_advance_request(employee=self.emp, amount=100, purpose="x")


class TestDayOff(StaffCase):
	@classmethod
	def before_fixtures(cls):
		if not svc.day_off_ready():
			# CI tests the pushed code on staging before `bench migrate` creates the table.
			# Checked before the fixtures are built so a skip leaves none behind.
			raise unittest.SkipTest("Jarz Day Off Request not migrated on this site")

	def setUp(self):
		super().setUp()
		self.d1 = getdate(add_days(nowdate(), 20))
		self.d2 = getdate(add_days(nowdate(), 22))

	def _request(self, start=None, end=None, kind="Vacation", reason="family"):
		self.as_user(CASHIER)
		return staff_api.request_day_off(str(start or self.d1), str(end or self.d2), kind, reason)

	def test_request_and_shape(self):
		res = self._request()
		self.assertTrue(res["ok"], res)
		req = res["request"]
		self.assertEqual(req["status"], "Pending")
		self.assertEqual(req["doctype"], "Jarz Day Off Request")
		self.assertEqual(req["from_date"], str(self.d1))
		self.assertEqual(req["day_off_kind"], "Vacation")
		self.assertEqual(self.pushes[-1][1]["kind"], "day_off_request")
		self.assertEqual(self.pushes[-1][1]["apps"], ("staff", "pos", ""))

	def test_rules(self):
		self.as_user(CASHIER)
		self.assertEqual(staff_api.request_day_off("x", str(self.d1))["code"], "BAD_DATE")
		self.assertEqual(staff_api.request_day_off(str(self.d2), str(self.d1))["code"], "BAD_RANGE")
		yesterday = add_days(nowdate(), -1)
		self.assertEqual(staff_api.request_day_off(yesterday, yesterday)["code"], "PAST_DATE")
		self.assertEqual(staff_api.request_day_off(str(self.d1), str(self.d2), "Holiday")["code"], "BAD_KIND")
		self.assertEqual(
			staff_api.request_day_off(str(self.d1), str(add_days(self.d1, 40)))["code"], "RANGE_TOO_LARGE"
		)

	def test_overlap_with_pending_and_approved_but_not_cancelled(self):
		first = self._request()["request"]["name"]
		clash = staff_api.request_day_off(str(self.d2), str(add_days(self.d2, 1)))
		self.assertEqual(clash["code"], "OVERLAP")
		self.assertEqual(clash["conflict"], first)
		# adjacent is fine
		self.assertTrue(staff_api.request_day_off(str(add_days(self.d2, 1)), str(add_days(self.d2, 2)))["ok"])
		# cancelled frees the days
		self.assertTrue(staff_api.cancel_request("Jarz Day Off Request", first)["ok"])
		self.assertTrue(staff_api.request_day_off(str(self.d1), str(self.d2))["ok"])
		# someone else's request never blocks me
		self.as_user(OTHER)
		self.assertTrue(staff_api.request_day_off(str(self.d1), str(self.d2))["ok"])

	def test_request_locks_the_employee_row_before_the_overlap_check(self):
		queries = []
		real_sql = frappe.db.sql

		def spy(query, *a, **kw):
			queries.append(" ".join(str(query).split()))
			return real_sql(query, *a, **kw)

		with patch.object(frappe.db, "sql", side_effect=spy):
			self.assertTrue(self._request()["ok"])
		lock = next(i for i, q in enumerate(queries) if "FROM `tabEmployee`" in q and "FOR UPDATE" in q)
		clash = next(i for i, q in enumerate(queries) if "FROM `tabJarz Day Off Request`" in q)
		self.assertLess(lock, clash)

	def test_cancel_rules(self):
		name = self._request()["request"]["name"]
		self.as_user(OTHER)
		self.assertEqual(staff_api.cancel_request("Jarz Day Off Request", name)["code"], "NOT_FOUND")
		self.as_user(CASHIER)
		self.assertEqual(staff_api.cancel_request("ToDo", name)["code"], "BAD_DOCTYPE")
		self.assertTrue(staff_api.cancel_request("Jarz Day Off Request", name)["ok"])
		self.assertEqual(frappe.db.get_value("Jarz Day Off Request", name, "status"), "Cancelled")
		self.assertEqual(staff_api.cancel_request("Jarz Day Off Request", name)["code"], "NOT_PENDING")

	def test_staff_cannot_decide_or_list_pending(self):
		name = self._request()["request"]["name"]
		for user in (CASHIER, LINE):
			self.as_user(user)
			self.assertEqual(
				staff_api.decide_request("Jarz Day Off Request", name, 1)["code"], "NOT_APPROVER"
			)
			self.assertEqual(staff_api.get_pending_requests()["code"], "NOT_APPROVER")
			self.assertEqual(staff_api.get_paying_accounts()["code"], "NOT_APPROVER")

	def test_approve_marks_each_day_on_the_roster(self):
		name = self._request(kind="Sick")["request"]["name"]
		self.as_user(MANAGER)
		pending = staff_api.get_pending_requests()
		self.assertIn(name, [r["name"] for r in pending["requests"]])
		res = staff_api.decide_request("Jarz Day Off Request", name, True, "get well")
		self.assertTrue(res["ok"], res)
		self.assertEqual(res["request"]["status"], "Approved")
		self.assertEqual(len(res["days_marked"]), 3)
		rows = frappe.get_all(
			"Jarz Roster Day Off",
			filters={"employee": self.emp, "off_date": ["between", [self.d1, self.d2]]},
			fields=["off_type", "notes"],
		)
		self.assertEqual(len(rows), 3)
		self.assertEqual({r.off_type for r in rows}, {"Sick"})
		doc = frappe.get_doc("Jarz Day Off Request", name)
		self.assertEqual(doc.decided_by, MANAGER)
		self.assertEqual(doc.decision_note, "get well")
		self.assertEqual(self.pushes[-1][1]["kind"], "day_off_approved")
		self.assertEqual(self.pushes[-1][0][0], [CASHIER])
		# decided once only
		self.assertEqual(staff_api.decide_request("Jarz Day Off Request", name, True)["code"], "NOT_PENDING")
		# the schedule shows it
		self.as_user(CASHIER)
		if roster_service.hrms_available():
			days = staff_api.get_my_schedule(str(self.d1), str(self.d2))["days"]
			self.assertEqual([d["kind"] for d in days], ["day_off"] * 3)
		mine = staff_api.get_my_requests()["requests"]
		self.assertEqual(mine[0]["status"], "Approved")
		self.assertEqual(mine[0]["decision_note"], "get well")
		self.assertFalse(mine[0]["can_cancel"])

	def test_days_already_off_are_kept_not_duplicated(self):
		roster_service.set_day_off(self.emp, self.d1, off_type="Weekly Off")
		name = self._request()["request"]["name"]
		self.as_user(MANAGER)
		res = staff_api.decide_request("Jarz Day Off Request", name, True)
		self.assertTrue(res["ok"], res)
		self.assertEqual(res["already_off"], [str(self.d1)])
		self.assertEqual(len(res["days_marked"]), 2)
		self.assertEqual(
			frappe.db.count("Jarz Roster Day Off", {"employee": self.emp, "off_date": self.d1}), 1
		)

	def test_roster_refusal_discards_the_commit_callbacks_it_queued(self):
		name = self._request()["request"]["name"]
		frappe.db.after_commit.add(lambda: None)
		before = len(frappe.db.after_commit._functions)

		def flaky(**_kwargs):
			frappe.db.after_commit.add(lambda: None)
			frappe.throw("Branch has nobody else that day")

		self.as_user(MANAGER)
		try:
			with patch.object(roster_service, "set_day_off", side_effect=flaky):
				res = staff_api.decide_request("Jarz Day Off Request", name, True)
			self.assertEqual(res["code"], "ROSTER_REFUSED")
			self.assertEqual(len(frappe.db.after_commit._functions), before)
		finally:
			frappe.db.after_commit.reset()

	def test_roster_refusal_is_atomic_and_surfaced(self):
		name = self._request()["request"]["name"]
		calls = []
		real = roster_service.set_day_off

		def flaky(**kwargs):
			calls.append(kwargs["off_date"])
			if len(calls) == 2:
				frappe.throw("Branch has nobody else that day")
			return real(**kwargs)

		self.as_user(MANAGER)
		with patch.object(roster_service, "set_day_off", side_effect=flaky):
			res = staff_api.decide_request("Jarz Day Off Request", name, True)
		self.assertFalse(res["ok"])
		self.assertEqual(res["code"], "ROSTER_REFUSED")
		self.assertIn("nobody else", res["message"])
		# the first day's row was rolled back with the rest, the request is still pending
		self.assertEqual(
			frappe.db.count("Jarz Roster Day Off", {"employee": self.emp, "off_date": self.d1}), 0
		)
		self.assertEqual(frappe.db.get_value("Jarz Day Off Request", name, "status"), "Pending")

	def test_reject_writes_nothing(self):
		name = self._request()["request"]["name"]
		self.as_user(MANAGER)
		res = staff_api.decide_request("Jarz Day Off Request", name, "0", "short staffed")
		self.assertTrue(res["ok"])
		self.assertEqual(res["request"]["status"], "Rejected")
		self.assertEqual(res["request"]["decision_note"], "short staffed")
		self.assertEqual(frappe.db.count("Jarz Roster Day Off", {"employee": self.emp}), 0)
		self.assertEqual(self.pushes[-1][1]["kind"], "day_off_rejected")

	def test_nobody_decides_their_own_request(self):
		self.as_user(MANAGER)
		own = staff_api.request_day_off(str(self.d1), str(self.d2))["request"]["name"]
		res = staff_api.decide_request("Jarz Day Off Request", own, True)
		self.assertEqual(res["code"], "SELF_APPROVAL")
		self.assertEqual(frappe.db.get_value("Jarz Day Off Request", own, "status"), "Pending")

	def test_a_request_whose_days_have_passed_cannot_be_approved(self):
		name = self._request()["request"]["name"]
		past = add_days(nowdate(), -3)
		frappe.db.set_value("Jarz Day Off Request", name, {"from_date": past, "to_date": add_days(past, 1)})
		self.as_user(MANAGER)
		self.assertEqual(staff_api.decide_request("Jarz Day Off Request", name, True)["code"], "EXPIRED")

	def test_unknown_request_type(self):
		self.as_user(MANAGER)
		self.assertEqual(staff_api.decide_request("ToDo", "x", True)["code"], "BAD_DOCTYPE")
		self.assertEqual(staff_api.decide_request("Jarz Day Off Request", "nope", True)["code"], "NOT_FOUND")

	def test_get_my_requests_is_mine_only(self):
		mine = self._request()["request"]["name"]
		self.as_user(OTHER)
		theirs = staff_api.request_day_off(str(self.d1), str(self.d2))["request"]["name"]
		names = [r["name"] for r in staff_api.get_my_requests()["requests"]]
		self.assertEqual(names, [theirs])
		self.as_user(CASHIER)
		self.assertEqual([r["name"] for r in staff_api.get_my_requests()["requests"]], [mine])


class TestBeforeMigrate(StaffCase):
	"""Code reaches a server before `bench migrate` creates the day-off table: lists must
	stay usable and day-off writes must refuse, not raise."""

	def setUp(self):
		super().setUp()
		patcher = patch.object(svc, "day_off_ready", return_value=False)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_lists_degrade_and_writes_refuse(self):
		self.as_user(CASHIER)
		self.assertTrue(staff_api.get_my_requests()["ok"])
		self.assertFalse(staff_api.get_staff_bootstrap()["features"]["day_off"])
		d = add_days(nowdate(), 5)
		self.assertEqual(staff_api.request_day_off(d, d)["code"], "NOT_READY")
		self.assertEqual(staff_api.cancel_request("Jarz Day Off Request", "x")["code"], "NOT_READY")
		self.as_user(MANAGER)
		self.assertTrue(staff_api.get_pending_requests()["ok"])
		self.assertEqual(staff_api.decide_request("Jarz Day Off Request", "x", True)["code"], "NOT_READY")


if __name__ == "__main__":
	unittest.main()
