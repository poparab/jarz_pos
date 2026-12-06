"""Fixing the material a production batch is short of (Staff Assistant, Version 6).

Owner's rule: a short item that is made in-house (it has a default, active, submitted, non-phantom BOM:
the bases, mixes and cakes) is MANUFACTURED; anything else (labels, jars, lids, packaging, raw
materials) is ADDED BY A STOCK RECONCILIATION (counted wrong). Production is always recorded after the
jars were made, so a shortage is either an unrecorded base batch or a miscount.

``shortage_plan`` is what the draft and the confirm both compute (the client only ever sends a
``{item_code: method}`` choice, never a quantity); ``apply_fix`` posts it in this order:

0. sub-bases (a base's own raw that is itself made in-house) -> produce_now, 20 min before production;
1. the raw materials the missing bases themselves are short of -> stock count (10 min before production);
2. the missing bases -> ``produce_now`` 10 minutes before the production moment, into the shortage warehouse;
3. what is still short (only count-method items may be) -> stock count;
4. the caller then produces the real lines.

Every step is shortage-driven, so a retry recomputes and never makes a base twice. Nothing here edits
``api/production.py`` / ``api/manufacturing.py`` / ``production_planning``: they are called in-process.
"""

from __future__ import annotations

import importlib
import math
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import now_datetime

from jarz_pos.services import assistant_lang as lang_mod

BASE_LEAD_MINUTES = 10
METHODS = ("make", "count")
PLAN_BUDGET_SECONDS = 8.0  # the raw sub-plans are skipped once the plan took this long
NEEDS_MANAGER = "needs a manager"


def _production_api() -> Any:
	return importlib.import_module("jarz_pos.api.production")


def _manufacturing_api() -> Any:
	return importlib.import_module("jarz_pos.api.manufacturing")


def _planning() -> Any:
	return importlib.import_module("jarz_pos.services.production_planning")


def _roles(user: str | None) -> set[str]:
	try:
		return set(frappe.get_roles(user) if user else frappe.get_roles())
	except Exception:
		return set()


def gates(user: str | None = None) -> tuple[bool, bool]:
	"""``(can_make, can_count)`` for the user: PRODUCTION_EXECUTE makes, PRODUCTION_BACKDATE counts."""
	from jarz_pos.constants import ROLES

	roles = _roles(user)
	return bool(roles & set(ROLES.PRODUCTION_EXECUTE)), bool(roles & set(ROLES.PRODUCTION_BACKDATE))


def _ceil3(value: Any) -> float:
	try:
		return math.ceil(float(value or 0) * 1000 - 1e-6) / 1000
	except (TypeError, ValueError):
		return 0.0



def _log_error(title: str, message: str) -> None:
	"""``frappe.log_error`` can raise (v16): logging never breaks a fix."""
	try:
		frappe.log_error(title=title[:130], message=message[:1000])
	except Exception:
		pass


def _default_bom(item_code: str) -> dict[str, Any] | None:
	"""The item's default active submitted BOM unless it is phantom (a phantom is not "made in-house" stock)."""
	try:
		row = frappe.db.get_value(
			"BOM",
			{"item": item_code, "is_default": 1, "is_active": 1, "docstatus": 1},
			["name", "quantity", "process_loss_percentage"],
			as_dict=True,
		)
	except Exception:
		return None
	if not row or not row.get("name"):
		return None
	try:
		if row["name"] in _planning().resolve_phantom_boms([row["name"]]):
			return None
	except Exception:
		pass
	return row


def make_qty(missing: float, bom: dict[str, Any] | None) -> float:
	"""How much to put on the Work Order so that, after the BOM's process loss, ``missing`` is really produced."""
	try:
		loss = float((bom or {}).get("process_loss_percentage") or 0)
	except (TypeError, ValueError):
		loss = 0.0
	loss = min(max(loss, 0.0), 50.0)
	return _ceil3(missing / (1 - loss / 100)) if loss else _ceil3(missing)


def _fmt_time(value: Any) -> str:
	return value.strftime("%Y-%m-%d %H:%M:%S") if hasattr(value, "strftime") else str(value)


