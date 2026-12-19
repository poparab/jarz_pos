"""Recurring checklists: periods, due times, who ticks what (feature ``checklists``).

The contract is ``.scratch/task_board/CHECKLIST_CONTRACT.md``. Same split as
``services/task_board.py``:

* **Pure rules** (top half): business-day maths, when a template produces an
  Item, due / closes / late / out-of-range, completion and template validation,
  the Arabic digest texts. stdlib only, no database -- ``tests/test_checklists.py``
  pins them with plain unittest.
* **Lookups** (bottom half): scope (which locations a person works at / may
  manage), alert recipients, and idempotent Item generation. The API
  (``api/checklists.py``) and the scheduler (``services/checklist_cycle.py``)
  both go through these so they cannot disagree.

The business day runs 04:00 -> 04:00 of the next calendar day (branches close
around 00:30). A due time below 04:00 therefore belongs to the NEXT calendar
day of its business date. Weeks are Saturday-Friday.
"""

# ruff: noqa: RUF001, RUF002  (Arabic-Indic digits are the point of the Arabic texts)
from __future__ import annotations

import calendar
import datetime
import hashlib
import math
from collections.abc import Iterable
from typing import Any

import frappe

from jarz_pos.constants import ROLES

# ── DocTypes ────────────────────────────────────────────────────────────────

TEMPLATE_DOCTYPE = "Jarz Checklist Template"
ITEM_DOCTYPE = "Jarz Checklist Item"

# ── Constants ───────────────────────────────────────────────────────────────

BUSINESS_DAY_START_HOUR = 4
TITLE_MAX_LENGTH = 140

FREQ_DAILY = "Daily"
FREQ_WEEKLY = "Weekly"
FREQ_MONTHLY = "Monthly"
FREQ_ONCE = "Once"
FREQUENCIES: tuple[str, ...] = (FREQ_DAILY, FREQ_WEEKLY, FREQ_MONTHLY, FREQ_ONCE)

TARGET_LOCATION = "Location"
TARGET_PERSON = "Person"
TARGET_TYPES: tuple[str, ...] = (TARGET_LOCATION, TARGET_PERSON)

RESP_CHECK = "Check"
RESP_READING = "Reading"
RESPONSE_TYPES: tuple[str, ...] = (RESP_CHECK, RESP_READING)

ST_PENDING = "Pending"
ST_DONE = "Done"
ST_MISSED = "Missed"
STATUSES: tuple[str, ...] = (ST_PENDING, ST_DONE, ST_MISSED)

#: Saturday-first, the order of the working week here.
WEEKDAY_CODES: tuple[str, ...] = ("Sat", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri")
_PY_WEEKDAY_TO_CODE = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat", 6: "Sun"}

MONTH_DAY_MAX = 28
#: Push events (data payload of a ``checklist_notification``). Wire contract.
EV_DUE_SOON = "due_soon"
EV_OVERDUE = "overdue"
EV_MISSED = "missed"
EV_OUT_OF_RANGE = "out_of_range"
#: Events that go to the staff on the floor; the rest go to the alert recipients.
STAFF_EVENTS = frozenset({EV_DUE_SOON})

#: Photos on a checkpoint are photos only.
PHOTO_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".heic"})
DUE_SOON_WINDOW_MINUTES = 60
#: Hard cap per cycle step so a backlog can never crowd the scheduler slot.
CYCLE_BATCH_CAP = 2000
COMPLIANCE_MAX_DAYS = 62
COMPLIANCE_ITEMS_CAP = 500
COMPLIANCE_PROBLEMS_CAP = 200

#: Manager digests (overdue / missed) are only sent from this local hour (site
#: time, Africa/Cairo) to midnight: the business day rolls over at 04:00 and
#: nobody wants every manager woken by a day's worth of "missed".
MANAGER_DIGEST_FROM_HOUR = 9
#: A missed digest never reaches further back than this (a backlog is not news).
MISSED_DIGEST_LOOKBACK_DAYS = 2

MSG_CLOSED = "This checkpoint has closed"


# ═══════════════════════════════════════════════════════════════════════════
# Pure rules
# ═══════════════════════════════════════════════════════════════════════════


def _val(obj: Any, key: str, default: Any = None) -> Any:
	if obj is None:
		return default
	getter = getattr(obj, "get", None)
	value = getter(key) if callable(getter) else getattr(obj, key, None)
	return default if value is None else value


def _flag(value: Any) -> bool:
	try:
		return bool(int(value or 0))
	except (TypeError, ValueError):
		return bool(value)


def as_date(value: Any) -> datetime.date | None:
	if not value:
		return None
	if isinstance(value, datetime.datetime):
		return value.date()
	if isinstance(value, datetime.date):
		return value
	try:
		return datetime.date.fromisoformat(str(value)[:10])
	except ValueError:
		return None


