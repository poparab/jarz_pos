from __future__ import annotations

import math
from typing import Any, Optional

import frappe
from frappe import _
from frappe.utils import cint, getdate

from jarz_pos.constants import DEFAULT_UOM, ROLES
from jarz_pos.utils.posting_datetime import apply_stock_posting_datetime


def _ensure_transfer_access() -> None:
	"""Gate every stock-transfer endpoint on ``ROLES.STOCK_TRANSFER``.

	That set is ``ROLES.MANAGER`` plus the line-manager tier: moving stock
	between a branch and Finished Goods is floor-supervisor work, and gating it
	on ``ROLES.MANAGER`` alone left the line manager with the drawer entry
	hidden and a "Not permitted" on every call.  Cash Transfer and the Purchase
	Invoice keep the narrower ``ROLES.MANAGER`` set — they commit money.
	"""
	roles = set(frappe.get_roles())
	allowed = ROLES.STOCK_TRANSFER
	if not roles.intersection(allowed):
		frappe.throw(_("Not permitted: Managers only"), frappe.PermissionError)


def can_post_direct(user: str | None = None) -> bool:
	"""May ``user`` post a branch transfer at once, without the other side's confirmation?"""
	return bool(set(frappe.get_roles(user)) & ROLES.STOCK_TRANSFER_DIRECT)


def _get_default_fg_warehouse(company: str | None = None) -> str | None:
	"""The Finished Goods store: ``company``'s, else the default company's.

	Read off the **Company**, not Manufacturing Settings: v16's
	``set_company_wise_warehouses`` patch moved ``default_fg_warehouse`` there.
	The old raw ``tabSingles`` read only kept working because both servers
	still carry the stale v15 row; a site without it got ``None`` and the
	Finished Goods option silently vanished. Same read as ``_get_mfg_defaults``
	in ``api/manufacturing.py``. Best-effort: ``None`` just omits the option.
	"""
	try:
		company = (company or "").strip() or frappe.db.get_single_value("Global Defaults", "default_company")
		if not company:
			return None
		return frappe.db.get_value("Company", company, "default_fg_warehouse") or None
	except Exception:
		return None


def _append_transfer_warehouse_option(
	out: list[dict[str, Any]],
	*,
	name: str,
	warehouse: str | None,
) -> None:
	warehouse = (warehouse or "").strip()
	if not warehouse:
		return
	if any((row.get("warehouse") or "").strip() == warehouse for row in out):
		return
	company = frappe.db.get_value("Warehouse", warehouse, "company")
	out.append(
		{
			"name": name,
			"company": company,
			"warehouse": warehouse,
		}
	)


@frappe.whitelist()
def list_pos_profiles() -> list[dict[str, Any]]:
	"""Return stock transfer options backed by warehouses.

	The stock transfer screen is centered on POS branches, but some warehouse-only
	destinations such as Finished Goods must also be selectable.
	"""
	_ensure_transfer_access()
	rows = frappe.get_all(
		"POS Profile",
		filters={"disabled": 0},
		fields=["name", "company", "warehouse"],
		order_by="name asc",
	)
	# Normalize field names
	out: list[dict[str, Any]] = []
	for r in rows:
		out.append(
			{
				"name": r.get("name"),
				"company": r.get("company"),
				"warehouse": r.get("warehouse"),
			}
		)
	_append_transfer_warehouse_option(
		out,
		name=_("Finished Goods"),
		warehouse=_get_default_fg_warehouse(),
	)
	out.sort(key=lambda row: ((row.get("name") or "").lower(), (row.get("warehouse") or "").lower()))
	return out


@frappe.whitelist()
def list_item_groups(search: str | None = None, only_leaf: int = 1, limit: int = 200) -> list[dict[str, Any]]:
	_ensure_transfer_access()
	filters: dict[str, Any] = {}
	if int(only_leaf or 0):
		filters["is_group"] = 0
	or_filters: list[Any] = []
	if search:
		like = f"%{search}%"
		or_filters = [["Item Group", "name", "like", like]]
	fields = ["name", "parent_item_group", "is_group"]
	return frappe.get_all(
		"Item Group", filters=filters, or_filters=or_filters, fields=fields, order_by="name asc", limit=limit
	)


