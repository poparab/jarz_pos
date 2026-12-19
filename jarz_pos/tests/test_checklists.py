"""Recurring checklist rules (services/checklists.py) -- pure functions, no site needed.

Pins the maths a wrong rule would get silently wrong (nothing errors, a checkpoint
just shows on the wrong day or closes at the wrong hour):

* the 04:00 business-day cutoff, and a due time below 04:00 landing on the NEXT
  calendar day;
* Daily weekday filters, Weekly (Saturday-Friday week), Monthly (incl. February),
  Once;
* generation never back-fills, never looks ahead, skips inactive templates;
* the deterministic Item name (concurrent generators insert the same row);
* late / out-of-range / overdue / missed, completion and undo refusals;
* template validation, photo sniffing, and the Arabic digest texts.

Plain ``unittest.TestCase`` with a ``frappe`` stub when frappe is not installed, like
``test_task_board`` (``python -m pytest`` works outside a bench).
"""

# ruff: noqa: RUF001  (Arabic-Indic digits are asserted on purpose)
import datetime
import sys
import types
import unittest
from types import SimpleNamespace

try:  # pragma: no cover - depends on the environment
	import frappe
except ImportError:  # pragma: no cover
	_fake = types.ModuleType("frappe")
	_fake.whitelist = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda fn: fn))
	_fake._ = lambda message: message
	_fake.local = SimpleNamespace()
	_fake.session = SimpleNamespace(user="Guest")
	_fake.db = SimpleNamespace()
	_fake.get_roles = lambda *a, **k: []
	_fake.DuplicateEntryError = type("DuplicateEntryError", (Exception,), {})
	sys.modules["frappe"] = _fake

from jarz_pos.services import checklists as cl

D = datetime.date
DT = datetime.datetime

# 2026-12-04 is a Friday.
FRI = D(2026, 12, 4)
SAT = D(2026, 12, 5)


def tpl(**overrides):
	base = {
		"name": "CHT-00001",
		"title": "Clean the fridge",
		"frequency": "Daily",
		"weekdays": "",
		"weekday": "",
		"month_day": 0,
		"once_date": None,
		"due_time": None,
		"target_type": "Location",
		"locations": [{"location": "Dokki"}],
		"users": [],
		"response_type": "Check",
		"active": 1,
	}
	base.update(overrides)
	return base


def item(**overrides):
	base = {
		"status": "Pending",
		"response_type": "Check",
		"photo_required": 0,
		"due_at": DT(2026, 12, 4, 14, 0),
		"closes_at": DT(2026, 12, 5, 4, 0),
		"done_by": None,
		"done_by_name": None,
	}
	base.update(overrides)
	return base


class TestBusinessDay(unittest.TestCase):
	def test_business_date_cutoff_at_four(self):
		self.assertEqual(cl.business_date(DT(2026, 12, 4, 10, 0)), FRI)
		self.assertEqual(cl.business_date(DT(2026, 12, 4, 4, 0)), FRI)
		self.assertEqual(cl.business_date(DT(2026, 12, 4, 3, 59, 59)), D(2026, 12, 3))
		# A branch closing at 00:30 is still on the previous business day.
		self.assertEqual(cl.business_date(DT(2026, 12, 5, 0, 30)), FRI)

	def test_business_day_end_is_next_calendar_day_four(self):
		self.assertEqual(cl.business_day_end(FRI), DT(2026, 12, 5, 4, 0))
		self.assertEqual(cl.business_day_end(D(2026, 12, 31)), DT(2027, 1, 1, 4, 0))

	def test_weeks_run_saturday_to_friday(self):
		self.assertEqual(cl.week_start(SAT), SAT)
		self.assertEqual(cl.week_start(FRI), D(2026, 11, 28))
		self.assertEqual(cl.week_start(D(2026, 12, 6)), SAT)  # Sunday
		self.assertEqual(cl.week_start(D(2026, 12, 11)), SAT)  # Friday of the next week

	def test_week_start_is_always_the_saturday_on_or_before(self):
		# Checklists keep the Saturday-to-Friday week. The branch stock count
		# moved to two periods a week on 2026-12-19, so the two rules no longer match.
		for offset in range(14):
			day = SAT + datetime.timedelta(days=offset)
			start = cl.week_start(day)
			self.assertEqual(start.weekday(), 5)
			self.assertTrue(0 <= (day - start).days <= 6)

	def test_weekday_codes(self):
		self.assertEqual(cl.weekday_code(FRI), "Fri")
		self.assertEqual(cl.weekday_code(SAT), "Sat")
		self.assertEqual(cl.weekday_code(D(2026, 12, 6)), "Sun")

	def test_parse_weekdays(self):
		self.assertEqual(cl.parse_weekdays("Mon, Sat ,sun,Mon"), ["Sat", "Sun", "Mon"])
		self.assertEqual(cl.parse_weekdays(""), [])
		self.assertEqual(cl.parse_weekdays(None), [])
		self.assertEqual(cl.parse_weekdays(["Fri", "Thu"]), ["Thu", "Fri"])
		self.assertEqual(cl.invalid_weekday_tokens("Mon,Foo"), ["Foo"])


