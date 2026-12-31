"""Ship from factory (feature factory-fulfilment, 2026-12-10). Pure mock / unittest.

A B2B Supply order may be booked on a branch POS Profile while its STOCK leaves the
factory finished-goods store (``Jarz POS Settings.factory_fulfilment_warehouse``).
These cases pin: who may do it and the refusals, the line stamp, the Delivery Note
drawing from the factory and never reading the branch, the hard "factory never
dispatches short" refusal (no shortage-confirm bypass), committed stock, the typed
B2B delivery income rule, the amendment carry, the branch move, labels, returns,
products and the app-side configuration endpoints.

No site and no real ``frappe`` needed: when ``frappe`` is not importable (the local
PC) a stand-in is installed BEFORE the app modules are imported -- a finder serves
auto-stub modules for ``frappe`` / ``erpnext`` / ``hrms`` (and any missing
third-party package the import chain asks for). On CI, where frappe exists, the
real one is used and every database call below is patched.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys
import types
import unittest
from contextlib import nullcontext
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
	utils.get_datetime = lambda v=None: v if isinstance(v, datetime) else datetime.now()
	utils.add_days = lambda d, n: _getdate(d).fromordinal(_getdate(d).toordinal() + int(n))
	frappe.utils = utils


_install_frappe_stub()

import frappe  # noqa: E402

from jarz_pos.services import commercial_policy as cp  # noqa: E402
from jarz_pos.services import factory_fulfilment as ff  # noqa: E402

FG = "Finished Goods - J"
BRANCH = "Dokki - J"
OTHER_FG = "Factory Store 2 - J"
APP_ROOT = Path(__file__).resolve().parents[1]

WAREHOUSES = {
	FG: {"name": FG, "company": "JARZ", "is_group": 0, "disabled": 0},
	BRANCH: {"name": BRANCH, "company": "JARZ", "is_group": 0, "disabled": 0},
	OTHER_FG: {"name": OTHER_FG, "company": "JARZ", "is_group": 0, "disabled": 0},
	"Stores - J": {"name": "Stores - J", "company": "JARZ", "is_group": 1, "disabled": 0},
	"Old Store - J": {"name": "Old Store - J", "company": "JARZ", "is_group": 0, "disabled": 1},
	"FG - Other": {"name": "FG - Other", "company": "Other Co", "is_group": 0, "disabled": 0},
}


class _Row(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


def _line(code="PIST-M", qty=3, warehouse=FG, **extra):
	data = {
		"name": f"SII-{code}",
		"item_code": code,
		"item_name": code,
		"description": code,
		"qty": qty,
		"stock_qty": qty,
		"conversion_factor": 1,
		"uom": "Nos",
		"stock_uom": "Nos",
		"rate": 100,
		"amount": 100 * qty,
		"warehouse": warehouse,
		"item_group": "Medium",
		"is_bundle_parent": 0,
	}
	data.update(extra)
	return _Row(**data)


def _invoice(factory=FG, items=None, **extra):
	data = {
		"name": "SI-1",
		"docstatus": 1,
		"company": "JARZ",
		"customer": "Shop",
		"pos_profile": "Dokki",
		"custom_kanban_profile": "Dokki",
		"custom_fulfilment_warehouse": factory,
		"items": items if items is not None else [_line()],
	}
	data.update(extra)
	return _Row(**data)


def _src(relative: str) -> str:
	return (APP_ROOT / relative).read_text(encoding="utf-8")


class _Base(unittest.TestCase):
	"""Patches the shared ``frappe`` object; works on the stub and on the real one."""

	setting = FG
	bins: dict = {}
	pos_profile_warehouse = None  # None: reading the POS Profile is a test failure

	def p(self, target, attr, **kwargs):
		patcher = patch.object(target, attr, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def db(self, *, roles=("B2B Sales Rep",)):
		self.pos_profile_reads = []

		def get_single_value(doctype, field, *a, **k):
			if field == ff.SETTING_FIELD:
				return self.setting
			return None

		def get_value(doctype, name=None, field=None, *a, as_dict=False, **k):
			if doctype == "POS Profile":
				self.pos_profile_reads.append(name)
				if self.pos_profile_warehouse is None:
					raise AssertionError(f"POS Profile {name} read for a factory order")
				return self.pos_profile_warehouse
			if doctype == "Warehouse":
				row = WAREHOUSES.get(name)
				if row is None:
					return None
				if isinstance(field, (list, tuple)):
					return _AttrDictLike(row) if as_dict else [row.get(f) for f in field]
				return row.get(field)
			if doctype == "Item":
				return 1
			if doctype == "Bin":
				return self.bins.get((name or {}).get("item_code"), 0)
			return None

		self.p(frappe.db, "get_single_value", side_effect=get_single_value)
		self.p(frappe.db, "get_value", side_effect=get_value)
		self.p(frappe.db, "exists", return_value=True)
		self.p(frappe, "get_roles", return_value=list(roles))


class _AttrDictLike(dict):
	def __getattr__(self, key):
		return self.get(key)


# ---------------------------------------------------------------------------
# Refusals and the line stamp
# ---------------------------------------------------------------------------
class TestStamping(_Base):
	def setUp(self):
		self.p(ff, "_invoice_field_ready", return_value=True)

	def test_b2b_rep_on_b2b_supply_gets_the_factory_store(self):
		self.db()
		self.assertEqual(FG, ff.assert_can_fulfil_from_factory("B2B Supply", "JARZ"))

	def test_manager_is_allowed_too(self):
		self.db(roles=("JARZ Manager",))
		self.assertEqual(FG, ff.assert_can_fulfil_from_factory("B2B Supply", "JARZ"))

	def test_wrong_purpose_refused(self):
		self.db()
		with self.assertRaises(frappe.ValidationError) as cm:
			ff.assert_can_fulfil_from_factory("Standard", "JARZ")
		self.assertIn("only for B2B Supply", str(cm.exception))

	def test_cashier_refused(self):
		self.db(roles=("Jarz POS Staff",))
		with self.assertRaises(frappe.ValidationError) as cm:
			ff.assert_can_fulfil_from_factory("B2B Supply", "JARZ")
		self.assertIn("Not permitted", str(cm.exception))

	def test_no_setting_refused(self):
		self.setting = None
		self.db()
		with self.assertRaises(frappe.ValidationError) as cm:
			ff.assert_can_fulfil_from_factory("B2B Supply", "JARZ")
		self.assertIn("Factory Finished-Goods Store", str(cm.exception))

	def _refused(self, setting, needle):
		self.setting = setting
		self.db()
		with self.assertRaises(frappe.ValidationError) as cm:
			ff.assert_can_fulfil_from_factory("B2B Supply", "JARZ")
		self.assertIn(needle, str(cm.exception))

	def test_disabled_store_refused(self):
		self._refused("Old Store - J", "disabled")

	def test_group_store_refused(self):
		self._refused("Stores - J", "group")

	def test_other_company_store_refused(self):
		self._refused("FG - Other", "Other Co")

	def test_missing_store_refused(self):
		self._refused("Nowhere - J", "was not found")

	def test_unmigrated_site_refused(self):
		self.db()
		self.p(ff, "_invoice_field_ready", return_value=False)
		with self.assertRaises(frappe.ValidationError) as cm:
			ff.assert_can_fulfil_from_factory("B2B Supply", "JARZ")
		self.assertIn("migrate", str(cm.exception))

	def test_stamp_points_every_line_at_the_factory(self):
		doc = SimpleNamespace(
			company="JARZ",
			items=[_line("A", warehouse=BRANCH), _line("B", warehouse=BRANCH), _Row(item_code="", warehouse=BRANCH)],
		)
		self.assertEqual(FG, ff.stamp_invoice(doc, FG))
		self.assertEqual(FG, doc.custom_fulfilment_warehouse)
		self.assertEqual([FG, FG, BRANCH], [r.warehouse for r in doc.items])
		self.assertEqual(FG, doc.set_warehouse)

	def test_creation_checks_before_insert_and_stamps_after_set_missing_values(self):
		# set_missing_values() (for_validate=False) rewrites every line warehouse from
		# the POS Profile, so the stamp must come after it and before the save.
		src = _src("services/invoice_creation.py")
		body = src[src.index("def create_pos_invoice(") :]
		check = body.index("_factory_fulfilment.assert_can_fulfil_from_factory(")
		create = body.index("invoice_doc = _create_invoice_document(logger)")
		validate = body.index("_validate_and_calculate_document(invoice_doc, logger)")
		stamp = body.index("_factory_fulfilment.stamp_invoice(invoice_doc, factory_warehouse)")
		save = body.index("_save_document(invoice_doc, delivery_datetime, logger")
		self.assertLess(check, create)
		self.assertLess(validate, stamp)
		self.assertLess(stamp, save)
		self.assertIn("fulfil_from_factory: bool | None = None", body)


# ---------------------------------------------------------------------------
# The stock route: resolver, Delivery Note, Out for Delivery refusal
# ---------------------------------------------------------------------------
class _FakeDN:
	def __init__(self):
		self.items = []
		self.flags = SimpleNamespace()
		self.name = "DN-1"
		self.set_warehouse = None
		self.inserted = False

	def append(self, table, row):
		self.items.append(row)

	def insert(self, **kwargs):
		self.inserted = True

	def submit(self):
		pass

	def db_set(self, *a, **k):
		pass


class TestStockRoute(_Base):
	def setUp(self):
		from jarz_pos.services import delivery_handling as dh

		self.dh = dh
		self.bins = {"PIST-M": 50, "MANGO-L": 50}
		self.p(dh, "_find_existing_delivery_note_for_invoice", return_value=None)
		self.p(dh, "_allow_disabled_invoice_items_for_delivery_note", side_effect=lambda codes: nullcontext())

	def test_factory_order_resolves_to_the_factory_without_reading_the_branch(self):
		self.db()
		self.assertEqual(FG, self.dh._resolve_invoice_operational_warehouse(_invoice()))
		self.assertEqual([], self.pos_profile_reads)

	def test_standard_order_still_resolves_to_the_branch(self):
		self.pos_profile_warehouse = BRANCH
		self.db()
		si = _invoice(factory=None, items=[_line(warehouse=BRANCH)])
		self.assertEqual(BRANCH, self.dh._resolve_invoice_operational_warehouse(si))
		self.assertEqual(["Dokki"], self.pos_profile_reads)

	def test_factory_store_of_another_company_is_refused(self):
		self.db()
		with self.assertRaises(frappe.ValidationError):
			self.dh._resolve_invoice_operational_warehouse(_invoice(factory="FG - Other"))

	def _ensure(self, si):
		self.p(frappe, "get_doc", return_value=si)
		dn = _FakeDN()
		new_doc = self.p(frappe, "new_doc", return_value=dn)
		return self.dh.ensure_delivery_note_for_invoice(si.name), dn, new_doc

	def test_delivery_note_draws_every_line_from_the_factory(self):
		self.db()
		si = _invoice(items=[_line("PIST-M", 3), _line("MANGO-L", 2)])
		out, dn, _new = self._ensure(si)
		self.assertIsNone(out["error"])
		self.assertEqual("DN-1", out["delivery_note"])
		self.assertTrue(dn.inserted)
		self.assertEqual(FG, dn.set_warehouse)
		self.assertEqual([FG, FG], [row["warehouse"] for row in dn.items])
		# The branch POS Profile was never consulted for this order's stock.
		self.assertEqual([], self.pos_profile_reads)

	def test_delivery_note_refuses_when_the_factory_is_short(self):
		self.bins = {"PIST-M": 1}
		self.db()
		out, dn, new_doc = self._ensure(_invoice(items=[_line("PIST-M", 3)]))
		self.assertIn("needs 3 from the factory store", out["error"])
		self.assertIn("only 1 there", out["error"])
		new_doc.assert_not_called()
		self.assertFalse(dn.inserted)

	def test_standard_order_delivery_note_unchanged(self):
		self.pos_profile_warehouse = BRANCH
		self.db()
		si = _invoice(factory=None, items=[_line("PIST-M", 3, warehouse=BRANCH)])
		out, dn, _new = self._ensure(si)
		self.assertIsNone(out["error"])
		self.assertEqual(BRANCH, dn.set_warehouse)
		self.assertEqual([BRANCH], [row["warehouse"] for row in dn.items])

	def test_preview_factory_shortage_is_a_hard_refusal(self):
		self.bins = {"PIST-M": 1}
		self.db()
		self.p(self.dh, "is_negative_stock_allowed", return_value=True)
		preview = self.dh.get_ofd_shortage_preview([_invoice(items=[_line("PIST-M", 3)])])
		self.assertTrue(preview["blocking"])
		self.assertEqual([], preview["approvable_shortages"])
		self.assertEqual([], preview["shortages"])
		self.assertFalse(preview["requires_reason"])
		self.assertEqual(1, len(preview["factory_shortages"]))
		entry = preview["factory_shortages"][0]
		self.assertEqual((3.0, 1.0, FG), (entry["required_qty"], entry["available_qty"], entry["warehouse"]))
		errors = self.dh.build_ofd_preview_errors(preview)
		self.assertTrue(any("cannot go out short" in e and "PIST-M" in e for e in errors))

	def test_preview_branch_shortage_stays_confirmable(self):
		self.pos_profile_warehouse = BRANCH
		self.bins = {"PIST-M": 1}
		self.db()
		self.p(self.dh, "is_negative_stock_allowed", return_value=True)
		si = _invoice(factory=None, items=[_line("PIST-M", 3, warehouse=BRANCH)])
		preview = self.dh.get_ofd_shortage_preview([si])
		self.assertEqual(1, len(preview["approvable_shortages"]))
		self.assertNotIn("factory_shortages", preview)
		self.assertFalse(preview["blocking"])

	def test_shortage_confirm_cannot_dispatch_a_factory_order(self):
		self.bins = {"PIST-M": 0}
		self.db()
		self.p(self.dh, "is_negative_stock_allowed", return_value=True)
		notify = self.p(self.dh, "notify_approved_shortage")
		update = self.p(self.dh, "update_submitted_sales_invoice_fields")
		territories = types.ModuleType("jarz_pos.api.territories")
		territories.territory_has_children = lambda t: False
		si = _invoice(items=[_line("PIST-M", 2)])
		with (
			patch.dict(sys.modules, {"jarz_pos.api.territories": territories}),
			patch("jarz_pos.services.ofd_pin_gate.build_missing_pin_errors", return_value=[]),
		):
			gates = self.dh.evaluate_dispatch_gates(si, shortage_approved=True, shortage_cause="count_wrong")
			self.assertTrue(any("cannot go out short" in e for e in gates["errors"]))
			self.assertFalse(gates["requires_shortage_reason"])
			self.assertEqual({}, gates["audit_field_values"])
			with self.assertRaises(frappe.ValidationError):
				self.dh.enforce_dispatch_gates(si, shortage_approved=True, shortage_cause="count_wrong")
		notify.assert_not_called()
		update.assert_not_called()

	def test_kanban_and_trips_error_builders_carry_validation_errors(self):
		# The factory refusal rides in validation_errors so the duplicated builders
		# in api/kanban.py and api/trips.py refuse it without their own copy.
		for rel in ("api/kanban.py", "api/trips.py"):
			src = _src(rel)
			body = src[src.index("def _build_ofd_preview_errors") :]
			self.assertIn('preview.get("validation_errors")', body[:300], rel)


# ---------------------------------------------------------------------------
# Delivery income typed on a B2B Supply order (owner decision 3)
# ---------------------------------------------------------------------------
class TestDeliveryIncomeRule(unittest.TestCase):
	def _suppressed(self, purpose="B2B Supply", typed=200.0, **flags):
		base = {
			"pickup": False,
			"explicit_hint": False,
			"partner_tax_suppressed": False,
			"free_shipping_bundle": False,
			"delivery_promotion": False,
			"policy_zero": False,
			"promo_free_delivery": False,
		}
		base.update(flags)
		return cp.resolve_shipping_income_suppression(
			order_purpose=purpose, delivery_income_override=typed, **base
		)

	def test_typed_200_is_charged_over_policy_zero_and_the_999_promotion(self):
		self.assertFalse(self._suppressed(policy_zero=True, delivery_promotion=True))

	def test_typed_beats_code_bundle_and_zero_hint_too(self):
		self.assertFalse(
			self._suppressed(
				policy_zero=True, promo_free_delivery=True, free_shipping_bundle=True, explicit_hint=True
			)
		)

	def test_untyped_b2b_stays_free(self):
		self.assertTrue(self._suppressed(typed=None, policy_zero=True))
		self.assertTrue(self._suppressed(typed=0.0, policy_zero=True))

	def test_pickup_still_suppresses(self):
		self.assertTrue(self._suppressed(pickup=True, policy_zero=True))

	def test_non_b2b_purpose_unchanged(self):
		self.assertTrue(self._suppressed(purpose="Standard", delivery_promotion=True))
		self.assertTrue(self._suppressed(purpose="Sample - Courier", policy_zero=True))
		self.assertFalse(self._suppressed(purpose="Standard"))

	def test_partner_order_keeps_no_tax_rows(self):
		self.assertTrue(self._suppressed(partner_tax_suppressed=True))

	def test_invoice_creation_uses_the_rule(self):
		src = _src("services/invoice_creation.py")
		self.assertIn("_commercial_policy.resolve_shipping_income_suppression(", src)
		self.assertIn("delivery_income_override=delivery_income_override", src)


# ---------------------------------------------------------------------------
# Amendment, branch move, alignment report
# ---------------------------------------------------------------------------
class _FakeInvoice:
	def __init__(self, **data):
		self._data = dict(data)
		self.name = self._data["name"]

	def __getattr__(self, key):
		if key in self._data:
			return self._data[key]
		raise AttributeError(key)

	def get(self, key, default=None):
		return self._data.get(key, default)

	def reload(self):
		return None


class TestAmendment(unittest.TestCase):
	def setUp(self):
		from jarz_pos.api import manager

		self.m = manager

	def test_carries_the_flag_by_default(self):
		source = _FakeInvoice(name="SI-1", custom_fulfilment_warehouse=FG)
		self.assertTrue(self.m._resolve_amendment_fulfil_from_factory(source, None))
		self.assertTrue(self.m._resolve_amendment_fulfil_from_factory(source, ""))

	def test_explicit_value_overrides(self):
		factory = _FakeInvoice(name="SI-1", custom_fulfilment_warehouse=FG)
		standard = _FakeInvoice(name="SI-2", custom_fulfilment_warehouse=None)
		self.assertFalse(self.m._resolve_amendment_fulfil_from_factory(factory, "0"))
		self.assertFalse(self.m._resolve_amendment_fulfil_from_factory(factory, 0))
		self.assertTrue(self.m._resolve_amendment_fulfil_from_factory(standard, "1"))
		self.assertFalse(self.m._resolve_amendment_fulfil_from_factory(standard, None))

	def test_request_id_unchanged_unless_the_switch_is_sent(self):
		kwargs = dict(
			invoice_id="SI-1",
			cart_json=[],
			pos_profile_name=None,
			customer_name=None,
			shipping_address_name=None,
			required_delivery_datetime=None,
			delivery_end_datetime=None,
			sales_partner=None,
			payment_type=None,
			pickup=None,
			payment_method=None,
		)
		plain = self.m._build_invoice_amendment_request_id(**kwargs)
		self.assertEqual(plain, self.m._build_invoice_amendment_request_id(**kwargs, fulfil_from_factory=None))
		self.assertNotEqual(plain, self.m._build_invoice_amendment_request_id(**kwargs, fulfil_from_factory="1"))

	def test_job_forwards_the_flag_and_creation_rechecks_it(self):
		src = _src("api/manager.py")
		job = src[src.index("def _run_invoice_amendment_job(") :]
		job = job[: job.index("\ndef ", 10)]
		self.assertIn("_resolve_amendment_fulfil_from_factory(source_invoice, fulfil_from_factory)", job)
		self.assertIn('{"fulfil_from_factory": True} if effective_fulfil_from_factory', job)
		endpoint = src[src.index("def submit_invoice_amendment(") :]
		self.assertIn("fulfil_from_factory: bool | int | str | None = None", endpoint[: endpoint.index('"""')])


