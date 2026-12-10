"""Whitelisted API for B2B customer label stock (mobile app + Desk buttons).

v2: one label per (customer, flavour item, storage location) -- a customer
filled by two branches keeps a stock of each flavour at each; ordering in sheets (21 Small / 18
Medium / 14 Large per sheet); a home storage location per label; and real money -- print
batches are billed on supplier Purchase Invoices into a Labels Inventory asset,
and consumption drains that value into Label Cost (COGS) via Journal Entries
posted by ``services.label_stock``.

Every quantity returned here is computed by ``services.label_stock`` from the
movement ledger, so the app, the Desk list view and the daily alert can never
disagree about how many labels a customer has or whether they need printing.

Access: B2B Sales Reps and the manager tier for the day-to-day flow. Billing a
batch (creating the supplier Purchase Invoice) additionally requires the
manager tier -- reps receive boxes; managers commit money.
"""

from __future__ import annotations

from typing import Any, Optional

import frappe

from jarz_pos.services import label_stock

LABEL_DOCTYPE = label_stock.LABEL_DOCTYPE
MOVEMENT_DOCTYPE = label_stock.MOVEMENT_DOCTYPE
PRINT_ORDER_DOCTYPE = label_stock.PRINT_ORDER_DOCTYPE
SWAP_DOCTYPE = label_stock.SWAP_DOCTYPE

_ACCESS_ROLES = {
	"B2B Sales Rep",
	"JARZ Manager",
	"System Manager",
	"Administrator",
}
_MANAGER_ROLES = {"JARZ Manager", "System Manager", "Administrator"}

MOVEMENT_TYPES = ("Print Received", "Consumed", "Adjustment", "Scrapped", "Opening")
PRINT_ORDER_STATUSES = ("Requested", "Printing", "Ready", "Received", "Cancelled")


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------
def _can_access() -> bool:
	roles = set(frappe.get_roles(frappe.session.user) or [])
	return bool(roles.intersection(_ACCESS_ROLES))


def _ensure_access() -> None:
	if not _can_access():
		frappe.throw("Not permitted: B2B sales or manager access required.")


def _user_branch_warehouses(user: str | None = None) -> set[str] | None:
	"""Stock locations of the user's branches (POS Profile User membership).

	``None`` means unrestricted (the user passes :func:`_can_access`). Otherwise
	the set of POS Profile warehouses for the profiles resolved by
	``access_control.get_user_pos_profiles`` -- empty when assigned to no branch.
	"""
	resolved = user or frappe.session.user
	roles = set(frappe.get_roles(resolved) or [])
	if roles.intersection(_ACCESS_ROLES):
		return None
	from jarz_pos.utils.access_control import get_user_pos_profiles

	profiles = get_user_pos_profiles(resolved)
	if not profiles:
		return set()
	rows = frappe.get_all(
		"POS Profile", filters={"name": ["in", list(profiles)]}, fields=["warehouse"], limit_page_length=0
	)
	return {r.get("warehouse") for r in rows or [] if r.get("warehouse")}


def _ensure_manager() -> None:
	roles = set(frappe.get_roles(frappe.session.user) or [])
	if not roles.intersection(_MANAGER_ROLES):
		frappe.throw("Not permitted: manager access required.")


def _int(value: Any, default: int = 0) -> int:
	try:
		if value in (None, ""):
			return default
		return int(float(value))
	except (TypeError, ValueError):
		return default


def _float(value: Any, default: float = 0.0) -> float:
	try:
		if value in (None, ""):
			return default
		return float(value)
	except (TypeError, ValueError):
		return default


def _bool(value: Any, default: bool = False) -> bool:
	if value in (None, ""):
		return default
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true", "yes", "on")
	return bool(value)


def _clean(value: Any) -> str | None:
	text = str(value or "").strip()
	return text or None


def _coerce_list(value: Any) -> list[Any]:
	if isinstance(value, str):
		import json

		try:
			value = json.loads(value)
		except Exception:
			return []
	return list(value) if isinstance(value, (list, tuple)) else []


def _require_label(label: str) -> str:
	name = _clean(label)
	if not name or not frappe.db.exists(LABEL_DOCTYPE, name):
		frappe.throw(f"Label {label!r} not found.")
	return name


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
@frappe.whitelist()
def get_label_dashboard(customer=None, storage_location=None, only_attention=0, include_untracked=1):
	"""Every tracked label with its stock, cover, value and reorder status.

	Shape: ``{"summary": {...}, "labels": [...], "settings": {...},
	"locations": [...]}``. One row per (customer, flavour), most urgent first.
	"""
	_ensure_access()

	snapshots = label_stock.list_label_snapshots(
		customer=_clean(customer),
		storage_location=_clean(storage_location),
		include_untracked=_bool(include_untracked, True),
		only_attention=_bool(only_attention, False),
	)
	settings = label_stock.get_label_settings()

	locations = sorted({s["storage_location"] for s in snapshots if s.get("storage_location")})

	swaps_total, swaps_by_label = label_stock.swap_month_summary([s.get("name") for s in snapshots])
	for snap in snapshots:
		snap["swapped_qty_month"] = _int(swaps_by_label.get(snap.get("name")))

	return {
		"swaps_this_month": swaps_total,
		"summary": label_stock.summarise(snapshots),
		"labels": snapshots,
		"locations": locations,
		"settings": _settings_payload(settings),
	}


def _settings_payload(settings: dict[str, Any]) -> dict[str, Any]:
	return {
		"lead_days_min": settings["lead_days_min"],
		"lead_days_max": settings["lead_days_max"],
		"rest_day": settings["rest_day"],
		"buffer_days": settings["buffer_days"],
		"auto_consume": settings["auto_consume"],
		"alerts_enabled": settings["alerts_enabled"],
		"sheet_small": settings["sheet_small"],
		"sheet_medium": settings["sheet_medium"],
		"sheet_large": settings["sheet_large"],
		"default_print_sheets": settings["default_print_sheets"],
		"post_cogs": settings["post_cogs"],
		"accounting_ready": bool(settings["inventory_account"] and settings["cogs_account"]),
		"expected_ready_if_ordered_today": str(label_stock.expected_ready_date(settings=settings)),
	}


