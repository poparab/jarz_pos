"""Ship from factory: a B2B Supply order whose STOCK leaves the factory store.

Owner decision (2026-12-10, "Option B"): the order stays booked under the branch
POS Profile it was rung in on -- that branch's kanban, shift, cash and courier
settlement -- and only the jars come out of the factory finished-goods store
(``Jarz POS Settings.factory_fulfilment_warehouse``, ``Finished Goods - J`` on
production). The invoice says so in one field, ``custom_fulfilment_warehouse``;
empty means an ordinary branch order and every path behaves exactly as before.

Why one field and not "just set the line warehouses": the Sales Invoice is created
with ``update_stock=0`` and stock moves at Out for Delivery through a Delivery Note
whose warehouse comes from ``delivery_handling._resolve_invoice_operational_warehouse``.
That resolver, the branch-move endpoint and the alignment repair all used to derive
the warehouse from the POS Profile and treat any other line warehouse as drift to be
"fixed". The field is what lets each of them tell a deliberate factory order from a
misaligned one.

Why the factory is never allowed to go negative: a negative finished-goods Bin
poisons the FIFO valuation the next manufacture posts into (negative incoming rate).
Branches may dispatch short with a manager's confirmation; the factory may not.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _

from jarz_pos.constants import ROLES

SETTINGS = "Jarz POS Settings"
SETTING_FIELD = "factory_fulfilment_warehouse"
INVOICE_FIELD = "custom_fulfilment_warehouse"
B2B_SUPPLY_PURPOSE = "B2B Supply"
B2B_SALES_REP_ROLE = "B2B Sales Rep"

#: The same people who may book a B2B Supply order in the first place
#: (``commercial_policy._ensure_policy_permission``: a B2B Sales Rep, or the
#: manager-pricing tier ``ROLES.LINE_MANAGER_TIER``). Not a new list on purpose:
#: a rep who can sell to a shop must be able to ship that shop from the factory.
ALLOWED_ROLES = frozenset(ROLES.LINE_MANAGER_TIER | {B2B_SALES_REP_ROLE})

#: Who may CHANGE the factory store from the app (owner: everything manageable
#: without Desk). The same three named roles as a direct branch transfer
#: (``ROLES.STOCK_TRANSFER_DIRECT``), built from the shared role constants: picking
#: the store a whole B2B channel ships from is owner-level, not line-manager work.
CONFIGURE_ROLES = frozenset({ROLES.JARZ_MANAGER, ROLES.SYSTEM_MANAGER, ROLES.ADMINISTRATOR})

#: Board states whose goods will never leave, so their lines no longer hold stock.
_CLOSED_STATES = ("Cancelled", "Returned")

_QTY_EPS = 1e-6


def _clean(value: Any) -> str:
	return value.strip() if isinstance(value, str) else ""


def _float(value: Any) -> float:
	try:
		return float(value or 0)
	except (TypeError, ValueError):
		return 0.0


def get_factory_warehouse() -> str | None:
	"""The configured factory store, or None when unset or unreadable.

	Never raises: a site that has not migrated the setting yet simply has the
	feature off. ``isinstance`` rather than truthiness so a mocked database can
	never switch the feature on by accident.
	"""
	try:
		return _clean(frappe.db.get_single_value(SETTINGS, SETTING_FIELD)) or None
	except Exception:
		return None


def can_use_factory_fulfilment(user: str | None = None) -> bool:
	"""True when ``user`` (default: the session user) may ship an order from the factory."""
	try:
		roles = frappe.get_roles(user or frappe.session.user) or []
	except Exception:
		return False
	return bool({str(r or "").strip() for r in roles} & ALLOWED_ROLES)


def can_configure_factory_fulfilment(user: str | None = None) -> bool:
	"""True when ``user`` (default: the session user) may change the factory store."""
	try:
		roles = frappe.get_roles(user or frappe.session.user) or []
	except Exception:
		return False
	return bool({str(r or "").strip() for r in roles} & CONFIGURE_ROLES)


def default_company() -> str | None:
	"""The site's default company, or None. Never raises."""
	try:
		company = frappe.defaults.get_global_default("company")
	except Exception:
		company = None
	if not _clean(company):
		try:
			company = frappe.db.get_single_value("Global Defaults", "default_company")
		except Exception:
			company = None
	return _clean(company) or None