def as_datetime(value: Any) -> datetime.datetime | None:
	if not value:
		return None
	if isinstance(value, datetime.datetime):
		return value
	if isinstance(value, datetime.date):
		return datetime.datetime.combine(value, datetime.time())
	text = str(value).strip().replace("T", " ")
	for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
		try:
			return datetime.datetime.strptime(text, fmt)
		except ValueError:
			continue
	return None


def as_time(value: Any) -> datetime.time | None:
	"""A Frappe Time value (timedelta, time or 'HH:MM[:SS]') as a ``datetime.time``."""
	if value in (None, ""):
		return None
	if isinstance(value, datetime.datetime):
		return value.time().replace(microsecond=0)
	if isinstance(value, datetime.time):
		return value.replace(microsecond=0)
	if isinstance(value, datetime.timedelta):
		seconds = int(value.total_seconds()) % 86400
		return datetime.time(seconds // 3600, (seconds % 3600) // 60, seconds % 60)
	parts = str(value).strip().split(":")
	try:
		hour = int(parts[0])
		minute = int(parts[1]) if len(parts) > 1 else 0
		second = int(float(parts[2])) if len(parts) > 2 else 0
		return datetime.time(hour, minute, second)
	except (ValueError, IndexError):
		return None


def as_number(value: Any) -> float | None:
	"""A finite float, or None for blank / non-numeric / NaN / infinity."""
	if value is None or isinstance(value, bool):
		return None
	if isinstance(value, str):
		value = value.strip().replace(",", ".")
		if not value:
			return None
	try:
		number = float(value)
	except (TypeError, ValueError):
		return None
	return number if math.isfinite(number) else None


def bound(value: Any, has_flag: Any) -> float | None:
	"""A reading bound: ``value`` only when its ``has_*`` flag is up (blank Floats are stored as 0)."""
	return as_number(value) if _flag(has_flag) else None


# ── Business day ────────────────────────────────────────────────────────────


def business_date(now: datetime.datetime) -> datetime.date:
	"""The business day *now* belongs to: ``(now - 4h).date()``."""
	return (now - datetime.timedelta(hours=BUSINESS_DAY_START_HOUR)).date()


def business_day_end(day: datetime.date) -> datetime.datetime:
	"""The instant business day *day* ends: 04:00 the next calendar day."""
	return datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(BUSINESS_DAY_START_HOUR))


def week_start(day: datetime.date) -> datetime.date:
	"""The Saturday starting the Saturday-Friday week that contains *day*.

	Not the branch stock count's rule any more: that one runs two periods a
	week (Sat-Tue, Wed-Fri) since 2026-12-19.
	"""
	return day - datetime.timedelta(days=(day.weekday() - 5) % 7)


def weekday_code(day: datetime.date) -> str:
	return _PY_WEEKDAY_TO_CODE[day.weekday()]


def parse_weekdays(value: Any) -> list[str]:
	"""Valid weekday codes from a comma / space separated string or list, Saturday-first, de-duplicated."""
	if isinstance(value, str):
		tokens = value.replace(";", ",").replace(" ", ",").split(",")
	else:
		tokens = list(value or [])
	lookup = {code.lower(): code for code in WEEKDAY_CODES}
	wanted = {lookup[t.strip().lower()[:3]] for t in map(str, tokens) if t.strip().lower()[:3] in lookup}
	return [code for code in WEEKDAY_CODES if code in wanted]


def invalid_weekday_tokens(value: Any) -> list[str]:
	if isinstance(value, str):
		tokens = value.replace(";", ",").replace(" ", ",").split(",")
	else:
		tokens = list(value or [])
	lookup = {code.lower() for code in WEEKDAY_CODES}
	return [str(t).strip() for t in tokens if str(t).strip() and str(t).strip().lower() not in lookup]


# ── Periods ─────────────────────────────────────────────────────────────────


def due_datetime(day: datetime.date, due_time: Any) -> datetime.datetime:
	"""When a checkpoint appearing on business date *day* is due.

	No due time -> end of that business day. A due time AT or below 04:00 is
	after midnight (04:00 itself is the END of the day, not its start), so it
	falls on the next calendar day of *day*.
	"""
	t = as_time(due_time)
	if t is None:
		return business_day_end(day)
	after_midnight = t <= datetime.time(BUSINESS_DAY_START_HOUR)
	calendar_day = day + datetime.timedelta(days=1) if after_midnight else day
	return datetime.datetime.combine(calendar_day, t)


def has_explicit_due(period_start: datetime.date, due_at: Any) -> bool:
	"""True when the Item has a real "do it by" time rather than the end-of-day default."""
	due = as_datetime(due_at)
	return bool(due and due != business_day_end(period_start))