@frappe.whitelist()
def get_label_alert_count():
	"""Cheap badge count: how many labels currently need printing attention."""
	_ensure_access()
	snapshots = label_stock.list_label_snapshots(include_untracked=False, only_attention=True)
	summary = label_stock.summarise(snapshots)
	return {
		"needs_attention": summary["needs_attention"],
		"out_of_stock": summary["out_of_stock"],
		"reorder_now": summary["reorder_now"],
		"reorder_soon": summary["reorder_soon"],
	}


@frappe.whitelist()
def get_label_detail(label, movement_limit=40):
	"""One label with its recent ledger (costed) and its print orders."""
	_ensure_access()
	name = _require_label(label)

	row = frappe.db.get_value(
		LABEL_DOCTYPE,
		name,
		[
			"name",
			"customer",
			"customer_name",
			"label_title",
			"item",
			"size",
			"storage_location",
			"enabled",
			"we_print",
			"labels_per_unit",
			"labels_per_sheet",
			"default_print_sheets",
			"min_stock_qty",
			"last_counted_on",
			"notes",
		],
		as_dict=True,
	)
	snapshot = label_stock.build_snapshot(row)

	movements = frappe.get_all(
		MOVEMENT_DOCTYPE,
		filters={"label": name},
		fields=[
			"name",
			"movement_type",
			"qty",
			"unit_cost",
			"value",
			"posting_date",
			"remarks",
			"reference_doctype",
			"reference_name",
			"print_order",
			"journal_entry",
			"owner",
			"creation",
		],
		order_by="posting_date desc, creation desc",
		limit_page_length=_int(movement_limit, 40) or 40,
	)

	print_orders = frappe.get_all(
		PRINT_ORDER_DOCTYPE,
		filters={"label": name},
		fields=[
			"name",
			"qty",
			"qty_sheets",
			"status",
			"requested_on",
			"expected_ready_date",
			"received_on",
			"received_qty",
			"printer_name",
			"supplier",
			"purchase_invoice",
			"total_cost",
			"cost_per_label",
			"billing_status",
			"notes",
			"requested_by",
		],
		order_by="requested_on desc, creation desc",
		limit_page_length=25,
	)

	snapshot["movements"] = [
		{
			"name": m.get("name"),
			"movement_type": m.get("movement_type"),
			"qty": _int(m.get("qty")),
			"unit_cost": _float(m.get("unit_cost")),
			"value": _float(m.get("value")),
			"posting_date": str(m.get("posting_date") or "") or None,
			"remarks": m.get("remarks"),
			"reference_doctype": m.get("reference_doctype"),
			"reference_name": m.get("reference_name"),
			"print_order": m.get("print_order"),
			"journal_entry": m.get("journal_entry"),
			"owner": m.get("owner"),
		}
		for m in movements or []
	]
	snapshot["print_orders"] = [_print_order_payload(p) for p in print_orders or []]
	snapshot["swaps"] = _recent_swaps(name)
	_, month = label_stock.swap_month_summary([name])
	snapshot["swapped_qty_month"] = _int(month.get(name))
	return snapshot


def _recent_swaps(label: str, limit: int = 20) -> list[dict[str, Any]]:
	"""Last swaps for one label (empty before the DocType is migrated)."""
	if not frappe.db.exists("DocType", SWAP_DOCTYPE):
		return []
	rows = frappe.get_all(
		SWAP_DOCTYPE,
		filters={"customer_label": label},
		fields=["name", "posting_date", "qty", "value", "our_label_item", "remarks", "owner"],
		order_by="posting_date desc, creation desc",
		limit_page_length=limit,
	)
	return [
		{
			"name": r.get("name"),
			"posting_date": str(r.get("posting_date") or "") or None,
			"qty": _int(r.get("qty")),
			"value": _float(r.get("value")),
			"our_label_item": r.get("our_label_item"),
			"remarks": r.get("remarks"),
			"owner": r.get("owner"),
		}
		for r in rows or []
	]


def _print_order_payload(p: dict[str, Any]) -> dict[str, Any]:
	return {
		"name": p.get("name"),
		"qty": _int(p.get("qty")),
		"qty_sheets": _int(p.get("qty_sheets")),
		"status": p.get("status"),
		"requested_on": str(p.get("requested_on") or "") or None,
		"expected_ready_date": str(p.get("expected_ready_date") or "") or None,
		"received_on": str(p.get("received_on") or "") or None,
		"received_qty": _int(p.get("received_qty")),
		"printer_name": p.get("printer_name"),
		"supplier": p.get("supplier"),
		"purchase_invoice": p.get("purchase_invoice"),
		"total_cost": _float(p.get("total_cost")),
		"cost_per_label": _float(p.get("cost_per_label")),
		"billing_status": p.get("billing_status") or "Unbilled",
		"notes": p.get("notes"),
		"requested_by": p.get("requested_by"),
	}


@frappe.whitelist()
def search_label_customers(query=""):
	"""Company customers, flagged with whether they already have a label."""
	_ensure_access()

	filters: dict[str, Any] = {}
	try:
		if frappe.get_meta("Customer").get_field("customer_type"):
			filters["customer_type"] = "Company"
	except Exception:
		pass

	or_filters = None
	text = _clean(query)
	if text:
		or_filters = {"name": ["like", f"%{text}%"], "customer_name": ["like", f"%{text}%"]}

	try:
		rows = frappe.get_all(
			"Customer",
			filters=filters,
			or_filters=or_filters,
			fields=["name", "customer_name", "customer_group", "default_price_list"],
			order_by="customer_name asc",
			limit_page_length=50,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "labels.search_label_customers")
		rows = []

	existing: dict[str, int] = {}
	if rows:
		try:
			for row in frappe.get_all(
				LABEL_DOCTYPE,
				filters={"customer": ["in", [r["name"] for r in rows]]},
				fields=["customer"],
				limit_page_length=0,
			):
				existing[row["customer"]] = existing.get(row["customer"], 0) + 1
		except Exception:
			existing = {}

	return {
		"customers": [
			{
				"customer": r.get("name"),
				"customer_name": r.get("customer_name") or r.get("name"),
				"customer_group": r.get("customer_group"),
				"default_price_list": (r.get("default_price_list") or "").strip() or None,
				"label_count": existing.get(r.get("name"), 0),
			}
			for r in rows
		]
	}