class TestDue(unittest.TestCase):
	def test_no_due_time_is_end_of_business_day(self):
		self.assertEqual(cl.due_datetime(FRI, None), DT(2026, 12, 5, 4, 0))
		self.assertEqual(cl.due_datetime(FRI, ""), DT(2026, 12, 5, 4, 0))

	def test_due_time_after_four_stays_on_the_day(self):
		self.assertEqual(cl.due_datetime(FRI, "14:00:00"), DT(2026, 12, 4, 14, 0))
		self.assertEqual(cl.due_datetime(FRI, datetime.time(23, 30)), DT(2026, 12, 4, 23, 30))
		self.assertEqual(cl.due_datetime(FRI, datetime.timedelta(hours=4, minutes=1)), DT(2026, 12, 4, 4, 1))

	def test_due_time_exactly_four_is_the_end_of_the_day_not_the_start(self):
		self.assertEqual(cl.due_datetime(FRI, "04:00:00"), DT(2026, 12, 5, 4, 0))
		self.assertEqual(cl.due_datetime(FRI, datetime.time(4, 0)), cl.business_day_end(FRI))
		self.assertEqual(cl.due_datetime(FRI, datetime.timedelta(hours=4)), DT(2026, 12, 5, 4, 0))
		period = cl.period_for(tpl(due_time="04:00:00"), FRI)
		self.assertEqual(period["due_at"], period["closes_at"])

	def test_due_time_below_four_is_the_next_calendar_day(self):
		self.assertEqual(cl.due_datetime(FRI, "01:00:00"), DT(2026, 12, 5, 1, 0))
		self.assertEqual(cl.due_datetime(FRI, datetime.timedelta(minutes=30)), DT(2026, 12, 5, 0, 30))
		self.assertEqual(cl.due_datetime(FRI, "03:59"), DT(2026, 12, 5, 3, 59))
		self.assertEqual(cl.due_datetime(D(2026, 12, 31), "00:00:00"), DT(2027, 1, 1, 0, 0))

	def test_as_time_accepts_every_frappe_shape(self):
		self.assertEqual(cl.as_time(datetime.timedelta(hours=14, minutes=5)), datetime.time(14, 5))
		self.assertEqual(cl.as_time("9:30"), datetime.time(9, 30))
		self.assertEqual(cl.as_time("09:30:15.5"), datetime.time(9, 30, 15))
		self.assertIsNone(cl.as_time(None))
		self.assertIsNone(cl.as_time(""))
		self.assertIsNone(cl.as_time("soon"))

	def test_explicit_due_detection(self):
		self.assertFalse(cl.has_explicit_due(FRI, DT(2026, 12, 5, 4, 0)))
		self.assertTrue(cl.has_explicit_due(FRI, DT(2026, 12, 4, 14, 0)))
		self.assertTrue(cl.has_explicit_due(FRI, DT(2026, 12, 5, 1, 0)))