def period_for(template: Any, today: datetime.date) -> dict[str, Any] | None:
	"""The period the template starts on business date *today*, or None.

	``{"period_start", "period_end", "due_at", "closes_at"}``. A template only
	produces an Item ON its appear-day (Weekly/Monthly are not back-filled
	later in the period): a template created after this period's appear-day
	starts with the next period.
	"""
	frequency = _val(template, "frequency")
	due_time = _val(template, "due_time")
	end: datetime.date | None = None

	if frequency == FREQ_DAILY:
		days = parse_weekdays(_val(template, "weekdays", ""))
		if days and weekday_code(today) not in days:
			return None
		end = today
	elif frequency == FREQ_WEEKLY:
		if weekday_code(today) != _val(template, "weekday"):
			return None
		end = week_start(today) + datetime.timedelta(days=6)
	elif frequency == FREQ_MONTHLY:
		month_day = int(as_number(_val(template, "month_day")) or 0)
		if not 1 <= month_day <= MONTH_DAY_MAX or today.day != month_day:
			return None
		end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
	elif frequency == FREQ_ONCE:
		if as_date(_val(template, "once_date")) != today:
			return None
		end = today
	if end is None:
		return None
	return {
		"period_start": today,
		"period_end": end,
		"due_at": due_datetime(today, due_time),
		"closes_at": business_day_end(end),
	}


def item_name(template_name: str, target: str, period_start: datetime.date) -> str:
	"""Deterministic Item name: ``CHI-`` + first 16 hex of md5(template|target|period_start)."""
	raw = f"{template_name}|{target}|{period_start.isoformat()}"
	return "CHI-" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]  # an id, not security


def template_targets(template: Any) -> list[tuple[str, str]]:
	"""``[(kind, target)]``: ('location', Shift Location) or ('user', User), de-duplicated, in order."""
	out: list[tuple[str, str]] = []
	if _val(template, "target_type") == TARGET_PERSON:
		for row in _val(template, "users", []) or []:
			user = str(_val(row, "user") or (row if isinstance(row, str) else "") or "").strip()
			if user and ("user", user) not in out:
				out.append(("user", user))
	else:
		for row in _val(template, "locations", []) or []:
			loc = str(_val(row, "location") or (row if isinstance(row, str) else "") or "").strip()
			if loc and ("location", loc) not in out:
				out.append(("location", loc))
	return out


def plan_items(
	template: Any, today: datetime.date, created_on: datetime.date | None = None
) -> list[dict[str, Any]]:
	"""The Items *template* yields on business date *today* (none when inactive / not its day).

	Never back-fills before the template existed (*created_on*) and never
	looks ahead: only the period that STARTS today.
	"""
	if not _flag(_val(template, "active", 1)):
		return []
	if created_on and today < created_on:
		return []
	period = period_for(template, today)
	if not period:
		return []
	name = str(_val(template, "name") or "")
	rows = []
	for kind, target in template_targets(template):
		rows.append(
			{
				"name": item_name(name, target, period["period_start"]),
				"template": name,
				"location": target if kind == "location" else None,
				"assigned_user": target if kind == "user" else None,
				**period,
			}
		)
	return rows


def item_snapshot(template: Any) -> dict[str, Any]:
	"""The template fields an Item copies when it is made (and refreshes while Pending)."""
	return {
		"title": " ".join(str(_val(template, "title") or "").split())[:TITLE_MAX_LENGTH],
		"instructions": _val(template, "instructions"),
		"frequency": _val(template, "frequency"),
		"response_type": _val(template, "response_type") or RESP_CHECK,
		"reading_unit": _val(template, "reading_unit"),
		"reading_min": bound(_val(template, "reading_min"), _val(template, "has_reading_min")),
		"reading_max": bound(_val(template, "reading_max"), _val(template, "has_reading_max")),
		"photo_required": 1 if _flag(_val(template, "photo_required")) else 0,
	}


# ── State of one Item ───────────────────────────────────────────────────────


def is_late(done_at: Any, due_at: Any) -> bool:
	done, due = as_datetime(done_at), as_datetime(due_at)
	return bool(done and due and done > due)


def is_out_of_range(value: Any, minimum: Any = None, maximum: Any = None) -> bool:
	"""True when *value* lies outside ``[minimum, maximum]``; a blank bound is open."""
	number = as_number(value)
	if number is None:
		return False
	low, high = as_number(minimum), as_number(maximum)
	return (low is not None and number < low) or (high is not None and number > high)


def manager_digest_allowed(now: datetime.datetime) -> bool:
	"""Manager digests go out 09:00 -> 23:59 local time only (quiet hours otherwise)."""
	return now.hour >= MANAGER_DIGEST_FROM_HOUR


def is_closed(item: Any, now: datetime.datetime) -> bool:
	closes = as_datetime(_val(item, "closes_at"))
	return bool(closes and now >= closes)


def is_overdue(item: Any, now: datetime.datetime) -> bool:
	"""Pending, past its due time and still open (once closed it is Missed, not overdue)."""
	if _val(item, "status") != ST_PENDING:
		return False
	due = as_datetime(_val(item, "due_at"))
	return bool(due and now > due) and not is_closed(item, now)