@frappe.whitelist()
def get_flavour_options(customer, storage_location=None):
	"""The flavours a customer deals in, grouped by size, for the setup wizard.

	Sources, in order of authority:
	  1. Item Price rows on the customer's effective price list -- their agreed
	     per-flavour rates ARE the flavour list.
	  2. Items they have actually bought (submitted Sales Invoices) -- catches
	     customers priced by category rate, where no per-item rows exist.

	Each option is flagged with where it came from and whether a label already
	tracks it, so the wizard renders confirm-a-list, not type-from-memory.
	When *storage_location* is given, ``has_label`` means "tracked AT that
	location" -- so setting up a customer's second branch shows every flavour
	as still to do. Without it, any location counts (the original behaviour).
	"""
	_ensure_access()
	name = _clean(customer)
	if not name or not frappe.db.exists("Customer", name):
		frappe.throw(f"Customer {customer!r} not found.")

	price_list = (frappe.db.get_value("Customer", name, "default_price_list") or "").strip()

	options: dict[str, dict[str, Any]] = {}

	def add(item_code: str, source: str) -> None:
		if not item_code or item_code in options:
			if item_code in options and source not in options[item_code]["sources"]:
				options[item_code]["sources"].append(source)
			return
		meta = frappe.db.get_value("Item", item_code, ["item_name", "item_group", "disabled"], as_dict=True)
		if not meta or _int(meta.get("disabled")):
			return
		group = (meta.get("item_group") or "").strip()
		if group not in label_stock.LABEL_BEARING_GROUPS:
			return  # merch/services never carry a customer label
		options[item_code] = {
			"item_code": item_code,
			"item_name": meta.get("item_name") or item_code,
			"size": group,
			"sources": [source],
			"has_label": False,
			"label": None,
		}

	if price_list:
		try:
			for row in frappe.get_all(
				"Item Price",
				filters={"price_list": price_list, "selling": 1},
				fields=["item_code"],
				limit_page_length=0,
			):
				add(row["item_code"], "price_list")
		except Exception:
			frappe.log_error(frappe.get_traceback(), "labels.get_flavour_options price list")

	try:
		bought = frappe.db.sql(
			"""
            select sii.item_code, count(*) as n
            from `tabSales Invoice Item` sii
            join `tabSales Invoice` si on si.name = sii.parent
            where si.customer = %(customer)s and si.docstatus = 1
            group by sii.item_code
            order by n desc
            limit 100
            """,
			{"customer": name},
			as_dict=True,
		)
		for row in bought or []:
			add(row["item_code"], "history")
	except Exception:
		frappe.log_error(frappe.get_traceback(), "labels.get_flavour_options history")

	location = _clean(storage_location)
	try:
		for row in frappe.get_all(
			LABEL_DOCTYPE,
			filters={"customer": name},
			fields=["name", "item", "storage_location"],
			limit_page_length=0,
		):
			code = (row.get("item") or "").strip()
			if code:
				add(code, "label")
				if location and (_clean(row.get("storage_location")) or None) != location:
					continue  # tracked elsewhere, not at the branch being set up
				if code in options:
					options[code]["has_label"] = True
					options[code]["label"] = row["name"]
	except Exception:
		pass

	# Smallest jar first. Sorting on the group name alone put Large before Medium
	# and would have put Small last.
	size_rank = {"Small": 0, "Medium": 1, "Meduim": 1, "Large": 2}
	grouped = sorted(
		options.values(),
		key=lambda o: (size_rank.get(o["size"], 9), o["size"], o["item_name"].lower()),
	)
	return {
		"customer": name,
		"price_list": price_list or None,
		"flavours": grouped,
	}


@frappe.whitelist()
def get_storage_locations():
	"""Leaf warehouses a label can live in (branches + the factory)."""
	_ensure_access()
	try:
		rows = frappe.get_all(
			"Warehouse",
			filters={"is_group": 0, "disabled": 0},
			fields=["name", "warehouse_name"],
			order_by="warehouse_name asc",
			limit_page_length=0,
		)
	except Exception:
		rows = []
	return {"locations": [{"name": r["name"], "label": r.get("warehouse_name") or r["name"]} for r in rows]}


@frappe.whitelist()
def get_label_item_groups():
	"""DEPRECATED v1 shim -- kept so already-shipped v1 clients don't 404.

	v1's "Track a label" sheet scoped labels by Item Group; v2 scopes by exact
	flavour Item and the app no longer calls this. Remove once no v1 build is
	in the field.
	"""
	_ensure_access()
	try:
		rows = frappe.get_all(
			"Item",
			filters={"disabled": 0, "is_sales_item": 1},
			fields=["item_group"],
			limit_page_length=0,
		)
	except Exception:
		rows = []
	return {"item_groups": sorted({r.get("item_group") for r in rows or [] if r.get("item_group")})}