def _sum_bin_quantities(warehouse: str, item_codes: list[str]) -> dict[str, float]:
	if not item_codes:
		return {}
	placeholders = ",".join(["%s"] * len(item_codes))
	# nosemgrep: frappe-sql-format-injection -- only a generated %s placeholder list is interpolated; values are bound
	sql = f"""
        SELECT b.item_code, COALESCE(SUM(b.actual_qty), 0) AS qty
        FROM `tabBin` b
        WHERE b.warehouse = %s AND b.item_code IN ({placeholders})
        GROUP BY b.item_code
    """
	args = [warehouse] + item_codes
	rows = frappe.db.sql(sql, args, as_dict=True)  # type: ignore
	out: dict[str, float] = {}
	for r in rows:
		out[str(r.get("item_code"))] = float(r.get("qty") or 0)
	return out


def _sum_reserved_from_sinv(warehouse: str, item_codes: list[str]) -> dict[str, float]:
	"""Approximate 'reserved' from submitted Sales Invoices not yet delivered.

	We treat reserved as (qty - delivered_qty) for Sales Invoice Items where:
	  - parent docstatus=1 and is_return=0
	  - update_stock=0 (stock not affected yet)
	  - sii.warehouse = target warehouse
	"""
	if not item_codes:
		return {}
	placeholders = ",".join(["%s"] * len(item_codes))
	# nosemgrep: frappe-sql-format-injection -- only a generated %s placeholder list is interpolated; values are bound
	sql = f"""
        SELECT sii.item_code, COALESCE(SUM(sii.qty - COALESCE(sii.delivered_qty, 0)), 0) AS reserved
        FROM `tabSales Invoice Item` sii
        INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
        WHERE si.docstatus = 1
          AND COALESCE(si.is_return, 0) = 0
          AND COALESCE(si.update_stock, 0) = 0
          AND sii.warehouse = %s
          AND sii.item_code IN ({placeholders})
          AND COALESCE(sii.qty, 0) > COALESCE(sii.delivered_qty, 0)
        GROUP BY sii.item_code
    """
	args = [warehouse] + item_codes
	rows = frappe.db.sql(sql, args, as_dict=True)  # type: ignore
	out: dict[str, float] = {}
	for r in rows:
		out[str(r.get("item_code"))] = float(r.get("reserved") or 0)
	return out


@frappe.whitelist()
def search_items_with_stock(
	source_warehouse: str,
	target_warehouse: str,
	search: str | None = None,
	item_group: str | None = None,
	limit: int = 200,
) -> list[dict[str, Any]]:
	_ensure_transfer_access()
	if not source_warehouse or not target_warehouse:
		frappe.throw(_("Both source_warehouse and target_warehouse are required"))
	if source_warehouse == target_warehouse:
		frappe.throw(_("Source and Target warehouses must be different"))

	filters: dict[str, Any] = {
		"disabled": 0,
		"has_variants": 0,
	}
	or_filters: list[Any] = []
	if item_group:
		filters["item_group"] = item_group
	if search:
		like = f"%{search}%"
		or_filters = [["Item", "name", "like", like], ["Item", "item_name", "like", like]]
	# Select fields dynamically to tolerate installations without POS extension field
	fields = ["name as item_code", "item_name", "item_group", "stock_uom"]
	try:
		if frappe.db.has_column("Item", "include_item_in_pos"):
			fields.append("include_item_in_pos")
	except Exception:
		# If introspection fails, proceed without the optional column
		pass
	items = frappe.get_all(
		"Item", filters=filters, or_filters=or_filters, fields=fields, limit=limit, order_by="modified desc"
	)
	codes = [it["item_code"] for it in items]

	src_qty = _sum_bin_quantities(source_warehouse, codes)
	dst_qty = _sum_bin_quantities(target_warehouse, codes)
	reserved_src = _sum_reserved_from_sinv(source_warehouse, [c for c in codes])
	reserved_dst = _sum_reserved_from_sinv(target_warehouse, [c for c in codes])

	out: list[dict[str, Any]] = []
	for it in items:
		code = it["item_code"]
		out.append(
			{
				"item_code": code,
				"item_name": it.get("item_name") or code,
				"item_group": it.get("item_group"),
				"stock_uom": it.get("stock_uom") or DEFAULT_UOM,
				"qty_source": float(src_qty.get(code, 0)),
				"qty_target": float(dst_qty.get(code, 0)),
				"reserved_source": float(reserved_src.get(code, 0)),
				"reserved_target": float(reserved_dst.get(code, 0)),
				# include_item_in_pos may not exist in some setups
				"pos_item": int((it.get("include_item_in_pos") if isinstance(it, dict) else None) or 0),
			}
		)
	return out