def should_mark_missed(item: Any, now: datetime.datetime) -> bool:
	return _val(item, "status") == ST_PENDING and is_closed(item, now)


def completion_error(
	item: Any, now: datetime.datetime, value: Any = None, has_photo: bool = False
) -> str | None:
	"""Why this Item cannot be completed as asked, or None. A validation message."""
	status = _val(item, "status")
	if status == ST_DONE:
		who = _val(item, "done_by_name") or _val(item, "done_by") or ""
		return f"Already done by {who}".strip() if who else "Already done"
	if status != ST_PENDING or is_closed(item, now):
		return MSG_CLOSED
	if _val(item, "response_type") == RESP_READING:
		if value is None or (isinstance(value, str) and not value.strip()):
			return "A reading is required"
		if as_number(value) is None:
			return "The reading must be a number"
	if _flag(_val(item, "photo_required")) and not has_photo:
		return "A photo is required"
	return None


def undo_error(item: Any, now: datetime.datetime) -> str | None:
	if _val(item, "status") != ST_DONE:
		return "Only a done checkpoint can be undone"
	if is_closed(item, now):
		return MSG_CLOSED
	return None


def sniff_image_ext(content: bytes) -> str | None:
	"""The extension of an allowed photo format by its magic bytes, or None."""
	if content.startswith(b"\x89PNG\r\n\x1a\n"):
		return ".png"
	if content.startswith(b"\xff\xd8\xff"):
		return ".jpg"
	if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
		return ".webp"
	if content[4:8] == b"ftyp" and content[8:12] in (
		b"heic",
		b"heix",
		b"hevc",
		b"hevx",
		b"heim",
		b"heis",
		b"mif1",
		b"msf1",
	):
		return ".heic"
	return None


# ── Template validation ─────────────────────────────────────────────────────


def template_error(data: Any, today: datetime.date | None = None) -> str | None:
	"""Why a template cannot be saved as written, or None. Pure (no scope checks).

	Pass *today* (business date) to also refuse a Once date already in the past.
	"""
	title = " ".join(str(_val(data, "title") or "").split())
	if not title:
		return "Title is required"
	if len(title) > TITLE_MAX_LENGTH:
		return f"Title is limited to {TITLE_MAX_LENGTH} characters"
	frequency = _val(data, "frequency")
	if frequency not in FREQUENCIES:
		return "Choose how often: daily, weekly, monthly or once"
	if frequency == FREQ_DAILY:
		bad = invalid_weekday_tokens(_val(data, "weekdays", ""))
		if bad:
			return "Unknown weekday: " + ", ".join(bad)
	elif frequency == FREQ_WEEKLY:
		if _val(data, "weekday") not in WEEKDAY_CODES:
			return "Choose the weekday this checkpoint appears on"
	elif frequency == FREQ_MONTHLY:
		day = as_number(_val(data, "month_day"))
		if day is None or int(day) != day or not 1 <= int(day) <= MONTH_DAY_MAX:
			return f"Day of month must be between 1 and {MONTH_DAY_MAX}"
	elif frequency == FREQ_ONCE:
		once = as_date(_val(data, "once_date"))
		if not once:
			return "Choose the date for this one-time checkpoint"
		if today and once < today:
			return "That date has already passed"
	due_time = _val(data, "due_time")
	if due_time not in (None, "") and as_time(due_time) is None:
		return "Due time is not a valid time"
	target_type = _val(data, "target_type")
	if target_type not in TARGET_TYPES:
		return "Choose who does it: locations or people"
	if not template_targets(data):
		return (
			"Choose at least one location" if target_type == TARGET_LOCATION else "Choose at least one person"
		)
	response = _val(data, "response_type") or RESP_CHECK
	if response not in RESPONSE_TYPES:
		return "Choose the response: check or reading"
	low, high = _val(data, "reading_min"), _val(data, "reading_max")
	for raw in (low, high):
		if raw not in (None, "") and as_number(raw) is None:
			return "Reading limits must be numbers"
	low_n, high_n = as_number(low), as_number(high)
	if low_n is not None and high_n is not None and low_n > high_n:
		return "The minimum reading cannot be above the maximum"
	return None


def schedule_label(template: Any) -> str:
	"""A short English label ("Daily", "Weekly Mon", "Monthly day 5", "Once 2026-12-04") + due time."""
	frequency = _val(template, "frequency")
	if frequency == FREQ_DAILY:
		days = parse_weekdays(_val(template, "weekdays", ""))
		label = "Daily" if not days or len(days) == 7 else "Daily " + ",".join(days)
	elif frequency == FREQ_WEEKLY:
		label = f"Weekly {_val(template, 'weekday', '')}".strip()
	elif frequency == FREQ_MONTHLY:
		label = f"Monthly day {int(as_number(_val(template, 'month_day')) or 0)}"
	else:
		label = f"Once {as_date(_val(template, 'once_date')) or ''}".strip()
	t = as_time(_val(template, "due_time"))
	return f"{label} by {t.strftime('%H:%M')}" if t else label