class TestBranchMove(unittest.TestCase):
	def test_moving_a_factory_order_keeps_its_lines_on_the_factory(self):
		from jarz_pos.api import manager

		row = SimpleNamespace(name="SII-001", item_code="PIST-M", warehouse=FG)
		invoice = _FakeInvoice(
			name="INV-001",
			docstatus=1,
			is_pos=1,
			company="JARZ",
			pos_profile="Dokki",
			custom_kanban_profile="Dokki",
			custom_sales_invoice_state="In Progress",
			custom_fulfilment_warehouse=FG,
			items=[row],
		)
		invoice.add_comment = MagicMock()
		meta = MagicMock()
		meta.get_field.side_effect = lambda f: object() if f in {"custom_kanban_profile", "set_warehouse"} else None

		def get_value(doctype, name=None, field=None, *a, as_dict=False, **k):
			if doctype == "Warehouse" and isinstance(field, (list, tuple)):
				return _AttrDictLike(WAREHOUSES[name])
			return {
				("POS Profile", "Nasr city", "disabled"): 0,
				("POS Profile", "Nasr city", "warehouse"): "Nasr city - J",
				("Warehouse", "Nasr city - J", "company"): "JARZ",
				("Item", "PIST-M", "is_stock_item"): 1,
			}.get((doctype, name, field))

		mock_frappe = MagicMock()
		mock_frappe.ValidationError = frappe.ValidationError
		mock_frappe.PermissionError = frappe.PermissionError
		mock_frappe.flags = SimpleNamespace(ignore_permissions=False, ignore_validate=False)
		mock_frappe.db.exists.return_value = True
		mock_frappe.db.get_value.side_effect = get_value
		mock_frappe.get_doc.return_value = invoice
		mock_frappe.get_meta.return_value = meta
		updates = {}
		mock_frappe.db.set_value.side_effect = lambda dt, name, field, value, update_modified=True: updates.setdefault(
			(dt, field), value
		)

		with (
			patch.object(manager, "frappe", mock_frappe),
			patch.object(ff, "frappe", mock_frappe),
			patch.object(manager, "_ensure_profile_scoped_invoice_access"),
			patch.object(manager, "_get_state_field_options", return_value=["Received", "In Progress"]),
			patch.object(manager, "record_state_change"),
			patch.object(manager, "_publish_invoice_reassignment_refresh"),
			patch.object(manager, "notify_invoice_reassignment"),
		):
			result = manager.update_invoice_branch(invoice_id="INV-001", new_branch="Nasr city")

		self.assertTrue(result.get("success"), result)
		self.assertEqual("Nasr city", updates[("Sales Invoice", "custom_kanban_profile")])
		self.assertEqual(FG, updates[("Sales Invoice", "set_warehouse")])
		self.assertNotIn(("Sales Invoice Item", "warehouse"), updates)
		self.assertEqual(FG, row.warehouse)
		self.assertEqual(FG, result["target_warehouse"])

	def test_alignment_report_leaves_factory_orders_alone(self):
		from jarz_pos.api import manager

		mock_frappe = MagicMock()
		mock_frappe.db.has_column.return_value = True
		mock_frappe.db.sql.return_value = []
		with (
			patch.object(manager, "frappe", mock_frappe),
			patch.object(manager, "_ensure_manager_dashboard_access"),
		):
			manager.get_invoice_warehouse_alignment_report()
		query = mock_frappe.db.sql.call_args_list[0][0][0]
		self.assertIn("IFNULL(si.custom_fulfilment_warehouse, '') = ''", query)