def _clean_transfer_lines(lines: Any) -> list[dict[str, Any]]:
	"""Validate ``lines`` (list[{item_code, qty}]) the way :func:`submit_transfer` always has.

	Every line must name an item and carry a positive, finite qty; anything
	else refuses the whole request rather than silently dropping a line.
	"""
	out: list[dict[str, Any]] = []
	for ln in lines or []:
		if not isinstance(ln, dict):
			frappe.throw(_("Each line must be an object"))
		item_code = ln.get("item_code") or ln.get("item")
		qty = float(ln.get("qty") or 0)
		if not item_code or not math.isfinite(qty) or qty <= 0:
			frappe.throw(_("Invalid item or qty in lines"))
		out.append({"item_code": str(item_code).strip(), "qty": qty})
	return out


def _build_material_transfer(
	source_warehouse: str,
	target_warehouse: str,
	lines: list[dict[str, Any]],
	posting_date: str | None = None,
	remarks: str | None = None,
) -> Any:
	"""An unsaved Material Transfer Stock Entry ``source -> target`` for ``lines``.

	Shared by :func:`submit_transfer` and the stock-handover confirmation
	(``jarz_pos.services.stock_handover``), so both post exactly the same
	shape: one line per item, ``uom`` = the item's stock UOM.
	"""
	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = "Material Transfer"
	# ``posting_date`` may carry a time ("YYYY-MM-DD HH:MM:SS"). Date-only is
	# the legacy shape and still leaves ``posting_time`` untouched.
	apply_stock_posting_datetime(se, posting_date)
	if remarks:
		se.remarks = remarks

	for ln in _clean_transfer_lines(lines):
		item_code = ln["item_code"]
		stock_uom = frappe.db.get_value("Item", item_code, "stock_uom") or DEFAULT_UOM
		se.append(
			"items",
			{
				"item_code": item_code,
				"uom": stock_uom,
				"qty": ln["qty"],
				"s_warehouse": source_warehouse,
				"t_warehouse": target_warehouse,
			},
		)
	return se


def _insert_and_submit_stock_entry(se: Any) -> Any:
	"""Insert and submit ``se`` without Desk permission checks; the callers gate."""
	se.flags.ignore_permissions = True
	se.insert()
	se.flags.ignore_permissions = True
	se.submit()
	return se


# How long an identical transfer by the same user is treated as a repeat tap.
# On 2026-10-27, while production was throttled, one direct Finished Goods ->
# Nasr City transfer (8 lines, 5,697.96 EGP) was posted twice 16 s apart.
DUPLICATE_TRANSFER_WINDOW = 120


def _transfer_claim_key(source_warehouse: str, target_warehouse: str, lines: list[dict[str, Any]]) -> str:
	import hashlib
	import json

	lines_key = sorted([ln["item_code"], round(float(ln["qty"]), 6)] for ln in lines)
	raw = json.dumps([str(frappe.session.user), source_warehouse, target_warehouse, lines_key])
	return frappe.cache.make_key("jarz_pos:transfer_claim:" + hashlib.sha256(raw.encode()).hexdigest())