def produce_lines(lines: list[dict[str, Any]], posting: str | None) -> list[dict[str, Any]]:
	"""``produce_now`` shaped lines from ``{item_code, bom_name, qty|item_qty}`` rows that still need producing."""
	out = []
	for ln in lines or []:
		qty = float(ln.get("item_qty") if ln.get("item_qty") is not None else ln.get("qty") or 0)
		if ln.get("item_code") and ln.get("bom_name") and qty > 1e-9:
			out.append(
				{
					"item_code": ln["item_code"],
					"bom_name": ln["bom_name"],
					"item_qty": qty,
					"scheduled_at": posting or None,
				}
			)
	return out


#: stock coming IN after the production moment: receipts, bills that update stock, material receipts
LATER_RECEIPT_TYPES = ("Purchase Receipt", "Purchase Invoice", "Stock Entry")
LATER_RECEIPT_BUFFER_MINUTES = 5


def later_receipts(item_code: str, warehouse: str | None, after: datetime, until: datetime | None = None) -> list[dict[str, Any]]:
	"""Stock that came INTO ``item_code`` / ``warehouse`` after ``after`` (and up to ``until``, default now), oldest first.

	Stock Ledger Entries, not cancelled, from a submitted Purchase Receipt, a Purchase Invoice that updated stock,
	or a Stock Entry of purpose Material Receipt. A purchase RETURN (a negative row) takes its quantity back, so a
	bill that was returned and re-entered counts once. A failing lookup is no receipts.
	"""
	if not item_code or not warehouse:
		return []
	until = until or _site_now()
	try:
		rows = frappe.db.sql(
			"""select sle.voucher_type, sle.voucher_no, sle.actual_qty,
				timestamp(sle.posting_date, sle.posting_time) as at
			from `tabStock Ledger Entry` sle
			left join `tabStock Entry` se on sle.voucher_type = 'Stock Entry' and se.name = sle.voucher_no
			where sle.item_code = %(item)s and sle.warehouse = %(wh)s and sle.actual_qty != 0 and sle.is_cancelled = 0
				and sle.voucher_type in %(types)s
				and (sle.voucher_type != 'Stock Entry' or se.purpose = 'Material Receipt')
				and timestamp(sle.posting_date, sle.posting_time) > %(after)s
				and timestamp(sle.posting_date, sle.posting_time) <= %(until)s
			order by at asc""",
			{
				"item": item_code,
				"wh": warehouse,
				"types": LATER_RECEIPT_TYPES,
				"after": _fmt_time(after),
				"until": _fmt_time(until),
			},
			as_dict=True,
		)
		return [
			{
				"voucher_type": r["voucher_type"],
				"voucher_no": r["voucher_no"],
				"at": _fmt_time(r["at"]),
				"qty": float(r.get("actual_qty") or 0),
			}
			for r in rows or []
		]
	except Exception as exc:
		_log_error("assistant: later receipts lookup failed", str(exc))
		return []


def _site_now() -> datetime:
	"""The site's clock (Cairo), not the container's (UTC); the process clock only when the site's cannot be read."""
	try:
		return now_datetime()
	except Exception:
		return datetime.now()


def covering_receipt(missing: float, receipts: list[dict[str, Any]]) -> dict[str, Any] | None:
	"""``later_receipt`` when what came in later covers ``missing`` for good: the receipt from which the running total
	stays covered (a return that drops it back below moves the cover to the next receipt) + the final total."""
	total = 0.0
	cover: dict[str, Any] | None = None
	for r in receipts:
		total += float(r.get("qty") or 0)
		if total >= missing - 1e-6:
			cover = cover or r
		else:
			cover = None
	return {**cover, "covered": round(total, 3)} if cover else None


def _mark_later_receipts(rows: list[dict[str, Any]], production_at: datetime, plan: dict[str, Any]) -> None:
	"""A row that is short only because a later receipt is not counted yet is NOT a miscount: no stock count for it.

	Sets ``later_receipt`` on it, takes ``count`` out of what it allows, and records on the plan the earliest moment
	the batch would not be short (the latest covering receipt + ``LATER_RECEIPT_BUFFER_MINUTES``).
	"""
	latest: datetime | None = None
	for row in rows:
		if row.get("method") != "count" or "count" not in row.get("allowed", []):
			continue  # a base that is MADE is unaffected
		cover = covering_receipt(row["missing"], later_receipts(row["item_code"], row.get("warehouse"), production_at))
		if not cover:
			continue
		row["later_receipt"] = cover
		row["allowed"] = [m for m in row["allowed"] if m != "count"]
		row.pop("blocked", None)
		try:
			moment = datetime.fromisoformat(cover["at"]) + timedelta(minutes=LATER_RECEIPT_BUFFER_MINUTES)
		except ValueError:
			continue
		latest = moment if latest is None or moment > latest else latest
	if latest:
		plan["suggested_at"] = _fmt_time(latest)