# ── Arabic texts ────────────────────────────────────────────────────────────

_AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def ar_number(value: Any) -> str:
	"""*value* with Arabic-Indic digits."""
	return str(value).translate(_AR_DIGITS)


def ar_tasks(count: int) -> str:
	"""Counted noun phrase: مهمة واحدة / مهمتان / ٣ مهام / ١١ مهمة."""
	n = int(count)
	if n == 1:
		return "مهمة واحدة"
	if n == 2:
		return "مهمتان"
	if 3 <= n <= 10:
		return f"{ar_number(n)} مهام"
	return f"{ar_number(n)} مهمة"


def digest_text(
	event: str, count: int, label: str, person: bool = False, yesterday: bool = False
) -> tuple[str, str]:
	"""``(title, body)`` of a digest push, in Arabic (staff UI language).

	*label* is the location (branch / Shift Location) or, with ``person``, the
	person's name. Example: due_soon at Dokki, 3 -> ("تذكير بمهام اليوم",
	"٣ مهام في دقي مطلوبة خلال ساعة").
	"""
	phrase = ar_tasks(count)
	if event == EV_DUE_SOON:
		body = f"{phrase} مطلوبة منك خلال ساعة" if person else f"{phrase} في {label} مطلوبة خلال ساعة"
		return "تذكير بمهام اليوم", body
	if event == EV_OVERDUE:
		body = f"{phrase} متأخرة عند {label}" if person else f"{phrase} متأخرة في {label}"
		return "مهام متأخرة", body
	if event == EV_MISSED:
		when = " أمس" if yesterday else ""
		body = f"{phrase} لم تُنجز{when} عند {label}" if person else f"{phrase} لم تُنجز{when} في {label}"
		return "مهام فائتة", body
	return "قائمة المهام", f"{phrase} في {label}"


def out_of_range_text(
	item_title: str, label: str, value: Any, unit: Any, minimum: Any, maximum: Any
) -> tuple[str, str]:
	"""``(title, body)`` for an out-of-range reading, in Arabic."""

	def fmt(number: Any) -> str:
		n = as_number(number)
		if n is None:
			return ""
		return ar_number(f"{n:g}")

	unit_text = f" {unit}" if unit else ""
	low, high = fmt(minimum), fmt(maximum)
	if low and high:
		allowed = f"المسموح {low} إلى {high}{unit_text}"
	elif low:
		allowed = f"الحد الأدنى {low}{unit_text}"
	elif high:
		allowed = f"الحد الأقصى {high}{unit_text}"
	else:
		allowed = ""
	body = f"{item_title} في {label}: {fmt(value)}{unit_text}" + (f" ({allowed})" if allowed else "")
	return "قراءة خارج النطاق", body


# ═══════════════════════════════════════════════════════════════════════════
# Lookups (database)
# ═══════════════════════════════════════════════════════════════════════════


def _cache() -> dict[str, Any]:
	"""Per-request memo on ``frappe.local`` (never module-level: it would leak across users)."""
	cache = getattr(frappe.local, "jarz_checklist_cache", None)
	if not isinstance(cache, dict):
		cache = {}
		try:
			frappe.local.jarz_checklist_cache = cache
		except Exception:
			pass
	return cache


def clear_cache() -> None:
	try:
		frappe.local.jarz_checklist_cache = {}
	except Exception:
		pass


def roles_of(user: str) -> set[str]:
	key = f"roles::{user}"
	cache = _cache()
	if key not in cache:
		cache[key] = {str(r) for r in (frappe.get_roles(user) or [])}
	return cache[key]


def is_manager(user: str) -> bool:
	"""Administrator or a ``ROLES.TASK_MANAGER`` holder: acts on every location."""
	if not user or user == "Guest":
		return False
	return user == ROLES.ADMINISTRATOR or bool(roles_of(user) & ROLES.TASK_MANAGER)


def is_line_manager_tier(user: str) -> bool:
	if not user or user == "Guest":
		return False
	return user == ROLES.ADMINISTRATOR or bool(roles_of(user) & ROLES.LINE_MANAGER_TIER)


def _profile_location_maps() -> tuple[dict[str, str], dict[str, str]]:
	"""``(location -> profile, profile -> location)`` for branches that have a Shift Location."""
	cache = _cache()
	if "profile_maps" not in cache:
		from jarz_pos.services.branch_access import profiles_by_shift_location

		by_location = dict(profiles_by_shift_location() or {})
		cache["profile_maps"] = (by_location, {p: loc for loc, p in by_location.items()})
	return cache["profile_maps"]


def all_locations() -> list[str]:
	cache = _cache()
	if "all_locations" not in cache:
		try:
			cache["all_locations"] = sorted(
				frappe.get_all("Shift Location", pluck="name", limit_page_length=0)
			)
		except Exception:
			cache["all_locations"] = []
	return cache["all_locations"]