def _claim_transfer(source_warehouse: str, target_warehouse: str, lines: list[dict[str, Any]]) -> str | None:
	"""Atomically claim this exact transfer for ``DUPLICATE_TRANSFER_WINDOW`` seconds.

	Refuses when the same user sent the same warehouses and lines within the
	window, naming what the first request posted. A Redis ``SET NX`` rather
	than a DB check: a request's plain reads answer from its own snapshot, so
	two requests in flight at once would each miss the other. Returns the key
	to record the result under, or ``None`` when Redis is unreachable (fails
	open: a broken cache must not stop stock moving).
	"""
	try:
		key = _transfer_claim_key(source_warehouse, target_warehouse, lines)
		if frappe.cache.set(key, "in progress", nx=True, ex=DUPLICATE_TRANSFER_WINDOW):
			return key
		previous = frappe.cache.get(key)
	except Exception:
		frappe.log_error(title="submit_transfer: duplicate claim unavailable", message=frappe.get_traceback())
		return None
	if isinstance(previous, bytes):
		previous = previous.decode()
	frappe.throw(
		_(
			"This exact transfer was already sent in the last {0} seconds ({1}). "
			"Check the transfer history; send it again after that only if it really is a second transfer."
		).format(DUPLICATE_TRANSFER_WINDOW, previous or _("in progress")),
		title=_("Transfer already sent"),
	)


def _record_transfer_claim(key: str | None, result: str | None) -> None:
	if not key:
		return
	try:
		if result:
			frappe.cache.set(key, result, xx=True, keepttl=True)
		else:
			frappe.cache.delete(key)
	except Exception:
		pass


_CARTON_PLAN_MAX_CHARS = 20000


def _clean_carton_plan(plan: Any) -> str | None:
	"""Compact JSON of a valid carton plan dict, else None (never fails the transfer)."""
	import json

	try:
		if isinstance(plan, str):
			plan = json.loads(plan) if plan.strip() else None
		if not isinstance(plan, dict) or not plan:
			return None
		out = json.dumps(plan, separators=(",", ":"), ensure_ascii=False)
	except Exception:
		return None
	return out if len(out) <= _CARTON_PLAN_MAX_CHARS else None


def _is_deadlock(exc: BaseException) -> bool:
	"""True for an InnoDB deadlock, however Frappe surfaced it."""
	try:
		if isinstance(exc, frappe.QueryDeadlockError):
			return True
	except Exception:
		pass
	try:
		return frappe.db.is_deadlocked(exc) is True
	except Exception:
		return False