# ---------------------------------------------------------------------------
# Labels and returns
# ---------------------------------------------------------------------------
class TestLabelsAndReturns(unittest.TestCase):
	def test_factory_line_consumes_the_label_stored_at_the_factory(self):
		from jarz_pos.services import label_stock as ls

		labels = [
			{"name": "L-DOKKI", "item": "PIST-M", "storage_location": BRANCH, "labels_per_unit": 1},
			{"name": "L-FG", "item": "PIST-M", "storage_location": FG, "labels_per_unit": 1},
		]
		doc = SimpleNamespace(set_warehouse=FG, items=[_line("PIST-M", 3, warehouse=FG)])
		usage, unmatched = ls.invoice_label_usage(doc, labels, profile_warehouse=BRANCH)
		self.assertEqual({"L-FG": 3}, usage)
		self.assertEqual([], unmatched)

	def test_return_delivery_note_puts_jars_back_where_they_left(self):
		from jarz_pos.services import invoice_return as ir

		rdn = SimpleNamespace(
			items=[_Row(dn_detail="DNI-1", si_detail=None, warehouse=FG, qty=-3, item_code="PIST-M", idx=1)],
			flags=SimpleNamespace(),
		)
		with (
			patch("erpnext.controllers.sales_and_purchase_return.make_return_doc", return_value=rdn) as make,
			patch.object(frappe, "get_all", return_value=[{"name": "DNI-1", "si_detail": "SII-1"}]),
			patch.object(frappe.db, "get_value", side_effect=AssertionError("no warehouse lookup expected")),
		):
			out = ir._build_return_delivery_note("DN-1", "SI-1", {"SII-1": 2})
		make.assert_called_once_with("Delivery Note", "DN-1")
		self.assertEqual([FG], [row.warehouse for row in out.items])
		self.assertEqual(-2, out.items[0].qty)
		self.assertNotIn("set_warehouse", _src("services/invoice_return.py"))