def warehouse_options(company: str | None = None) -> list[dict[str, Any]]:
	"""Enabled, non-group warehouses of ``company`` (default company) for the app's picker."""
	company = _clean(company) or default_company()
	filters: dict[str, Any] = {"is_group": 0, "disabled": 0}
	if company:
		filters["company"] = company
	try:
		rows = frappe.get_all(
			"Warehouse",
			filters=filters,
			fields=["name", "warehouse_name"],
			order_by="warehouse_name asc",
			limit_page_length=0,
		)
	except Exception:
		return []
	return [{"name": r.get("name"), "warehouse_name": r.get("warehouse_name") or r.get("name")} for r in rows or []]


def count_undispatched_factory_orders(warehouse: str | None) -> int:
	"""Submitted factory orders on ``warehouse`` whose stock has not left yet.

	Same population as :func:`committed_factory_qty` (not returned, not Cancelled /
	Returned on the board, no submitted Delivery Note). Raises on a read failure:
	the caller is about to repoint live orders and must not guess "none".
	"""
	warehouse = _clean(warehouse)
	if not warehouse:
		return 0
	rows = frappe.db.sql(
		"""
		SELECT COUNT(*) FROM `tabSales Invoice` si
		WHERE si.docstatus = 1
		  AND IFNULL(si.is_return, 0) = 0
		  AND si.custom_fulfilment_warehouse = %(warehouse)s
		  AND IFNULL(si.custom_sales_invoice_state, '') NOT IN %(closed)s
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabDelivery Note Item` dni
		      WHERE dni.against_sales_invoice = si.name AND dni.docstatus = 1
		  )
		""",
		{"warehouse": warehouse, "closed": _CLOSED_STATES},
	)
	try:
		return int((rows or [[0]])[0][0] or 0)
	except (TypeError, ValueError, IndexError):
		return 0


def set_factory_warehouse(warehouse: str | None) -> str | None:
	"""Change (or clear, with an empty value) the factory store; returns the new value.

	Refuses a change while undispatched factory orders still name the old store:
	their Delivery Notes would draw from a store nobody plans for any more, and the
	committed-stock figures would stop counting them. Leaves an Info comment on
	Jarz POS Settings naming who changed what, since the app has no Desk history.
	"""
	if not can_configure_factory_fulfilment():
		frappe.throw(_("Not permitted: only a JARZ Manager can change the factory store."), frappe.PermissionError)
	new_value = _clean(warehouse) or None
	old_value = get_factory_warehouse()
	if new_value == old_value:
		return old_value
	if new_value:
		problem = warehouse_problem(new_value, default_company())
		if problem:
			frappe.throw(problem)
	if old_value and _invoice_field_ready():
		pending = count_undispatched_factory_orders(old_value)
		if pending:
			frappe.throw(
				_(
					"{0} factory order(s) booked from {1} have not gone Out for Delivery yet. Dispatch or "
					"cancel them first; changing the factory store now would strand them."
				).format(pending, old_value)
			)
	frappe.db.set_single_value(SETTINGS, SETTING_FIELD, new_value)
	try:
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Info",
				"reference_doctype": SETTINGS,
				"reference_name": SETTINGS,
				"content": _("{0} changed the Factory Finished-Goods Store from {1} to {2} (from the app).").format(
					frappe.session.user, old_value or _("none"), new_value or _("none")
				),
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_fulfilment: settings comment failed")
	return new_value


def warehouse_problem(warehouse: str | None, company: str | None = None) -> str | None:
	"""Why ``warehouse`` cannot be the factory store for ``company``, or None when it can."""
	name = _clean(warehouse)
	if not name:
		return _("Ship from factory is off: set the Factory Finished-Goods Store in Jarz POS Settings.")
	row = frappe.db.get_value("Warehouse", name, ["name", "company", "is_group", "disabled"], as_dict=True)
	if not row:
		return _("The Factory Finished-Goods Store {0} was not found.").format(name)
	if int(row.get("disabled") or 0):
		return _("The Factory Finished-Goods Store {0} is disabled.").format(name)
	if int(row.get("is_group") or 0):
		return _("The Factory Finished-Goods Store {0} is a group warehouse; pick a store that holds stock.").format(
			name
		)
	wh_company = _clean(row.get("company"))
	company = _clean(company)
	if company and wh_company and company != wh_company:
		return _("The Factory Finished-Goods Store {0} belongs to {1}, not {2}.").format(name, wh_company, company)
	return None