def location_label(location: str | None) -> str:
	"""POS Profile name for a branch, otherwise the Shift Location name."""
	if not location:
		return ""
	by_location, _by_profile = _profile_location_maps()
	return by_location.get(location) or location


def is_factory(location: str | None) -> bool:
	"""A location no POS Profile claims (the Factory)."""
	by_location, _ = _profile_location_maps()
	return bool(location) and location not in by_location


def profile_for_location(location: str | None) -> str | None:
	by_location, _ = _profile_location_maps()
	return by_location.get(location or "")


def user_full_name(user: str) -> str:
	try:
		return frappe.db.get_value("User", user, "full_name") or user
	except Exception:
		return user


def member_locations(user: str) -> list[str]:
	"""Locations of the POS Profiles *user* is a member of."""
	from jarz_pos.utils.access_control import get_user_pos_profiles

	_, by_profile = _profile_location_maps()
	out: list[str] = []
	for profile in get_user_pos_profiles(user) or []:
		loc = by_profile.get(profile)
		if loc and loc not in out:
			out.append(loc)
	return out


def _open_shift_locations(user: str) -> list[str]:
	rows = frappe.get_all(
		"POS Opening Entry",
		filters={"user": user, "status": "Open", "docstatus": 1},
		pluck="pos_profile",
	)
	_, by_profile = _profile_location_maps()
	return [by_profile[p] for p in dict.fromkeys(rows or []) if p in by_profile]


def my_locations(user: str, today: datetime.date) -> list[str]:
	"""Where *user* works today: rostered location, open-shift branches, else member branches."""
	from jarz_pos.services import roster
	from jarz_pos.services.branch_access import _employee_for_user

	out: list[str] = []
	try:
		employee, _name = _employee_for_user(user)
		loc = roster.scheduled_location_on(employee, today) if employee else None
		if loc:
			out.append(loc)
	except Exception:
		pass
	try:
		for loc in _open_shift_locations(user):
			if loc not in out:
				out.append(loc)
	except Exception:
		pass
	if not out and not is_line_manager_tier(user):
		# Staff with no shift today and no open POS shift fall back to the
		# branches they belong to. Line managers and managers do NOT: for them
		# membership is a management scope, not "where I work" (it would put a
		# checklist badge on every manager).
		for loc in member_locations(user):
			if loc not in out:
				out.append(loc)
	return out


def manage_locations(user: str) -> list[str]:
	"""Locations *user* may manage: everything for a manager, member branches for a line manager."""
	if not user or user == "Guest":
		return []
	if is_manager(user):
		return list(all_locations())
	if is_line_manager_tier(user):
		return member_locations(user)
	return []


def allowed_locations(user: str, today: datetime.date) -> set[str]:
	"""Locations whose Items *user* may tick: where they work, their branches, and what they manage."""
	return set(my_locations(user, today)) | set(member_locations(user)) | set(manage_locations(user))


def manage_users(user: str) -> list[dict[str, str]]:
	"""Enabled users *user* may target with a Person checkpoint (manager: all system users; line manager: branch members)."""
	if not user or user == "Guest":
		return []
	if is_manager(user):
		names = frappe.get_all(
			"User",
			filters={
				"enabled": 1,
				"user_type": "System User",
				"name": ["not in", ["Administrator", "Guest"]],
			},
			fields=["name", "full_name"],
			order_by="full_name asc",
			limit_page_length=0,
		)
	elif is_line_manager_tier(user):
		from jarz_pos.utils.access_control import get_user_pos_profiles, get_users_for_pos_profiles

		members = get_users_for_pos_profiles(get_user_pos_profiles(user) or []) or []
		names = (
			frappe.get_all(
				"User",
				filters={"enabled": 1, "name": ["in", sorted(set(members))]},
				fields=["name", "full_name"],
				order_by="full_name asc",
				limit_page_length=0,
			)
			if members
			else []
		)
	else:
		names = []
	return [{"user": r["name"], "full_name": r.get("full_name") or r["name"]} for r in names]


def manage_user_ids(user: str) -> set[str]:
	cache = _cache()
	key = f"manage_users::{user}"
	if key not in cache:
		cache[key] = {row["user"] for row in manage_users(user)}
	return cache[key]


def can_manage(user: str) -> bool:
	return is_manager(user) or (is_line_manager_tier(user) and bool(manage_locations(user)))


def alert_recipients(location: str | None, exclude: Iterable[str] = ()) -> list[str]:
	"""Line managers whose branches include *location* + every enabled manager (not Administrator)."""
	from jarz_pos.api.notifications import _get_users_with_roles
	from jarz_pos.utils.access_control import get_users_for_pos_profiles

	managers = set(_get_users_with_roles(sorted(ROLES.TASK_MANAGER - {ROLES.ADMINISTRATOR})))
	line: set[str] = set()
	profile = profile_for_location(location)
	if profile:
		members = set(get_users_for_pos_profiles([profile]) or [])
		holders = set(_get_users_with_roles([ROLES.JARZ_LINE_MANAGER, ROLES.JARZ_LINE_MANAGER_ALT]))
		line = members & holders
	out = (managers | line) - {ROLES.ADMINISTRATOR, "Guest", ""} - set(exclude or ())
	return sorted(out)