@frappe.whitelist()
def get_print_suppliers(query=""):
	"""Suppliers for the print house picker."""
	_ensure_access()
	filters = {"disabled": 0}
	or_filters = None
	text = _clean(query)
	if text:
		or_filters = {"name": ["like", f"%{text}%"], "supplier_name": ["like", f"%{text}%"]}
	try:
		rows = frappe.get_all(
			"Supplier",
			filters=filters,
			or_filters=or_filters,
			fields=["name", "supplier_name"],
			order_by="supplier_name asc",
			limit_page_length=25,
		)
	except Exception:
		rows = []
	return {
		"suppliers": [{"name": r["name"], "supplier_name": r.get("supplier_name") or r["name"]} for r in rows]
	}


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------
@frappe.whitelist()
def create_label(
	customer,
	item=None,
	label_title=None,
	we_print=1,
	storage_location=None,
	labels_per_unit=1,
	labels_per_sheet=0,
	default_print_sheets=0,
	min_stock_qty=0,
	opening_qty=0,
	notes=None,
):
	"""Start tracking one flavour's label for a customer.

	``opening_qty`` posts the first ledger row (at zero cost -- historic stock
	has no bill to price it), so a customer whose labels are already on the
	shelf does not start life firing an Out of Stock alert.
	"""
	_ensure_access()

	name = _clean(customer)
	if not name or not frappe.db.exists("Customer", name):
		frappe.throw(f"Customer {customer!r} not found.")

	doc = frappe.new_doc(LABEL_DOCTYPE)
	doc.customer = name
	doc.item = _clean(item)
	doc.label_title = _clean(label_title)
	doc.enabled = 1
	# ``we_print`` is still accepted so older app builds don't break, but JARZ
	# prints every label: it is always 1 (the controller forces it too).
	doc.we_print = 1
	doc.storage_location = _clean(storage_location)
	doc.labels_per_unit = _float(labels_per_unit, 1.0) or 1.0
	doc.labels_per_sheet = max(_int(labels_per_sheet), 0)
	doc.default_print_sheets = max(_int(default_print_sheets), 0)
	doc.min_stock_qty = max(_int(min_stock_qty), 0)
	doc.notes = _clean(notes)
	doc.insert(ignore_permissions=True)

	opening = _int(opening_qty)
	if opening:
		label_stock.post_movement(
			label=doc.name,
			movement_type="Opening",
			qty=opening,
			unit_cost=0,
			remarks="Opening label count",
		)
		frappe.db.set_value(
			LABEL_DOCTYPE, doc.name, "last_counted_on", frappe.utils.today(), update_modified=False
		)

	label_stock.refresh_label(doc.name)
	return get_label_detail(doc.name)


@frappe.whitelist()
def setup_customer_labels(
	customer,
	flavours,
	storage_location=None,
	price_list=None,
	default_print_sheets=0,
	we_print=1,
):
	"""One-shot account setup: assign the price list, create every flavour label.

	*flavours*: list of ``{"item_code", "opening_qty"?, "min_stock_qty"?}``.
	A label is one stock at one location, so "existing" means the same
	(customer, flavour, storage_location): those are left untouched (reported
	under ``skipped``), and running the wizard again for a second branch
	creates that branch's set. Re-running is additive, never destructive.
	``we_print`` is accepted for older app builds and ignored (always 1).

	This is the "new customer ilo" flow: pick his flavours off his price list,
	say where his labels live, and every design is tracked in one tap.
	"""
	_ensure_access()

	name = _clean(customer)
	if not name or not frappe.db.exists("Customer", name):
		frappe.throw(f"Customer {customer!r} not found.")

	rows = _coerce_list(flavours)
	if not rows:
		frappe.throw("Pick at least one flavour.")

	assigned_price_list = None
	price_list_error = None
	wanted_list = _clean(price_list)
	if wanted_list:
		# Reuse the pricing module's write path: it owns the double-entry
		# bookkeeping between Customer.default_price_list and the list itself.
		# Its gate is TIGHTER than ours (full manager pricing access; B2B reps
		# are read-only on pricing by design), so a rep running the wizard must
		# not lose the label setup over the pricing half -- the assignment is
		# skipped and reported instead.
		try:
			from jarz_pos.api.price_lists import assign_customer_to_price_list

			assign_customer_to_price_list(customer=name, price_list=wanted_list)
			assigned_price_list = wanted_list
		except Exception as exc:
			price_list_error = str(exc)

	location = _clean(storage_location)
	sheets = max(_int(default_print_sheets), 0)

	created: list[str] = []
	skipped: list[dict[str, Any]] = []
	for row in rows:
		if not isinstance(row, dict):
			continue
		item_code = _clean(row.get("item_code"))
		if not item_code:
			continue
		existing = frappe.db.get_value(
			LABEL_DOCTYPE,
			{
				"customer": name,
				"item": item_code,
				# "is not set" matches NULL and "": a blank location is one key.
				"storage_location": location if location else ["is", "not set"],
			},
			"name",
		)
		if existing:
			skipped.append({"item_code": item_code, "label": existing, "storage_location": location})
			continue

		doc = frappe.new_doc(LABEL_DOCTYPE)
		doc.customer = name
		doc.item = item_code
		doc.enabled = 1
		doc.we_print = 1
		doc.storage_location = location
		doc.labels_per_unit = 1
		doc.default_print_sheets = sheets
		doc.min_stock_qty = max(_int(row.get("min_stock_qty")), 0)
		doc.insert(ignore_permissions=True)

		opening = _int(row.get("opening_qty"))
		if opening:
			label_stock.post_movement(
				label=doc.name,
				movement_type="Opening",
				qty=opening,
				unit_cost=0,
				remarks="Opening label count (account setup)",
				refresh=False,
			)
			frappe.db.set_value(
				LABEL_DOCTYPE,
				doc.name,
				"last_counted_on",
				frappe.utils.today(),
				update_modified=False,
			)
		label_stock.refresh_label(doc.name)
		created.append(doc.name)

	snapshots = label_stock.list_label_snapshots(customer=name)
	return {
		"created": created,
		"skipped": skipped,
		"price_list": assigned_price_list,
		"price_list_error": price_list_error,
		"labels": snapshots,
		"summary": label_stock.summarise(snapshots),
	}