def covered_rows(plan: dict[str, Any], choices: dict[str, Any] | None = None) -> list[dict[str, Any]]:
	"""Rows that would be fixed by a stock count although a later receipt covers them."""
	return [r for r in plan.get("items") or [] if r.get("later_receipt") and method_of(r, choices) == "count"]


def _row(
	short: dict[str, Any], missing: float, can_make: bool, can_count: bool, bom: dict[str, Any] | None
) -> dict[str, Any]:
	"""One plan row. Recommended: make when it can be made (and the user may), else count."""
	code = short.get("item_code")
	method = "make" if bom and (can_make or not can_count) else "count"
	row: dict[str, Any] = {
		"item_code": code,
		"item_name": short.get("item_name") or code,
		"uom": short.get("uom") or "",
		"warehouse": short.get("source_warehouse") or short.get("warehouse"),
		"required": float(short.get("required_qty") or 0),
		"available": float(short.get("available_qty") or 0),
		"missing": missing,
		"method": method,
		"allowed": ["make", "count"] if bom else ["count"],
		"bom_name": bom["name"] if bom else None,
		"batch_qty": (float(bom.get("quantity") or 0) or None) if bom else None,
		"make_qty": make_qty(missing, bom) if bom else None,
		"raw": [],
	}
	if method == "count" and not can_count:
		row["blocked"] = NEEDS_MANAGER
	if method == "make" and not can_make:
		row["blocked_make"] = NEEDS_MANAGER
	return row


def shortage_plan(
	lines: list[dict[str, Any]], posting_datetime: str | None, user: str | None = None, budget: bool = True
) -> dict[str, Any]:
	"""What the batch is short of and how each item would be fixed. Posts nothing.

	``lines`` are the lines that still need producing (``produce_lines`` shape). Returns
	``{"production_at", "base_at", "items", "can_count", "can_make"}``. ``budget`` (the draft's) skips the raw
	sub-plans once the plan took too long; the confirm never uses it (a skipped sub-plan would skip a step).
	A base's own raw shortage that is itself made in-house (a sub-base) is a ``make`` row too, one level down.
	"""
	started = time.monotonic()
	can_make, can_count = gates(user)
	plan: dict[str, Any] = {
		"production_at": None,
		"base_at": None,
		"items": [],
		"can_count": can_count,
		"can_make": can_make,
	}
	lines = produce_lines(lines, posting_datetime)
	if not lines:
		return plan
	planning = _planning()
	production_api = _production_api()
	company = planning._resolve_default_company()
	production_at = _manufacturing_api()._resolve_scheduled_datetime(posting_datetime)
	base_at = production_at - timedelta(minutes=BASE_LEAD_MINUTES)
	plan["production_at"], plan["base_at"] = _fmt_time(production_at), _fmt_time(base_at)

	for short in planning.build_basket_rollup(lines, company).get("shortages") or []:
		missing = _ceil3(short.get("missing_qty"))
		if missing <= 0 or short.get("reason") == "missing_source_warehouse":
			continue
		bom = _default_bom(short.get("item_code"))
		row = _row(short, missing, can_make, can_count, bom)
		if bom and (not budget or time.monotonic() - started < PLAN_BUDGET_SECONDS):
			try:
				sub = production_api._shortage_count_plan(
					[
						{
							"item_code": row["item_code"],
							"bom_name": bom["name"],
							"item_qty": row["make_qty"],
							"scheduled_at": plan["base_at"],
						}
					],
					plan["base_at"],
					company,
				)
				for r in sub.get("items") or []:
					sub_bom = _default_bom(r["item_code"])
					raw = _row({**r, "required_qty": r.get("required_qty"), "available_qty": r.get("available_qty")}, _ceil3(r["missing_qty"]), can_make, can_count, sub_bom)
					raw["raw"] = []
					if sub_bom:
						try:
							deeper = production_api._shortage_count_plan(
								_count_lines([raw], _sub_at(plan["base_at"])), _sub_at(plan["base_at"]), company
							)
							for d in deeper.get("items") or []:
								drow = _row(d, _ceil3(d["missing_qty"]), can_make, can_count, None)
								drow.pop("raw", None)
								raw["raw"].append(drow)
						except Exception as exc:
							_log_error("assistant: sub-base shortage sub-plan failed", str(exc))
					row["raw"].append(raw)
			except Exception as exc:
				_log_error("assistant: base shortage sub-plan failed", str(exc))
		plan["items"].append(row)
	_mark_later_receipts(plan["items"], production_at, plan)
	return plan