def alert_recipients_for_user(user: str, exclude: Iterable[str] = ()) -> list[str]:
	"""Alert recipients for a Person item: managers + line managers of any branch the person belongs to."""
	out: set[str] = set()
	for loc in member_locations(user) or [None]:
		out.update(alert_recipients(loc, exclude))
	return sorted(out)


def staff_today(location: str, today: datetime.date) -> list[str]:
	"""Who works at *location* today: rostered there, plus open-shift holders at its branch."""
	from jarz_pos.services import roster

	users: set[str] = set()
	try:
		users.update(roster.users_rostered_at(location, today))
	except Exception:
		pass
	profile = profile_for_location(location)
	if profile:
		try:
			rows = frappe.get_all(
				"POS Opening Entry",
				filters={"status": "Open", "docstatus": 1, "pos_profile": profile},
				pluck="user",
			)
			users.update(u for u in rows or [] if u and u != "Guest")
		except Exception:
			pass
	return sorted(users)


# ── Templates & Items ───────────────────────────────────────────────────────


def active_templates(names: Iterable[str] | None = None) -> list[Any]:
	filters: dict[str, Any] = {"active": 1}
	if names is not None:
		filters["name"] = ["in", list(names) or [""]]
	rows = frappe.get_all(TEMPLATE_DOCTYPE, filters=filters, pluck="name", limit_page_length=0)
	return [frappe.get_doc(TEMPLATE_DOCTYPE, name) for name in rows or []]


def _template_rows(names: Iterable[str] | None) -> list[dict[str, Any]]:
	"""Active templates as plain dicts with their targets (three queries, no Document loads)."""
	filters: dict[str, Any] = {"active": 1}
	if names is not None:
		filters["name"] = ["in", list(names) or [""]]
	rows = frappe.get_all(
		TEMPLATE_DOCTYPE,
		filters=filters,
		fields=[
			"name",
			"active",
			"creation",
			"frequency",
			"weekdays",
			"weekday",
			"month_day",
			"once_date",
			"due_time",
			"target_type",
		],
		limit_page_length=0,
	)
	if not rows:
		return []
	wanted = [r["name"] for r in rows]
	locations: dict[str, list[dict[str, str]]] = {}
	users: dict[str, list[dict[str, str]]] = {}
	for child, key, store in (
		("Jarz Checklist Template Location", "location", locations),
		("Jarz Checklist Template User", "user", users),
	):
		for c in frappe.get_all(
			child,
			filters={"parent": ["in", wanted], "parenttype": TEMPLATE_DOCTYPE},
			fields=["parent", key],
			order_by="idx asc",
			limit_page_length=0,
		):
			store.setdefault(c["parent"], []).append({key: c[key]})
	return [{**r, "locations": locations.get(r["name"], []), "users": users.get(r["name"], [])} for r in rows]


def generate_items(
	today: datetime.date,
	now: datetime.datetime | None = None,
	template_names: Iterable[str] | None = None,
	location: str | None = None,
	user: str | None = None,
) -> int:
	"""Create today's Items for active templates. Idempotent; returns the number really created.

	With *location* / *user* only templates that target them are considered, and
	only their items made. Planning runs on plain rows; a template Document is
	loaded only when one of its planned names does not exist yet, so a load of
	the checklist costs a handful of reads once everything is generated.
	"""
	filtered = bool(location or user)
	planned: list[tuple[str, dict[str, Any]]] = []
	for row in _template_rows(template_names):
		created = as_datetime(row.get("creation"))
		for plan in plan_items(row, today, business_date(created) if created else None):
			if filtered and plan.get("location") != location and plan.get("assigned_user") != user:
				continue
			planned.append((row["name"], plan))
	if not planned:
		return 0
	names = [plan["name"] for _t, plan in planned]
	existing = set(
		frappe.get_all(ITEM_DOCTYPE, filters={"name": ["in", names]}, pluck="name", limit_page_length=0)
	)
	missing = [(t, plan) for t, plan in planned if plan["name"] not in existing]
	docs: dict[str, Any] = {}
	created_count = 0
	for template_name, plan in missing:
		if template_name not in docs:
			docs[template_name] = frappe.get_doc(TEMPLATE_DOCTYPE, template_name)
		doc = frappe.get_doc(
			{"doctype": ITEM_DOCTYPE, "status": ST_PENDING, **item_row(docs[template_name], plan)}
		)
		try:
			doc.insert(ignore_permissions=True, set_name=plan["name"])
		except frappe.DuplicateEntryError:
			# A concurrent generator won the race: not ours to count.
			continue
		created_count += 1
	return created_count


