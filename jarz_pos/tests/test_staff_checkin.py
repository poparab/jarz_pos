"""Jarz Staff app: own check-in, courier remote check-out, push tagging, reminders.

Two layers, both safe to run on a populated site (``unittest.TestCase``, never
``FrappeTestCase``, so ERPNext's test bootstrap is not pulled in; every
database test rolls back):

* pure / mocked -- the code mapping, the reminder schedule arithmetic, the push
  token filter, the device header, the remote-check-out measurement;
* real site -- an Employee, a Shift Location and an Active Shift Assignment are
  created and the punch goes through the real ``Employee Checkin`` insert, so the
  HRMS geofence, the roster gate and the remote-check-out override all run.
  Skipped (not passed) when HRMS or a Company is not available.

What this pins:

* **Employee from the session only.** No employee argument exists; a login with
  no Active Employee gets ``NO_EMPLOYEE``.
* **Rules, not copies of them.** A refusal raised by an existing rule comes back
  as the contract code with the English message, never as an exception.
* **Remote check-out is OUT only.** A flagged courier's OUT outside the radius is
  accepted with the distance stored; the same press as IN is still refused.
* **POS pushes never reach the Staff app.** Default token lookups skip
  ``app == "staff"`` rows; ``apps=("staff",)`` returns only them.
* **Reminders.** Boundaries of +15 / +45 / end+30, once per (employee, date, kind).
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import add_days, getdate, now_datetime

from jarz_pos.api import notifications as notifications_api
from jarz_pos.events.employee_checkin import RosterCheckinBlocked
from jarz_pos.services import checkin_device, checkin_location, staff_push
from jarz_pos.services import staff_checkin as svc
from jarz_pos.services import staff_checkin_reminders as rem
from jarz_pos.services.checkin_log_type import CheckOutTooSoonError

USER = "staff.app.a@jarz.test"
USER_NO_EMP = "staff.app.none@jarz.test"

# A point and a spot ~1.1 km north of it (0.01 degree of latitude).
BRANCH_LAT, BRANCH_LNG = 30.0444, 31.2357
FAR_LAT = BRANCH_LAT + 0.01


class _FakeDoc:
	"""Just enough of a Document for ``apply_remote_checkout``."""

	def __init__(self, **values):
		self.values = dict(values)
		self.employee = values.get("employee")
		self.latitude = values.get("latitude")
		self.longitude = values.get("longitude")

	def get(self, key, default=None):
		return self.values.get(key, default)

	def set(self, key, value):
		self.values[key] = value


# ---------------------------------------------------------------------------
# Pure / mocked
# ---------------------------------------------------------------------------


class TestCodeMapping(unittest.TestCase):
	def test_each_rule_maps_to_its_code(self):
		cases = [
			(
				RosterCheckinBlocked("You are marked off today (Weekly Off), so you cannot check in."),
				svc.DAY_OFF,
			),
			(
				RosterCheckinBlocked("You are not on the roster today, so you cannot check in."),
				svc.NOT_ROSTERED,
			),
			(CheckOutTooSoonError("You checked in at 09:00. You are on shift now."), svc.TOO_SOON),
			(
				frappe.ValidationError("This employee already has a log with the same timestamp."),
				svc.TOO_SOON,
			),
			(
				frappe.ValidationError("Latitude and longitude values are required for checking in."),
				svc.NO_LOCATION,
			),
			(
				frappe.ValidationError("You must be within 200 meters of your shift location to check in."),
				svc.OUT_OF_RANGE,
			),
			(
				frappe.ValidationError("You must be within 200 meters of one of the branches to check in."),
				svc.OUT_OF_RANGE,
			),
			(frappe.ValidationError("something nobody planned for"), svc.OTHER),
		]
		for exc, code in cases:
			self.assertEqual(svc.classify_error(exc, str(exc)), code, str(exc))

	def test_hrms_radius_error_class_maps_even_with_other_text(self):
		from hrms.hr.doctype.employee_checkin.employee_checkin import CheckinRadiusExceededError

		self.assertEqual(svc.classify_error(CheckinRadiusExceededError("x"), "x"), svc.OUT_OF_RANGE)

	def test_codes_are_the_contract(self):
		self.assertEqual(
			{
				svc.NO_EMPLOYEE,
				svc.CHECKIN_DISABLED,
				svc.NO_LOCATION,
				svc.NOT_ROSTERED,
				svc.DAY_OFF,
				svc.OUT_OF_RANGE,
				svc.TOO_SOON,
				svc.CLOCK_SKEW,
				svc.OTHER,
			},
			{
				"NO_EMPLOYEE",
				"CHECKIN_DISABLED",
				"NO_LOCATION",
				"NOT_ROSTERED",
				"DAY_OFF",
				"OUT_OF_RANGE",
				"TOO_SOON",
				"CLOCK_SKEW",
				"OTHER",
			},
		)


class TestSmallPieces(unittest.TestCase):
	def test_next_log_type_alternates_like_the_pwa(self):
		self.assertEqual(svc.next_log_type(None), "IN")
		self.assertEqual(svc.next_log_type({"log_type": "IN"}), "OUT")
		self.assertEqual(svc.next_log_type({"log_type": "OUT"}), "IN")

	def test_client_time_parsing(self):
		self.assertEqual(svc._parse_client_time("2026-12-05 14:00:00"), datetime(2026, 12, 5, 14, 0, 0))
		self.assertIsNone(svc._parse_client_time("not a time"))
		self.assertIsNone(svc._parse_client_time(None))
		aware = svc._parse_client_time("2026-12-05T12:00:00+00:00")
		self.assertIsNotNone(aware)
		self.assertIsNone(aware.tzinfo)

	def test_fail_shape(self):
		out = svc.fail("OUT_OF_RANGE", "far", distance_m=312.5, branch=None)
		self.assertEqual(out, {"ok": False, "code": "OUT_OF_RANGE", "message": "far", "distance_m": 312.5})


class TestDeviceHeader(unittest.TestCase):
	def _request(self, cookie=None, header=None):
		return SimpleNamespace(
			cookies={"jarz_device": cookie} if cookie else {},
			headers={checkin_device.DEVICE_HEADER: header} if header else {},
		)

	def test_header_used_when_there_is_no_cookie(self):
		manager = MagicMock()
		with patch.object(frappe.local, "cookie_manager", manager, create=True):
			token = checkin_device._read_or_issue_token(
				self._request(header="3f2a9c1e-7b64-4d0a-9e11-aaaabbbbcccc")
			)
		self.assertEqual(token, "3f2a9c1e-7b64-4d0a-9e11-aaaabbbbcccc")
		manager.set_cookie.assert_not_called()  # never turned into a cookie

	def test_cookie_wins_over_header(self):
		manager = MagicMock()
		with patch.object(frappe.local, "cookie_manager", manager, create=True):
			token = checkin_device._read_or_issue_token(
				self._request(cookie="cookietoken12345", header="3f2a9c1e-7b64-4d0a-9e11-aaaabbbbcccc")
			)
		self.assertEqual(token, "cookietoken12345")
		manager.set_cookie.assert_called_once()

	def test_malformed_header_is_ignored_and_browser_path_unchanged(self):
		manager = MagicMock()
		with patch.object(frappe.local, "cookie_manager", manager, create=True):
			token = checkin_device._read_or_issue_token(self._request(header="bad value!"))
		self.assertTrue(token)  # minted, as before
		manager.set_cookie.assert_called_once()


class TestRemoteCheckoutMeasurement(unittest.TestCase):
	"""``apply_remote_checkout`` with the database reads patched out."""

	def _run(self, log_type, lat, flagged=True, geo=True, radius=200, location="Branch A"):
		doc = _FakeDoc(employee="EMP-1", log_type=log_type, latitude=lat, longitude=BRANCH_LNG)
		meta = MagicMock()
		meta.has_field.return_value = True
		with (
			patch.object(checkin_location, "may_checkout_anywhere", return_value=flagged),
			patch.object(frappe.db, "get_single_value", return_value=1 if geo else 0),
			patch.object(frappe, "get_meta", return_value=meta),
			patch.object(
				frappe.db,
				"get_value",
				return_value=frappe._dict(checkin_radius=radius, latitude=BRANCH_LAT, longitude=BRANCH_LNG),
			),
		):
			return checkin_location.apply_remote_checkout(doc, location), doc

	def test_out_of_range_out_is_waived_flagged_and_measured(self):
		skip, doc = self._run("OUT", FAR_LAT)
		self.assertTrue(skip)
		self.assertEqual(doc.values["custom_remote_checkout"], 1)
		self.assertGreater(doc.values["custom_checkout_distance_m"], 1000)

	def test_in_is_never_widened(self):
		skip, doc = self._run("IN", FAR_LAT)
		self.assertFalse(skip)
		self.assertNotIn("custom_remote_checkout", doc.values)

	def test_unflagged_employee_is_untouched(self):
		skip, doc = self._run("OUT", FAR_LAT, flagged=False)
		self.assertFalse(skip)
		self.assertEqual(doc.values.get("custom_checkout_distance_m"), None)

	def test_inside_the_radius_is_not_remote_but_distance_is_stored(self):
		skip, doc = self._run("OUT", BRANCH_LAT)
		self.assertFalse(skip)
		self.assertNotIn("custom_remote_checkout", doc.values)
		self.assertLess(doc.values["custom_checkout_distance_m"], 5)

	def test_geolocation_off_changes_nothing(self):
		skip, doc = self._run("OUT", FAR_LAT, geo=False)
		self.assertFalse(skip)

	def test_missing_coordinates_fall_back_to_the_normal_rule(self):
		skip, doc = self._run("OUT", 0)
		doc2 = _FakeDoc(employee="EMP-1", log_type="OUT", latitude=0, longitude=0)
		with (
			patch.object(checkin_location, "may_checkout_anywhere", return_value=True),
			patch.object(frappe.db, "get_single_value", return_value=1),
		):
			self.assertFalse(checkin_location.apply_remote_checkout(doc2, "Branch A"))


class TestPushTagging(unittest.TestCase):
	ROWS = [
		{"token": "t-pos", "platform": "Android", "app": "pos"},
		{"token": "t-legacy", "platform": "Android", "app": ""},
		{"token": "t-studio", "platform": "Android", "app": "studio"},
		{"token": "t-staff", "platform": "Android", "app": "staff"},
	]

	def _targets(self, apps=None):
		meta = MagicMock()
		meta.has_field.return_value = True
		with (
			patch.object(frappe, "get_all", return_value=[dict(r) for r in self.ROWS]),
			patch.object(frappe, "get_meta", return_value=meta),
		):
			return notifications_api._get_token_targets_for_users(["u@x"], apps=apps)[0]

	def test_default_lookup_never_returns_staff_tokens(self):
		self.assertEqual(self._targets(), ["t-pos", "t-legacy", "t-studio"])

	def test_staff_lookup_returns_only_staff_tokens(self):
		self.assertEqual(self._targets(("staff",)), ["t-staff"])

	def test_pos_and_legacy_lookup(self):
		self.assertEqual(self._targets(("pos", "")), ["t-pos", "t-legacy"])

	def test_before_migrate_the_old_query_is_unchanged(self):
		meta = MagicMock()
		meta.has_field.return_value = False
		with (
			patch.object(frappe, "get_all", return_value=[{"token": "a", "platform": "Android"}]) as get_all,
			patch.object(frappe, "get_meta", return_value=meta),
		):
			tokens, _p = notifications_api._get_token_targets_for_users(["u@x"])
		self.assertEqual(tokens, ["a"])
		self.assertEqual(get_all.call_args.kwargs["fields"], ["token", "platform"])

	def test_payload_always_carries_kind_and_route(self):
		payload = staff_push.build_payload(
			"t", "b", {"kind": "checkin_reminder", "route": "/checkin", "key": "E-1"}
		)
		self.assertEqual(payload["type"], "staff_notification")
		self.assertEqual(payload["kind"], "checkin_reminder")
		self.assertEqual(payload["route"], "/checkin")
		self.assertTrue(payload["notification_id"].startswith("staff-checkin_reminder-E-1-"))
		bare = staff_push.build_payload("t", "b", None)
		self.assertEqual((bare["kind"], bare["route"]), ("general", "/"))

	def test_send_enqueues_after_commit_and_never_raises(self):
		with (
			patch.object(frappe, "enqueue") as enqueue,
			patch.object(notifications_api, "outbound_alerts_suppressed", return_value=False),
		):
			self.assertTrue(staff_push.send_staff_push(["a@x", "a@x", ""], "T", "B", {"kind": "k"}))
		kwargs = enqueue.call_args.kwargs
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertEqual(kwargs["users"], ["a@x"])
		self.assertEqual(kwargs["apps"], ["staff"])
		with patch.object(frappe, "enqueue", side_effect=RuntimeError("redis down")):
			self.assertFalse(staff_push.send_staff_push(["a@x"], "T", "B"))
		self.assertFalse(staff_push.send_staff_push([], "T", "B"))

	def test_suppressed_during_tests(self):
		# Real guard, not patched: a test run must never reach a phone.
		with patch.object(frappe, "enqueue") as enqueue:
			sent = staff_push.send_staff_push(["a@x"], "T", "B", {"kind": "k"})
		self.assertFalse(sent)
		enqueue.assert_not_called()


class TestReminderSchedule(unittest.TestCase):
	START = datetime(2026, 12, 5, 14, 0)
	END = datetime(2026, 12, 6, 1, 0)  # cross-midnight, like every branch shift

	def _due(self, now, has_in=False, last_is_in=False, has_punch=False):
		return rem.due_kinds(now, self.START, self.END, has_in, last_is_in, has_punch)

	def test_nothing_before_fifteen_minutes(self):
		self.assertEqual(self._due(self.START + timedelta(minutes=14, seconds=59)), [])

	def test_checkin_reminder_and_branch_alert_at_fifteen(self):
		self.assertEqual(self._due(self.START + timedelta(minutes=15)), [rem.KIND_CHECKIN, rem.KIND_BRANCH])

	def test_escalation_joins_at_forty_five(self):
		self.assertEqual(
			self._due(self.START + timedelta(minutes=45)),
			[rem.KIND_CHECKIN, rem.KIND_BRANCH, rem.KIND_ESCALATION],
		)
		self.assertNotIn(rem.KIND_ESCALATION, self._due(self.START + timedelta(minutes=44)))

	def test_an_arrival_silences_everything_before_the_end(self):
		self.assertEqual(
			self._due(self.START + timedelta(hours=2), has_in=True, has_punch=True, last_is_in=True), []
		)

	def test_no_arrival_reminder_after_the_shift_has_ended(self):
		self.assertEqual(self._due(self.END + timedelta(minutes=1)), [])

	def test_checkout_reminder_window(self):
		args = dict(has_in=True, last_is_in=True, has_punch=True)
		self.assertEqual(self._due(self.END + timedelta(minutes=29), **args), [])
		self.assertEqual(self._due(self.END + timedelta(minutes=30), **args), [rem.KIND_CHECKOUT])
		self.assertEqual(self._due(self.END + timedelta(hours=4), **args), [rem.KIND_CHECKOUT])
		self.assertEqual(self._due(self.END + timedelta(hours=4, minutes=1), **args), [])

	def test_no_checkout_reminder_when_already_out(self):
		self.assertEqual(
			self._due(self.END + timedelta(hours=1), has_in=True, last_is_in=False, has_punch=True), []
		)

	def test_texts_name_the_employee_for_the_branch(self):
		title, body = rem._texts(rem.KIND_BRANCH, "Mona", self.START, self.END)
		self.assertIn("Mona", body)
		self.assertIn("14:00", body)


class TestReminderOncePerKind(unittest.TestCase):
	def setUp(self):
		self.employee = "EMP-TEST-ONCE-%s" % frappe.generate_hash(length=6)

	def test_claim_is_once_per_employee_date_kind(self):
		self.assertTrue(rem.claim(rem.KIND_CHECKIN, self.employee, "2026-12-05"))
		self.assertFalse(rem.claim(rem.KIND_CHECKIN, self.employee, "2026-12-05"))
		self.assertTrue(rem.claim(rem.KIND_CHECKOUT, self.employee, "2026-12-05"))  # other kind
		self.assertTrue(rem.claim(rem.KIND_CHECKIN, self.employee, "2026-12-06"))  # other day

	def test_claim_is_one_atomic_set_nx_ex(self):
		"""Two overlapping ticks must not both win: the claim is a single SET NX EX."""
		cache = MagicMock()
		cache.make_key.side_effect = lambda k: "site|" + k
		cache.set.side_effect = [True, None]
		with patch.object(frappe, "cache", return_value=cache):
			self.assertTrue(rem.claim(rem.KIND_CHECKIN, self.employee, "2026-12-05"))
			self.assertFalse(rem.claim(rem.KIND_CHECKIN, self.employee, "2026-12-05"))
		first = cache.set.call_args_list[0]
		self.assertTrue(first.args[0].startswith("site|jarz_staff_reminder:checkin_reminder:"))
		self.assertEqual(first.kwargs, {"ex": rem.CACHE_TTL_SECONDS, "nx": True})
		cache.get_value.assert_not_called()

	def test_claim_never_sends_when_redis_is_down(self):
		with patch.object(frappe, "cache", side_effect=RuntimeError("redis down")):
			self.assertFalse(rem.claim(rem.KIND_CHECKIN, self.employee, "2026-12-05"))

	def test_claim_real_redis_is_exclusive(self):
		key = rem._key(rem.KIND_BRANCH, self.employee, "2031-01-01")
		self.addCleanup(lambda: frappe.cache().delete_value(key))
		self.assertTrue(rem.claim(rem.KIND_BRANCH, self.employee, "2031-01-01"))
		self.assertFalse(rem.claim(rem.KIND_BRANCH, self.employee, "2031-01-01"))

	def test_one_failing_employee_or_day_does_not_abort_the_run(self):
		today = getdate(now_datetime())
		assignments = [
			{"employee": "EMP-BAD", "start_date": today, "end_date": None},
			{"employee": "EMP-GOOD", "start_date": today, "end_date": None},
		]
		rows = {"EMP-BAD": {"name": "EMP-BAD"}, "EMP-GOOD": {"name": "EMP-GOOD"}}
		seen = []

		def run_day(now, employee, emp, day, *args):
			seen.append((employee, day))
			if employee == "EMP-BAD":
				raise RuntimeError("boom")

		with (
			patch.object(rem, "_assignments", return_value=assignments),
			patch.object(rem, "_employee_rows", return_value=rows),
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(rem.attendance_service, "_holidays", return_value={}),
			patch.object(rem, "_punches", return_value={}),
			patch.object(rem, "_run_day", side_effect=run_day),
			patch.object(rem, "_safe_log") as log,
		):
			summary = {"employees": 0}
			rem._run(now_datetime(), summary)  # must not raise
		# both days of the bad employee were tried, and the good one still ran
		self.assertEqual([e for e, _d in seen].count("EMP-BAD"), 2)
		self.assertEqual([e for e, _d in seen].count("EMP-GOOD"), 2)
		self.assertEqual(log.call_count, 2)

	def test_job_is_a_no_op_while_the_flag_is_off(self):
		with (
			patch.object(rem, "enabled", return_value=False),
			patch.object(rem, "_run") as run,
		):
			out = rem.run_staff_checkin_reminders()
		run.assert_not_called()
		self.assertEqual(out["checkin_reminder"], 0)

	def test_job_never_raises(self):
		with (
			patch.object(rem, "enabled", return_value=True),
			patch.object(rem.roster_service, "hrms_available", return_value=True),
			patch.object(rem, "_run", side_effect=RuntimeError("boom")),
		):
			rem.run_staff_checkin_reminders()

	def test_send_routes_each_kind_to_the_right_people(self):
		emp = {"name": "E-1", "employee_name": "Mona", "user_id": "mona@x"}
		shift = {
			"date": getdate("2026-12-05"),
			"start_dt": datetime(2026, 12, 5, 14, 0),
			"end_dt": datetime(2026, 12, 6, 1, 0),
			"shift_location": "Branch A",
		}
		summary = {
			k: 0
			for k in (
				"employees",
				"checkin_reminder",
				"branch_missing",
				"late_escalation",
				"checkout_reminder",
			)
		}
		with (
			patch.object(rem, "send_staff_push") as push,
			patch.object(rem, "branch_recipients", return_value=["mona@x", "cashier@x", "lm@x"]),
			patch.object(rem, "line_managers", return_value=["lm@x"]),
		):
			rem._send(rem.KIND_CHECKIN, emp, shift, summary)
			rem._send(rem.KIND_BRANCH, emp, shift, summary)
			rem._send(rem.KIND_ESCALATION, emp, shift, summary)
			rem._send(rem.KIND_CHECKOUT, emp, shift, summary)
		calls = {c.args[3]["kind"]: c for c in push.call_args_list}
		self.assertEqual(calls["checkin_reminder"].args[0], ["mona@x"])
		self.assertEqual(calls["checkin_reminder"].kwargs["apps"], ("staff",))
		self.assertEqual(calls["checkin_reminder"].args[3]["route"], "/checkin")
		self.assertEqual(calls["branch_missing"].args[0], ["cashier@x", "lm@x"])  # not the employee herself
		self.assertEqual(calls["branch_missing"].kwargs["apps"], ("pos", ""))
		self.assertEqual(calls["late_escalation"].args[0], ["lm@x"])
		self.assertEqual(calls["checkout_reminder"].args[3]["route"], "/checkin")


class TestRefusalsAreReturnedNotRaised(unittest.TestCase):
	"""``check`` with the Employee Checkin insert replaced by a refusing rule."""

	def _check(self, exc, **kwargs):
		doc = MagicMock()
		doc.insert.side_effect = exc
		with (
			patch.object(
				svc, "resolve_employee_for_user", return_value={"employee": "EMP-1", "employee_name": "A"}
			),
			patch.object(svc, "checkin_enabled", return_value=True),
			patch.object(svc, "geolocation_required", return_value=True),
			patch.object(frappe, "get_doc", return_value=doc),
			patch.object(svc, "_discard_failed_insert"),
			patch.object(svc, "current_shift", return_value=None),
			patch.object(svc, "last_checkin", return_value=None),
			patch.object(svc, "_distance_to_shift", return_value=(312.4, "Dokki")),
		):
			return svc.check("IN", kwargs.get("lat", BRANCH_LAT), kwargs.get("lng", BRANCH_LNG))

	def test_refusal_discards_commit_callbacks_queued_by_the_insert(self):
		kept, dropped = MagicMock(), MagicMock()
		frappe.db.after_commit.add(kept)
		before = len(frappe.db.after_commit._functions)

		def insert(**_kw):
			frappe.db.after_commit.add(dropped)
			raise frappe.ValidationError("Employee is inactive")

		doc = MagicMock()
		doc.insert.side_effect = insert
		try:
			with (
				patch.object(
					svc, "resolve_employee_for_user", return_value={"employee": "EMP-1", "employee_name": "A"}
				),
				patch.object(svc, "checkin_enabled", return_value=True),
				patch.object(svc, "geolocation_required", return_value=True),
				patch.object(frappe, "get_doc", return_value=doc),
				patch.object(svc, "current_shift", return_value=None),
				patch.object(svc, "last_checkin", return_value=None),
			):
				out = svc.check("IN", BRANCH_LAT, BRANCH_LNG)
			self.assertFalse(out["ok"])
			queue = frappe.db.after_commit._functions
			self.assertEqual(len(queue), before)
			self.assertIn(kept, queue)
			self.assertNotIn(dropped, queue)
		finally:
			frappe.db.after_commit.reset()

	def test_roster_refusal(self):
		out = self._check(RosterCheckinBlocked("You are not on the roster today, so you cannot check in."))
		self.assertEqual((out["ok"], out["code"]), (False, "NOT_ROSTERED"))
		self.assertIn("not on the roster", out["message"])

	def test_out_of_range_carries_distance_and_branch(self):
		out = self._check(
			frappe.ValidationError("You must be within 200 meters of your shift location to check in.")
		)
		self.assertEqual(out["code"], "OUT_OF_RANGE")
		self.assertEqual(out["distance_m"], 312.4)
		self.assertEqual(out["branch"], "Dokki")

	def test_unknown_refusal_keeps_the_original_message(self):
		out = self._check(frappe.ValidationError("Employee is inactive"))
		self.assertEqual((out["code"], out["message"]), ("OTHER", "Employee is inactive"))

	def test_no_coordinates_never_reaches_the_insert(self):
		with (
			patch.object(
				svc, "resolve_employee_for_user", return_value={"employee": "EMP-1", "employee_name": "A"}
			),
			patch.object(svc, "checkin_enabled", return_value=True),
			patch.object(svc, "geolocation_required", return_value=True),
			patch.object(frappe, "get_doc") as get_doc,
		):
			out = svc.check("IN", None, None)
		self.assertEqual(out["code"], "NO_LOCATION")
		get_doc.assert_not_called()

	def test_disabled_and_bad_log_type(self):
		with (
			patch.object(
				svc, "resolve_employee_for_user", return_value={"employee": "EMP-1", "employee_name": "A"}
			),
			patch.object(svc, "checkin_enabled", return_value=False),
		):
			self.assertEqual(svc.check("IN", 1, 1)["code"], "CHECKIN_DISABLED")
			self.assertEqual(svc.check("SIDEWAYS", 1, 1)["code"], "OTHER")

	def test_no_employee(self):
		with patch.object(svc, "resolve_employee_for_user", return_value=None):
			for call in (
				svc.get_checkin_state,
				lambda: svc.check("IN", 1, 1),
				lambda: svc.get_my_checkins("2026-12-01", "2026-12-05"),
				lambda: svc.get_my_attendance("2026-12"),
			):
				self.assertEqual(call()["code"], "NO_EMPLOYEE")


# ---------------------------------------------------------------------------
# Real site
# ---------------------------------------------------------------------------


def _hrms_ready() -> bool:
	try:
		return bool(
			frappe.db.exists("DocType", "Employee Checkin")
			and frappe.db.exists("DocType", "Shift Location")
			and frappe.db.exists("DocType", "Shift Assignment")
			and frappe.get_all("Company", limit=1)
			and frappe.get_meta("Employee").has_field("custom_checkout_anywhere")
			and frappe.get_meta("Employee Checkin").has_field("custom_remote_checkout")
		)
	except Exception:
		return False


class TestOnRealSite(unittest.TestCase):
	"""The punch through the real document path. Rolled back."""

	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls.ready = _hrms_ready()

	def setUp(self):
		if not self.ready:
			self.skipTest("HRMS / Company / staff-app custom fields not on this site (run bench migrate)")
		frappe.set_user("Administrator")
		self.company = frappe.get_all("Company", pluck="name", limit=1)[0]
		self.suffix = frappe.generate_hash(length=5)
		self.user = self._user("staff.app.%s@jarz.test" % self.suffix)
		self.employee = self._employee(self.user)
		self.location = self._location()
		self.shift_type = self._shift_type()
		frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", 1)
		if frappe.get_meta("HR Settings").has_field("allow_employee_checkin_from_mobile_app"):
			frappe.db.set_single_value("HR Settings", "allow_employee_checkin_from_mobile_app", 1)
		self._assign(self.employee)
		frappe.set_user(self.user)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_cache()

	# -- builders -------------------------------------------------------------

	def _user(self, email):
		doc = frappe.new_doc("User")
		doc.email = email
		doc.first_name = "StaffApp"
		doc.send_welcome_email = 0
		doc.user_type = "System User"
		doc.append("roles", {"role": "Employee"})
		doc.insert(ignore_permissions=True)
		return email

	def _employee(self, user, **extra):
		doc = frappe.new_doc("Employee")
		doc.first_name = "StaffApp"
		doc.last_name = self.suffix
		doc.gender = frappe.get_all("Gender", pluck="name", limit=1)[0]
		doc.date_of_birth = "1995-01-01"
		doc.date_of_joining = "2024-01-01"
		doc.company = self.company
		doc.status = "Active"
		doc.user_id = user
		doc.update(extra)
		# The naming series on a cloned site can lag its data and collide; the
		# name is irrelevant here, so choose one that cannot.
		name = "_TEST-EMP-%s" % frappe.generate_hash(length=6)

		def _autoname():
			doc.name = name
			doc.employee = name

		doc.autoname = _autoname
		doc.insert(ignore_permissions=True)
		return doc.name

	def _location(self):
		doc = frappe.get_doc(
			{
				"doctype": "Shift Location",
				"location_name": "_Test Staff Branch %s" % self.suffix,
				"latitude": BRANCH_LAT,
				"longitude": BRANCH_LNG,
				"checkin_radius": 200,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name

	@staticmethod
	def _off_window():
		"""A 30-minute shift 12 hours away from now that never crosses midnight."""
		start = now_datetime() + timedelta(hours=12)
		if start.hour == 23 and start.minute >= 30:
			start = start.replace(minute=0)
		end = start + timedelta(minutes=30)
		return start.strftime("%H:%M:00"), end.strftime("%H:%M:00")

	def _shift_type(self):
		self.shift_window = self._off_window()
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"name": "_Test Staff Shift %s" % self.suffix,
				# Not the current hour: the press must be OFF-window so the roster
				# gate's branch geofence (not HRMS's shift match) is what answers.
				# Placed 12 hours from now: a fixed 03:00-03:30 window (plus its
				# check-out grace) failed every CI run pushed between 03:00 and ~04:30.
				"start_time": self.shift_window[0],
				"end_time": self.shift_window[1],
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name

	def _assign(self, employee):
		doc = frappe.get_doc(
			{
				"doctype": "Shift Assignment",
				"employee": employee,
				"company": self.company,
				"shift_type": self.shift_type,
				"shift_location": self.location,
				"start_date": add_days(getdate(), -5),
				"end_date": add_days(getdate(), 5),
				"status": "Active",
			}
		)
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc.name

	def _rows(self):
		return frappe.get_all(
			"Employee Checkin",
			filters={"employee": self.employee},
			fields=["log_type", "custom_remote_checkout", "custom_checkout_distance_m"],
			order_by="creation asc",
		)

	def _age_punches(self):
		"""Step the IN back two hours so the double-press refusal does not answer first."""
		frappe.set_user("Administrator")
		frappe.db.set_value(
			"Employee Checkin",
			{"employee": self.employee},
			"time",
			now_datetime() - timedelta(hours=2),
		)
		frappe.set_user(self.user)

	# -- state ----------------------------------------------------------------

	def test_state_for_an_employee_with_a_rostered_shift(self):
		out = svc.get_checkin_state()
		self.assertTrue(out["ok"])
		self.assertEqual(out["employee"], self.employee)
		self.assertEqual(out["next_log_type"], "IN")
		self.assertIsNone(out["last"])
		self.assertTrue(out["geolocation_required"])
		self.assertFalse(out["can_checkout_anywhere"])
		self.assertEqual(out["today_shift"]["shift_type"], self.shift_type)
		self.assertEqual(out["today_shift"]["radius"], 200)
		self.assertEqual(out["today_shift"]["start"], self.shift_window[0][:5])
		self.assertIn("server_time", out)

	def test_login_without_employee_is_told_so(self):
		other = self._as_admin(lambda: self._user("staff.app.none.%s@jarz.test" % self.suffix))
		frappe.set_user(other)
		out = svc.get_checkin_state()
		self.assertEqual((out["ok"], out["code"]), (False, "NO_EMPLOYEE"))

	def _as_admin(self, fn):
		frappe.set_user("Administrator")
		return fn()

	# -- the punch ------------------------------------------------------------

	def test_check_in_near_the_branch_then_out_alternates(self):
		out = svc.check("IN", BRANCH_LAT, BRANCH_LNG)
		self.assertTrue(out["ok"], out)
		self.assertEqual(out["checkin"]["log_type"], "IN")
		self.assertFalse(out["checkin"]["remote"])
		self.assertEqual(svc.get_checkin_state()["next_log_type"], "OUT")
		self.assertEqual(svc.get_checkin_state()["last"]["log_type"], "IN")

	def test_check_in_far_from_the_branch_is_refused_with_distance(self):
		out = svc.check("IN", FAR_LAT, BRANCH_LNG)
		self.assertEqual((out["ok"], out["code"]), (False, "OUT_OF_RANGE"))
		self.assertGreater(out["distance_m"], 1000)
		self.assertEqual(out["branch"], self.location)
		self.assertEqual(self._rows(), [])  # nothing recorded

	def test_missing_coordinates_are_refused(self):
		out = svc.check("IN", None, None)
		self.assertEqual(out["code"], "NO_LOCATION")

	def test_day_off_is_refused_as_day_off(self):
		if not frappe.db.exists("DocType", "Jarz Roster Day Off"):
			self.skipTest("no Jarz Roster Day Off")
		frappe.set_user("Administrator")
		frappe.get_doc(
			{
				"doctype": "Jarz Roster Day Off",
				"employee": self.employee,
				"off_date": getdate(),
				"off_type": "Weekly Off",
			}
		).insert(ignore_permissions=True)
		frappe.set_user(self.user)
		out = svc.check("IN", BRANCH_LAT, BRANCH_LNG)
		self.assertEqual((out["ok"], out["code"]), (False, "DAY_OFF"))

	def test_client_clock_skew_is_reported_but_server_time_is_recorded(self):
		skewed = (now_datetime() - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
		out = svc.check("IN", BRANCH_LAT, BRANCH_LNG, client_time=skewed)
		self.assertTrue(out["ok"], out)
		self.assertEqual(out["warning"], "CLOCK_SKEW")
		self.assertLess(out["clock_skew_s"], -1500)
		recorded = datetime.strptime(out["checkin"]["time"], "%Y-%m-%d %H:%M:%S")
		self.assertLess(abs((recorded - now_datetime()).total_seconds()), 120)

	def test_history_lists_my_punches_only(self):
		svc.check("IN", BRANCH_LAT, BRANCH_LNG)
		today = str(getdate())
		out = svc.get_my_checkins(today, today)
		self.assertTrue(out["ok"])
		self.assertEqual(len(out["rows"]), 1)
		self.assertEqual(out["rows"][0]["log_type"], "IN")
		self.assertFalse(svc.get_my_checkins(today, str(add_days(getdate(), 200)))["ok"])

	def test_attendance_month_has_a_row_per_day_and_totals(self):
		month = getdate().strftime("%Y-%m")
		out = svc.get_my_attendance(month)
		self.assertTrue(out["ok"], out)
		self.assertGreaterEqual(len(out["days"]), 28)
		self.assertEqual(set(out["totals"]), {"present", "late", "absent", "off", "worked_minutes"})
		today_row = next(d for d in out["days"] if d["date"] == str(getdate()))
		self.assertEqual(today_row["shift_type"], self.shift_type)
		self.assertEqual(today_row["branch"], self.location)
		self.assertEqual(svc.get_my_attendance("2026-13")["code"], "OTHER")

	# -- courier remote check-out --------------------------------------------

	def test_flagged_courier_may_check_out_far_away_but_not_in(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("Employee", self.employee, "custom_checkout_anywhere", 1)
		frappe.set_user(self.user)

		refused = svc.check("IN", FAR_LAT, BRANCH_LNG)
		self.assertEqual(refused["code"], "OUT_OF_RANGE")  # IN never widened

		ok_in = svc.check("IN", BRANCH_LAT, BRANCH_LNG)
		self.assertTrue(ok_in["ok"], ok_in)
		self._age_punches()

		out = svc.check("OUT", FAR_LAT, BRANCH_LNG)
		self.assertTrue(out["ok"], out)
		self.assertEqual(out["checkin"]["log_type"], "OUT")
		self.assertTrue(out["checkin"]["remote"])
		self.assertGreater(out["checkin"]["distance_m"], 1000)
		self.assertTrue(svc.get_checkin_state()["can_checkout_anywhere"])
		self.assertTrue(svc.get_checkin_state()["last"]["remote"])

	def test_unflagged_employee_cannot_check_out_far_away(self):
		self.assertTrue(svc.check("IN", BRANCH_LAT, BRANCH_LNG)["ok"])
		self._age_punches()
		out = svc.check("OUT", FAR_LAT, BRANCH_LNG)
		self.assertEqual((out["ok"], out["code"]), (False, "OUT_OF_RANGE"))


class TestMobileDeviceRegistration(unittest.TestCase):
	"""``register_mobile_device`` with the new ``app`` argument. Rolled back."""

	def setUp(self):
		frappe.set_user("Administrator")
		self.suffix = frappe.generate_hash(length=5)
		if not frappe.get_meta("Jarz Mobile Device").has_field("app"):
			self.skipTest("Jarz Mobile Device.app not migrated on this site")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def test_staff_registration_needs_an_active_employee(self):
		token = "tok-%s-aaaaaaaaaaaaaaaaaaaa" % self.suffix
		frappe.set_user("Administrator")
		with patch.object(notifications_api, "_user_has_active_employee", return_value=False):
			with self.assertRaises(frappe.ValidationError):
				notifications_api.register_mobile_device(token=token, app="staff")

	def test_staff_registration_is_tagged_and_unknown_app_refused(self):
		token = "tok-%s-bbbbbbbbbbbbbbbbbbbb" % self.suffix
		with patch.object(notifications_api, "_user_has_active_employee", return_value=True):
			out = notifications_api.register_mobile_device(token=token, app="staff")
			self.assertTrue(out["success"])
			self.assertEqual(frappe.db.get_value("Jarz Mobile Device", out["device"], "app"), "staff")
			with self.assertRaises(frappe.ValidationError):
				notifications_api.register_mobile_device(token=token, app="mystery")

	def test_pos_registration_without_app_is_untouched(self):
		token = "tok-%s-cccccccccccccccccccc" % self.suffix
		out = notifications_api.register_mobile_device(token=token)
		self.assertTrue(out["success"])
		self.assertFalse(frappe.db.get_value("Jarz Mobile Device", out["device"], "app"))
