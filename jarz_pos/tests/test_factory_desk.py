"""Factory Desk (feature factory-desk, 2026-12-10). Pure mock / unittest.

The desk is a POS Profile typed ``Factory Desk``: B2B Supply orders whose jars,
cash and card all belong to the factory. These cases pin every place the desk is
kept out of a branch-only path (and that a site with NO desk behaves exactly as
before), the idempotent setup, the booking rules, the shift skip, the weekly till
count and its Journal Entry (over, short, zero), the config / on-off switch and
the production-plan demand.

Same harness as ``test_factory_fulfilment``: when ``frappe`` is not importable
(the local PC) a stand-in is installed BEFORE the app modules are imported. On
CI, where frappe exists, the real one is used and every database call below is
patched. The desk rows are always injected through
``utils.branches._read_desk_rows``, so no case ever reads a real POS Profile.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys
import types
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_STUB_ROOTS = {"frappe", "erpnext", "hrms", "payments"}
_OPTIONAL_THIRD_PARTY = (
	"requests",
	"redis",
	"rq",
	"firebase_admin",
	"pytz",
	"dateutil",
	"babel",
	"PIL",
	"boto3",
	"bs4",
	"openpyxl",
	"anthropic",
	"google",
	"jwt",
	"pywebpush",
	"py_vapid",
	"phonenumbers",
	"sentry_sdk",
	"httpx",
	"werkzeug",
	"jinja2",
	"pymysql",
	"MySQLdb",
	"bleach",
	"markdown",
	"rapidfuzz",
	"unidecode",
	"qrcode",
	"reportlab",
	"yaml",
	"pypika",
)


class _AutoModule(types.ModuleType):
	"""A module that answers any attribute: Errors as exception classes, Capitalised
	names as permissive classes, everything else as a MagicMock."""

	def __getattr__(self, name):
		if name.startswith("__"):
			raise AttributeError(name)
		if name[:1].isupper() and (name.endswith("Error") or name.endswith("Exception")):
			value = type(name, (Exception,), {})
		elif name[:1].isupper():
			value = type(name, (MagicMock,), {})
		else:
			value = MagicMock(name=f"{self.__name__}.{name}")
		setattr(self, name, value)
		return value


class _StubFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
	def find_spec(self, fullname, path, target=None):
		if fullname.split(".")[0] in _STUB_ROOTS:
			return importlib.util.spec_from_loader(fullname, self, is_package=True)
		return None

	def create_module(self, spec):
		return _AutoModule(spec.name)

	def exec_module(self, module):
		module.__path__ = []


class _AttrDict(dict):
	def __getattr__(self, key):
		return self.get(key)

	def __setattr__(self, key, value):
		self[key] = value


def _install_frappe_stub() -> None:
	try:
		import frappe  # noqa: F401

		return
	except Exception:
		pass
	for root in _OPTIONAL_THIRD_PARTY:
		try:
			if importlib.util.find_spec(root) is None:
				_STUB_ROOTS.add(root)
		except Exception:
			_STUB_ROOTS.add(root)
	sys.meta_path.append(_StubFinder())

	frappe = importlib.import_module("frappe")
	utils = importlib.import_module("frappe.utils")
	exceptions = importlib.import_module("frappe.exceptions")

	class ValidationError(Exception):
		pass

	class PermissionError_(Exception):
		pass

	def throw(msg, exc=None, *a, **k):
		raise (exc if isinstance(exc, type) and issubclass(exc, BaseException) else ValidationError)(msg)

	def whitelist(*a, **k):
		if len(a) == 1 and callable(a[0]) and not k:
			return a[0]
		return lambda f: f

	frappe.ValidationError = ValidationError
	frappe.PermissionError = PermissionError_
	frappe.DoesNotExistError = type("DoesNotExistError", (ValidationError,), {})
	for name in ("ValidationError", "PermissionError", "DoesNotExistError"):
		setattr(exceptions, name, getattr(frappe, name))
	frappe.throw = throw
	frappe.whitelist = whitelist
	frappe._ = lambda s, *a: s
	frappe._dict = _AttrDict
	frappe.db = MagicMock(name="frappe.db")
	frappe.flags = _AttrDict()
	frappe.local = SimpleNamespace(site="test", form_dict=_AttrDict(), flags=_AttrDict(), lang="en")
	frappe.form_dict = frappe.local.form_dict
	frappe.session = SimpleNamespace(user="u@example.com")
	frappe.get_roles = lambda user=None: ["System Manager"]
	frappe.get_traceback = lambda *a, **k: ""
	frappe.parse_json = lambda v: v

	def _getdate(value=None):
		if value is None:
			return date.today()
		if isinstance(value, datetime):
			return value.date()
		if isinstance(value, date):
			return value
		return date.fromisoformat(str(value)[:10])

	def _flt(value, precision=None):
		try:
			out = float(value or 0)
		except (TypeError, ValueError):
			out = 0.0
		return round(out, precision) if precision is not None else out

	def _cint(value, default=0):
		try:
			return int(float(value or 0))
		except (TypeError, ValueError):
			return default

	utils.flt = _flt
	utils.cint = _cint
	utils.cstr = lambda v=None: "" if v is None else str(v)
	utils.getdate = _getdate
	utils.today = lambda: date.today().isoformat()
	utils.nowdate = utils.today
	utils.now = lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S")
	utils.nowtime = lambda: "12:00:00"
	utils.now_datetime = datetime.now
	def _get_datetime(value=None):
		if value is None:
			return datetime.now()
		if isinstance(value, datetime):
			return value
		if isinstance(value, date):
			return datetime(value.year, value.month, value.day)
		return datetime.fromisoformat(str(value))

	utils.get_datetime = _get_datetime
	utils.add_days = lambda d, n: _getdate(d).fromordinal(_getdate(d).toordinal() + int(n))
	frappe.utils = utils


_install_frappe_stub()

import frappe  # noqa: E402

from jarz_pos.constants import ROLES  # noqa: E402
from jarz_pos.services import factory_desk as fd  # noqa: E402
from jarz_pos.services import factory_fulfilment as ff  # noqa: E402
from jarz_pos.utils import access_control as ac  # noqa: E402
from jarz_pos.utils import branches as br  # noqa: E402

FG = "Finished Goods - J"
DESK = "Factory Desk"
TILL = "Factory Desk - J"
OVER_SHORT = "Cash Over Short - J"
APP_ROOT = Path(__file__).resolve().parents[1]

DESK_ON = {DESK: {"disabled": False, "warehouse": FG}}
DESK_OFF = {DESK: {"disabled": True, "warehouse": FG}}
NO_DESK: dict = {}


def _src(relative: str) -> str:
	return (APP_ROOT / relative).read_text(encoding="utf-8")


class _Row(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class _FakeDoc:
	"""Just enough of a Document for the setup and till paths."""

	def __init__(self, **data):
		self.flags = SimpleNamespace()
		self.inserted = False
		self.submitted = False
		self.db_set = MagicMock()
		for key, value in data.items():
			setattr(self, key, value)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def set(self, key, value):
		setattr(self, key, value)

	def append(self, table, row):
		rows = getattr(self, table, None)
		if rows is None:
			rows = []
			setattr(self, table, rows)
		rows.append(_Row(**row))

	def insert(self, **kwargs):
		self.inserted = True
		return self

	def submit(self):
		self.submitted = True


class _Base(unittest.TestCase):
	"""Injects the desk rows and keeps the per-request cache clean around each case."""

	desks: dict = NO_DESK

	def p(self, target, attr, **kwargs):
		patcher = patch.object(target, attr, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def setUp(self):
		br.clear_cache()
		self.addCleanup(br.clear_cache)
		self.read_desks = self.p(br, "_read_desk_rows", side_effect=lambda: dict(self.desks))
		self.p(frappe, "log_error")

	def use(self, desks: dict) -> None:
		self.desks = desks
		br.clear_cache()


# ---------------------------------------------------------------------------
# The helper itself
# ---------------------------------------------------------------------------
class TestBranchesHelper(_Base):
	def test_no_desk_returns_the_input_unchanged(self):
		names = ["Dokki", "Nasr city"]
		rows = [{"name": "Dokki"}]
		self.assertIs(names, br.exclude_desks(names))
		self.assertIs(rows, br.exclude_desks(rows))
		self.assertIsNone(br.exclude_desks(None))
		self.assertFalse(br.is_factory_desk("Dokki"))
		self.assertEqual("Branch", br.profile_type("Dokki"))
		self.assertIsNone(br.factory_desk_profile())
		self.assertEqual(set(), br.desk_warehouses())

	def test_desk_is_removed_from_names_rows_maps_and_sets(self):
		self.use(DESK_ON)
		self.assertEqual(["Dokki"], br.exclude_desks(["Dokki", DESK]))
		self.assertEqual([{"name": "Dokki"}], br.exclude_desks([{"name": "Dokki"}, {"name": DESK}]))
		self.assertEqual({"Dokki": "Dokki - J"}, br.exclude_desks({"Dokki": "Dokki - J", DESK: FG}))
		self.assertEqual({"Dokki"}, br.exclude_desks({"Dokki", DESK}))
		self.assertTrue(br.is_factory_desk(DESK))
		self.assertEqual("Factory Desk", br.profile_type(DESK))
		self.assertEqual({FG}, br.desk_warehouses())

	def test_enabled_desk_vs_any_desk(self):
		self.use(DESK_OFF)
		self.assertIsNone(br.factory_desk_profile())
		self.assertEqual(DESK, br.any_desk_profile())
		self.use(DESK_ON)
		self.assertEqual(DESK, br.factory_desk_profile())

	def test_rows_are_read_once_per_request(self):
		self.use(DESK_ON)
		br.is_factory_desk(DESK)
		br.exclude_desks(["Dokki"])
		br.desk_warehouses()
		self.assertEqual(1, self.read_desks.call_count)
		br.clear_cache()
		br.is_factory_desk(DESK)
		self.assertEqual(2, self.read_desks.call_count)

	def test_prefer_branch_replaces_only_the_desk(self):
		self.use(DESK_ON)
		get_all = self.p(frappe, "get_all", return_value=[DESK, "Dokki", "Nasr city"])
		self.assertEqual("Nasr city", br.prefer_branch("Nasr city"))
		get_all.assert_not_called()
		self.assertEqual("Dokki", br.prefer_branch(DESK))
		self.assertIsNone(br.prefer_branch(None))

	def test_reader_is_strict_about_the_type_and_the_field(self):
		# The base case patches br._read_desk_rows; the real reader was captured at import.
		meta = SimpleNamespace(fields=[SimpleNamespace(fieldname=br.PROFILE_TYPE_FIELD)])
		rows = [
			{"name": DESK, "disabled": 0, "warehouse": FG, br.PROFILE_TYPE_FIELD: "Factory Desk"},
			{"name": "Dokki", "disabled": 0, "warehouse": "Dokki - J", br.PROFILE_TYPE_FIELD: "Branch"},
			{"name": None, "disabled": 0, br.PROFILE_TYPE_FIELD: "Factory Desk"},
		]
		with (
			patch.object(frappe, "get_meta", return_value=meta),
			patch.object(frappe.db, "get_values", return_value=rows) as get_values,
		):
			out = _REAL_READ_DESK_ROWS()
		self.assertEqual({DESK: {"disabled": False, "warehouse": FG}}, out)
		get_values.assert_called_once()
		with (
			patch.object(frappe, "get_meta", return_value=SimpleNamespace(fields=[])),
			patch.object(frappe.db, "get_values") as get_values,
		):
			self.assertEqual({}, _REAL_READ_DESK_ROWS())
		get_values.assert_not_called()


#: The real reader, captured before any case patches it.
_REAL_READ_DESK_ROWS = br._read_desk_rows


# ---------------------------------------------------------------------------
# Every exclusion site
# ---------------------------------------------------------------------------
class TestExclusionSites(_Base):
	def test_handover_sides_never_treat_the_factory_as_a_branch(self):
		from jarz_pos.services import stock_handover as svc

		rows = [{"name": "Dokki", "warehouse": "Dokki - J"}, {"name": DESK, "warehouse": FG}]
		self.p(frappe, "get_all", return_value=rows)
		self.p(svc.transfer_api, "_get_default_fg_warehouse", return_value=FG)
		before = svc._load_sides()
		self.assertTrue(before.is_branch(FG))  # today, with no desk: unchanged behaviour
		self.use(DESK_ON)
		sides = svc._load_sides()
		self.assertTrue(sides.is_factory(FG))
		self.assertFalse(sides.is_branch(FG))
		self.assertNotIn(DESK, sides.profile_warehouse)
		self.assertTrue(sides.is_branch("Dokki - J"))

	def test_weekly_count_scope_and_rows(self):
		from jarz_pos.api import branch_weekly_count as bwc

		self.use(DESK_ON)
		self.p(frappe, "get_all", return_value=["Dokki", DESK])
		self.p(bwc, "listed_count_approvers", return_value={"boss@x"})
		self.assertEqual(["Dokki"], bwc.count_scope("boss@x"))
		self.p(bwc, "get_allowed_pos_profiles_for_user", return_value=["Dokki", DESK])
		self.assertEqual(["Dokki"], bwc.count_scope("staff@x"))
		frappe.get_all.return_value = [
			{"name": "Dokki", "warehouse": "Dokki - J", "company": "JARZ"},
			{"name": DESK, "warehouse": FG, "company": "JARZ"},
		]
		self.assertEqual(["Dokki"], [r["name"] for r in bwc._branch_rows(["Dokki", DESK])])

	def test_weekly_count_scope_unchanged_without_a_desk(self):
		from jarz_pos.api import branch_weekly_count as bwc

		allowed = ["Dokki", "Nasr city"]
		self.p(bwc, "listed_count_approvers", return_value=set())
		self.p(bwc, "get_allowed_pos_profiles_for_user", return_value=allowed)
		self.assertIs(allowed, bwc.count_scope("staff@x"))

	def _chat_wh(self):
		from jarz_pos.services import chat_drafts as cd

		def get_all(doctype, *a, **k):
			return {"POS Profile": ["Dokki - J", FG], "Warehouse": ["Transit - J"], "Item": ["PIST-M"]}[doctype]

		self.p(frappe, "get_all", side_effect=get_all)
		sql = self.p(frappe.db, "sql", return_value=[])
		self.p(cd, "sum_menu_stock", return_value={})
		cd._branch_stock(["PIST-M"])
		return sql.call_args[0][1]["wh"]

	def test_chat_stock_never_offers_the_factory_store(self):
		self.assertEqual(("Dokki - J", FG, "Transit - J"), self._chat_wh())
		self.use(DESK_ON)
		self.assertEqual(("Dokki - J", "Transit - J"), self._chat_wh())

	def test_move_order_targets_skip_the_desk(self):
		from jarz_pos.api import manager

		self.p(frappe, "get_all", return_value=["Dokki", DESK, "Nasr city"])
		self.use(DESK_ON)
		out = manager.get_transfer_target_branches()
		self.assertEqual(["Dokki", "Nasr city"], [b["name"] for b in out["branches"]])

	def test_roster_auto_map_skips_the_desk(self):
		from jarz_pos.setup import roster_setup as rs

		def get_all(doctype, *a, **k):
			return {"Shift Location": ["Dokki", DESK], "POS Profile": ["Dokki", DESK]}[doctype]

		self.p(frappe, "get_all", side_effect=get_all)
		set_value = self.p(frappe.db, "set_value")
		self.use(DESK_ON)
		log = {"created": [], "existing": [], "mapped": []}
		rs._auto_map_profiles(log)
		self.assertEqual(["Dokki"], [c.args[1] for c in set_value.call_args_list])

	def _snapshot(self, profile):
		return {
			"sales_invoice": "SI-1",
			"docstatus": 1,
			"raw_territory": "",
			"pos_profile_used": profile,
			"territory_pos_profile": None,
			"commercial_policy": None,
			"order_lane": "POS",
		}

	def test_territory_exception_skips_desk_orders(self):
		from jarz_pos.services import territory_exceptions as te

		self.use(DESK_ON)
		self.p(te, "_exception_doctype_ready", return_value=True)
		self.p(te, "detect_exception_type", return_value="Branch Mismatch")
		self.p(te, "_is_counter_fulfilled", return_value=False)
		build = self.p(te, "build_snapshot")
		insert = self.p(te, "_insert_exception", return_value="EXC-1")
		build.return_value = self._snapshot(DESK)
		self.assertIsNone(te.record_invoice_territory_exception("SI-1"))
		insert.assert_not_called()
		build.return_value = self._snapshot("Dokki")
		self.assertEqual("EXC-1", te.record_invoice_territory_exception("SI-1"))

	def test_territory_sweep_counts_desk_orders_clean(self):
		from jarz_pos.services import territory_exceptions as te

		self.use(DESK_ON)
		self.p(te, "build_snapshot", return_value=self._snapshot(DESK))
		insert = self.p(te, "_insert_exception")
		summary = {
			"scanned": 1,
			"clean": 0,
			"created": 0,
			"already_recorded": 0,
			"failed": 0,
			"by_type": {},
			"by_lane": {},
			"historical_repointings": 0,
			"live": 0,
		}
		te._backfill_one({"name": "SI-1"}, summary, False)
		self.assertEqual(1, summary["clean"])
		insert.assert_not_called()

	def test_territory_assertion_skips_the_desk(self):
		from jarz_pos.utils import invoice_utils as iu

		self.use(DESK_ON)
		self.p(iu, "resolve_territory_pos_profile", side_effect=AssertionError("desk must not read territory"))
		self.assertIsNone(iu.assert_pos_profile_matches_territory("Shop", DESK))

	def test_territory_assertion_still_refuses_a_branch_mismatch(self):
		from jarz_pos.utils import invoice_utils as iu

		self.use(DESK_ON)
		self.p(iu, "resolve_territory_pos_profile", return_value="Nasr city")
		self.p(frappe.db, "get_value", return_value="Nasr")
		with self.assertRaises(frappe.ValidationError):
			iu.assert_pos_profile_matches_territory("Shop", "Dokki")

	def test_settlement_fallbacks_never_pick_the_desk(self):
		from jarz_pos.services import delivery_handling as dh
		from jarz_pos.services import settlement_strategies as ss

		self.use(DESK_ON)
		self.p(frappe.db, "get_value", return_value=DESK)
		self.p(frappe, "get_all", return_value=["Dokki", DESK])
		self.p(ac, "is_unrestricted_user", return_value=True)
		self.assertEqual("Dokki", dh._resolve_guarded_settlement_profile(None, action_label="settling"))
		self.assertEqual("Dokki", ss._first_branch_profile())

	def test_settlement_fallback_unchanged_for_a_branch_answer(self):
		from jarz_pos.services import settlement_strategies as ss

		self.use(DESK_ON)
		self.p(frappe.db, "get_value", return_value="Nasr city")
		get_all = self.p(frappe, "get_all")
		self.assertEqual("Nasr city", ss._first_branch_profile())
		get_all.assert_not_called()

	def test_default_profile_fallback_never_picks_the_desk(self):
		from jarz_pos.utils import validation_utils as vu

		self.use(DESK_ON)
		self.p(frappe.db, "get_value", return_value=DESK)
		self.p(frappe, "get_all", return_value=["Dokki", DESK])
		get_doc = self.p(
			frappe,
			"get_doc",
			side_effect=lambda dt, name: SimpleNamespace(
				name=name, company="JARZ", selling_price_list="Standard Selling", currency="EGP"
			),
		)
		profile = vu.validate_pos_profile(None, MagicMock())
		self.assertEqual("Dokki", profile.name)
		get_doc.assert_called_once_with("POS Profile", "Dokki")

	def test_stock_report_labels_the_factory_store_by_its_own_name(self):
		from jarz_pos.api import business_reports as brp

		rows = [{"name": "Dokki", "warehouse": "Dokki - J"}, {"name": DESK, "warehouse": FG}]
		self.p(frappe, "get_all", return_value=rows)
		self.assertEqual({"Dokki - J": "Dokki", FG: DESK}, brp._profile_warehouses())
		self.use(DESK_ON)
		self.assertEqual({"Dokki - J": "Dokki"}, brp._profile_warehouses())

	def test_materials_locations_do_not_call_the_factory_a_branch(self):
		from jarz_pos.api import reports

		self.use(DESK_ON)
		self.p(frappe, "get_all", return_value=[{"name": "Dokki", "warehouse": "Dokki - J"}, {"name": DESK, "warehouse": FG}])
		rows = reports._material_locations(["PIST-M"], None, {"PIST-M": {FG: 5.0, "Dokki - J": 3.0}}, {})
		by_wh = {r["warehouse"]: r["branch"] for r in rows}
		self.assertEqual({FG: None, "Dokki - J": "Dokki"}, by_wh)

	def test_assistant_branch_map_leaves_the_desk_out(self):
		from jarz_pos.api import expenses
		from jarz_pos.services import assistant

		self.use(DESK_ON)
		self.p(expenses, "_current_user_pos_profile_names", return_value=["Dokki", DESK])
		self.p(frappe, "get_all", return_value=[{"name": "Dokki", "warehouse": "Dokki - J"}, {"name": DESK, "warehouse": FG}])
		self.assertEqual({"Dokki": "Dokki - J"}, assistant.user_profiles(set()))

	def test_open_shift_is_not_required_on_the_desk(self):
		self.use(DESK_ON)
		self.p(ac, "user_requires_pos_shift", return_value=True)
		self.p(ac, "get_open_shift_for_profile", return_value=None)
		ac.ensure_open_shift(DESK, action_label="creating an order")
		with self.assertRaises(ac.ShiftRequiredError):
			ac.ensure_open_shift("Dokki", action_label="creating an order")

	def test_opening_a_shift_on_the_desk_is_refused(self):
		from jarz_pos.api import shift

		self.use(DESK_ON)
		self.p(shift, "_assert_user_has_profile_access", side_effect=AssertionError("refusal must come first"))
		with self.assertRaises(frappe.ValidationError) as cm:
			shift.start_shift(DESK)
		self.assertIn("no shift", str(cm.exception))

	def test_close_reminders_skip_the_desk(self):
		from jarz_pos.services import shift_close_gates as scg

		self.use(DESK_ON)
		self.p(scg, "load_timings", return_value={"Dokki": {}, DESK: {}})
		self.p(scg, "current_window", return_value={"start": 1})
		remind = self.p(scg, "_remind_branch")
		scg.run_reminders(now=datetime(2026, 12, 10, 20, 0))
		self.assertEqual(["Dokki"], [c.args[0] for c in remind.call_args_list])

	def test_branch_access_and_profiles_carry_the_type(self):
		self.assertIn('"profile_type": profile_type(profile)', _src("services/branch_access.py"))
		self.assertIn('entry["profile_type"] = profile_type(p["name"])', _src("api/pos.py"))


class TestPosProfilesEndpoint(_Base):
	def _call(self):
		from jarz_pos.api import pos

		def get_all(doctype, *a, **k):
			if doctype == "POS Profile User":
				return ["Dokki", DESK]
			return [{"name": "Dokki"}, {"name": DESK}]

		self.p(frappe, "get_all", side_effect=get_all)
		self.p(frappe, "get_meta", return_value=SimpleNamespace(get_field=lambda f: object(), fields=[]))
		self.p(frappe.db, "get_value", return_value=0)
		return {e["name"]: e["profile_type"] for e in pos.get_pos_profiles()}

	def test_profile_type_on_every_entry(self):
		self.assertEqual({"Dokki": "Branch", DESK: "Branch"}, self._call())
		self.use(DESK_ON)
		self.assertEqual({"Dokki": "Branch", DESK: "Factory Desk"}, self._call())

	def test_desk_cart_reads_the_factory_free_stock(self):
		from jarz_pos.api import pos

		self.p(ff, "get_factory_warehouse", return_value=FG)
		self.p(ff, "factory_enabled", return_value=True)
		stock = self.p(ff, "factory_stock", return_value={"PIST-M": {"actual": 9.0, "committed": 4.0, "available": 5.0}})
		self.assertIsNone(pos._factory_stock_for(None, ["PIST-M"], profile="Dokki"))
		self.use(DESK_ON)
		self.assertEqual(5.0, pos._factory_stock_for(None, ["PIST-M"], profile=DESK)["PIST-M"]["available"])
		stock.assert_called_once()


# ---------------------------------------------------------------------------
# Setup (idempotent)
# ---------------------------------------------------------------------------
class TestSetup(_Base):
	def setUp(self):
		super().setUp()
		self.till = None
		self.taken = False
		self.created: list = []
		self.src = _FakeDoc(
			name="Dokki",
			company="JARZ",
			currency="EGP",
			warehouse="Dokki - J",
			selling_price_list="Standard Selling",
			write_off_account="Write Off - J",
			write_off_cost_center="Main - J",
			custom_shift_location="Dokki",
			payments=[
				_Row(mode_of_payment="Cash", default=1, allow_in_returns=0),
				_Row(mode_of_payment="Instapay", default=0, allow_in_returns=0),
			],
			item_groups=[_Row(item_group="Medium"), _Row(item_group="Large")],
			customer_groups=[],
			applicable_for_users=[_Row(user="cashier@x")],
		)
		self.new_profile = _FakeDoc()
		self.p(fd, "ensure_profile_type_field", return_value=False)
		self.field_ready = self.p(fd, "_field_ready", return_value=True)
		self.p(ff, "get_factory_warehouse", return_value=FG)

		def get_value(doctype, name=None, field=None, *a, **k):
			if doctype == "Warehouse":
				return "JARZ"
			if doctype == "Account":
				if name.get("account_name") == fd.DESK_TILL_NAME:
					return self.till
				if name.get("account_name") == "Cash In Hand":
					return "Cash In Hand - J"
			if doctype == "Company":
				return "EGP"
			return None

		def get_doc(arg, name=None, *a, **k):
			if isinstance(arg, dict):
				doc = _FakeDoc(**arg)
				doc.name = f"{arg['account_name']} - J"
				self.created.append(doc)
				return doc
			self.assertEqual(("POS Profile", "Dokki"), (arg, name))
			return self.src

		self.p(frappe.db, "get_value", side_effect=get_value)
		self.p(frappe.db, "exists", side_effect=lambda dt, name=None, *a, **k: self.taken)
		self.p(frappe, "get_all", return_value=["Dokki", "Nasr city"])
		self.get_doc = self.p(frappe, "get_doc", side_effect=get_doc)
		self.new_doc = self.p(frappe, "new_doc", return_value=self.new_profile)

	def test_first_run_creates_the_disabled_desk_and_its_till(self):
		log = fd.ensure_factory_desk()
		self.assertEqual([], log["skipped"], log)
		till = self.created[0]
		self.assertTrue(till.inserted)
		self.assertEqual(
			("Factory Desk", "Cash In Hand - J", "Cash", "Asset", 0),
			(till.account_name, till.parent_account, till.account_type, till.root_type, till.is_group),
		)
		desk = self.new_profile
		self.assertTrue(desk.inserted)
		self.assertEqual(DESK, desk.name)
		self.assertEqual(DESK, desk.get("__newname"))
		self.assertEqual((FG, "JARZ", 1), (desk.warehouse, desk.company, desk.disabled))
		self.assertEqual("Factory Desk", desk.get(br.PROFILE_TYPE_FIELD))
		self.assertEqual(("EGP", "Standard Selling", "Write Off - J", "Main - J"), (
			desk.currency, desk.selling_price_list, desk.write_off_account, desk.write_off_cost_center
		))
		self.assertEqual(["Cash", "Instapay"], [r.mode_of_payment for r in desk.payments])
		self.assertEqual(["Medium", "Large"], [r.item_group for r in desk.item_groups])
		# No shift location, no members: the desk has no shift and its people are chosen in Branch Access.
		self.assertIsNone(desk.get("custom_shift_location"))
		self.assertIsNone(desk.get("applicable_for_users"))

	def test_second_run_creates_nothing(self):
		self.till = TILL
		self.use(DESK_OFF)
		log = fd.ensure_factory_desk()
		self.assertEqual([], log["created"])
		self.new_doc.assert_not_called()
		self.get_doc.assert_not_called()

	def test_a_branch_already_named_factory_desk_is_left_alone(self):
		self.till = TILL
		self.taken = True
		log = fd.ensure_factory_desk()
		self.new_doc.assert_not_called()
		self.assertTrue(any("left alone" in s for s in log["skipped"]))

	def test_no_type_column_means_no_desk(self):
		# An untyped profile would be a BRANCH to every exclusion: never create one.
		self.field_ready.return_value = False
		log = fd.ensure_factory_desk()
		self.new_doc.assert_not_called()
		self.assertTrue(any("custom_profile_type missing" in s for s in log["skipped"]))

	def test_no_factory_store_means_no_desk(self):
		ff.get_factory_warehouse.return_value = None
		log = fd.ensure_factory_desk()
		self.new_doc.assert_not_called()
		self.assertEqual([], self.created)
		self.assertTrue(log["skipped"])

	def test_patch_and_hooks_are_wired(self):
		self.assertIn("jarz_pos.Patches.v1_9.factory_desk_setup", _src("patches.txt"))
		self.assertIn("jarz_pos.services.factory_desk.ensure_factory_desk_after_migrate", _src("hooks.py"))
		patch_src = _src("Patches/v1_9/factory_desk_setup.py")
		self.assertLess(patch_src.index("ensure_profile_type_field()"), patch_src.index("UPDATE `tabPOS Profile`"))
		self.assertLess(patch_src.index("UPDATE `tabPOS Profile`"), patch_src.index("ensure_factory_desk()"))
		fixture = _src("fixtures/custom_field.json")
		self.assertIn('"name": "POS Profile-custom_profile_type"', fixture)
		self.assertIn('"options": "Branch\\nFactory Desk"', fixture)


# ---------------------------------------------------------------------------
# Booking on the desk
# ---------------------------------------------------------------------------
class TestDeskBooking(_Base):
	def test_desk_books_b2b_supply_only(self):
		self.p(ff, "can_use_factory_fulfilment", return_value=True)
		with self.assertRaises(frappe.ValidationError) as cm:
			fd.assert_can_book_on_desk("Standard", "JARZ")
		self.assertIn("B2B Supply orders only", str(cm.exception))

	def test_a_cashier_cannot_book_on_the_desk(self):
		self.p(ff, "can_use_factory_fulfilment", return_value=False)
		check = self.p(ff, "assert_can_fulfil_from_factory")
		with self.assertRaises(frappe.PermissionError):
			fd.assert_can_book_on_desk("B2B Supply", "JARZ")
		check.assert_not_called()

	def test_a_rep_gets_the_factory_store(self):
		self.p(ff, "can_use_factory_fulfilment", return_value=True)
		check = self.p(ff, "assert_can_fulfil_from_factory", return_value=FG)
		self.assertEqual(FG, fd.assert_can_book_on_desk("B2B Supply", "JARZ"))
		check.assert_called_once_with("B2B Supply", "JARZ")

	def test_branch_switch_untouched_while_the_desk_is_off(self):
		self.p(fd, "setting_on", return_value=False)
		self.use(DESK_ON)
		fd.assert_branch_factory_switch_allowed(None)

	def test_branch_switch_refused_for_a_new_order_once_the_desk_is_on(self):
		self.p(fd, "setting_on", return_value=True)
		self.use(DESK_ON)
		with self.assertRaises(frappe.ValidationError) as cm:
			fd.assert_branch_factory_switch_allowed(None)
		self.assertIn("Book factory orders on the Factory Desk", str(cm.exception))

	def test_amending_an_order_already_shipped_from_the_factory_keeps_working(self):
		self.p(fd, "setting_on", return_value=True)
		self.use(DESK_ON)
		get_value = self.p(frappe.db, "get_value", return_value=FG)
		fd.assert_branch_factory_switch_allowed("SI-OLD")
		get_value.assert_called_once_with("Sales Invoice", "SI-OLD", ff.INVOICE_FIELD)
		get_value.return_value = None
		with self.assertRaises(frappe.ValidationError):
			fd.assert_branch_factory_switch_allowed("SI-BRANCH")

	def test_creation_order_of_the_desk_rules(self):
		src = _src("services/invoice_creation.py")
		body = src[src.index("def create_pos_invoice(") :]
		desk = body.index("is_desk_order = _branches.is_factory_desk(pos_profile.name)")
		normalize = body.index("_normalize_delivery_window(")
		self.assertLess(desk, normalize)
		self.assertIn("delivery_end_datetime = _requested_delivery_end()", body[desk:normalize])
		book = body.index("_factory_desk.assert_can_book_on_desk(")
		switch = body.index("_factory_desk.assert_branch_factory_switch_allowed(amended_from)")
		branch_check = body.index("_factory_fulfilment.assert_can_fulfil_from_factory(")
		create = body.index("invoice_doc = _create_invoice_document(logger)")
		stamp = body.index("_factory_fulfilment.stamp_invoice(invoice_doc, factory_warehouse)")
		self.assertLess(book, switch)
		self.assertLess(switch, branch_check)
		self.assertLess(branch_check, create)
		self.assertLess(create, stamp)

	def _endpoint(self, form):
		from jarz_pos.api import invoices

		mock_frappe = MagicMock()
		mock_frappe.form_dict = form
		with (
			patch.object(invoices, "frappe", mock_frappe),
			patch.object(invoices, "_guard_branch_sale"),
			patch.object(invoices, "_create_invoice", return_value={"success": True}) as create,
			patch("jarz_pos.utils.invoice_utils.resolve_order_territory", return_value=None),
			patch("jarz_pos.utils.invoice_utils.assert_pos_profile_matches_territory"),
		):
			invoices.create_pos_invoice()
		return create.call_args.kwargs["required_delivery_datetime"]

	def _form(self, profile, **extra):
		form = {"cart_json": "[]", "customer_name": "Shop", "pos_profile_name": profile, "delivery_date": "2026-12-20"}
		form.update(extra)
		return form

	def test_desk_date_only_covers_the_working_day(self):
		self.use(DESK_ON)
		form = self._form(DESK)
		self.assertEqual("2026-12-20 10:00:00", self._endpoint(form))
		self.assertEqual("2026-12-20 22:00:00", form["delivery_end_datetime"])

	def test_desk_explicit_window_is_stored_as_given(self):
		self.use(DESK_ON)
		form = self._form(DESK, delivery_time_from="14:00:00", delivery_duration="7200")
		self.assertEqual("2026-12-20 14:00:00", self._endpoint(form))
		self.assertNotIn("delivery_end_datetime", form)

	def test_desk_date_with_own_duration_keeps_it(self):
		self.use(DESK_ON)
		form = self._form(DESK, delivery_duration="3600")
		self.assertEqual("2026-12-20 10:00:00", self._endpoint(form))
		self.assertNotIn("delivery_end_datetime", form)

	def test_branch_date_only_is_unchanged(self):
		self.use(DESK_ON)
		form = self._form("Dokki")
		self.assertIsNone(self._endpoint(form))
		self.assertNotIn("delivery_end_datetime", form)

	def test_desk_midnight_without_end_is_date_only(self):
		# The app's desk cart sends a date-only order as "<date> 00:00:00", no end.
		self.use(DESK_ON)
		form = {"cart_json": "[]", "customer_name": "Shop", "pos_profile_name": DESK,
			"required_delivery_datetime": "2026-12-20 00:00:00"}
		self.assertEqual("2026-12-20 10:00:00", self._endpoint(form))
		self.assertEqual("2026-12-20 22:00:00", form["delivery_end_datetime"])

	def test_desk_midnight_with_end_is_kept(self):
		self.use(DESK_ON)
		form = {"cart_json": "[]", "customer_name": "Shop", "pos_profile_name": DESK,
			"required_delivery_datetime": "2026-12-20 00:00:00",
			"delivery_end_datetime": "2026-12-20 02:00:00"}
		self.assertEqual("2026-12-20 00:00:00", self._endpoint(form))
		self.assertEqual("2026-12-20 02:00:00", form["delivery_end_datetime"])

	def test_branch_midnight_is_unchanged(self):
		self.use(DESK_ON)
		form = {"cart_json": "[]", "customer_name": "Shop", "pos_profile_name": "Dokki",
			"required_delivery_datetime": "2026-12-20 00:00:00"}
		self.assertEqual("2026-12-20 00:00:00", self._endpoint(form))
		self.assertNotIn("delivery_end_datetime", form)

	def test_date_only_window_is_ten_to_ten(self):
		self.assertEqual(("2026-12-20 10:00:00", "2026-12-20 22:00:00"), fd.date_only_window("2026-12-20"))
		self.assertEqual(43200, fd.DESK_DAY_SECONDS)

	def test_window_end_becomes_a_12_hour_duration(self):
		"""The service turns the end into custom_delivery_duration (seconds), uncapped."""
		from jarz_pos.services import invoice_creation as ic

		doc = SimpleNamespace(pos_profile=DESK)
		start, end = fd.date_only_window("2026-12-20")
		# A parser that holds whichever harness (or real frappe) is loaded first.
		self.p(frappe.utils, "get_datetime", new=lambda v=None: v if isinstance(v, datetime) else datetime.fromisoformat(str(v)))
		ic._apply_delivery_slot_fields(doc, start, end)
		self.assertEqual(43200, doc.custom_delivery_duration)
		self.assertEqual("10:00:00", doc.custom_delivery_time_from)

	def test_desk_skips_the_slot_grid_and_keeps_the_requested_end(self):
		src = _src("services/invoice_creation.py")
		body = src[src.index("if is_desk_order:") :]
		self.assertTrue(body.startswith("if is_desk_order:"))
		self.assertIn("delivery_end_datetime = _requested_delivery_end()", body[:400])
		self.assertIn('raw = getattr(frappe, "form_dict", {}).get("delivery_end_datetime")', src)

	def test_desk_membership_still_applies_but_not_the_shift(self):
		from jarz_pos.api import invoices

		self.use(DESK_ON)
		self.p(ac, "user_requires_pos_shift", return_value=True)
		self.p(ac, "get_open_shift_for_profile", return_value=None)
		guard = self.p(invoices, "ensure_profile_scoped_invoice_access")
		invoices._guard_branch_sale(DESK, action_label="creating an order")
		guard.assert_called_once()
		guard.side_effect = ac.BranchAccessError("Wrong Branch")
		with self.assertRaises(ac.BranchAccessError):
			invoices._guard_branch_sale(DESK, action_label="creating an order")


# ---------------------------------------------------------------------------
# The till count
# ---------------------------------------------------------------------------
class TestTillCount(_Base):
	def setUp(self):
		super().setUp()
		self.use(DESK_ON)
		self.p(fd, "_session_user", return_value="mgr@x")

	def _arm(self, balance=1000.0, prior=None):
		self.p(fd, "can_count_till", return_value=True)
		self.p(fd, "_existing_count", return_value=prior)
		self.p(fd, "_desk_company", return_value="JARZ")
		self.p(fd, "till_account", return_value=TILL)
		self.p(fd, "_balance", return_value=balance)
		self.p(fd, "_over_short_account", return_value=OVER_SHORT)
		self.p(fd, "_full_name", return_value="Manager")
		# frappe.db.sql is patched below, so a real nowdate() would read the system
		# timezone through it and try to cache the MagicMock it gets back.
		self.p(frappe.utils, "nowdate", return_value="2026-12-10")
		self.lock = self.p(frappe.db, "sql")
		self.count_doc = None

		def get_doc(arg, *a, **k):
			# Real Frappe (CI) also calls get_doc with a doctype name string from
			# inside framework helpers; only the till-count dict is ours.
			if not isinstance(arg, dict):
				# A plain, picklable dict: real Frappe caches some of these docs
				# (a MagicMock cannot be pickled into the cache).
				return _AttrDict(doctype=arg, name=(a[0] if a else arg))
			self.count_doc = _FakeDoc(**arg)
			self.count_doc.name = "JTC-00001"
			return self.count_doc

		self.p(frappe, "get_doc", side_effect=get_doc)
		self.je = _FakeDoc(name="ACC-JV-1")
		self.new_doc = self.p(frappe, "new_doc", return_value=self.je)

	def _lines(self):
		return [(r.account, r.debit_in_account_currency, r.credit_in_account_currency) for r in self.je.accounts]

	def test_over_debits_the_till(self):
		self._arm()
		out = fd.record_till_count(1200, remarks="weekly", client_request_id="req-1")
		self.assertEqual((1000.0, 1200.0, 200.0, "ACC-JV-1", False), (
			out["expected_amount"], out["counted_amount"], out["difference"], out["journal_entry"], out["deduplicated"]
		))
		self.assertEqual([(TILL, 200.0, 0), (OVER_SHORT, 0, 200.0)], self._lines())
		self.assertTrue(self.je.submitted)
		self.assertTrue(self.count_doc.inserted)
		self.assertEqual(("req-1", "mgr@x", DESK, TILL), (
			self.count_doc.client_request_id, self.count_doc.counted_by, self.count_doc.pos_profile, self.count_doc.till_account
		))
		self.count_doc.db_set.assert_called_once_with("journal_entry", "ACC-JV-1", update_modified=False)
		self.assertIn("FOR UPDATE", self.lock.call_args[0][0])

	def test_short_credits_the_till(self):
		self._arm()
		out = fd.record_till_count("900")
		self.assertEqual(-100.0, out["difference"])
		self.assertEqual([(OVER_SHORT, 100.0, 0), (TILL, 0, 100.0)], self._lines())

	def test_zero_records_the_count_and_posts_nothing(self):
		self._arm()
		out = fd.record_till_count(1000)
		self.assertEqual((0.0, None), (out["difference"], out["journal_entry"]))
		self.new_doc.assert_not_called()
		self.assertTrue(self.count_doc.inserted)
		self.count_doc.db_set.assert_not_called()

	def test_retry_returns_the_first_count(self):
		prior = {"name": "JTC-00001", "posting_date": "2026-12-10", "expected_amount": 1000, "counted_amount": 1200,
			"difference": 200, "journal_entry": "ACC-JV-1", "counted_by": "mgr@x"}
		self._arm(prior=prior)
		out = fd.record_till_count(1200, client_request_id="req-1")
		self.assertTrue(out["deduplicated"])
		self.assertEqual("ACC-JV-1", out["journal_entry"])
		self.new_doc.assert_not_called()
		self.assertIsNone(self.count_doc)

	def test_negative_count_refused(self):
		self._arm()
		for bad in (-1, "abc", float("nan")):
			with self.assertRaises(frappe.ValidationError):
				fd.record_till_count(bad)
		self.new_doc.assert_not_called()

	def test_non_counter_refused(self):
		self.p(fd, "can_count_till", return_value=False)
		with self.assertRaises(frappe.PermissionError):
			fd.record_till_count(100)

	def test_who_may_count(self):
		from jarz_pos.services import branch_access

		permanent = self.p(branch_access, "_is_permanent_member", return_value=True)
		roles = self.p(fd, "_roles")
		roles.return_value = {ROLES.JARZ_MANAGER}
		self.assertTrue(fd.can_count_till("boss@x"))
		roles.return_value = set()
		self.assertTrue(fd.can_count_till(ROLES.ADMINISTRATOR))
		roles.return_value = {ROLES.JARZ_LINE_MANAGER}
		self.assertTrue(fd.can_count_till("lm@x"))
		permanent.assert_called_with("lm@x", DESK)
		permanent.return_value = False  # a day access only
		self.assertFalse(fd.can_count_till("lm@x"))
		roles.return_value = {"Jarz POS Staff"}
		permanent.return_value = True
		self.assertFalse(fd.can_count_till("cashier@x"))

	def test_status_for_a_manager(self):
		self.p(fd, "can_count_till", return_value=True)
		self.p(fd, "_desk_company", return_value="JARZ")
		self.p(fd, "till_account", return_value=TILL)
		self.p(fd, "_balance", return_value=1500.0)
		self.p(fd, "_full_name", return_value="Manager")
		self.p(fd, "_count_rows", return_value=[
			{"posting_date": date(2026, 12, 3), "counted_amount": 900, "difference": -100, "counted_by": "mgr@x"}
		])
		self.p(frappe.utils, "nowdate", return_value="2026-12-10")
		self.assertEqual(
			{
				"till_account": TILL,
				"balance": 1500.0,
				"last_count": {"date": "2026-12-03", "counted": 900.0, "difference": -100.0, "by": "Manager"},
				"days_since_count": 7,
				"can_count": True,
			},
			fd.till_status(),
		)

	def test_status_for_an_outsider_is_empty_not_an_error(self):
		self.p(fd, "can_count_till", return_value=False)
		self.p(fd, "_can_view_till", return_value=False)
		balance = self.p(fd, "_balance")
		self.assertEqual(
			{"till_account": None, "balance": None, "last_count": None, "days_since_count": None, "can_count": False},
			fd.till_status(),
		)
		balance.assert_not_called()

	def test_counts_list_is_for_viewers_only(self):
		self.p(fd, "_can_view_till", return_value=False)
		with self.assertRaises(frappe.PermissionError):
			fd.till_counts()

	def test_endpoints_delegate(self):
		from jarz_pos.api import factory_desk as api

		record = self.p(fd, "record_till_count", return_value={"name": "JTC-1"})
		self.assertEqual({"name": "JTC-1"}, api.record_desk_till_count("50", remarks="r", client_request_id="c"))
		record.assert_called_once_with("50", remarks="r", client_request_id="c")
		self.p(fd, "till_status", return_value={"can_count": True})
		self.assertEqual({"can_count": True}, api.get_desk_till_status())
		counts = self.p(fd, "till_counts", return_value=[])
		self.assertEqual([], api.get_desk_till_counts(5))
		counts.assert_called_once_with(5)


# ---------------------------------------------------------------------------
# Config and the on/off switch
# ---------------------------------------------------------------------------
class TestConfigAndToggle(_Base):
	def setUp(self):
		super().setUp()
		self.p(ff, "get_factory_warehouse", return_value=FG)
		self.p(ff, "warehouse_problem", return_value=None)
		self.p(ff, "default_company", return_value="JARZ")
		self.p(ff, "can_use_factory_fulfilment", return_value=True)

	def _config(self):
		from jarz_pos.api import factory_fulfilment as api

		self.p(ff, "can_configure_factory_fulfilment", return_value=False)
		return api.get_factory_fulfilment_config()

	def test_config_for_a_desk_member(self):
		self.use(DESK_ON)
		self.p(fd, "setting_on", return_value=True)
		self.p(ac, "get_user_pos_profiles", return_value=["Dokki", DESK])
		config = self._config()
		self.assertEqual((True, DESK, True), (config["desk_enabled"], config["desk_profile"], config["desk_member"]))
		self.assertTrue(config["enabled"])

	def test_config_for_a_rep_outside_the_desk(self):
		self.use(DESK_ON)
		self.p(fd, "setting_on", return_value=True)
		self.p(ac, "get_user_pos_profiles", return_value=["Dokki"])
		self.assertFalse(self._config()["desk_member"])

	def test_config_while_the_desk_is_off(self):
		self.use(DESK_OFF)
		self.p(fd, "setting_on", return_value=True)
		config = self._config()
		self.assertEqual((False, None, False), (config["desk_enabled"], config["desk_profile"], config["desk_member"]))

	def _toggle_env(self, desks, flag_on, pending=0, configurer=True):
		self.use(desks)
		self.p(ff, "can_configure_factory_fulfilment", return_value=configurer)
		self.p(fd, "setting_on", return_value=flag_on)
		self.p(fd, "count_undispatched_desk_orders", return_value=pending)
		self.p(frappe.db, "get_value", return_value="JARZ")
		self.set_value = self.p(frappe.db, "set_value")
		self.set_single = self.p(frappe.db, "set_single_value")
		self.comment = MagicMock()
		self.get_doc = self.p(frappe, "get_doc", return_value=self.comment)

	def test_switching_on_enables_the_profile_and_comments(self):
		self._toggle_env(DESK_OFF, flag_on=False)
		self.assertTrue(fd.set_desk_enabled("1"))
		self.set_value.assert_called_once_with("POS Profile", DESK, "disabled", 0)
		self.set_single.assert_called_once_with(fd.SETTINGS, fd.SETTING_ENABLED, 1)
		payload = self.get_doc.call_args[0][0]
		self.assertEqual(("Comment", "Info", fd.SETTINGS), (payload["doctype"], payload["comment_type"], payload["reference_doctype"]))
		self.assertIn("switched the Factory Desk on", payload["content"])
		self.comment.insert.assert_called_once()

	def test_switching_off_is_refused_while_desk_orders_wait(self):
		self._toggle_env(DESK_ON, flag_on=True, pending=3)
		with self.assertRaises(frappe.ValidationError) as cm:
			fd.set_desk_enabled(0)
		self.assertIn("3 Factory Desk order(s)", str(cm.exception))
		self.set_value.assert_not_called()
		self.set_single.assert_not_called()

	def test_switching_off_disables_the_profile(self):
		self._toggle_env(DESK_ON, flag_on=True)
		self.assertFalse(fd.set_desk_enabled("0"))
		self.set_value.assert_called_once_with("POS Profile", DESK, "disabled", 1)
		self.set_single.assert_called_once_with(fd.SETTINGS, fd.SETTING_ENABLED, 0)

	def test_no_change_writes_nothing(self):
		self._toggle_env(DESK_ON, flag_on=True)
		self.assertTrue(fd.set_desk_enabled(1))
		self.set_value.assert_not_called()
		self.get_doc.assert_not_called()

	def test_non_configurer_refused(self):
		self._toggle_env(DESK_OFF, flag_on=False, configurer=False)
		with self.assertRaises(frappe.PermissionError):
			fd.set_desk_enabled(1)
		self.set_value.assert_not_called()

	def test_switching_on_without_a_desk_runs_the_setup_then_refuses(self):
		self._toggle_env(NO_DESK, flag_on=False)
		setup = self.p(fd, "ensure_factory_desk", return_value={})
		with self.assertRaises(frappe.ValidationError) as cm:
			fd.set_desk_enabled(1)
		setup.assert_called_once()
		self.assertIn("not set up yet", str(cm.exception))

	def test_undispatched_query(self):
		sql = self.p(frappe.db, "sql", return_value=[[2]])
		self.assertEqual(2, fd.count_undispatched_desk_orders(DESK))
		query, params = sql.call_args[0][:2]
		for needle in ("custom_kanban_profile = %(profile)s", "NOT EXISTS", "is_return"):
			self.assertIn(needle, query)
		self.assertEqual(DESK, params["profile"])
		self.assertEqual(0, fd.count_undispatched_desk_orders(None))

	def test_endpoint_switches_and_returns_the_config(self):
		from jarz_pos.api import factory_fulfilment as api

		toggle = self.p(fd, "set_desk_enabled", return_value=True)
		self.p(api, "get_factory_fulfilment_config", return_value={"desk_enabled": True})
		self.assertEqual({"desk_enabled": True}, api.set_factory_desk_enabled("1"))
		toggle.assert_called_once_with("1")


# ---------------------------------------------------------------------------
# Production plan demand
# ---------------------------------------------------------------------------
CONTEXT = {
	"company": "Jarz Co",
	"season": {"name": "Ramadan", "multiplier": 1.8},
	"default_target_days": 10,
	"thresholds": {"critical_days": 5, "watch_days": 14, "overstock_days": 90},
}


def _board_row(item_code="PIST-M", **overrides):
	row = {
		"item_code": item_code,
		"item_name": "Pistachio Medium",
		"stock_uom": "Nos",
		"item_group": "Medium",
		"default_bom": f"BOM-{item_code}",
		"bom_qty": 10.0,
		"company": "Jarz Co",
		"velocity_30d": 4.0,
		"velocity_60d": 5.0,
		"velocity_trend": "Rising",
		"velocity_updated_on": "2026-07-28 03:00:00",
		"target_days_override": None,
	}
	row.update(overrides)
	return row


DEMAND = {"PIST-M": {"qty": 150.0, "orders": 2, "next_delivery_date": "2026-12-12"}}


class TestProductionDemand(_Base):
	def test_demand_query_carries_the_delivery_date(self):
		sql = self.p(frappe.db, "sql", return_value=[
			{"item_code": "PIST-M", "qty": 150, "orders": 2, "next_delivery_date": date(2026, 12, 12)}
		])
		self.assertEqual(DEMAND, ff.committed_factory_demand(["PIST-M"], warehouse=FG))
		query, params = sql.call_args[0][:2]
		for needle in ("custom_fulfilment_warehouse = %(warehouse)s", "NOT EXISTS", "MIN(si.custom_delivery_date)"):
			self.assertIn(needle, query)
		self.assertEqual(FG, params["warehouse"])

	def test_annotate_adds_the_keys_in_place(self):
		self.p(ff, "get_factory_warehouse", return_value=FG)
		self.p(ff, "committed_factory_demand", return_value=DEMAND)
		items = [{"item_code": "PIST-M"}, {"item_code": "MANGO-L"}]
		self.assertIs(items, fd.annotate_b2b_demand(items))
		self.assertEqual((150.0, 2, "2026-12-12"), (
			items[0]["b2b_committed_qty"], items[0]["b2b_order_count"], items[0]["b2b_next_delivery_date"]
		))
		self.assertEqual((0.0, 0, None), (
			items[1]["b2b_committed_qty"], items[1]["b2b_order_count"], items[1]["b2b_next_delivery_date"]
		))

	def test_no_factory_store_adds_nothing(self):
		self.p(ff, "get_factory_warehouse", return_value=None)
		demand = self.p(ff, "committed_factory_demand")
		items = [{"item_code": "PIST-M"}]
		fd.annotate_b2b_demand(items)
		self.assertEqual([{"item_code": "PIST-M"}], items)
		demand.assert_not_called()

	def test_daily_plan_template_shows_b2b_orders(self):
		from jarz_pos.api import daily_plan

		self.p(ff, "get_factory_warehouse", return_value=FG)
		self.p(ff, "committed_factory_demand", return_value=DEMAND)
		self.p(daily_plan, "_ensure_view_access")
		self.p(daily_plan, "_resolve_company", return_value="JARZ")
		self.p(daily_plan, "_find_open_plan", return_value=None)
		self.p(daily_plan.planning, "_resolve_mix_item", return_value="Cheesecake Mix")
		self.p(daily_plan.planning, "_resolve_mix_batch_qty", return_value=(9.52, "Kg", "BOM-MIX"))
		self.p(daily_plan.planning, "_resolve_planable_rows", return_value=[
			{"item_code": "PIST-M", "item_name": "Pistachio Medium", "item_group": "Medium", "stock_uom": "Nos",
				"default_bom": "BOM-PIST-M", "mix_qty_per_unit": 0.079}
		])
		self.p(daily_plan.planning, "jars_per_batch", return_value=120)
		self.p(daily_plan.planning, "_resolve_run_quality", return_value={1.5: 1.0})
		out = daily_plan.get_plan_template(plan_date="2026-12-10")
		self.assertEqual(150.0, out["items"][0]["b2b_committed_qty"])
		self.assertEqual("2026-12-12", out["items"][0]["b2b_next_delivery_date"])

	def test_production_board_shows_b2b_orders(self):
		from jarz_pos.api import production

		self.p(ff, "get_factory_warehouse", return_value=FG)
		self.p(ff, "committed_factory_demand", return_value=DEMAND)
		with (
			patch("jarz_pos.api.production._ensure_production_view_access"),
			patch("jarz_pos.api.production.planning.get_planning_context", return_value=CONTEXT),
			patch("jarz_pos.api.production.planning._resolve_default_company", return_value="Jarz Co"),
			patch("jarz_pos.api.production.planning._resolve_producible_rows", return_value=[_board_row()]),
			patch("jarz_pos.api.production.planning.resolve_phantom_boms", return_value=set()),
			patch("jarz_pos.api.production.planning._resolve_on_hand_map", return_value={"PIST-M": 20.0}),
			patch("jarz_pos.api.production.planning.build_capacity_map", return_value={}),
			patch("jarz_pos.api.production.planning._resolve_cache") as mock_cache,
			patch("jarz_pos.api.production.frappe") as mock_frappe,
		):
			mock_cache.return_value.get_value.return_value = None
			mock_frappe.utils.now_datetime.return_value = "2026-12-10 09:00:00"
			payload = production.get_production_suggestions()
		self.assertEqual(150.0, payload["items"][0]["b2b_committed_qty"])
		self.assertEqual(2, payload["items"][0]["b2b_order_count"])


# ---------------------------------------------------------------------------
# Branch profiles unchanged
# ---------------------------------------------------------------------------
class TestBranchesUnchanged(_Base):
	def test_branch_profiles_lists_every_profile_without_a_desk(self):
		self.p(frappe, "get_all", return_value=["Dokki", "Nasr city"])
		self.assertEqual(["Dokki", "Nasr city"], br.branch_profiles())

	def test_branch_profiles_drops_the_desk(self):
		self.use(DESK_ON)
		self.p(frappe, "get_all", return_value=["Dokki", DESK, "Nasr city"])
		self.assertEqual(["Dokki", "Nasr city"], br.branch_profiles())

	def test_a_mocked_answer_passes_through_prefer_branch(self):
		sentinel = MagicMock()
		self.assertIs(sentinel, br.prefer_branch(sentinel))

	def test_desk_off_leaves_the_phase1_switch_alone(self):
		self.p(fd, "setting_on", return_value=False)
		get_value = self.p(frappe.db, "get_value")
		fd.assert_branch_factory_switch_allowed(None)
		get_value.assert_not_called()

	def test_config_keys_off_without_a_desk(self):
		self.p(fd, "setting_on", return_value=True)
		self.assertEqual({"desk_enabled": False, "desk_profile": None, "desk_member": False}, fd.config_keys())


# ---------------------------------------------------------------------------
# Moving orders across the desk boundary
# ---------------------------------------------------------------------------
MOVE_REFUSAL = "Factory Desk orders stay on the desk; book a new order instead."


class TestDeskMoves(_Base):
	def _move(self, inv_profile, target, kanban=None, docstatus=0):
		"""Drive update_invoice_branch up to the first refusal it reaches."""
		from jarz_pos.api import manager

		inv = {"name": "SI-1", "pos_profile": inv_profile, "custom_kanban_profile": kanban or inv_profile,
			"docstatus": docstatus, "is_pos": 1}
		mock_frappe = MagicMock()
		mock_frappe.db.exists.return_value = True
		mock_frappe.db.get_value.return_value = 0
		mock_frappe.get_doc.return_value = SimpleNamespace(get=inv.get, name="SI-1")
		with (
			patch.object(manager, "frappe", mock_frappe),
			patch.object(manager, "_ensure_profile_scoped_invoice_access") as scoped,
		):
			out = manager.update_invoice_branch("SI-1", target)
		scoped.assert_called_once()
		return out

	def test_moving_onto_the_desk_is_refused(self):
		self.use(DESK_ON)
		self.assertEqual({"success": False, "error": MOVE_REFUSAL}, self._move("Dokki", DESK))

	def test_moving_a_desk_order_off_the_desk_is_refused(self):
		self.use(DESK_ON)
		self.assertEqual({"success": False, "error": MOVE_REFUSAL}, self._move(DESK, "Dokki"))

	def test_branch_to_branch_passes_the_desk_check(self):
		# Reaches the next, pre-existing rule (a draft cannot be reassigned).
		for desks in (DESK_ON, NO_DESK):
			self.use(desks)
			out = self._move("Dokki", "Nasr city")
			self.assertEqual("Only submitted POS invoices can be reassigned", out["error"])

	def test_no_desk_reads_nothing(self):
		self.assertIsNone(fd.desk_move_refusal(("Dokki",), "Nasr city"))
		self.read_desks.assert_called_once()  # the cached desk rows only, no other read

	def test_refusal_helper(self):
		self.use(DESK_ON)
		self.assertEqual(MOVE_REFUSAL, fd.desk_move_refusal(("Dokki", "Dokki"), DESK))
		self.assertEqual(MOVE_REFUSAL, fd.desk_move_refusal((DESK, None), "Dokki"))
		self.assertEqual(MOVE_REFUSAL, fd.desk_move_refusal(("Dokki", DESK), "Nasr city"))
		self.assertIsNone(fd.desk_move_refusal(("Dokki", None), "Nasr city"))

	def test_amendment_cannot_cross_the_desk(self):
		self.use(DESK_ON)
		get_value = self.p(frappe.db, "get_value", return_value={"pos_profile": DESK, "custom_kanban_profile": DESK})
		with self.assertRaises(frappe.ValidationError) as cm:
			fd.assert_amendment_stays_on_its_side("SI-OLD", "Dokki")
		self.assertIn(MOVE_REFUSAL, str(cm.exception))
		fd.assert_amendment_stays_on_its_side("SI-OLD", DESK)
		get_value.return_value = {"pos_profile": "Dokki", "custom_kanban_profile": "Dokki"}
		with self.assertRaises(frappe.ValidationError):
			fd.assert_amendment_stays_on_its_side("SI-OLD", DESK)
		fd.assert_amendment_stays_on_its_side("SI-OLD", "Nasr city")

	def test_amendment_check_costs_nothing_without_a_desk_or_source(self):
		get_value = self.p(frappe.db, "get_value")
		fd.assert_amendment_stays_on_its_side("SI-OLD", "Dokki")
		self.use(DESK_ON)
		fd.assert_amendment_stays_on_its_side(None, DESK)
		get_value.assert_not_called()

	def test_amendment_check_runs_before_the_factory_rules(self):
		src = _src("services/invoice_creation.py")
		guard = src.index("_factory_desk.assert_amendment_stays_on_its_side(amended_from, pos_profile.name)")
		self.assertLess(guard, src.index("_factory_desk.assert_can_book_on_desk("))
		self.assertLess(guard, src.index("invoice_doc = _create_invoice_document(logger)"))


# ---------------------------------------------------------------------------
# Branch Access lists the switched-off desk for managers of every branch
# ---------------------------------------------------------------------------
class TestBranchAccessOffDesk(_Base):
	def setUp(self):
		super().setUp()
		from jarz_pos.services import branch_access as ba

		self.ba = ba
		self.p(ba, "ensure_access")
		self.p(ba, "_session_user", return_value="boss@x")
		self.p(ba, "_enabled_profiles", return_value=["Dokki", "Nasr city"])
		self.p(ba, "profiles_by_shift_location", return_value={})
		self.p(ba, "_open_shift_payload", return_value=None)
		self.p(ba, "_home_locations", return_value={})
		self.get_all = self.p(frappe, "get_all", return_value=[])

	def _branches(self, manage_all):
		self.p(self.ba, "can_manage_all", return_value=manage_all)
		self.p(self.ba, "manageable_profiles", return_value=["Dokki", "Nasr city"] if manage_all else ["Dokki"])
		return {b["pos_profile"]: b for b in self.ba.get_branch_access()["branches"]}

	def test_manager_sees_the_switched_off_desk(self):
		self.use(DESK_OFF)
		rows = self._branches(True)
		self.assertEqual(["Dokki", DESK, "Nasr city"], list(rows))
		self.assertEqual("Factory Desk", rows[DESK]["profile_type"])
		self.assertTrue(rows[DESK]["manageable"])
		member_query = [c for c in self.get_all.call_args_list if c.args and c.args[0] == self.ba.MEMBER_DOCTYPE]
		self.assertIn(DESK, member_query[0].kwargs["filters"]["parent"][1])

	def test_line_manager_does_not_see_the_switched_off_desk(self):
		self.use(DESK_OFF)
		self.assertEqual(["Dokki", "Nasr city"], list(self._branches(False)))

	def test_no_desk_lists_exactly_the_enabled_branches(self):
		rows = self._branches(True)
		self.assertEqual(["Dokki", "Nasr city"], list(rows))
		self.assertEqual({"Branch"}, {r["profile_type"] for r in rows.values()})

	def test_manager_may_add_members_to_the_switched_off_desk(self):
		self.use(DESK_OFF)
		self.p(self.ba, "can_manage_all", return_value=True)
		self.ba.ensure_can_manage(DESK, "cashier@x")

	def test_line_manager_may_not(self):
		self.use(DESK_OFF)
		self.p(self.ba, "can_manage_all", return_value=False)
		with self.assertRaises(frappe.ValidationError) as cm:
			self.ba.ensure_can_manage(DESK, "cashier@x")
		self.assertIn("is not an active branch", str(cm.exception))

	def test_a_disabled_branch_is_still_refused(self):
		self.use(DESK_OFF)
		self.p(self.ba, "can_manage_all", return_value=True)
		with self.assertRaises(frappe.ValidationError):
			self.ba.ensure_can_manage("Old branch", "cashier@x")


if __name__ == "__main__":
	unittest.main()