class TestPeriods(unittest.TestCase):
	def test_daily_every_day_when_no_weekday_filter(self):
		for offset in range(7):
			day = SAT + datetime.timedelta(days=offset)
			period = cl.period_for(tpl(), day)
			self.assertEqual(period["period_start"], day)
			self.assertEqual(period["period_end"], day)
			self.assertEqual(period["closes_at"], cl.business_day_end(day))
			self.assertEqual(period["due_at"], cl.business_day_end(day))

	def test_daily_weekday_filter(self):
		t = tpl(weekdays="Sat,Mon")
		self.assertIsNotNone(cl.period_for(t, SAT))
		self.assertIsNone(cl.period_for(t, D(2026, 12, 6)))  # Sun
		self.assertIsNotNone(cl.period_for(t, D(2026, 12, 7)))  # Mon
		self.assertIsNone(cl.period_for(t, FRI))

	def test_daily_due_time_and_after_midnight_due(self):
		period = cl.period_for(tpl(due_time="14:00:00"), FRI)
		self.assertEqual(period["due_at"], DT(2026, 12, 4, 14, 0))
		self.assertEqual(period["closes_at"], DT(2026, 12, 5, 4, 0))
		late = cl.period_for(tpl(due_time="01:00:00"), FRI)
		self.assertEqual(late["due_at"], DT(2026, 12, 5, 1, 0))
		self.assertEqual(late["closes_at"], DT(2026, 12, 5, 4, 0))
		self.assertLess(late["due_at"], late["closes_at"])

	def test_weekly_appears_on_its_day_and_runs_to_friday(self):
		t = tpl(frequency="Weekly", weekday="Mon", due_time="10:00:00")
		self.assertIsNone(cl.period_for(t, SAT))
		period = cl.period_for(t, D(2026, 12, 7))
		self.assertEqual(period["period_start"], D(2026, 12, 7))
		self.assertEqual(period["period_end"], D(2026, 12, 11))  # that week's Friday
		self.assertEqual(period["due_at"], DT(2026, 12, 7, 10, 0))
		self.assertEqual(period["closes_at"], DT(2026, 12, 12, 4, 0))

	def test_weekly_on_friday_and_saturday_edges(self):
		fri = cl.period_for(tpl(frequency="Weekly", weekday="Fri"), FRI)
		self.assertEqual((fri["period_start"], fri["period_end"]), (FRI, FRI))
		self.assertEqual(fri["closes_at"], DT(2026, 12, 5, 4, 0))
		sat = cl.period_for(tpl(frequency="Weekly", weekday="Sat"), SAT)
		self.assertEqual(sat["period_end"], D(2026, 12, 11))

	def test_weekly_default_due_is_end_of_the_appear_day_not_the_week(self):
		period = cl.period_for(tpl(frequency="Weekly", weekday="Sat"), SAT)
		self.assertEqual(period["due_at"], DT(2026, 12, 6, 4, 0))
		self.assertEqual(period["closes_at"], DT(2026, 12, 12, 4, 0))

	def test_monthly_appears_on_its_day_and_runs_to_month_end(self):
		t = tpl(frequency="Monthly", month_day=5)
		self.assertIsNone(cl.period_for(t, D(2026, 12, 4)))
		period = cl.period_for(t, D(2026, 12, 5))
		self.assertEqual(period["period_end"], D(2026, 12, 31))
		self.assertEqual(period["closes_at"], DT(2027, 1, 1, 4, 0))

	def test_monthly_february_and_the_28th(self):
		t = tpl(frequency="Monthly", month_day=28)
		self.assertEqual(cl.period_for(t, D(2027, 2, 28))["period_end"], D(2027, 2, 28))
		self.assertEqual(cl.period_for(t, D(2028, 2, 28))["period_end"], D(2028, 2, 29))  # leap year
		self.assertIsNone(cl.period_for(tpl(frequency="Monthly", month_day=29), D(2026, 12, 29)))
		self.assertIsNone(cl.period_for(tpl(frequency="Monthly", month_day=0), D(2026, 12, 1)))

	def test_once(self):
		t = tpl(frequency="Once", once_date="2026-12-10")
		self.assertIsNone(cl.period_for(t, D(2026, 12, 9)))
		period = cl.period_for(t, D(2026, 12, 10))
		self.assertEqual((period["period_start"], period["period_end"]), (D(2026, 12, 10), D(2026, 12, 10)))
		self.assertEqual(period["closes_at"], DT(2026, 12, 11, 4, 0))
		self.assertIsNone(cl.period_for(t, D(2026, 12, 11)))

	def test_unknown_frequency_yields_nothing(self):
		self.assertIsNone(cl.period_for(tpl(frequency="Yearly"), FRI))