def item_row(template: Any, plan: dict[str, Any]) -> dict[str, Any]:
	snap = item_snapshot(template)
	return {
		"template": plan["template"],
		"location": plan.get("location"),
		"assigned_user": plan.get("assigned_user"),
		"period_start": plan["period_start"],
		"period_end": plan["period_end"],
		"due_at": plan["due_at"],
		"closes_at": plan["closes_at"],
		**{k: v for k, v in snap.items() if k not in ("reading_min", "reading_max")},
		"reading_min": snap["reading_min"] if snap["reading_min"] is not None else 0,
		"has_reading_min": 0 if snap["reading_min"] is None else 1,
		"reading_max": snap["reading_max"] if snap["reading_max"] is not None else 0,
		"has_reading_max": 0 if snap["reading_max"] is None else 1,
	}


def _norm_ids(rows: Iterable[Any], key: str) -> list[str]:
	return sorted({str(_val(r, key) or "").strip() for r in rows or [] if _val(r, key)})


def schedule_signature(template: Any) -> tuple:
	"""Everything that decides WHEN and FOR WHOM an item exists. A change means regenerate."""
	t = as_time(_val(template, "due_time"))
	return (
		_val(template, "frequency"),
		tuple(parse_weekdays(_val(template, "weekdays", ""))),
		_val(template, "weekday") or "",
		int(as_number(_val(template, "month_day")) or 0),
		as_date(_val(template, "once_date")),
		t.strftime("%H:%M:%S") if t else "",
		_val(template, "target_type"),
		tuple(_norm_ids(_val(template, "locations", []), "location")),
		tuple(_norm_ids(_val(template, "users", []), "user")),
	)


def refresh_pending_items(template: Any, now: datetime.datetime) -> dict[str, int]:
	"""Text-only edit: refresh still-open Pending items from the template.

	Updates title / instructions / reading bounds / photo flag and the timing
	(``due_at``, ``closes_at`` from ``period_end``); when ``due_at`` moves the
	reminder flags are reset so the new time can be reminded again. Done /
	Missed items are history and never rewritten. Returns ``{updated}``.
	"""
	name = str(_val(template, "name") or "")
	rows = frappe.get_all(
		ITEM_DOCTYPE,
		filters={"template": name, "status": ST_PENDING, "closes_at": [">", now]},
		fields=["name", "period_start", "period_end", "due_at"],
		limit_page_length=0,
	)
	snap = item_snapshot(template)
	due_time = _val(template, "due_time")
	updated = 0
	for row in rows or []:
		values = {k: v for k, v in snap.items() if k not in ("reading_min", "reading_max")}
		values["reading_min"] = snap["reading_min"] if snap["reading_min"] is not None else 0
		values["has_reading_min"] = 0 if snap["reading_min"] is None else 1
		values["reading_max"] = snap["reading_max"] if snap["reading_max"] is not None else 0
		values["has_reading_max"] = 0 if snap["reading_max"] is None else 1
		start, end = as_date(row.get("period_start")), as_date(row.get("period_end"))
		if start:
			new_due = due_datetime(start, due_time)
			values["due_at"] = new_due
			if new_due != as_datetime(row.get("due_at")):
				values["reminded_due_soon"] = 0
				values["alerted_overdue"] = 0
		if end:
			values["closes_at"] = business_day_end(end)
		frappe.db.set_value(ITEM_DOCTYPE, row["name"], values, update_modified=False)
		updated += 1
	return {"updated": updated}


def delete_open_pending(template_name: str, now: datetime.datetime) -> int:
	"""Delete a template's still-open Pending items (this period's and earlier open ones)."""
	rows = frappe.get_all(
		ITEM_DOCTYPE,
		filters={"template": template_name, "status": ST_PENDING, "closes_at": [">", now]},
		pluck="name",
		limit_page_length=0,
	)
	for name in rows or []:
		frappe.delete_doc(ITEM_DOCTYPE, name, ignore_permissions=True, force=True)
	return len(rows or [])


def sync_items_after_save(template: Any, before: Any, now: datetime.datetime | None = None) -> str:
	"""Template ``on_update``: keep the open items in step with the edit. Returns what it did.

	* inactive -> delete open Pending items;
	* new / schedule / targets / activation changed -> delete open Pending items
	  and regenerate today's (an earlier open weekly item is not recreated);
	* text-only edit -> refresh in place.
	Lives in the controller hook so a Desk edit behaves like the app's.
	"""
	from frappe.utils import now_datetime

	now = now or now_datetime()
	name = str(_val(template, "name") or "")
	if not _flag(_val(template, "active", 1)):
		delete_open_pending(name, now)
		return "deactivated"
	reactivated = before is not None and not _flag(_val(before, "active", 1))
	if before is None or reactivated or schedule_signature(before) != schedule_signature(template):
		delete_open_pending(name, now)
		generate_items(business_date(now), now, [name])
		return "regenerated"
	refresh_pending_items(template, now)
	return "refreshed"