def _sub_at(base_at: str) -> str:
	return _fmt_time(datetime.fromisoformat(base_at) - timedelta(minutes=BASE_LEAD_MINUTES))


def method_of(item: dict[str, Any], choices: dict[str, Any] | None) -> str:
	"""The chosen method for an item: its recommended one unless the card chose another allowed one."""
	chosen = (choices or {}).get(item["item_code"])
	return chosen if chosen in item["allowed"] else item["method"]


def _error(message: str) -> Exception:
	from jarz_pos.services import assistant

	return assistant.DraftInvalid(message)


def _every_row(plan: dict[str, Any]):
	for item in plan["items"]:
		yield item
		yield from item.get("raw") or []


def validate_choices(plan: dict[str, Any], choices: dict[str, Any]) -> None:
	"""An explicit choice that the item does not allow is refused, never swapped for another method."""
	for row in _every_row(plan):
		chosen = choices.get(row["item_code"])
		if chosen is not None and chosen not in row["allowed"]:
			raise _error(_("{0} cannot be fixed by {1}").format(row["item_code"], chosen))


_LOCK_NAME = "jarz_assistant_shortage_fix"
_SAVEPOINT = "jarz_assistant_shortage_count"


_HELD = threading.local()


@contextmanager
def fix_lock():
	"""A named database lock: two requests must not both make the same base. No lock service = no lock.

	Re-entrant for the holder: the confirm takes it around ``apply_fix`` AND the jars it produces afterwards,
	``apply_fix`` then finds it held.
	"""
	if getattr(_HELD, "depth", 0) > 0:
		_HELD.depth += 1
		try:
			yield
		finally:
			_HELD.depth -= 1
		return
	got = True
	try:
		res = frappe.db.sql("select get_lock(%s, 0)", (_LOCK_NAME,))
		got = bool(res and res[0] and (res[0][0] if not isinstance(res[0], dict) else list(res[0].values())[0]))
	except Exception as exc:
		_log_error("assistant: shortage lock unavailable", str(exc))
		yield
		return
	if not got:
		raise _error(_("Another shortage fix is running. Wait a minute and try again"))
	_HELD.depth = 1
	try:
		yield
	finally:
		_HELD.depth = 0
		try:
			frappe.db.sql("select release_lock(%s)", (_LOCK_NAME,))
		except Exception:
			pass


_one_fix_at_a_time = fix_lock


def _count_atomic(fn: Any) -> Any:
	"""Run a stock-count call (one reconciliation per warehouse, committed at its end) all or none."""
	frappe.db.savepoint(_SAVEPOINT)
	try:
		return fn()
	except Exception:
		try:
			frappe.db.rollback(save_point=_SAVEPOINT)
		except Exception as exc:
			_log_error("assistant: shortage count rollback failed", str(exc))
		raise


def _refuse_covered(plan: dict[str, Any], choices: dict[str, Any] | None) -> None:
	"""Never count in what a later receipt already covers: that stock is counted twice. Nothing is posted."""
	for row in covered_rows(plan, choices):
		got = row["later_receipt"]
		raise _error(
			_("{0}: {1} came in at {2} ({3}), after the production time {4} - production was probably after that. "
			"Set the real time instead of adding stock by count").format(
				row.get("item_name") or row["item_code"],
				f"{float(got.get('covered') or got.get('qty') or 0):g} {row.get('uom') or ''}".strip(),
				got.get("at"),
				got.get("voucher_no"),
				plan.get("production_at"),
			)
		)


def _tag(exc: Exception) -> Exception:
	exc.shortage = True  # type: ignore[attr-defined]
	return exc


def apply_fix(
	lines: list[dict[str, Any]],
	posting_datetime: str | None,
	choices: dict[str, Any] | None,
	user: str | None = None,
) -> dict[str, Any]:
	"""Post the fix for the lines still to produce. Returns what was done (empty when nothing was short).

	A failure carries what was already posted on ``exc.fixes``; one that is a (still) shortage carries
	``exc.shortage = True`` so the caller can offer a fresh plan.
	"""
	fixes: dict[str, Any] = {"work_orders": [], "counted": [], "stock_reconciliations": []}
	try:
		return _apply_fix(lines, posting_datetime, choices, user, fixes)
	except Exception as exc:
		exc.fixes = fixes  # type: ignore[attr-defined]
		raise