class TestPlanItems(unittest.TestCase):
	def test_one_item_per_location_with_deterministic_names(self):
		t = tpl(locations=[{"location": "Dokki"}, {"location": "Factory"}, {"location": "Dokki"}])
		rows = cl.plan_items(t, FRI)
		self.assertEqual([r["location"] for r in rows], ["Dokki", "Factory"])
		self.assertTrue(all(r["assigned_user"] is None for r in rows))
		again = cl.plan_items(t, FRI)
		self.assertEqual([r["name"] for r in rows], [r["name"] for r in again])
		self.assertEqual(len({r["name"] for r in rows}), 2)

	def test_person_targets(self):
		t = tpl(target_type="Person", users=[{"user": "a@x.com"}], locations=[{"location": "Dokki"}])
		rows = cl.plan_items(t, FRI)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["assigned_user"], "a@x.com")
		self.assertIsNone(rows[0]["location"])

	def test_item_name_shape_and_inputs(self):
		name = cl.item_name("CHT-00001", "Dokki", FRI)
		self.assertRegex(name, r"^CHI-[0-9a-f]{16}$")
		self.assertEqual(name, cl.item_name("CHT-00001", "Dokki", FRI))
		self.assertNotEqual(name, cl.item_name("CHT-00001", "Dokki", SAT))
		self.assertNotEqual(name, cl.item_name("CHT-00001", "Nasr", FRI))
		self.assertNotEqual(name, cl.item_name("CHT-00002", "Dokki", FRI))

	def test_no_backfill_before_the_template_existed(self):
		self.assertEqual(cl.plan_items(tpl(), FRI, created_on=SAT), [])
		self.assertEqual(len(cl.plan_items(tpl(), FRI, created_on=FRI)), 1)
		self.assertEqual(len(cl.plan_items(tpl(), SAT, created_on=FRI)), 1)

	def test_weekly_created_after_its_appear_day_waits_for_next_week(self):
		t = tpl(frequency="Weekly", weekday="Sat")
		# created Monday 7 Dec: Saturday 12 Dec is its first appear-day; nothing on the days between.
		created = D(2026, 12, 7)
		for offset in range(1, 5):
			self.assertEqual(cl.plan_items(t, created + datetime.timedelta(days=offset), created), [])
		self.assertEqual(len(cl.plan_items(t, D(2026, 12, 12), created)), 1)

	def test_inactive_template_yields_nothing(self):
		self.assertEqual(cl.plan_items(tpl(active=0), FRI), [])

	def test_template_without_targets_yields_nothing(self):
		self.assertEqual(cl.plan_items(tpl(locations=[]), FRI), [])

	def test_snapshot_keeps_blank_bounds_blank(self):
		snap = cl.item_snapshot(tpl(response_type="Reading", reading_min=0, reading_max=8, has_reading_max=1))
		self.assertIsNone(snap["reading_min"])
		self.assertEqual(snap["reading_max"], 8.0)
		snap = cl.item_snapshot(tpl(reading_min=0, has_reading_min=1, reading_max=0))
		self.assertEqual(snap["reading_min"], 0.0)  # an explicit zero minimum
		self.assertIsNone(snap["reading_max"])