def validate_factory_warehouse(company: str | None) -> str:
	"""The factory store, checked usable for ``company``; throws with the reason otherwise."""
	warehouse = get_factory_warehouse()
	problem = warehouse_problem(warehouse, company)
	if problem:
		frappe.throw(problem)
	return warehouse  # type: ignore[return-value]


def factory_enabled(company: str | None = None) -> bool:
	"""True when the setting names a usable store. Never raises."""
	try:
		return warehouse_problem(get_factory_warehouse(), company) is None
	except Exception:
		return False


def _invoice_field_ready() -> bool:
	try:
		return bool(frappe.get_meta("Sales Invoice").has_field(INVOICE_FIELD))
	except Exception:
		return False


def assert_can_fulfil_from_factory(order_purpose: str | None, company: str | None) -> str:
	"""Every refusal for "ship this order from the factory"; returns the store.

	Runs before anything is inserted, so a refusal leaves no trace. Order of the
	checks is the order a person can fix them in: the purpose they picked, who
	they are, then the configuration.
	"""
	if str(order_purpose or "").strip() != B2B_SUPPLY_PURPOSE:
		frappe.throw(_("Ship from factory is only for B2B Supply orders."))
	if not can_use_factory_fulfilment():
		frappe.throw(_("Not permitted: only a manager or a B2B Sales Rep can ship an order from the factory."))
	if not _invoice_field_ready():
		frappe.throw(_("Ship from factory needs the latest update (bench migrate) before it can be used."))
	return validate_factory_warehouse(company)


def stamp_invoice(invoice_doc: Any, warehouse: str | None = None) -> str:
	"""Mark ``invoice_doc`` as shipped from the factory and point its lines there.

	Call it AFTER ``set_missing_values()``: that pass (``for_validate=False``)
	overwrites every line warehouse with the POS Profile's. The validate pass that
	runs on insert/submit uses ``for_validate=True``, which only fills blanks, so
	the stamp survives from here on.

	Every line is stamped, not only stock lines: a non-stock line moves nothing,
	and one store per invoice keeps ``set_warehouse`` and the Delivery Note
	header honest.
	"""
	warehouse = _clean(warehouse) or validate_factory_warehouse(getattr(invoice_doc, "company", None))
	setattr(invoice_doc, INVOICE_FIELD, warehouse)
	for row in list(getattr(invoice_doc, "items", None) or []):
		if not _clean(getattr(row, "item_code", None)):
			continue
		row.warehouse = warehouse
	try:
		invoice_doc.set_warehouse = warehouse
	except Exception:
		pass
	return warehouse


def invoice_factory_warehouse(si: Any) -> str | None:
	"""``custom_fulfilment_warehouse`` of an invoice (doc or dict), or None."""
	getter = getattr(si, "get", None)
	value = getter(INVOICE_FIELD) if callable(getter) else getattr(si, INVOICE_FIELD, None)
	return _clean(value) or None


def resolve_invoice_warehouse(si: Any) -> str | None:
	"""The factory store a factory invoice ships from, checked; None for a branch order.

	Raises ``frappe.ValidationError`` (the resolver's own contract) when the store
	stamped on the invoice no longer exists, is a group, or belongs to another
	company. A disabled store is NOT refused here: the jars promised from it still
	have to leave.
	"""
	warehouse = invoice_factory_warehouse(si)
	if not warehouse:
		return None
	row = frappe.db.get_value("Warehouse", warehouse, ["name", "company", "is_group"], as_dict=True)
	if not row:
		raise frappe.ValidationError(
			_("Factory warehouse {0} on Sales Invoice {1} was not found.").format(warehouse, getattr(si, "name", ""))
		)
	if int(row.get("is_group") or 0):
		raise frappe.ValidationError(_("Factory warehouse {0} is a group warehouse.").format(warehouse))
	invoice_company = _clean(si.get("company") if hasattr(si, "get") else getattr(si, "company", None))
	warehouse_company = _clean(row.get("company"))
	if invoice_company and warehouse_company and invoice_company != warehouse_company:
		raise frappe.ValidationError(_("Warehouse {0} belongs to a different company.").format(warehouse))
	return warehouse