@frappe.whitelist()
def update_label(
	label,
	label_title=None,
	item=None,
	enabled=None,
	we_print=None,
	storage_location=None,
	labels_per_unit=None,
	labels_per_sheet=None,
	default_print_sheets=None,
	min_stock_qty=None,
	notes=None,
):
	"""Change a label's policy. Only the arguments actually passed are written."""
	_ensure_access()
	name = _require_label(label)
	doc = frappe.get_doc(LABEL_DOCTYPE, name)

	if label_title is not None:
		doc.label_title = _clean(label_title) or doc.label_title
	if item is not None:
		doc.item = _clean(item)
	if enabled is not None:
		doc.enabled = 1 if _bool(enabled) else 0
	# ``we_print`` is accepted for older app builds and ignored: always 1.
	doc.we_print = 1
	if storage_location is not None:
		# An explicit empty string clears the location.
		doc.storage_location = _clean(storage_location)
	if labels_per_unit is not None:
		doc.labels_per_unit = _float(labels_per_unit, 1.0) or 1.0
	if labels_per_sheet is not None:
		doc.labels_per_sheet = max(_int(labels_per_sheet), 0)
	if default_print_sheets is not None:
		doc.default_print_sheets = max(_int(default_print_sheets), 0)
	if min_stock_qty is not None:
		doc.min_stock_qty = max(_int(min_stock_qty), 0)
	if notes is not None:
		doc.notes = _clean(notes)

	doc.save(ignore_permissions=True)
	label_stock.refresh_label(name)
	return get_label_detail(name)


@frappe.whitelist()
def record_movement(label, movement_type, qty, posting_date=None, remarks=None):
	"""Post one ledger row by hand (a receipt, a scrap, a correction).

	Values at the label's current average cost, and the value is mirrored into
	the COGS journal -- scrapped labels are real money leaving the shelf.
	"""
	_ensure_access()
	name = _require_label(label)

	kind = _clean(movement_type)
	if kind not in MOVEMENT_TYPES:
		frappe.throw(f"Unknown movement type {movement_type!r}.")

	amount = _int(qty)
	if amount == 0:
		frappe.throw("Quantity cannot be zero.")

	movement = label_stock.post_movement(
		label=name,
		movement_type=kind,
		qty=amount,
		posting_date=_clean(posting_date),
		remarks=_clean(remarks),
		# A hand-entered receipt has no bill behind it. Pricing it at the
		# running average would credit Label Cost for money never spent, so it
		# lands at zero; batch value only ever arrives with a supplier bill.
		unit_cost=0.0 if kind == "Print Received" else None,
	)
	return {"movement": movement, "label": get_label_detail(name)}


@frappe.whitelist()
def record_count(label, counted_qty, remarks=None):
	"""Reconcile the ledger to a physical count.

	Posts the *difference* as an Adjustment rather than overwriting the balance,
	so the count is visible in the ledger as an event with a size -- which is the
	only way anybody later notices that a label keeps going missing. The
	difference is valued at average cost and mirrored to the GL: shrinkage is a
	real cost, not a free correction.
	"""
	_ensure_access()
	name = _require_label(label)

	counted = _int(counted_qty, -1)
	if counted < 0:
		frappe.throw("Counted quantity must be zero or more.")

	on_hand = label_stock.get_on_hand(name)
	delta = counted - on_hand
	movement = None
	if delta:
		movement = label_stock.post_movement(
			label=name,
			movement_type="Adjustment",
			qty=delta,
			remarks=_clean(remarks) or f"Physical count: {counted} (was {on_hand})",
		)

	frappe.db.set_value(LABEL_DOCTYPE, name, "last_counted_on", frappe.utils.today(), update_modified=False)
	label_stock.refresh_label(name)
	return {"movement": movement, "delta": delta, "label": get_label_detail(name)}


@frappe.whitelist()
def create_print_order(
	label,
	qty_sheets,
	supplier=None,
	printer_name=None,
	total_cost=0,
	requested_on=None,
	notes=None,
):
	"""Send a batch to the print house, in SHEETS.

	The label quantity and the expected-ready date are computed server-side, so
	the promise the app shows is the one alert suppression is based on.
	``total_cost`` (net) may be given now if the printer quoted, or later when
	the bill arrives -- billing itself happens in :func:`bill_print_order`.
	"""
	_ensure_access()
	name = _require_label(label)

	sheets = _int(qty_sheets)
	if sheets <= 0:
		frappe.throw("Order at least one sheet.")

	doc = frappe.new_doc(PRINT_ORDER_DOCTYPE)
	doc.label = name
	doc.qty_sheets = sheets
	doc.status = "Requested"
	doc.requested_on = _clean(requested_on) or frappe.utils.today()
	doc.supplier = _clean(supplier)
	doc.printer_name = _clean(printer_name)
	doc.total_cost = max(_float(total_cost), 0.0)
	doc.notes = _clean(notes)
	doc.insert(ignore_permissions=True)

	label_stock.refresh_label(name)
	return {"print_order": doc.name, "label": get_label_detail(name)}


@frappe.whitelist()
def update_print_order(
	print_order,
	status=None,
	received_qty=None,
	received_on=None,
	total_cost=None,
	supplier=None,
	notes=None,
	printer_name=None,
):
	"""Advance a print order. Setting ``Received`` credits the stock exactly once."""
	_ensure_access()

	name = _clean(print_order)
	if not name or not frappe.db.exists(PRINT_ORDER_DOCTYPE, name):
		frappe.throw(f"Print order {print_order!r} not found.")

	doc = frappe.get_doc(PRINT_ORDER_DOCTYPE, name)

	if status is not None:
		new_status = _clean(status)
		if new_status not in PRINT_ORDER_STATUSES:
			frappe.throw(f"Unknown print order status {status!r}.")
		if doc.status == "Received" and new_status != "Received":
			frappe.throw(
				"A received batch cannot be reopened. Post a Scrapped or Adjustment "
				"movement on the label instead."
			)
		doc.status = new_status
	if received_qty is not None:
		doc.received_qty = max(_int(received_qty), 0)
	if received_on is not None:
		doc.received_on = _clean(received_on)
	# Once billed, the cost and supplier ARE the Purchase Invoice's; a stale
	# value sent back by a client must not drift the batch off its bill.
	if total_cost is not None and not doc.purchase_invoice:
		doc.total_cost = max(_float(total_cost), 0.0)
	if supplier is not None and not doc.purchase_invoice:
		doc.supplier = _clean(supplier)
	if notes is not None:
		doc.notes = _clean(notes)
	if printer_name is not None:
		doc.printer_name = _clean(printer_name)

	doc.save(ignore_permissions=True)
	return {"print_order": doc.name, "label": get_label_detail(doc.label)}