def _produce(
	plan: dict[str, Any], rows: list[dict[str, Any]], at: str, fixes: dict[str, Any], what: str
) -> None:
	"""Make ``rows`` (plan rows chosen ``make``) at ``at`` into their shortage warehouse; stop on anything odd."""
	production_api, manufacturing = _production_api(), _manufacturing_api()
	later = production_api._later_stock_counts([(r["item_code"], r["warehouse"]) for r in rows], at, plan["production_at"])
	if later:
		first = later[0]
		raise _error(
			_("{0} was counted again at {1} ({2}) before the batch: making it now would be erased").format(
				first["item_code"], first.get("posted_at"), first.get("voucher_no")
			)
		)
	res = manufacturing.produce_now(
		lines=[
			{
				"item_code": r["item_code"],
				"bom_name": r["bom_name"],
				"item_qty": r["make_qty"],
				"scheduled_at": at,
				"fg_warehouse": r["warehouse"],  # the shortage warehouse, never the BOM / company default
			}
			for r in rows
		],
		strict_basket=1,
	)
	results = (res or {}).get("results") or []
	for r, out in zip(rows, results, strict=False):
		if out.get("ok"):
			fixes["work_orders"].append(
				{
					"item_code": r["item_code"],
					"item_name": r["item_name"],
					"qty": r["make_qty"],
					"uom": r["uom"],
					"work_order": out.get("work_order"),
				}
			)
	failed = [o for o in results if not o.get("ok")]
	if failed or len(results) < len(rows):
		raise RuntimeError(
			f"Making the missing {what} failed: " + "; ".join(str(o.get("error") or "no result") for o in failed or [{}])
		)
	for r, out in zip(rows, results, strict=True):
		if out.get("fg_warehouse") and out["fg_warehouse"] != r["warehouse"]:
			raise RuntimeError(
				f"{r['item_code']} was made into {out['fg_warehouse']}, not {r['warehouse']}; nothing more was posted"
			)
	frappe.db.commit()


def _count_lines(rows: list[dict[str, Any]], at: str) -> list[dict[str, Any]]:
	return [
		{"item_code": r["item_code"], "bom_name": r["bom_name"], "item_qty": r["make_qty"], "scheduled_at": at}
		for r in rows
	]


def _apply_fix(
	lines: list[dict[str, Any]],
	posting_datetime: str | None,
	choices: dict[str, Any] | None,
	user: str | None,
	fixes: dict[str, Any],
) -> dict[str, Any]:
	choices = choices if isinstance(choices, dict) else {}
	production_api = _production_api()
	with fix_lock():
		first = shortage_plan(lines, posting_datetime, user, budget=False)  # inside the lock: no stale plan
		if not first["items"]:
			return fixes
		validate_choices(first, choices)
		_refuse_covered(first, choices)
		can_make, can_count = first["can_make"], first["can_count"]
		posting = first["production_at"]  # one moment for every recompute below
		sub_at = _fmt_time(datetime.fromisoformat(first["base_at"]) - timedelta(minutes=BASE_LEAD_MINUTES))
		bases = [i for i in first["items"] if method_of(i, choices) == "make"]
		subs = [r for i in bases for r in i["raw"] if method_of(r, choices) == "make"]
		counts_first = [i for i in first["items"] if method_of(i, choices) == "count"] + [
			r for i in bases for r in i["raw"] if method_of(r, choices) == "count"
		]
		if (bases or subs) and not can_make:
			raise _error(_("You may not make the missing bases: ask a production manager"))
		if counts_first and not can_count:
			raise _error(_("Adding missing stock by count needs a manager"))

		def need_count() -> None:
			if not can_count:
				raise _error(_("Adding missing stock by count needs a manager"))

		# 0. a base's own raw that is itself made in-house (a sub-base): its raws by count, then the sub-base
		if subs:
			sub_with_raw = [r for r in subs if r.get("raw")]
			if sub_with_raw:
				need_count()
				res = _count_atomic(
					lambda: production_api.fix_shortage_by_count(
						_count_lines(sub_with_raw, sub_at), scheduled_at=sub_at, confirm_miscount=1
					)
				)
				_note_counts(fixes, res)
			_produce(first, subs, sub_at, fixes, "sub-bases")
		plan = shortage_plan(lines, posting, user, budget=False) if subs else first
		# 1+2. the bases (and any other make-method item that turns up): the raws they are short of by count
		# (count-allowed only), then the base; repeated for the residue a process loss leaves (at most 3 passes)
		for _pass in range(MAX_MAKE_PASSES):
			todo = [i for i in plan["items"] if method_of(i, choices) == "make"]
			if not todo:
				break
			if not can_make:
				raise _error(_("You may not make the missing bases: ask a production manager"))
			raws = [r for i in todo for r in i["raw"] if method_of(r, choices) == "count"]
			if raws:
				need_count()
				res = _count_atomic(
					lambda: production_api.fix_shortage_by_count(
						_count_lines(todo, plan["base_at"]), scheduled_at=plan["base_at"], confirm_miscount=1
					)
				)
				_note_counts(fixes, res)
			_produce(plan, todo, plan["base_at"], fixes, "bases")
			plan = shortage_plan(lines, posting, user, budget=False)
		left_made = [i for i in plan["items"] if method_of(i, choices) == "make"]
		if left_made:
			raise _tag(
				RuntimeError(
					"Still short after making the bases ("
					+ ", ".join(i["item_code"] for i in left_made)
					+ "); nothing more was posted"
				)
			)
		# 3. what is left is counted: the items chosen by count, and what the bases' own consumption of a shared
		# raw uncovered (the owner's rule: anything that is not made is added by a stock count)
		_refuse_covered(plan, choices)
		if plan["items"]:
			need_count()
			res = _count_atomic(
				lambda: production_api.fix_shortage_by_count(
					lines=produce_lines(lines, posting), scheduled_at=plan["production_at"], confirm_miscount=1
				)
			)
			_note_counts(fixes, res)
	return fixes