# ---------------------------------------------------------------------------
# Stock: what the factory holds, what it has promised, what is short
# ---------------------------------------------------------------------------
def row_stock_qty(row: Any) -> float:
	"""A line's quantity in stock units (``stock_qty``, else ``qty * conversion_factor``)."""
	getter = getattr(row, "get", None)

	def _val(field):
		return getter(field) if callable(getter) else getattr(row, field, None)

	stock_qty = _float(_val("stock_qty"))
	if stock_qty:
		return stock_qty
	return _float(_val("qty")) * (_float(_val("conversion_factor")) or 1.0)


def committed_factory_qty(item_codes=None, warehouse: str | None = None) -> dict[str, float]:
	"""Stock units promised to factory orders that have not left yet, per item.

	Lines of submitted, non-return invoices stamped with the factory store, still
	on that store, not in a Cancelled/Returned board state and with no submitted
	Delivery Note yet. Those jars are on the shelf but already sold, so nothing
	else (another B2B order, a branch send, the production plan) may count them as
	free. Never raises; ``{}`` when the feature is off or the read fails.
	"""
	warehouse = _clean(warehouse) or get_factory_warehouse()
	if not warehouse:
		return {}
	codes = sorted({str(c) for c in (item_codes or []) if c}) if item_codes is not None else None
	if codes is not None and not codes:
		return {}
	params: dict[str, Any] = {"warehouse": warehouse, "closed": _CLOSED_STATES}
	item_cond = ""
	if codes is not None:
		item_cond = "AND sii.item_code IN %(codes)s"
		params["codes"] = tuple(codes)
	try:
		# nosemgrep: frappe-sql-format-injection -- only a constant fragment is interpolated; values are bound
		rows = frappe.db.sql(
			f"""
			SELECT sii.item_code, SUM(COALESCE(NULLIF(sii.stock_qty, 0), sii.qty * COALESCE(NULLIF(sii.conversion_factor, 0), 1))) AS qty
			FROM `tabSales Invoice Item` sii
			JOIN `tabSales Invoice` si ON si.name = sii.parent AND sii.parenttype = 'Sales Invoice'
			WHERE si.docstatus = 1
			  AND IFNULL(si.is_return, 0) = 0
			  AND si.custom_fulfilment_warehouse = %(warehouse)s
			  AND sii.warehouse = %(warehouse)s
			  AND IFNULL(si.custom_sales_invoice_state, '') NOT IN %(closed)s
			  {item_cond}
			  AND NOT EXISTS (
			      SELECT 1 FROM `tabDelivery Note Item` dni
			      WHERE dni.against_sales_invoice = si.name AND dni.docstatus = 1
			  )
			GROUP BY sii.item_code
			""",
			params,
			as_dict=True,
		)
	except Exception:
		return {}
	out: dict[str, float] = {}
	for row in rows or []:
		code = row.get("item_code") if hasattr(row, "get") else None
		if code:
			out[str(code)] = _float(row.get("qty"))
	return out