@frappe.whitelist()
def bill_print_order(
	print_order,
	supplier=None,
	total_cost=None,
	bill_no=None,
	bill_date=None,
	is_paid=0,
	payment_option=None,
):
	"""Book the printer's bill: a real supplier Purchase Invoice into Labels Inventory.

	Manager-gated -- this commits money. The PI bills the ``Customer Label
	Printing`` non-stock item (sheets x per-sheet rate), whose expense account
	is the Labels Inventory asset, so the batch value lands on the balance
	sheet; consumption later drains it into Label Cost via the movement JEs.

	Works before OR after the batch is received:
	  * before -- the receipt that follows prices at this bill's cost;
	  * after  -- the receipt was booked at zero, so the bill's value arrives
	    as a revaluation; the share of the batch already used goes straight to
	    Label Cost (see ``label_stock.sync_batch_value``).
	Cancelling the PI reverses all of it and returns the batch to Unbilled.
	"""
	_ensure_manager()

	name = _clean(print_order)
	if not name or not frappe.db.exists(PRINT_ORDER_DOCTYPE, name):
		frappe.throw(f"Print order {print_order!r} not found.")

	doc = frappe.get_doc(PRINT_ORDER_DOCTYPE, name)
	pi_name = _bill_print_order_doc(
		doc,
		supplier=supplier,
		total_cost=total_cost,
		bill_no=bill_no,
		bill_date=bill_date,
		is_paid=is_paid,
		payment_option=payment_option,
	)

	return {
		"print_order": name,
		"purchase_invoice": pi_name,
		"label": get_label_detail(doc.label),
	}


def _printing_item_or_throw() -> str:
	"""The configured ``Customer Label Printing`` item, or a clear refusal."""
	settings = label_stock.get_label_settings()
	printing_item = settings.get("printing_item")
	if not printing_item or not frappe.db.exists("Item", printing_item):
		frappe.throw(
			"The label printing item is not configured (Jarz POS Settings > "
			"Label Printing Item). Run bench migrate or create it, then retry."
		)
	return printing_item


def _bill_print_order_doc(
	doc: Any,
	*,
	supplier: Any = None,
	total_cost: Any = None,
	bill_no: Any = None,
	bill_date: Any = None,
	is_paid: Any = 0,
	payment_option: Any = None,
	posting_date: Any = None,
) -> str:
	"""Book the supplier Purchase Invoice for one print order; return the PI name.

	The single billing code path, shared by :func:`bill_print_order` and
	:func:`record_bought_batch`. The caller owns the manager gate and the
	lookup. ``posting_date`` empty means "today" (what ``bill_print_order``
	has always done); a backdated purchase passes its real date.

	Never commits: a throw anywhere after this rolls the PI back with the rest
	of the request.
	"""
	name = doc.name
	if doc.purchase_invoice:
		frappe.throw(f"{name} is already billed on {doc.purchase_invoice}.")
	if doc.status == "Cancelled":
		frappe.throw("A cancelled batch cannot be billed.")

	supplier_name = _clean(supplier) or _clean(doc.supplier)
	if not supplier_name:
		frappe.throw("Pick the print supplier.")

	cost = _float(total_cost) if total_cost is not None else _float(doc.total_cost)
	if cost <= 0:
		frappe.throw("Enter what the printer charged (net of VAT).")

	printing_item = _printing_item_or_throw()

	sheets = _int(doc.qty_sheets) or 1
	from jarz_pos.api.purchase import create_purchase_invoice

	# No "uom": the line is billed in the printing item's own stock unit, where
	# one sheet is one unit. This used to hard-code "Nos", which only matched
	# because label_setup creates the item with stock_uom "Nos" — but the item
	# is configurable in Jarz POS Settings and a pre-existing item keeps its own
	# unit. create_purchase_invoice now refuses a unit with no conversion row
	# instead of booking it 1:1, so the hard-coded name would block the printer's
	# bill for any printing item whose stock unit is not "Nos".
	result = create_purchase_invoice(
		supplier=supplier_name,
		# None -> create_purchase_invoice leaves the date alone (today), which is
		# exactly bill_print_order's long-standing behaviour.
		posting_date=_clean(posting_date),
		is_paid=1 if _bool(is_paid) else 0,
		payment_option=_clean(payment_option),
		items=[
			{
				"item_code": printing_item,
				"qty": sheets,
				"rate": round(cost / sheets, 4),
			}
		],
		bill_no=_clean(bill_no),
		bill_date=_clean(bill_date),
		remarks=f"Label print batch {name} ({doc.label})",
		idempotency_key=f"label-po-{name}",
	)
	pi_name = result.get("purchase_invoice")
	if frappe.db.get_value("Purchase Invoice", pi_name, "docstatus") != 1:
		# The idempotency key matched a DRAFT bill (someone started it in
		# Desk). A draft is not on the books; linking it would claim it is.
		frappe.throw(
			f"A draft bill {pi_name} already exists for {name}. Submit it in Desk "
			"and the batch links to it automatically."
		)

	# Submitting the PI already linked the batch and booked its value
	# (label_stock.link_bill_on_purchase_invoice_submit). Calling link_bill
	# again is idempotent -- it covers a deduplicated retry, where the PI
	# existed before this call and no submit hook fired this time.
	label_stock.link_bill(name, pi_name)
	return pi_name


# ---------------------------------------------------------------------------
# One-step "bought & received" batch
# ---------------------------------------------------------------------------
def _request_id_supported() -> bool:
	"""True once ``client_request_id`` exists on the print order (after migrate).

	The field and the code that reads it ship in one commit; between the pull
	and ``bench migrate`` the column is legitimately absent, and querying it
	would turn every one-step save into a 500. The broad except is scoped to
	this single meta lookup.
	"""
	try:
		return bool(frappe.get_meta(PRINT_ORDER_DOCTYPE).has_field("client_request_id"))
	except Exception:
		return False


def _print_order_for_request(request_id: str, lock: bool = False) -> str | None:
	"""The print order an earlier attempt with this ``client_request_id`` created.

	``lock`` makes it a locking read, needed after a concurrent twin's insert
	lost on the unique key: a plain REPEATABLE READ snapshot taken before the
	winner committed would still not see its row.
	"""
	if not request_id or not _request_id_supported():
		return None
	return frappe.db.get_value(
		PRINT_ORDER_DOCTYPE, {"client_request_id": request_id}, "name", for_update=lock
	)