class TestItemState(unittest.TestCase):
	def test_late_only_after_due(self):
		due = DT(2026, 12, 4, 14, 0)
		self.assertFalse(cl.is_late(DT(2026, 12, 4, 14, 0), due))
		self.assertFalse(cl.is_late(DT(2026, 12, 4, 13, 59), due))
		self.assertTrue(cl.is_late(DT(2026, 12, 4, 14, 1), due))
		self.assertFalse(cl.is_late(None, due))
		self.assertFalse(cl.is_late(DT(2026, 12, 4, 14, 1), None))

	def test_out_of_range_bounds(self):
		self.assertFalse(cl.is_out_of_range(4, 0, 8))
		self.assertFalse(cl.is_out_of_range(0, 0, 8))
		self.assertFalse(cl.is_out_of_range(8, 0, 8))
		self.assertTrue(cl.is_out_of_range(8.01, 0, 8))
		self.assertTrue(cl.is_out_of_range(-0.5, 0, 8))
		self.assertTrue(cl.is_out_of_range(9, None, 8))
		self.assertFalse(cl.is_out_of_range(-100, None, 8))
		self.assertTrue(cl.is_out_of_range(-1, 0, None))
		self.assertFalse(cl.is_out_of_range(100, 0, None))
		self.assertFalse(cl.is_out_of_range(100, None, None))
		self.assertFalse(cl.is_out_of_range(None, 0, 8))

	def test_bound_needs_its_flag(self):
		self.assertIsNone(cl.bound(0, 0))
		self.assertEqual(cl.bound(0, 1), 0.0)
		self.assertEqual(cl.bound("5.5", 1), 5.5)
		self.assertIsNone(cl.bound(None, 1))

	def test_overdue_and_missed(self):
		it = item()
		self.assertFalse(cl.is_overdue(it, DT(2026, 12, 4, 13, 0)))
		self.assertTrue(cl.is_overdue(it, DT(2026, 12, 4, 14, 1)))
		self.assertTrue(cl.is_overdue(it, DT(2026, 12, 5, 3, 59)))
		# Closed items are Missed, not overdue.
		self.assertFalse(cl.is_overdue(it, DT(2026, 12, 5, 4, 0)))
		self.assertTrue(cl.should_mark_missed(it, DT(2026, 12, 5, 4, 0)))
		self.assertFalse(cl.should_mark_missed(it, DT(2026, 12, 5, 3, 59)))
		self.assertFalse(cl.should_mark_missed(item(status="Done"), DT(2026, 12, 6, 0, 0)))
		self.assertFalse(cl.is_overdue(item(status="Done"), DT(2026, 12, 4, 15, 0)))

	def test_default_due_item_never_overdue_before_it_closes(self):
		# No due time: due == closes, so the day simply ends in Missed.
		it = item(due_at=DT(2026, 12, 5, 4, 0))
		self.assertFalse(cl.is_overdue(it, DT(2026, 12, 5, 3, 59)))
		self.assertTrue(cl.should_mark_missed(it, DT(2026, 12, 5, 4, 0)))


class TestCompletion(unittest.TestCase):
	NOW = DT(2026, 12, 4, 15, 0)

	def test_plain_check_is_fine(self):
		self.assertIsNone(cl.completion_error(item(), self.NOW))

	def test_done_item_names_who_did_it(self):
		msg = cl.completion_error(item(status="Done", done_by_name="Mona"), self.NOW)
		self.assertEqual(msg, "Already done by Mona")

	def test_closed_item_refused(self):
		self.assertEqual(cl.completion_error(item(), DT(2026, 12, 5, 4, 0)), cl.MSG_CLOSED)
		self.assertEqual(cl.completion_error(item(status="Missed"), self.NOW), cl.MSG_CLOSED)

	def test_reading_needs_a_number(self):
		it = item(response_type="Reading")
		self.assertEqual(cl.completion_error(it, self.NOW), "A reading is required")
		self.assertEqual(cl.completion_error(it, self.NOW, value=""), "A reading is required")
		self.assertEqual(cl.completion_error(it, self.NOW, value="warm"), "The reading must be a number")
		self.assertEqual(cl.completion_error(it, self.NOW, value="nan"), "The reading must be a number")
		self.assertIsNone(cl.completion_error(it, self.NOW, value="4"))
		self.assertIsNone(cl.completion_error(it, self.NOW, value=0))
		self.assertIsNone(cl.completion_error(it, self.NOW, value="3,5"))

	def test_photo_required(self):
		it = item(photo_required=1)
		self.assertEqual(cl.completion_error(it, self.NOW), "A photo is required")
		self.assertIsNone(cl.completion_error(it, self.NOW, has_photo=True))

	def test_undo_rules(self):
		done = item(status="Done")
		self.assertIsNone(cl.undo_error(done, self.NOW))
		self.assertEqual(cl.undo_error(done, DT(2026, 12, 5, 4, 0)), cl.MSG_CLOSED)
		self.assertEqual(cl.undo_error(item(), self.NOW), "Only a done checkpoint can be undone")