MAX_MAKE_PASSES = 3


def _note_counts(fixes: dict[str, Any], res: Any) -> None:
	for name in (res or {}).get("stock_reconciliations") or []:
		fixes["stock_reconciliations"].append(name)
	for r in (res or {}).get("items") or []:
		fixes["counted"].append(
			{
				"item_code": r.get("item_code"),
				"item_name": r.get("item_name") or r.get("item_code"),
				"qty": r.get("missing_qty"),
				"uom": r.get("uom") or "",
			}
		)


def _qty(value: Any) -> str:
	num = float(value or 0)
	return f"{num:g}" if abs(num) >= 0.001 else "0"


_UOM_AR = {"kg": "كيلو", "litre": "لتر", "nos": "حبة", "piece": "حبة", "gram": "جرام"}


def fix_message(fixes: dict[str, Any]) -> str:
	"""«اتعمل 2.77 كيلو بلوبيري ميكس (WO)، واتضاف بالجرد: ...»; empty when nothing was fixed."""
	en = lang_mod.is_en()
	uoms = {} if en else _UOM_AR
	made = [
		f"{_qty(w['qty'])} {uoms.get(str(w.get('uom')).casefold(), w.get('uom') or '')} {w.get('item_name')} ({w.get('work_order')})"
		for w in fixes.get("work_orders") or []
	]
	added = [
		f"{_qty(c['qty'])} {uoms.get(str(c.get('uom')).casefold(), c.get('uom') or '')} {c.get('item_name')}"
		for c in fixes.get("counted") or []
	]
	parts = []
	if en:
		if made:
			parts.append("Made " + ", ".join(made))
		if added:
			parts.append("added to the count: " + ", ".join(added) if parts else "Added to the count: " + ", ".join(added))
		return ", ".join(parts)
	if made:
		parts.append("اتعمل " + "، ".join(made))
	if added:
		parts.append("واتضاف بالجرد: " + "، ".join(added) if parts else "اتضاف بالجرد: " + "، ".join(added))
	return "، ".join(parts)


def draft_block(plan: dict[str, Any], enabled: bool) -> dict[str, Any] | None:
	"""The ``shortage_fix`` block of a draft / failed request, ``None`` when nothing is short."""
	if not plan or not plan.get("items"):
		return None
	return {
		"enabled": bool(enabled),
		"production_at": plan.get("production_at"),
		"base_at": plan.get("base_at"),
		"can_make": plan.get("can_make"),
		"can_count": plan.get("can_count"),
		"suggested_at": plan.get("suggested_at"),
		"items": plan["items"],
	}