def _bought_batch_result(print_order: str, deduplicated: bool = False) -> dict[str, Any]:
	row = (
		frappe.db.get_value(PRINT_ORDER_DOCTYPE, print_order, ["label", "purchase_invoice"], as_dict=True)
		or {}
	)
	return {
		"print_order": print_order,
		"purchase_invoice": row.get("purchase_invoice"),
		"label": get_label_detail(row.get("label")),
		# True when this call booked nothing: an earlier attempt with the same
		# client_request_id already recorded the batch.
		"deduplicated": deduplicated,
	}


def _date_or_none(value: Any, what: str) -> str | None:
	"""A ``YYYY-MM-DD`` string, or None when empty. Refuses junk and future dates."""
	text = _clean(value)
	if not text:
		return None
	try:
		day = frappe.utils.getdate(text)
	except Exception:
		frappe.throw(f"{what} {text!r} is not a valid date (YYYY-MM-DD).")
	if day > frappe.utils.getdate(frappe.utils.today()):
		frappe.throw(f"{what} cannot be in the future.")
	return str(day)


@frappe.whitelist()
def record_bought_batch(
	label,
	qty_sheets,
	supplier,
	total_cost,
	received_qty=None,
	bill_no=None,
	bill_date=None,
	received_on=None,
	is_paid=0,
	payment_option=None,
	notes=None,
	client_request_id=None,
):
	"""Record a batch that was already bought AND delivered, in one save.

	The same three steps as the normal flow -- :func:`create_print_order`,
	:func:`bill_print_order`, then ``update_print_order(status="Received")`` --
	in one request, in the order that books it right: billed BEFORE received,
	so the receipt prices at the bill's cost instead of arriving at zero and
	being revalued. ``bill_date`` (else ``received_on``) is the bill's posting
	date, so a purchase recorded days later lands on the day it happened.

	Manager-gated (it commits money). Nothing here commits: any refusal rolls
	the order, the Purchase Invoice and the receipt back together.

	``client_request_id`` makes a retry safe -- the order an earlier attempt
	created is returned as-is, and nothing is booked twice.
	"""
	_ensure_manager()

	request_id = _clean(client_request_id)
	if request_id:
		existing = _print_order_for_request(request_id)
		if existing:
			return _bought_batch_result(existing, deduplicated=True)

	# -- validate everything before a single row is written -----------------
	name = _require_label(label)

	sheets = _int(qty_sheets)
	if sheets <= 0:
		frappe.throw("Order at least one sheet.")

	supplier_name = _clean(supplier)
	if not supplier_name:
		frappe.throw("Pick the print supplier.")
	if not frappe.db.exists("Supplier", supplier_name):
		frappe.throw(f"Supplier {supplier_name!r} not found.")

	cost = _float(total_cost)
	if cost <= 0:
		frappe.throw("Enter what the printer charged (net of VAT).")

	# Same derivation as JarzLabelPrintOrder._derive_label_qty.
	row = frappe.db.get_value(LABEL_DOCTYPE, name, ["size", "labels_per_sheet"], as_dict=True) or {}
	expected_labels = sheets * label_stock.labels_per_sheet_for(row)
	if received_qty in (None, ""):
		labels_received = expected_labels
	else:
		labels_received = _int(received_qty)
	if labels_received <= 0:
		frappe.throw("Enter how many labels arrived.")
	if expected_labels and labels_received > 2 * expected_labels:
		# A typo (2100 for 210) would inflate the shelf and cut the per-label
		# cost tenfold until the next count; the bill's total stays right.
		frappe.throw(
			f"{labels_received} labels from {sheets} sheet(s) is more than twice what "
			f"they hold ({expected_labels}). Check the number of labels or sheets."
		)

	received_day = _date_or_none(received_on, "Received on") or frappe.utils.today()
	bill_day = _date_or_none(bill_date, "Bill date")
	paid = _bool(is_paid)

	_printing_item_or_throw()

	# -- 1. the order --------------------------------------------------------
	doc = frappe.new_doc(PRINT_ORDER_DOCTYPE)
	doc.label = name
	doc.qty_sheets = sheets
	doc.status = "Requested"
	doc.requested_on = bill_day or received_day
	doc.supplier = supplier_name
	doc.total_cost = cost
	doc.notes = _clean(notes)
	if request_id and _request_id_supported():
		doc.client_request_id = request_id
	try:
		doc.insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		# A twin request with the same key (the app retried while the first
		# save was still running) committed first. client_request_id is a
		# unique column, so this insert -- the first write here -- lost, and
		# nothing has been booked twice. Hand back the winner.
		existing = _print_order_for_request(request_id, lock=True) if request_id else None
		if not existing:
			raise
		return _bought_batch_result(existing, deduplicated=True)

	# -- 2. the bill (before the receipt, so the receipt prices at its cost) --
	pi_name = _bill_print_order_doc(
		doc,
		supplier=supplier_name,
		total_cost=cost,
		bill_no=bill_no,
		bill_date=bill_day,
		is_paid=1 if paid else 0,
		payment_option=payment_option if paid else None,
		posting_date=bill_day or received_day,
	)

	# -- 3. the receipt ------------------------------------------------------
	# link_bill wrote purchase_invoice / total_cost / cost_per_label straight to
	# the row with update_modified=True; saving the in-memory doc without a
	# reload would fail its timestamp check.
	doc.reload()
	doc.status = "Received"
	doc.received_qty = labels_received
	doc.received_on = received_day
	doc.save(ignore_permissions=True)  # on_update posts the Print Received movement once

	return {
		"print_order": doc.name,
		"purchase_invoice": pi_name,
		"label": get_label_detail(name),
		"deduplicated": False,
	}