class TestTemplateValidation(unittest.TestCase):
	def ok(self, **kw):
		return cl.template_error(tpl(**kw))

	def test_valid_templates(self):
		self.assertIsNone(self.ok())
		self.assertIsNone(self.ok(weekdays="Sat,Mon"))
		self.assertIsNone(self.ok(frequency="Weekly", weekday="Sun"))
		self.assertIsNone(self.ok(frequency="Monthly", month_day=28))
		self.assertIsNone(self.ok(frequency="Once", once_date="2026-12-10"))
		self.assertIsNone(self.ok(target_type="Person", users=[{"user": "a@x.com"}], locations=[]))
		self.assertIsNone(self.ok(response_type="Reading", reading_min=0, reading_max=8))
		self.assertIsNone(self.ok(response_type="Reading", reading_min=None, reading_max=8))
		self.assertIsNone(self.ok(due_time="01:00:00"))

	def test_refusals(self):
		self.assertEqual(self.ok(title="   "), "Title is required")
		self.assertIn("how often", self.ok(frequency="Never"))
		self.assertIn("Unknown weekday", self.ok(weekdays="Mon,Xyz"))
		self.assertIn("weekday", self.ok(frequency="Weekly", weekday=""))
		self.assertIn("Day of month", self.ok(frequency="Monthly", month_day=0))
		self.assertIn("Day of month", self.ok(frequency="Monthly", month_day=29))
		self.assertIn("Day of month", self.ok(frequency="Monthly", month_day=3.5))
		self.assertIn("date", self.ok(frequency="Once", once_date=None))
		self.assertEqual(self.ok(locations=[]), "Choose at least one location")
		self.assertEqual(self.ok(target_type="Person", users=[]), "Choose at least one person")
		self.assertIn("who does it", self.ok(target_type="Team"))
		self.assertIn("response", self.ok(response_type="Essay"))
		self.assertIn("minimum", self.ok(response_type="Reading", reading_min=9, reading_max=8))
		self.assertIn("numbers", self.ok(response_type="Reading", reading_min="cold"))
		self.assertIn("Due time", self.ok(due_time="later"))

	def test_once_in_the_past_refused_only_when_today_is_given(self):
		past = tpl(frequency="Once", once_date="2026-12-01")
		self.assertIsNone(cl.template_error(past))
		self.assertEqual(cl.template_error(past, FRI), "That date has already passed")
		self.assertIsNone(cl.template_error(tpl(frequency="Once", once_date="2026-12-04"), FRI))

	def test_schedule_signature_changes_only_with_schedule_or_targets(self):
		base = cl.schedule_signature(tpl())
		self.assertEqual(
			base, cl.schedule_signature(tpl(title="New text", instructions="x", photo_required=1))
		)
		for change in (
			{"frequency": "Weekly", "weekday": "Mon"},
			{"weekdays": "Mon"},
			{"due_time": "10:00:00"},
			{"locations": [{"location": "Dokki"}, {"location": "Nasr"}]},
			{"target_type": "Person", "users": [{"user": "a@x.com"}]},
		):
			self.assertNotEqual(base, cl.schedule_signature(tpl(**change)), change)

	def test_schedule_label(self):
		self.assertEqual(cl.schedule_label(tpl()), "Daily")
		self.assertEqual(cl.schedule_label(tpl(weekdays="Mon,Sat")), "Daily Sat,Mon")
		self.assertEqual(
			cl.schedule_label(tpl(frequency="Weekly", weekday="Mon", due_time="14:00:00")),
			"Weekly Mon by 14:00",
		)
		self.assertEqual(cl.schedule_label(tpl(frequency="Monthly", month_day=5)), "Monthly day 5")


class TestQuietHours(unittest.TestCase):
	def test_manager_digests_only_from_nine_to_midnight(self):
		for hour, allowed in (
			(0, False),
			(3, False),
			(4, False),
			(8, False),
			(9, True),
			(13, True),
			(23, True),
		):
			self.assertEqual(cl.manager_digest_allowed(DT(2026, 12, 4, hour, 59)), allowed, hour)
		self.assertFalse(cl.manager_digest_allowed(DT(2026, 12, 4, 8, 59, 59)))
		self.assertTrue(cl.manager_digest_allowed(DT(2026, 12, 4, 9, 0)))

	def test_missed_text_can_say_yesterday(self):
		today = cl.digest_text(cl.EV_MISSED, 2, "دقي")[1]
		yesterday = cl.digest_text(cl.EV_MISSED, 2, "دقي", yesterday=True)[1]
		self.assertNotIn("أمس", today)
		self.assertIn("أمس", yesterday)