@frappe.whitelist(methods=["POST"])
def submit_transfer(
	source_warehouse: str,
	target_warehouse: str,
	lines: Any,
	posting_date: str | None = None,
	direct: Any = 0,
	carton_plan: Any = None,
	check_duplicates: Any = 0,
) -> dict[str, Any]:
	"""Create a Stock Entry (Material Transfer) between warehouses for given items.

	lines: list[{item_code, qty}]

	When the source OR the target is a branch warehouse (one an enabled POS
	Profile sells from), nothing is posted yet: a pending Jarz Stock Handover is
	created instead, declared by the source side, and the Stock Entry is posted
	only when the other side confirms it (``api.stock_handover.respond``). The
	reply is then ``{"ok": True, "stock_entry": None, "handover": <name>,
	"pending": True}``. ``posting_date`` does not apply to that path: a
	confirmed handover always posts at the moment of confirmation.

	``direct=1`` skips that confirmation for a holder of
	``ROLES.STOCK_TRANSFER_DIRECT``: the branch transfer posts at once, like a
	non-branch one, and the reply carries ``"direct": True``. Anyone else asking
	for it is refused rather than silently sent down the handover path.

	Transfers touching no branch keep posting immediately, unchanged.

	``check_duplicates=1`` on any branch transfer, direct or the normal pending-handover path (factory to
	branch included), first looks for a pending handover or a recent Stock Entry on the same route with
	overlapping items; if any, nothing is posted, claimed or created and the reply is
	``{"ok": False, "needs_confirmation": True, "possible_duplicates": [...]}``. The client re-sends with
	``check_duplicates=0`` to go ahead anyway. Old clients never send it.

	``carton_plan`` (JSON string or dict, optional) is the factory's carton packing
	plan; it is stored on the pending handover only and silently dropped when it
	is malformed or over ``_CARTON_PLAN_MAX_CHARS``.
	"""
	_ensure_transfer_access()
	direct = bool(cint(direct))
	try:
		if isinstance(lines, str):
			import json

			lines = json.loads(lines)
	except Exception:
		frappe.throw(_("Invalid JSON for lines"))
	if not isinstance(lines, list) or not lines:
		frappe.throw(_("lines must be a non-empty list"))

	if not source_warehouse or not target_warehouse:
		frappe.throw(_("Both source_warehouse and target_warehouse are required"))
	if source_warehouse == target_warehouse:
		frappe.throw(_("Source and Target warehouses must be different"))

	cleaned = _clean_transfer_lines(lines)

	# Imported here, not at module level: the service imports this module.
	from jarz_pos.services import stock_handover as handover_service

	remarks = None
	branch = handover_service.touches_branch(source_warehouse, target_warehouse)
	if branch and direct and not can_post_direct():
		frappe.throw(
			_("Not permitted: only a JARZ Manager can post a branch transfer without confirmation."),
			frappe.PermissionError,
		)

	# The factory never sends what it does not have: on this site ERPNext allows
	# negative stock, so an over-send posts and leaves the factory Bin negative.
	if branch:
		try:
			shortage = handover_service.factory_send_shortage(source_warehouse, target_warehouse, cleaned)
		except Exception as exc:
			if not _is_deadlock(exc):
				raise
			# MariaDB already rolled this request back; nothing was recorded.
			frappe.throw(
				_("Another transfer from the factory was being saved at the same moment. Nothing was sent: try again.")
			)
		if shortage:
			frappe.throw(shortage)

	# Both paths: a direct post and a pending handover (the normal path, which
	# is where factory sends and two staff sending the same jars collide).
	if branch and cint(check_duplicates):
		dups = handover_service.find_possible_duplicates(
			source_warehouse, target_warehouse, [ln["item_code"] for ln in cleaned]
		)
		if dups:
			return {"ok": False, "needs_confirmation": True, "possible_duplicates": dups}

	# A repeat tap while the server is slow must not move the stock twice
	# (or open a second pending handover for the same goods).
	claim = _claim_transfer(source_warehouse, target_warehouse, cleaned)
	try:
		if branch and not direct:
			plan_json = _clean_carton_plan(carton_plan)
			if plan_json:
				handover = handover_service.create_manager_handover(
					source_warehouse, target_warehouse, cleaned, carton_plan=plan_json
				)
			else:
				handover = handover_service.create_manager_handover(source_warehouse, target_warehouse, cleaned)
			_record_transfer_claim(claim, handover)
			return {"ok": True, "stock_entry": None, "handover": handover, "pending": True}
		if branch:
			remarks = _("Direct transfer by {0}, posted without the other side's confirmation.").format(
				frappe.session.user
			)

		se = _build_material_transfer(source_warehouse, target_warehouse, cleaned, posting_date, remarks)
		_insert_and_submit_stock_entry(se)
		frappe.db.commit()
	except Exception:
		_record_transfer_claim(claim, None)
		raise
	_record_transfer_claim(claim, se.name)

	out: dict[str, Any] = {"ok": True, "stock_entry": se.name}
	if remarks:
		out["direct"] = True
	return out