def committed_factory_demand(item_codes=None, warehouse: str | None = None) -> dict[str, dict[str, Any]]:
	""":func:`committed_factory_qty` with the WHEN: per item ``qty``, ``orders``, ``next_delivery_date``.

	The production plan shows booked-but-undispatched factory orders (the
	Factory Desk's and the phase-1 "Ship from factory" ones alike: both carry
	``custom_fulfilment_warehouse``) as confirmed demand, so a 150-jar order
	drives what the factory makes. Same population and quantity rule as
	:func:`committed_factory_qty`; ``next_delivery_date`` is the earliest
	``custom_delivery_date`` among those orders (None when none carries one).
	Never raises; ``{}`` when the feature is off or the read fails.
	"""
	warehouse = _clean(warehouse) or get_factory_warehouse()
	if not warehouse:
		return {}
	codes = sorted({str(c) for c in (item_codes or []) if c}) if item_codes is not None else None
	if codes is not None and not codes:
		return {}
	params: dict[str, Any] = {"warehouse": warehouse, "closed": _CLOSED_STATES}
	item_cond = ""
	if codes is not None:
		item_cond = "AND sii.item_code IN %(codes)s"
		params["codes"] = tuple(codes)
	try:
		# nosemgrep: frappe-sql-format-injection -- only a constant fragment is interpolated; values are bound
		rows = frappe.db.sql(
			f"""
			SELECT sii.item_code,
			       SUM(COALESCE(NULLIF(sii.stock_qty, 0), sii.qty * COALESCE(NULLIF(sii.conversion_factor, 0), 1))) AS qty,
			       COUNT(DISTINCT si.name) AS orders,
			       MIN(si.custom_delivery_date) AS next_delivery_date
			FROM `tabSales Invoice Item` sii
			JOIN `tabSales Invoice` si ON si.name = sii.parent AND sii.parenttype = 'Sales Invoice'
			WHERE si.docstatus = 1
			  AND IFNULL(si.is_return, 0) = 0
			  AND si.custom_fulfilment_warehouse = %(warehouse)s
			  AND sii.warehouse = %(warehouse)s
			  AND IFNULL(si.custom_sales_invoice_state, '') NOT IN %(closed)s
			  {item_cond}
			  AND NOT EXISTS (
			      SELECT 1 FROM `tabDelivery Note Item` dni
			      WHERE dni.against_sales_invoice = si.name AND dni.docstatus = 1
			  )
			GROUP BY sii.item_code
			""",
			params,
			as_dict=True,
		)
	except Exception:
		return {}
	out: dict[str, dict[str, Any]] = {}
	for row in rows or []:
		getter = getattr(row, "get", None)
		if not callable(getter):
			continue
		code = getter("item_code")
		if not code:
			continue
		when = getter("next_delivery_date")
		try:
			orders = int(getter("orders") or 0)
		except (TypeError, ValueError):
			orders = 0
		out[str(code)] = {
			"qty": _float(getter("qty")),
			"orders": orders,
			"next_delivery_date": str(when)[:10] if when else None,
		}
	return out


def factory_stock(item_codes, warehouse: str | None = None) -> dict[str, dict[str, float]]:
	"""Per item: factory ``actual`` (Bin), ``committed`` and ``available`` = actual - committed."""
	warehouse = _clean(warehouse) or get_factory_warehouse()
	codes = sorted({str(c) for c in (item_codes or []) if c})
	if not warehouse or not codes:
		return {}
	actual: dict[str, float] = {}
	try:
		for row in (
			frappe.get_all(
				"Bin",
				filters={"warehouse": warehouse, "item_code": ["in", codes]},
				fields=["item_code", "actual_qty"],
				limit_page_length=0,
			)
			or []
		):
			actual[str(row.get("item_code"))] = actual.get(str(row.get("item_code")), 0.0) + _float(
				row.get("actual_qty")
			)
	except Exception:
		actual = {}
	committed = committed_factory_qty(codes, warehouse=warehouse)
	return {
		code: {
			"actual": actual.get(code, 0.0),
			"committed": committed.get(code, 0.0),
			"available": actual.get(code, 0.0) - committed.get(code, 0.0),
		}
		for code in codes
	}


def subtract_committed(
	available: dict[str, float], warehouse: str | None, *, for_branch_send: bool = False
) -> dict[str, float]:
	"""``available`` less what factory orders still hold, when ``warehouse`` IS the factory store.

	``for_branch_send`` gives back the flavours a manager released to the branches
	(``services.factory_holds``). The production planners must NOT pass it: a
	released jar is still owed to its order, so it has to be made again.

	For the planners that read the factory Bin to decide what can go to a branch
	or what must be made. Any other warehouse, or any failure, returns the input
	unchanged -- a planning screen must not break on this.
	"""
	try:
		factory = get_factory_warehouse()
		if not factory or _clean(warehouse) != factory or not available:
			return available
		committed = committed_factory_qty(list(available), warehouse=factory)
		if not committed:
			return available
		if for_branch_send:
			from jarz_pos.services import factory_holds

			released = factory_holds.released_qty(list(committed), factory)
			committed = {
				code: max(0.0, qty - released.get(code, 0.0)) for code, qty in committed.items()
			}
		return {code: _float(qty) - committed.get(code, 0.0) for code, qty in available.items()}
	except Exception:
		return available