class TestPhotoSniff(unittest.TestCase):
	PNG = bytes.fromhex(
		"89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
		"0000000d49444154789c6360f8cfc0f01f0005000201a5f645400000000049454e44ae426082"
	)

	def test_formats(self):
		self.assertEqual(cl.sniff_image_ext(self.PNG), ".png")
		self.assertEqual(cl.sniff_image_ext(b"\xff\xd8\xff\xe0abcd"), ".jpg")
		self.assertEqual(cl.sniff_image_ext(b"RIFF\x00\x00\x00\x00WEBPVP8 "), ".webp")
		self.assertEqual(cl.sniff_image_ext(b"\x00\x00\x00\x18ftypheic\x00\x00"), ".heic")

	def test_non_images_refused(self):
		self.assertIsNone(cl.sniff_image_ext(b"<html><script>alert(1)</script>"))
		self.assertIsNone(cl.sniff_image_ext(b"<svg xmlns='http://www.w3.org/2000/svg'/>"))
		self.assertIsNone(cl.sniff_image_ext(b"%PDF-1.7"))
		self.assertIsNone(cl.sniff_image_ext(b""))

	def test_allowed_extensions_are_photos_only(self):
		self.assertEqual(cl.PHOTO_EXTENSIONS, {".jpg", ".jpeg", ".png", ".webp", ".heic"})


class TestArabicTexts(unittest.TestCase):
	def test_counts(self):
		self.assertEqual(cl.ar_number(2026), "٢٠٢٦")
		self.assertEqual(cl.ar_tasks(1), "مهمة واحدة")
		self.assertEqual(cl.ar_tasks(2), "مهمتان")
		self.assertEqual(cl.ar_tasks(3), "٣ مهام")
		self.assertEqual(cl.ar_tasks(10), "١٠ مهام")
		self.assertEqual(cl.ar_tasks(11), "١١ مهمة")

	def test_due_soon_matches_the_contract_example(self):
		title, body = cl.digest_text(cl.EV_DUE_SOON, 3, "دقي")
		self.assertEqual(title, "تذكير بمهام اليوم")
		self.assertEqual(body, "٣ مهام في دقي مطلوبة خلال ساعة")

	def test_other_digests(self):
		self.assertEqual(cl.digest_text(cl.EV_OVERDUE, 2, "دقي"), ("مهام متأخرة", "مهمتان متأخرة في دقي"))
		self.assertEqual(cl.digest_text(cl.EV_MISSED, 1, "المصنع")[0], "مهام فائتة")
		person = cl.digest_text(cl.EV_DUE_SOON, 1, "Mona", person=True)
		self.assertEqual(person[1], "مهمة واحدة مطلوبة منك خلال ساعة")

	def test_out_of_range_text(self):
		title, body = cl.out_of_range_text("حرارة الثلاجة", "دقي", 12.5, "°C", 0, 8)
		self.assertEqual(title, "قراءة خارج النطاق")
		self.assertIn("١٢.٥", body)
		self.assertIn("المسموح ٠ إلى ٨", body)
		self.assertIn("°C", body)