# ---------------------------------------------------------------------------
# Label swaps: our label removed, the customer's put on (record only)
# ---------------------------------------------------------------------------
def _swap_for_request(request_id: str, label: str, lock: bool = False) -> str | None:
	"""The caller's own earlier swap of THIS label for this request id (never someone else's)."""
	if not request_id:
		return None
	return frappe.db.get_value(
		SWAP_DOCTYPE,
		{"client_request_id": request_id, "owner": frappe.session.user, "customer_label": label},
		"name",
		for_update=lock,
	)


def _swap_result(name: str, deduplicated: bool) -> dict[str, Any]:
	row = (
		frappe.db.get_value(
			SWAP_DOCTYPE,
			name,
			["customer_label", "qty", "our_label_item", "unit_cost", "value", "posting_date"],
			as_dict=True,
		)
		or {}
	)
	return {
		"name": name,
		"label": row.get("customer_label"),
		"qty": _int(row.get("qty")),
		"our_label_item": row.get("our_label_item"),
		"unit_cost": _float(row.get("unit_cost")),
		"value": _float(row.get("value")),
		"posting_date": str(row.get("posting_date") or "") or None,
		"deduplicated": deduplicated,
	}


@frappe.whitelist()
def record_label_swap(label, qty, posting_date=None, remarks=None, client_request_id=None):
	"""Log that a branch peeled OUR label off ``qty`` jars and put the customer's on.

	Record only: no Stock Entry, no GL (the BOM already consumed our label).  It
	exists to show how many of our labels, and how much money, were wasted.
	``client_request_id`` makes a retry return the first record unchanged.
	"""
	name = _require_label(label)
	row = frappe.db.get_value(LABEL_DOCTYPE, name, ["item", "storage_location"], as_dict=True) or {}
	if not _can_access():
		warehouses = _user_branch_warehouses() or set()
		if not row.get("storage_location") or row.get("storage_location") not in warehouses:
			frappe.throw("Not permitted: this label is not stored at your branch.")

	request_id = _clean(client_request_id)
	if request_id:
		existing = _swap_for_request(request_id, name)
		if existing:
			return _swap_result(existing, deduplicated=True)

	amount = _int(qty)
	if amount <= 0:
		frappe.throw("Enter how many jars were swapped (at least 1).")
	day = _date_or_none(posting_date, "Date") or frappe.utils.today()

	ours = label_stock.resolve_our_label(row.get("item"))
	unit_cost = label_stock.our_label_unit_cost(ours.get("item_code"), ours.get("source_warehouse"))

	doc = frappe.new_doc(SWAP_DOCTYPE)
	doc.posting_date = day
	doc.customer_label = name
	doc.flavour_item = row.get("item")
	doc.our_label_item = ours.get("item_code")
	doc.qty = amount
	doc.unit_cost = unit_cost
	doc.value = round(amount * unit_cost, 2)
	doc.warehouse = row.get("storage_location")
	doc.remarks = _clean(remarks)
	if request_id:
		doc.client_request_id = request_id
	try:
		doc.insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		existing = _swap_for_request(request_id, name, lock=True) if request_id else None
		if not existing:
			raise
		return _swap_result(existing, deduplicated=True)
	return _swap_result(doc.name, deduplicated=False)


@frappe.whitelist()
def get_branch_swap_labels():
	"""Labels the caller may log swaps for, grouped by customer.

	Label-access users get every enabled label; branch staff only labels stored
	at their branch warehouse(s). Shape: ``{"can_record": True, "branches": [..],
	"customers": [{"customer", "customer_name", "labels": [{"name", "item",
	"item_name", "size", "storage_location", "swapped_qty_month"}]}]}``.
	"""
	warehouses = _user_branch_warehouses()
	filters: dict[str, Any] = {"enabled": 1}
	if warehouses is not None:
		if not warehouses:
			frappe.throw("Not permitted: you are not assigned to a branch.")
		filters["storage_location"] = ["in", sorted(warehouses)]

	rows = frappe.get_all(
		LABEL_DOCTYPE,
		filters=filters,
		fields=["name", "customer", "customer_name", "item", "size", "storage_location"],
		limit_page_length=0,
	)
	rows = rows or []

	item_codes = list({r.get("item") for r in rows if r.get("item")})
	item_names: dict[str, str] = {}
	if item_codes:
		for it in frappe.get_all(
			"Item", filters={"name": ["in", item_codes]}, fields=["name", "item_name"], limit_page_length=0
		) or []:
			item_names[it.get("name")] = it.get("item_name")

	_, month = label_stock.swap_month_summary([r.get("name") for r in rows])

	grouped: dict[str, dict[str, Any]] = {}
	for r in rows:
		cust = r.get("customer")
		group = grouped.setdefault(
			cust,
			{"customer": cust, "customer_name": r.get("customer_name") or cust, "labels": []},
		)
		group["labels"].append(
			{
				"name": r.get("name"),
				"item": r.get("item"),
				"item_name": item_names.get(r.get("item")) or r.get("item"),
				"size": r.get("size"),
				"storage_location": r.get("storage_location"),
				"swapped_qty_month": _int(month.get(r.get("name"))),
			}
		)
	customers = sorted(grouped.values(), key=lambda g: (str(g["customer_name"]).lower(), str(g["customer"])))
	for g in customers:
		g["labels"].sort(key=lambda x: str(x["item_name"] or "").lower())

	return {
		"can_record": True,
		"branches": sorted(warehouses) if warehouses is not None else [],
		"customers": customers,
	}


@frappe.whitelist()
def delete_label_swap(name):
	"""Undo a mistaken swap record (manager only). Nothing else is affected."""
	_ensure_manager()
	swap = _clean(name)
	if not swap or not frappe.db.exists(SWAP_DOCTYPE, swap):
		frappe.throw(f"Label swap {name!r} not found.")
	label = frappe.db.get_value(SWAP_DOCTYPE, swap, "customer_label")
	frappe.delete_doc(SWAP_DOCTYPE, swap, ignore_permissions=True)
	return {"name": swap, "label": label, "deleted": True}


@frappe.whitelist()
def run_alerts_now():
	"""Run the daily alert pass on demand (manager tooling / smoke test)."""
	_ensure_manager()
	return label_stock.run_label_stock_alerts()