def factory_shortage_message(
	invoices, item_code: str, item_name: str | None, required, available, warehouse
) -> str:
	"""The refusal shown when a factory order cannot leave: item, needed and available."""
	invoice_label = ", ".join(sorted(invoices or [])) or "?"
	return _(
		"Invoice(s) {0}: {1} needs {2} from the factory store {3}, only {4} there. A factory order "
		"cannot go out short: finish or move the jars into the factory first."
	).format(
		invoice_label,
		item_name or item_code,
		_fmt(required),
		warehouse,
		_fmt(max(_float(available), 0.0)),
	)


def _fmt(value: Any) -> str:
	qty = _float(value)
	if abs(qty - round(qty)) < 0.0001:
		return str(int(round(qty)))
	return f"{qty:.3f}".rstrip("0").rstrip(".")


def _is_stock_item(item_code: str, cache: dict[str, bool]) -> bool:
	if item_code not in cache:
		cache[item_code] = bool(int(frappe.db.get_value("Item", item_code, "is_stock_item") or 0))
	return cache[item_code]


def stock_shortages(si: Any, warehouse: str) -> list[dict[str, Any]]:
	"""Stock lines of ``si`` the factory Bin cannot cover right now, summed per item.

	``actual_qty`` only: at the moment of dispatch the jars either are on the
	factory shelf or are not. Committed stock is a booking-time concern.
	"""
	demand: dict[str, dict[str, Any]] = {}
	cache: dict[str, bool] = {}
	for row in list(getattr(si, "items", None) or []):
		code = _clean(getattr(row, "item_code", None))
		if not code or not _is_stock_item(code, cache):
			continue
		qty = row_stock_qty(row)
		if qty <= 0:
			continue
		entry = demand.setdefault(
			code, {"item_code": code, "item_name": getattr(row, "item_name", None) or code, "required_qty": 0.0}
		)
		entry["required_qty"] += qty
	shortages = []
	for code, entry in demand.items():
		available = _float(frappe.db.get_value("Bin", {"warehouse": warehouse, "item_code": code}, "actual_qty"))
		if entry["required_qty"] > max(available, 0.0) + _QTY_EPS:
			shortages.append(
				{
					**entry,
					"warehouse": warehouse,
					"available_qty": round(available, 3),
					"shortage_qty": round(entry["required_qty"] - max(available, 0.0), 3),
				}
			)
	return shortages


def booking_stock_warnings(invoice_doc: Any) -> list[str]:
	"""Warnings for a factory order booked beyond what the factory has free.

	A WARNING, not a refusal, on purpose: branch orders are not stock-checked
	when they are booked either (only at Out for Delivery), and a B2B order is
	often booked days ahead of the batch that will fill it. The hard stop is at
	dispatch (see ``stock_shortages``). ``available`` is the Bin less what other
	factory orders already hold, so call it BEFORE this order is submitted
	(its own lines would otherwise be counted as promised). Never raises.
	"""
	try:
		warehouse = invoice_factory_warehouse(invoice_doc)
		if not warehouse:
			return []
		demand: dict[str, float] = {}
		names: dict[str, str] = {}
		cache: dict[str, bool] = {}
		for row in list(getattr(invoice_doc, "items", None) or []):
			code = _clean(getattr(row, "item_code", None))
			if not code or not _is_stock_item(code, cache):
				continue
			demand[code] = demand.get(code, 0.0) + row_stock_qty(row)
			names[code] = getattr(row, "item_name", None) or code
		if not demand:
			return []
		stock = factory_stock(list(demand), warehouse=warehouse)
		warnings = []
		for code in sorted(demand):
			info = stock.get(code) or {"actual": 0.0, "committed": 0.0, "available": 0.0}
			free = _float(info.get("available"))
			if demand[code] > free + _QTY_EPS:
				warnings.append(
					_(
						"{0}: this order needs {1} from the factory, only {2} free there ({3} on the shelf, "
						"{4} already promised). It cannot go Out for Delivery until the factory has it."
					).format(
						names.get(code, code),
						_fmt(demand[code]),
						_fmt(max(free, 0.0)),
						_fmt(info.get("actual")),
						_fmt(info.get("committed")),
					)
				)
		return warnings
	except Exception:
		return []