class TestCycleSteps(unittest.TestCase):
	"""The scheduler steps with the database mocked: bookkeeping is written BEFORE the push."""

	def setUp(self):
		from unittest.mock import MagicMock, patch

		from jarz_pos.services import checklist_cycle as cc

		self.cc = cc
		self.patch = patch
		self.MagicMock = MagicMock
		self.events = []
		self.today = FRI
		self.now = DT(2026, 12, 4, 13, 30)

	def _run(self, step, rows, staff=("cash@x.com",), alert=("mgr@x.com",)):
		cc = self.cc
		summary = {"generated": 0, "due_soon": 0, "overdue": 0, "missed": 0, "pushes": 0, "errors": 0}
		db = self.MagicMock()
		db.set_value.side_effect = lambda *a, **k: self.events.append(("mark", a[1], a[2]))
		fake_frappe = self.MagicMock()
		# Each _select call gets the next batch (the missed step selects twice).
		batches = iter(rows if rows and isinstance(rows[0], list) else [rows])
		fake_frappe.get_all.side_effect = lambda *a, **k: next(batches, [])
		fake_frappe.db = db
		with (
			self.patch.object(cc, "frappe", fake_frappe),
			self.patch.object(cc.cl, "staff_today", return_value=list(staff)),
			self.patch.object(cc.cl, "alert_recipients", return_value=list(alert)),
			self.patch.object(cc.cl, "location_label", side_effect=lambda x: x),
			self.patch.object(
				cc,
				"_queue",
				side_effect=lambda *a, **k: self.events.append(("push", a[0], tuple(a[2]), a[4])) or True,
			),
		):
			step(self.now, self.today, summary)
		return summary

	def row(self, name, **kw):
		base = {
			"name": name,
			"title": "T",
			"location": "Dokki",
			"assigned_user": None,
			"status": "Pending",
			"period_start": FRI,
			"due_at": DT(2026, 12, 4, 14, 0),
			"closes_at": DT(2026, 12, 5, 4, 0),
			"reminded_due_soon": 0,
			"alerted_overdue": 0,
			"alerted_missed": 0,
		}
		base.update(kw)
		return base

	def test_due_soon_one_digest_per_location_marks_first(self):
		rows = [self.row("A"), self.row("B"), self.row("C", location="Factory")]
		summary = self._run(self.cc._step_due_soon, rows)
		self.assertEqual(summary["due_soon"], 3)
		self.assertEqual(summary["pushes"], 2)
		pushes_text = " | ".join(e[3] for e in self.events if e[0] == "push")
		kinds = [e[0] for e in self.events]
		self.assertEqual(kinds, ["mark", "mark", "mark", "push", "push"])
		self.assertTrue(all(e[2] == ("cash@x.com",) for e in self.events if e[0] == "push"))
		self.assertIn("مهمتان في Dokki", pushes_text)

	def test_due_soon_skips_end_of_day_defaults(self):
		rows = [self.row("A", due_at=DT(2026, 12, 5, 4, 0))]
		summary = self._run(self.cc._step_due_soon, rows)
		self.assertEqual(summary["due_soon"], 0)
		self.assertEqual(self.events, [])

	def test_overdue_goes_to_the_alert_recipients(self):
		summary = self._run(self.cc._step_overdue, [self.row("A")])
		self.assertEqual(summary["overdue"], 1)
		self.assertEqual(self.events[-1][2], ("mgr@x.com",))

	def test_overdue_is_silent_and_unflagged_in_quiet_hours(self):
		self.now = DT(2026, 12, 5, 4, 5)
		summary = self._run(self.cc._step_overdue, [self.row("A", due_at=DT(2026, 12, 5, 4, 0))])
		self.assertEqual(summary["overdue"], 0)
		self.assertEqual(self.events, [])  # nothing marked, nothing sent
		self.now = DT(2026, 12, 5, 9, 0)
		summary = self._run(self.cc._step_overdue, [self.row("A", due_at=DT(2026, 12, 5, 4, 0))])
		self.assertEqual(summary["overdue"], 1)  # the first run after 09:00 announces it

	def test_missed_closes_at_night_but_the_digest_waits_for_nine(self):
		self.now = DT(2026, 12, 5, 4, 5)
		closing = [self.row("A"), self.row("B", alerted_overdue=1)]
		summary = self._run(self.cc._step_missed, [closing])
		self.assertEqual(summary["missed"], 2)
		self.assertEqual([e for e in self.events if e[0] == "push"], [])
		marks = [e for e in self.events if e[0] == "mark"]
		self.assertEqual(marks, [("mark", "A", {"status": "Missed"}), ("mark", "B", {"status": "Missed"})])
		self.assertNotIn("alerted_missed", str(marks))

	def test_missed_digest_goes_out_after_nine_for_unannounced_missed_items(self):
		self.now = DT(2026, 12, 5, 9, 30)
		self.today = D(2026, 12, 5)
		# 1st batch: nothing left to close; 2nd: Missed rows never announced.
		summary = self._run(self.cc._step_missed, [[], [self.row("A", status="Missed")]])
		self.assertEqual(summary["missed"], 0)
		pushes = [e for e in self.events if e[0] == "push"]
		self.assertEqual(len(pushes), 1)
		self.assertIn("أمس", pushes[0][3])  # the item belongs to yesterday's business day
		self.assertIn(("mark", "A", {"alerted_missed": 1}), self.events)

	def test_person_items_notify_the_person(self):
		rows = [self.row("A", location=None, assigned_user="mona@x.com")]
		with self.patch.object(self.cc.cl, "user_full_name", return_value="Mona"):
			summary = self._run(self.cc._step_due_soon, rows)
		self.assertEqual(summary["pushes"], 1)
		self.assertEqual(self.events[-1][2], ("mona@x.com",))


if __name__ == "__main__":  # pragma: no cover
	unittest.main()