@frappe.whitelist()
def list_transfers(
	limit: Any = 30,
	page: Any = 0,
	source_warehouse: str | None = None,
	target_warehouse: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	search: str | None = None,
) -> dict[str, Any]:
	"""Return submitted Material Transfer stock entries — the history view.

	The screen that calls :func:`submit_transfer` had no way to show what it
	had already moved, so a repeated transfer was indistinguishable from a
	first one.  Filters are optional and combine with AND; ``search`` matches
	the Stock Entry name or any item code / item name on it.

	Warehouse filters read the *child* rows rather than the parent, because a
	Stock Entry carries its warehouses per line, not in the header.
	"""
	_ensure_transfer_access()
	limit = max(1, min(cint(limit) or 30, 200))
	start = max(0, cint(page)) * limit

	filters: dict[str, Any] = {
		"docstatus": 1,
		"stock_entry_type": "Material Transfer",
	}
	if from_date and to_date:
		filters["posting_date"] = ["between", [getdate(from_date), getdate(to_date)]]
	elif from_date:
		filters["posting_date"] = [">=", getdate(from_date)]
	elif to_date:
		filters["posting_date"] = ["<=", getdate(to_date)]

	# Narrowing by warehouse or free text means asking the child table which
	# parents qualify first. `None` = "no restriction", which is not the same
	# as an empty set ("nothing matches") — collapsing the two would silently
	# return the unfiltered list.
	allowed_parents: set[str] | None = None

	def _restrict(names: set[str]) -> None:
		nonlocal allowed_parents
		allowed_parents = names if allowed_parents is None else (allowed_parents & names)

	child_filters: dict[str, Any] = {}
	if source_warehouse:
		child_filters["s_warehouse"] = source_warehouse
	if target_warehouse:
		child_filters["t_warehouse"] = target_warehouse
	if child_filters:
		_restrict(
			{
				row["parent"]
				for row in frappe.get_all(
					"Stock Entry Detail",
					filters=child_filters,
					fields=["parent"],
					limit_page_length=0,
				)
			}
		)

	search = (search or "").strip()
	if search:
		like = f"%{search}%"
		by_name = {
			row["name"]
			for row in frappe.get_all(
				"Stock Entry",
				filters={**filters, "name": ["like", like]},
				fields=["name"],
				limit_page_length=0,
			)
		}
		by_item = {
			row["parent"]
			for row in frappe.get_all(
				"Stock Entry Detail",
				or_filters=[
					["item_code", "like", like],
					["item_name", "like", like],
				],
				fields=["parent"],
				limit_page_length=0,
			)
		}
		_restrict(by_name | by_item)

	if allowed_parents is not None:
		if not allowed_parents:
			return {"transfers": [], "total": 0}
		filters["name"] = ["in", sorted(allowed_parents)]

	total = frappe.db.count("Stock Entry", filters=filters)
	entries = frappe.get_all(
		"Stock Entry",
		filters=filters,
		fields=[
			"name",
			"posting_date",
			"posting_time",
			"total_outgoing_value",
			"owner",
			"creation",
			"remarks",
		],
		order_by="posting_date desc, posting_time desc, creation desc",
		limit_page_length=limit,
		limit_start=start,
	)

	# One query for every line on the page rather than one per entry.
	names = [e["name"] for e in entries]
	lines_by_parent: dict[str, list[dict[str, Any]]] = {name: [] for name in names}
	if names:
		for row in frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ["in", names]},
			fields=[
				"parent",
				"item_code",
				"item_name",
				"qty",
				"uom",
				"s_warehouse",
				"t_warehouse",
				"basic_rate",
				"amount",
			],
			order_by="parent asc, idx asc",
			limit_page_length=0,
		):
			lines_by_parent.setdefault(row["parent"], []).append(row)

	owners = {e["owner"] for e in entries if e.get("owner")}
	full_names = (
		{
			row["name"]: row.get("full_name") or row["name"]
			for row in frappe.get_all(
				"User", filters={"name": ["in", list(owners)]}, fields=["name", "full_name"]
			)
		}
		if owners
		else {}
	)

	out: list[dict[str, Any]] = []
	for entry in entries:
		lines = lines_by_parent.get(entry["name"], [])
		# The header has no warehouses, so the pair shown on the card is
		# derived from the lines. A transfer built by this app is always one
		# pair; a hand-made entry may not be, hence the distinct sets.
		sources = sorted({(ln.get("s_warehouse") or "") for ln in lines} - {""})
		targets = sorted({(ln.get("t_warehouse") or "") for ln in lines} - {""})
		out.append(
			{
				**entry,
				"owner_name": full_names.get(entry.get("owner"), entry.get("owner")),
				"source_warehouse": sources[0] if len(sources) == 1 else None,
				"target_warehouse": targets[0] if len(targets) == 1 else None,
				"source_warehouses": sources,
				"target_warehouses": targets,
				"total_qty": sum(float(ln.get("qty") or 0) for ln in lines),
				"items": lines,
			}
		)

	return {"transfers": out, "total": total}