# ---------------------------------------------------------------------------
# Committed factory stock and everything that reads factory stock
# ---------------------------------------------------------------------------
class TestCommittedStock(_Base):
	def test_committed_query_counts_only_undispatched_factory_lines(self):
		self.db()
		sql = self.p(frappe.db, "sql", return_value=[{"item_code": "PIST-M", "qty": 4}])
		self.assertEqual({"PIST-M": 4.0}, ff.committed_factory_qty(["PIST-M"]))
		query, params = sql.call_args[0][:2]
		for needle in ("custom_fulfilment_warehouse = %(warehouse)s", "NOT EXISTS", "is_return", "sii.item_code IN"):
			self.assertIn(needle, query)
		self.assertEqual(FG, params["warehouse"])
		self.assertIn("Cancelled", params["closed"])

	def test_committed_is_empty_when_the_feature_is_off(self):
		self.setting = None
		self.db()
		sql = self.p(frappe.db, "sql")
		self.assertEqual({}, ff.committed_factory_qty(["PIST-M"]))
		sql.assert_not_called()

	def test_subtract_committed_only_for_the_factory_store(self):
		self.db()
		self.p(ff, "committed_factory_qty", return_value={"A": 4.0})
		self.assertEqual({"A": 6.0, "B": 3.0}, ff.subtract_committed({"A": 10.0, "B": 3.0}, FG))
		self.assertEqual({"A": 10.0}, ff.subtract_committed({"A": 10.0}, BRANCH))

	def test_released_flavour_is_free_for_branches_but_still_owed_to_production(self):
		from jarz_pos.services import factory_holds

		self.db()
		self.p(ff, "committed_factory_qty", return_value={"A": 14.0, "B": 4.0})
		self.p(factory_holds, "released_qty", return_value={"A": 14.0})
		stock = {"A": 18.0, "B": 60.0}
		self.assertEqual({"A": 18.0, "B": 56.0}, ff.subtract_committed(stock, FG, for_branch_send=True))
		self.assertEqual({"A": 4.0, "B": 56.0}, ff.subtract_committed(stock, FG))

	def test_an_unreadable_release_keeps_the_jars(self):
		self.db()
		self.p(ff, "committed_factory_qty", return_value={"A": 4.0})
		self.p(frappe.db, "sql", side_effect=Exception("no table yet"))
		self.assertEqual({"A": 6.0}, ff.subtract_committed({"A": 10.0}, FG, for_branch_send=True))

	def test_release_ends_at_the_next_batch_and_only_covers_waiting_orders(self):
		from jarz_pos.services import factory_holds

		self.db()
		rows = [
			{"item_code": "A", "qty": 14, "kept": 0},
			{"item_code": "A", "qty": 10, "kept": 6},
			{"item_code": "A", "qty": 5, "kept": None},
			{"item_code": "B", "qty": 5, "kept": 9},
		]
		sql = self.p(frappe.db, "sql", return_value=rows)
		self.assertEqual({"A": 18.0}, factory_holds.released_qty(["A", "B"], FG))
		query = sql.call_args[0][0]
		for needle in ("se.purpose = 'Manufacture'", "sle.creation > hr.released_at", "tabDelivery Note Item"):
			self.assertIn(needle, query)

	def test_set_keep_writes_one_row_and_refuses_a_gone_order(self):
		from jarz_pos.services import factory_holds

		self.db()
		line = {"item_code": "A", "item_name": "A", "qty": 24.0, "keep_qty": 24.0}
		order = {"invoice": "SI-1", "lines": [line]}
		self.p(factory_holds, "list_orders", return_value=[order])
		delete = self.p(frappe.db, "delete")
		get_doc = self.p(frappe, "get_doc")
		factory_holds.set_keep("SI-1", "A", None, ["A"])
		factory_holds.set_keep("SI-1", "A", 30.0, ["A"])
		get_doc.assert_not_called()
		factory_holds.set_keep("SI-1", "A", 10.0, ["A"])
		delete.assert_called_once()
		row = get_doc.call_args_list[0][0][0]
		self.assertEqual(("SI-1", 10.0), (row["sales_invoice"], row["keep_qty"]))
		with self.assertRaises(Exception):
			factory_holds.set_keep("SI-2", "A", 0.0, ["A"])
		with self.assertRaises(Exception):
			factory_holds.set_keep("SI-1", "A", float("nan"), ["A"])

	def test_the_hold_endpoint_still_understands_older_apps(self):
		from jarz_pos.api import replenishment as api

		self.p(api, "_ensure_transfer_access")
		self.p(api, "_resolve_jar_items", return_value=[{"item_code": "A"}])
		self.p(api._factory_holds, "list_orders", return_value=[])
		set_keep = self.p(api._factory_holds, "set_keep")
		for sent, kept in (
			({"keep": 1}, None),
			({"keep": "0"}, 0.0),
			({"keep": 0, "keep_qty": "10"}, 10.0),
		):
			api.set_factory_order_hold("SI-1", "A", **sent)
			set_keep.assert_called_with("SI-1", "A", kept, ["A"])

	def test_factory_stock_is_actual_less_committed(self):
		self.db()
		self.p(frappe, "get_all", return_value=[{"item_code": "PIST-M", "actual_qty": 30}])
		self.p(ff, "committed_factory_qty", return_value={"PIST-M": 12.0})
		self.assertEqual(
			{"PIST-M": {"actual": 30.0, "committed": 12.0, "available": 18.0}}, ff.factory_stock(["PIST-M"])
		)

	def test_booking_beyond_free_factory_stock_warns_not_refuses(self):
		self.db()
		self.p(ff, "factory_stock", return_value={"PIST-M": {"actual": 10.0, "committed": 8.0, "available": 2.0}})
		doc = _invoice(items=[_line("PIST-M", 5)])
		warnings = ff.booking_stock_warnings(doc)
		self.assertEqual(1, len(warnings))
		self.assertIn("needs 5 from the factory, only 2 free", warnings[0])
		doc_ok = _invoice(items=[_line("PIST-M", 2)])
		self.assertEqual([], ff.booking_stock_warnings(doc_ok))
		self.assertEqual([], ff.booking_stock_warnings(_invoice(factory=None)))

	def test_branch_send_cannot_take_jars_promised_to_a_b2b_order(self):
		from jarz_pos.services import stock_handover as svc

		self.db()
		sides = SimpleNamespace(is_factory=lambda w: w == FG, is_branch=lambda w: w == BRANCH)
		self.p(svc, "_doctype_ready", return_value=True)
		self.p(svc, "_load_sides", return_value=sides)
		self.p(svc, "factory_free_stock", return_value={"PIST-M": 10.0})
		self.p(svc, "_item_meta", return_value={"PIST-M": {"item_name": "Pistachio Medium"}})
		self.p(ff, "committed_factory_qty", return_value={"PIST-M": 8.0})
		message = svc.factory_send_shortage(FG, BRANCH, [{"item_code": "PIST-M", "qty": 5}])
		self.assertIn("Pistachio Medium: 5 to send, 2 free", message)

	def test_replenishment_does_not_offer_committed_jars_to_branches(self):
		from jarz_pos.api import replenishment as api

		def _call(committed):
			patches = {
				"_ensure_transfer_access": lambda: None,
				"_resolve_company": lambda company: "Jarz",
				"_resolve_warehouse_rows": lambda company: [
					{"name": "Finished Goods - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
					{"name": "Nasr city - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
					{"name": "Dokki - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
				],
				"_resolve_source_warehouse": lambda source, rows, company: "Finished Goods - J",
				"_resolve_branch_labels": lambda: {},
				"_resolve_jar_items": lambda: [
					{"item_code": "CHOC-L", "item_name": "Chocolate Hazelnut Large", "stock_uom": "Nos"}
				],
				"_resolve_stock": lambda warehouses, codes: {
					("Finished Goods - J", "CHOC-L"): 100.0,
					("Nasr city - J", "CHOC-L"): -55.0,
					("Dokki - J", "CHOC-L"): 10.0,
				},
				"_resolve_sales": lambda warehouses, codes, days: {
					("Nasr city - J", "CHOC-L"): 300.0,
					("Dokki - J", "CHOC-L"): 150.0,
				},
				"_resolve_pending_moves": lambda warehouses, codes, source=None: {},
				"_resolve_reserved": lambda warehouses, codes: {},
				"_generated_on": lambda: "2026-12-10 09:00:00",
			}
			with (
				patch.multiple(api, **{k: MagicMock(side_effect=v) for k, v in patches.items()}),
				patch.object(ff, "get_factory_warehouse", return_value=FG),
				patch.object(ff, "committed_factory_qty", return_value=committed),
			):
				return api.get_branch_replenishment()

		self.assertEqual(100.0, _call({})["summary"]["total_send_now"])
		self.assertEqual(0.0, _call({"CHOC-L": 100.0})["summary"]["total_send_now"])


# ---------------------------------------------------------------------------
# Products, the create endpoint, the kanban payload
# ---------------------------------------------------------------------------
class TestProducts(_Base):
	def setUp(self):
		from jarz_pos.api import pos

		self.pos = pos
		self.pos_profile_warehouse = BRANCH
		self.bins = {"PIST-M": 5}
		self.db()
		self.p(pos, "_resolve_effective_price_list", return_value=(None, None))
		self.p(ff, "factory_enabled", return_value=True)
		self.p(ff, "committed_factory_qty", return_value={"PIST-M": 12.0})

		def get_all(doctype, *a, **kw):
			if doctype == "POS Profile Item Group":
				return ["Medium"]
			if doctype == "Item":
				return [{"id": "PIST-M", "name": "Pist M", "price": 100, "item_group": "Medium", "allow_negative_stock": 0}]
			if doctype == "Bin":
				return [{"item_code": "PIST-M", "actual_qty": 30}]
			if doctype == "Jarz Bundle":
				return [{"id": "B1", "name": "Box", "price": 300, "free_shipping": 0, "erpnext_item": "BNDL"}]
			if doctype == "Jarz Bundle Item Group":
				return [{"name": "G1", "idx": 1, "item_group": "Medium", "quantity": 2}]
			return []

		self.p(frappe, "get_all", side_effect=get_all)

	def test_products_read_the_factory_when_asked(self):
		items = self.pos.get_profile_products("Dokki", from_factory=1)
		self.assertEqual(18.0, items[0]["qty"])
		self.assertEqual(30.0, items[0]["factory_actual_qty"])
		self.assertEqual(12.0, items[0]["factory_committed_qty"])

	def test_products_default_to_the_branch(self):
		items = self.pos.get_profile_products("Dokki")
		self.assertEqual(5, items[0]["qty"])
		self.assertNotIn("factory_actual_qty", items[0])

	def test_bundles_read_the_factory_when_asked(self):
		self.p(self.pos, "_get_valid_sales_item_codes", return_value={"BNDL"})
		self.p(frappe.db, "has_column", return_value=True)
		with patch("jarz_pos.utils.validation_utils.assert_pos_profile_enabled"):
			bundles = self.pos.get_profile_bundles("Dokki", from_factory="1")
		item = bundles[0]["item_groups"][0]["items"][0]
		self.assertEqual((18.0, 18.0, 30.0, 12.0), (
			item["qty"], item["actual_qty"], item["factory_actual_qty"], item["factory_committed_qty"]
		))


class TestCreateEndpointAndCards(unittest.TestCase):
	def _call(self, form):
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
		return create.call_args.kwargs

	def test_create_endpoint_forwards_the_switch(self):
		form = {"cart_json": "[]", "customer_name": "Shop", "pos_profile_name": "Dokki", "fulfil_from_factory": "1"}
		self.assertIs(True, self._call(form)["fulfil_from_factory"])
		form.pop("fulfil_from_factory")
		self.assertIs(False, self._call(form)["fulfil_from_factory"])

	def test_kanban_card_and_details_carry_the_keys(self):
		src = _src("api/kanban.py")
		self.assertIn('"custom_fulfilment_warehouse": inv.get("custom_fulfilment_warehouse") or None', src)
		self.assertIn('"from_factory": bool(inv.get("custom_fulfilment_warehouse"))', src)
		self.assertIn('data["from_factory"] = bool(data["custom_fulfilment_warehouse"])', src)


# ---------------------------------------------------------------------------
# Configuration from the app (no Desk)
# ---------------------------------------------------------------------------
class TestConfigEndpoints(_Base):
	def setUp(self):
		from jarz_pos.api import factory_fulfilment as api

		self.api = api
		self.p(ff, "default_company", return_value="JARZ")
		self.p(ff, "_invoice_field_ready", return_value=True)

	# The Factory Desk keys (feature factory-desk) read as off here: the mocked
	# Settings answer None for factory_desk_enabled. test_factory_desk covers them.
	DESK_OFF = {"desk_enabled": False, "desk_profile": None, "desk_member": False}

	def test_config_for_a_b2b_rep(self):
		self.db(roles=("B2B Sales Rep",))
		self.assertEqual(
			{
				"enabled": True,
				"warehouse": FG,
				"allowed": True,
				"can_configure": False,
				"warehouse_options": [],
				**self.DESK_OFF,
			},
			self.api.get_factory_fulfilment_config(),
		)

	def test_config_for_a_cashier_with_no_store(self):
		self.setting = None
		self.db(roles=("Jarz POS Staff",))
		self.assertEqual(
			{
				"enabled": False,
				"warehouse": None,
				"allowed": False,
				"can_configure": False,
				"warehouse_options": [],
				**self.DESK_OFF,
			},
			self.api.get_factory_fulfilment_config(),
		)

	def test_config_for_a_jarz_manager_lists_leaf_warehouses(self):
		self.db(roles=("JARZ Manager",))
		get_all = self.p(frappe, "get_all", return_value=[{"name": FG, "warehouse_name": "Finished Goods"}])
		config = self.api.get_factory_fulfilment_config()
		self.assertTrue(config["can_configure"])
		self.assertEqual([{"name": FG, "warehouse_name": "Finished Goods"}], config["warehouse_options"])
		self.assertEqual({"is_group": 0, "disabled": 0, "company": "JARZ"}, get_all.call_args.kwargs["filters"])

	def test_disabled_store_reads_as_off(self):
		self.setting = "Old Store - J"
		self.db()
		config = self.api.get_factory_fulfilment_config()
		self.assertFalse(config["enabled"])
		self.assertIsNone(config["warehouse"])

	def test_set_refuses_a_non_configurer(self):
		self.db(roles=("B2B Sales Rep", "JARZ Line Manager"))
		write = self.p(frappe.db, "set_single_value")
		with self.assertRaises(Exception):
			self.api.set_factory_fulfilment_warehouse(OTHER_FG)
		write.assert_not_called()

	def test_set_refuses_an_unusable_store(self):
		self.db(roles=("JARZ Manager",))
		write = self.p(frappe.db, "set_single_value")
		for bad in ("Stores - J", "Old Store - J", "FG - Other", "Nowhere - J"):
			with self.assertRaises(frappe.ValidationError):
				self.api.set_factory_fulfilment_warehouse(bad)
		write.assert_not_called()

	def test_set_refuses_while_orders_are_pending_on_the_old_store(self):
		self.db(roles=("JARZ Manager",))
		self.p(ff, "count_undispatched_factory_orders", return_value=2)
		write = self.p(frappe.db, "set_single_value")
		with self.assertRaises(frappe.ValidationError) as cm:
			self.api.set_factory_fulfilment_warehouse(OTHER_FG)
		self.assertIn("2 factory order(s)", str(cm.exception))
		self.assertIn(FG, str(cm.exception))
		write.assert_not_called()
		with self.assertRaises(frappe.ValidationError):
			self.api.set_factory_fulfilment_warehouse("")  # clearing strands them too

	def test_set_writes_comments_and_returns_the_new_config(self):
		self.db(roles=("JARZ Manager",))
		self.p(ff, "count_undispatched_factory_orders", return_value=0)
		self.p(ff, "get_factory_warehouse", side_effect=[FG, OTHER_FG, OTHER_FG])
		write = self.p(frappe.db, "set_single_value")
		comment = MagicMock()
		get_doc = self.p(frappe, "get_doc", return_value=comment)
		self.p(frappe, "get_all", return_value=[])
		config = self.api.set_factory_fulfilment_warehouse(OTHER_FG)
		write.assert_called_once_with(ff.SETTINGS, ff.SETTING_FIELD, OTHER_FG)
		payload = get_doc.call_args[0][0]
		self.assertEqual(("Comment", "Info", ff.SETTINGS), (payload["doctype"], payload["comment_type"], payload["reference_doctype"]))
		self.assertIn(FG, payload["content"])
		self.assertIn(OTHER_FG, payload["content"])
		comment.insert.assert_called_once()
		self.assertEqual(OTHER_FG, config["warehouse"])
		self.assertTrue(config["enabled"])

	def test_pending_count_query(self):
		self.db()
		sql = self.p(frappe.db, "sql", return_value=[[3]])
		self.assertEqual(3, ff.count_undispatched_factory_orders(FG))
		query, params = sql.call_args[0][:2]
		self.assertIn("NOT EXISTS", query)
		self.assertEqual(FG, params["warehouse"])
		self.assertEqual(0, ff.count_undispatched_factory_orders(None))


class TestPartnerRoutesRefuseFactoryShortage(unittest.TestCase):
	"""The two partner-day paths in settlement_strategies ignore a Delivery Note
	error for branches; for a factory order that would ship jars the books never
	move, so they must refuse instead."""

	def setUp(self):
		from jarz_pos.services import settlement_strategies as ss

		self.ss = ss

	def test_factory_order_with_dn_error_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.ss._refuse_factory_dn_error(_invoice(), {"error": "Factory short"})

	def test_branch_order_with_dn_error_keeps_old_behaviour(self):
		self.ss._refuse_factory_dn_error(_invoice(factory=None), {"error": "branch short"})

	def test_factory_order_without_error_passes(self):
		self.ss._refuse_factory_dn_error(_invoice(), {"delivery_note": "DN-1", "error": None})


if __name__ == "__main__":
	unittest.main()
