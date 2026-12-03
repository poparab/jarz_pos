"""Jarz Staff Assistant: read-only "Ask Anything" engine and the morning briefing.

``answer()`` lets Claude look things up with a small set of READ-ONLY tools (find items, recipes,
stock, sales, cash, supplier balances, production, prices) and do its arithmetic with a safe
calculator, then returns an answer, a spoken line, the key figures and a "how I worked it out"
list. Nothing here ever writes.

Every tool re-checks its own gate (the gate of the screen/endpoint that owns that data) and a tool
the user may not use returns ``{"error": "not allowed"}``; the model is only offered the tools the
user may use, but it is never trusted to stay within them.

``briefing()`` is deterministic (no model): each section appears only when the user may see it, and
every slow source is wrapped in try/except with a time budget.

``jarz_pos.services.assistant`` is imported lazily inside functions (another worker edits it) and
its helpers are reused, not copied.
"""

from __future__ import annotations

import ast
import json
import math
import re
import time
from contextlib import contextmanager
from fractions import Fraction
from typing import Any

import frappe

MAX_ROUNDS = 8
CALL_TIMEOUT_SECONDS = 45.0
MAX_CALLS_PER_ROUND = 6
MAX_INPUT_TOKENS = 120_000
WALL_CLOCK_SECONDS = 75.0
MAX_TOKENS = 6000
TOOL_RESULT_CHARS = 6000
MAX_QUESTION_CHARS = 2000
MAX_SUMMARY_TOOLS = 24
MAX_ROWS = 14
MAX_RECIPE_DEPTH = 5
MAX_EXPR_CHARS = 300
BRIEFING_BUDGET_SECONDS = 25.0
SLOW_SOURCE_SECONDS = 10.0
DEFAULT_MODEL = "claude-sonnet-5-5"
ALIAS_DOCTYPE = "Jarz Assistant Alias"

TOOL_NAMES = (
	"find_items",
	"get_recipe",
	"get_stock",
	"get_sales",
	"get_branch_cash",
	"get_supplier_balance",
	"get_production",
	"get_item_price",
	"calculate",
)

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

QUEUE_LABELS_AR = {
	"expenses": "مصروفات",
	"employee_advances": "سلف موظفين",
	"item_requests": "طلبات أصناف",
	"payment_receipts": "إيصالات انستاباي",
	"custom_shipping": "شحن مخصوص",
	"tasks_assigned": "مهام عليك",
	"tasks_review": "مهام للمراجعة",
	"credit_collections": "تحصيلات آجلة",
	"branch_counts": "جرد فروع",
}

SYSTEM_PROMPT = """\
You are the read-only question-answering brain of the Jarz staff assistant (Jarz makes jars of desserts: \
tiramisu, cheesecake-style jars, in Small / Medium / Large sizes, and sells them from branches).
You answer questions about the business by LOOKING THINGS UP with the tools. You never write or change anything.

Rules:
- Answer in the user's language and dialect (Egyptian Arabic by default), short and direct. Write numbers with Western digits (0-9).
- ALWAYS use the `calculate` tool for any arithmetic (multiplying, dividing, rounding up a count). Never do sums in your head.
- Never invent a number. Every figure in the answer must come from a tool result or from `calculate`. When data is missing or a tool says not allowed, say so plainly.
- Item names in the system are mostly English (for example "Tiramisu Medium"). The user may write Arabic or slang: call `find_items` with the English word(s) as well as the Arabic. Arabic aliases are matched too.
- Jar sizes: "صغير"=Small, "وسط"/"ميديم"=Medium, "كبير"/"لارج"=Large. If the user did not say the jar size, assume Medium, SAY that you assumed it, and give the other sizes in the rows when it is cheap.
- A recipe quantity is per ONE finished unit in the item's stock unit; `get_recipe` scales it to the quantity you ask for and already converts units. When the user wants to swap one ingredient between two products, get both recipes, work out how much of that ingredient the target needs, and how many units of the other product that is (round UP to whole units, and mention the unit count just below that falls short).
- "How many X can we make" = stock on hand of the limiting ingredient divided by the ingredient per unit (round DOWN); use get_stock and get_recipe.
- Some tools may be missing for this user (for example recipes); then say you cannot look that up for them. Call tools in parallel when they are independent (at most 6 per round). Stop calling tools as soon as you can answer.
- Your FINAL message must be ONLY one JSON object, no markdown fences, with exactly these keys:
  {"answer": "<the answer, a few short lines, show the working briefly>", "say": "<one or two short spoken sentences>", "rows": [{"label": "<short>", "value": "<figure with unit>"}]}
  `rows` are the key figures only (at most 10). `say` has no lists and no symbols.
"""

# ── small helpers ───────────────────────────────────────────────────────


def _now() -> float:
	return time.monotonic()


def _digits(text: Any) -> str:
	return str(text if text is not None else "").translate(_DIGITS)


def _num(value: Any) -> float:
	try:
		return float(value or 0)
	except (TypeError, ValueError):
		return 0.0


def _fmt(value: Any, places: int = 2) -> str:
	"""``12,345.5`` style: thousands separators, up to ``places`` decimals, no trailing zeros."""
	number = round(_num(value), places)
	if number == int(number):
		return f"{int(number):,}"
	return f"{number:,.{places}f}".rstrip("0").rstrip(".")


def _clean_json(value: Any) -> Any:
	"""Make a tool result JSON-safe (dates, Decimals, Fractions)."""
	if isinstance(value, dict):
		return {str(k): _clean_json(v) for k, v in value.items()}
	if isinstance(value, (list, tuple, set)):
		return [_clean_json(v) for v in value]
	if value is None or isinstance(value, (str, bool, int)):
		return value
	if isinstance(value, float):
		return round(value, 6) if math.isfinite(value) else None
	if isinstance(value, Fraction):
		return round(float(value), 6)
	try:
		return float(value) if value.__class__.__name__ == "Decimal" else str(value)
	except Exception:
		return str(value)


def _trim(value: Any, per_list: int) -> Any:
	if isinstance(value, dict):
		return {k: _trim(v, per_list) for k, v in value.items()}
	if isinstance(value, list):
		kept = [_trim(v, per_list) for v in value[:per_list]]
		if len(value) > per_list:
			kept.append({"note": f"{len(value) - per_list} more not shown"})
		return kept
	return value


def cap_result(result: Any, limit: int = TOOL_RESULT_CHARS) -> str:
	"""JSON text of a tool result, never longer than ``limit`` characters.

	Long lists are shortened first (so the text stays valid JSON); only if that is not enough the
	text is cut and wrapped.
	"""
	data = _clean_json(result)
	text = json.dumps(data, ensure_ascii=False, default=str)
	if len(text) <= limit:
		return text
	per_list = 40
	while per_list >= 2:
		text = json.dumps(_trim(data, per_list), ensure_ascii=False, default=str)
		if len(text) <= limit:
			return text
		per_list //= 2
	return json.dumps({"truncated": True, "text": text[: max(limit - 60, 100)]}, ensure_ascii=False)


def _like(query: str) -> str:
	return "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _words(text: Any) -> list[str]:
	out = re.split(r"\s+", re.sub(r"[ً-ٰٟـ]", "", _digits(text)).strip().lower())
	return [w for w in out if w][:6]


def _log(what: str, exc: Exception) -> None:
	try:
		frappe.log_error(title=f"assistant ask: {what}", message=f"{type(exc).__name__}: {exc}"[:500])
	except Exception:
		pass


def _assistant() -> Any:
	"""The assistant service module, or None when it cannot be imported (tests, mid-edit)."""
	try:
		from jarz_pos.services import assistant

		return assistant
	except Exception:
		return None


def _assistant_fn(name: str) -> Any:
	module = _assistant()
	fn = getattr(module, name, None) if module is not None else None
	if not callable(fn):
		raise RuntimeError(f"assistant.{name} is not available")
	return fn


@contextmanager
def _as_user(user: str):
	"""Run as ``user`` (the gates read the session), then put the previous user back."""
	previous = getattr(frappe.session, "user", None)
	switched = bool(user) and previous != user
	if switched:
		frappe.set_user(user)
	try:
		yield
	finally:
		if switched and previous:
			frappe.set_user(previous)


# ── gates ───────────────────────────────────────────────────────────────


class Access:
	"""What one user may read. Each property mirrors the gate of the data it protects."""

	def __init__(self, user: str, roles: set[str] | None = None):
		self.user = user
		self.roles = set(roles) if roles is not None else set(frappe.get_roles(user))
		self._stock: bool | None = None
		self._sides: list[str] | None = None

	def _has(self, *role_sets: Any) -> bool:
		allowed: set[str] = set()
		for s in role_sets:
			allowed |= set(s)
		return bool(self.roles & allowed)

	@property
	def sales(self) -> bool:
		"""business_topics: the sales question needs the line-manager tier."""
		from jarz_pos.constants import ROLES

		return self._has(ROLES.LINE_MANAGER_TIER)

	@property
	def cash(self) -> bool:
		"""manager.get_manager_dashboard_summary: admin or line-manager tier."""
		from jarz_pos.constants import ROLES

		return self._has(ROLES.ADMIN, ROLES.LINE_MANAGER_TIER)

	@property
	def owed(self) -> bool:
		"""Supplier balances: purchase roles (create/pay purchase invoice)."""
		from jarz_pos.constants import ROLES

		return self._has(ROLES.PURCHASE)

	@property
	def production(self) -> bool:
		"""Read access to the production board."""
		from jarz_pos.constants import ROLES

		return self._has(ROLES.PRODUCTION_VIEW)

	@property
	def all_branches(self) -> bool:
		from jarz_pos.constants import ROLES

		return bool(self.roles & {ROLES.JARZ_MANAGER, ROLES.SYSTEM_MANAGER, ROLES.ADMINISTRATOR})

	@property
	def monthly(self) -> bool:
		"""recurring_expenses._ensure_manager (the monthly payment kind)."""
		from jarz_pos.constants import ROLES

		return bool(
			self.roles & {ROLES.JARZ_MANAGER, ROLES.ADMINISTRATOR, ROLES.SYSTEM_MANAGER, "Accounts Manager"}
		)

	@property
	def stock(self) -> bool:
		"""``stock_question``: any of the seven original assistant kinds is allowed.

		Same union ``assistant.compute_kinds`` builds: purchase, expense (a JARZ Manager or anyone with a
		POS profile), production, inventory count, item requests, supplier payment, stock transfer.
		"""
		if self._stock is None:
			from jarz_pos.constants import ROLES

			ok = self._has(
				ROLES.PURCHASE,
				ROLES.PRODUCTION_EXECUTE,
				ROLES.STOCK,
				ROLES.PURCHASE_REQUEST,
				{ROLES.JARZ_MANAGER},
			)
			if not ok:
				ok = bool(_profile_names()) or bool(self.side_warehouses())
			self._stock = ok
		return self._stock

	def side_warehouses(self) -> list[str]:
		"""Warehouses of the stock handover sides the user may send from / to (the factory is one)."""
		if self._sides is None:
			sides: list[str] = []
			try:
				got = _assistant_fn("transfer_sides")()
				for side in [*(got.get("from") or []), *(got.get("to") or [])]:
					if side.get("warehouse"):
						sides.append(side["warehouse"])
			except Exception:
				sides = []
			self._sides = list(dict.fromkeys(sides))
		return self._sides

	def profiles(self) -> dict[str, str]:
		"""``{pos_profile: warehouse}`` the user may act in."""
		try:
			return dict(_assistant_fn("user_profiles")(self.roles) or {})
		except Exception as exc:
			_log("profiles", exc)
			return {}

	def stock_scope(self) -> list[str] | None:
		"""Warehouses the user may read stock from; ``None`` = every warehouse (managers)."""
		if self.all_branches:
			return None
		return list(dict.fromkeys([*self.profiles().values(), *self.side_warehouses()]))

	def allows(self, tool: str) -> bool:
		if tool == "calculate":
			return True
		if tool in ("find_items", "get_stock"):
			return self.stock
		if tool == "get_recipe":
			# Mirrors recipe_book.get_recipe: _ensure_production_view_access (PRODUCTION_VIEW).
			return self.production
		if tool == "get_item_price":
			return self.stock or self.sales
		if tool == "get_sales":
			return self.sales
		if tool == "get_branch_cash":
			return self.cash
		if tool == "get_supplier_balance":
			return self.owed
		if tool == "get_production":
			return self.production
		return False


def _profile_names() -> list[str]:
	try:
		from jarz_pos.api import expenses

		return list(expenses._current_user_pos_profile_names() or [])
	except Exception:
		return []


def available_tools(user: str) -> list[str]:
	"""Names of the tools ``user`` may use (for bootstrap and tests)."""
	with _as_user(user):
		access = Access(user)
		return [name for name in TOOL_NAMES if access.allows(name)]


# ── calculator ──────────────────────────────────────────────────────────

_BIN = {
	ast.Add: lambda a, b: a + b,
	ast.Sub: lambda a, b: a - b,
	ast.Mult: lambda a, b: a * b,
}
_MAX_BITS = 4000
_MAX_EXPONENT = 100


class CalcError(ValueError):
	pass


def _guard(value: Fraction) -> Fraction:
	if value.numerator.bit_length() > _MAX_BITS or value.denominator.bit_length() > _MAX_BITS:
		raise CalcError("number too large")
	return value


def _round_half_up(value: Fraction, places: int = 0) -> Fraction:
	scale = Fraction(10) ** places
	scaled = value * scale
	floor = math.floor(scaled)
	diff = scaled - floor
	if value >= 0:
		rounded = floor + (1 if diff >= Fraction(1, 2) else 0)
	else:
		rounded = floor + (1 if diff > Fraction(1, 2) else 0)
	return Fraction(rounded) / scale


def _power(base: Fraction, exp: Fraction) -> Fraction:
	if abs(exp) > _MAX_EXPONENT:
		raise CalcError("exponent too large")
	if exp.denominator == 1:
		if base == 0 and exp < 0:
			raise CalcError("division by zero")
		n = int(exp)
		if abs(base.numerator).bit_length() * abs(n) > _MAX_BITS or base.denominator.bit_length() * abs(n) > _MAX_BITS:
			raise CalcError("number too large")
		return _guard(base**n)
	if base < 0:
		raise CalcError("fractional power of a negative number")
	if abs(base) > 10**9:
		raise CalcError("number too large")
	result = float(base) ** float(exp)
	if not math.isfinite(result):
		raise CalcError("result is not finite")
	return Fraction(str(result))


def _call(name: str, args: list[Fraction]) -> Fraction:
	if name == "round":
		if not 1 <= len(args) <= 2:
			raise CalcError("round takes 1 or 2 arguments")
		places = 0
		if len(args) == 2:
			if args[1].denominator != 1 or abs(args[1]) > 12:
				raise CalcError("bad number of decimals")
			places = int(args[1])
		return _round_half_up(args[0], places)
	if name in ("ceil", "floor", "abs"):
		if len(args) != 1:
			raise CalcError(f"{name} takes 1 argument")
		if name == "abs":
			return abs(args[0])
		return Fraction(math.ceil(args[0]) if name == "ceil" else math.floor(args[0]))
	if name in ("min", "max"):
		if not 1 <= len(args) <= 20:
			raise CalcError(f"{name} takes 1 to 20 arguments")
		return min(args) if name == "min" else max(args)
	raise CalcError(f"function '{name}' is not allowed")


def _eval(node: ast.AST) -> Fraction:
	if isinstance(node, ast.Expression):
		return _eval(node.body)
	if isinstance(node, ast.Constant):
		value = node.value
		if isinstance(value, bool) or not isinstance(value, (int, float)):
			raise CalcError("only numbers are allowed")
		if isinstance(value, float) and not math.isfinite(value):
			raise CalcError("number is not finite")
		return _guard(Fraction(str(value)) if isinstance(value, float) else Fraction(value))
	if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
		value = _eval(node.operand)
		return value if isinstance(node.op, ast.UAdd) else -value
	if isinstance(node, ast.BinOp):
		left, right = _eval(node.left), _eval(node.right)
		op = type(node.op)
		if op in _BIN:
			return _guard(_BIN[op](left, right))
		if op in (ast.Div, ast.FloorDiv, ast.Mod):
			if right == 0:
				raise CalcError("division by zero")
			if op is ast.Div:
				return _guard(left / right)
			if op is ast.FloorDiv:
				return Fraction(math.floor(left / right))
			return _guard(left - right * math.floor(left / right))
		if op is ast.Pow:
			return _power(left, right)
		raise CalcError("operator not allowed")
	if isinstance(node, ast.Call):
		if not isinstance(node.func, ast.Name) or node.keywords:
			raise CalcError("only round, ceil, floor, min, max and abs may be called")
		if any(isinstance(a, ast.Starred) for a in node.args):
			raise CalcError("starred arguments are not allowed")
		return _guard(_call(node.func.id, [_eval(a) for a in node.args]))
	raise CalcError("only numbers, + - * / // % ** ( ) and round/ceil/floor/min/max/abs are allowed")


def calculate(expression: Any) -> dict[str, Any]:
	"""Exact arithmetic on a string expression, with no ``eval`` and no names or attributes."""
	text = _digits(expression).strip()
	text = text.replace("×", "*").replace("÷", "/").replace("٫", ".")
	if not text:
		return {"error": "empty expression"}
	if len(text) > MAX_EXPR_CHARS:
		return {"error": f"expression is longer than {MAX_EXPR_CHARS} characters"}
	try:
		tree = ast.parse(text, mode="eval")
		value = _eval(tree)
	except CalcError as exc:
		return {"error": str(exc)}
	except (SyntaxError, ValueError, RecursionError, MemoryError, OverflowError, ZeroDivisionError):
		return {"error": "could not read the expression"}
	if value.denominator == 1:
		return {"expression": text, "result": int(value)}
	return {"expression": text, "result": round(float(value), 10), "exact": f"{value.numerator}/{value.denominator}"}


# ── database access (small functions so tests can replace them) ────────


def _db_items_like(words: list[str], limit: int) -> list[dict[str, Any]]:
	conds, vals = [], []
	for w in words:
		conds.append("(item_name like %s or name like %s)")
		vals += [_like(w), _like(w)]
	vals.append(int(limit))
	# nosemgrep: frappe-sql-format-injection -- only code-built "like" fragments are interpolated; values are bound
	return frappe.db.sql(
		f"""select name, item_name, stock_uom from `tabItem`
		where disabled = 0 and {" and ".join(conds)} order by item_name limit %s""",
		vals,
		as_dict=True,
	)


def _db_items_by_codes(codes: list[str]) -> dict[str, dict[str, Any]]:
	if not codes:
		return {}
	rows = frappe.get_all(
		"Item",
		filters={"name": ["in", list(codes)], "disabled": 0},
		fields=["name", "item_name", "stock_uom"],
		limit_page_length=0,
	)
	return {r["name"]: r for r in rows}


def _db_aliases() -> list[dict[str, Any]]:
	return frappe.get_all(
		ALIAS_DOCTYPE,
		fields=["source_text", "item_code"],
		order_by="hits desc, last_used desc",
		limit_page_length=300,
	)


def _db_default_boms(codes: list[str]) -> dict[str, dict[str, Any]]:
	"""``{item: {name, quantity, uom, is_phantom}}`` for the default active submitted BOMs."""
	if not codes:
		return {}
	rows = frappe.get_all(
		"BOM",
		filters={
			"item": ["in", list(codes)],
			"is_default": 1,
			"is_active": 1,
			"docstatus": 1,
		},
		fields=["name", "item", "quantity", "uom", "is_phantom_bom"],
		limit_page_length=0,
	)
	return {
		r["item"]: {
			"name": r["name"],
			"quantity": _num(r.get("quantity")) or 1.0,
			"uom": r.get("uom"),
			"is_phantom": bool(r.get("is_phantom_bom")),
		}
		for r in rows
	}


def _db_bom_lines(bom_names: list[str]) -> list[dict[str, Any]]:
	if not bom_names:
		return []
	return frappe.get_all(
		"BOM Item",
		filters={"parent": ["in", list(bom_names)], "parenttype": "BOM"},
		fields=[
			"parent",
			"item_code",
			"item_name",
			"qty",
			"uom",
			"stock_qty",
			"stock_uom",
			"conversion_factor",
			"idx",
		],
		order_by="parent asc, idx asc",
		limit_page_length=0,
	)


def _db_bins(code: str, warehouses: list[str] | None, like: str | None) -> list[dict[str, Any]]:
	filters: dict[str, Any] = {"item_code": code}
	if warehouses is not None:
		if not warehouses:
			return []
		filters["warehouse"] = ["in", warehouses]
	rows = frappe.get_all(
		"Bin",
		filters=filters,
		fields=["warehouse", "actual_qty"],
		order_by="actual_qty desc",
		limit_page_length=300,
	)
	if like:
		needle = like.casefold()
		rows = [r for r in rows if needle in str(r["warehouse"]).casefold()]
	return rows


def _db_suppliers(text: str) -> list[dict[str, Any]]:
	return frappe.db.sql(
		"""select name, supplier_name from `tabSupplier` where disabled = 0
		and (name like %s or supplier_name like %s) order by supplier_name limit 8""",
		[_like(text), _like(text)],
		as_dict=True,
	)


def _db_production(code: str | None, start: str, end: str) -> list[dict[str, Any]]:
	cond = "and wo.production_item = %(item)s" if code else ""
	# nosemgrep: frappe-sql-format-injection -- only a code-built fragment is interpolated; values are bound
	return frappe.db.sql(
		f"""select wo.production_item as item_code, i.item_name, i.stock_uom,
		sum(wo.produced_qty) as produced, count(*) as orders
		from `tabWork Order` wo left join `tabItem` i on i.name = wo.production_item
		where wo.docstatus = 1 and wo.status = 'Completed'
		and date(coalesce(wo.actual_end_date, wo.modified)) between %(start)s and %(end)s {cond}
		group by wo.production_item, i.item_name, i.stock_uom
		order by produced desc limit 40""",
		{"start": start, "end": end, "item": code},
		as_dict=True,
	)


def _db_price(code: str, price_list: str) -> list[dict[str, Any]]:
	today = str(frappe.utils.nowdate())
	rows = frappe.get_all(
		"Item Price",
		filters={"item_code": code, "price_list": price_list, "selling": 1},
		fields=["price_list_rate", "currency", "uom", "valid_from", "valid_upto"],
		order_by="valid_from desc",
		limit_page_length=20,
	)
	return [
		r
		for r in rows
		if (not r.get("valid_upto") or str(r["valid_upto"]) >= today)
		and (not r.get("valid_from") or str(r["valid_from"]) <= today)
	]


def _db_selling_price_list() -> str:
	try:
		default = frappe.db.get_single_value("Selling Settings", "selling_price_list")
	except Exception:
		default = None
	return default or "Standard Selling"


def _db_profile_price_lists(profiles: list[str]) -> list[str]:
	if not profiles:
		return []
	rows = frappe.get_all(
		"POS Profile",
		filters={"name": ["in", profiles]},
		fields=["selling_price_list"],
		order_by="name asc",
		limit_page_length=0,
	)
	return list(dict.fromkeys(r["selling_price_list"] for r in rows if r.get("selling_price_list")))


def _db_price_list_exists(name: str) -> bool:
	return bool(frappe.db.exists("Price List", {"name": name, "selling": 1, "enabled": 1}))


# ── tools ───────────────────────────────────────────────────────────────


def _date_arg(value: Any, label: str) -> str:
	text = _digits(value).strip().lower()
	today = str(frappe.utils.nowdate())
	if text in ("today", "النهاردة", ""):
		return today
	if text == "yesterday":
		return str(frappe.utils.add_days(today, -1))
	import datetime

	try:
		return datetime.date.fromisoformat(text[:10]).isoformat()
	except ValueError as exc:
		raise ValueError(f"{label} must be a date like 2026-12-01") from exc


def _range(args: dict[str, Any]) -> tuple[str, str]:
	start = _date_arg(args.get("date_from"), "date_from")
	end = _date_arg(args.get("date_to") or args.get("date_from"), "date_to")
	if start > end:
		start, end = end, start
	import datetime

	if (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days > 400:
		raise ValueError("the date range is longer than 400 days")
	return start, end


def tool_find_items(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	query = str(args.get("query") or "").strip()[:80]
	limit = max(1, min(int(_num(args.get("limit")) or 10), 20))
	words = _words(query)
	if not words:
		return {"error": "query is empty"}
	found: dict[str, dict[str, Any]] = {}
	try:
		normalise = _assistant_fn("normalize_alias")
	except Exception:
		normalise = lambda t: " ".join(_words(t))  # noqa: E731
	norm_query = normalise(query)
	hits: list[str] = []
	try:
		for alias in _db_aliases():
			text = normalise(alias.get("source_text"))
			if text and norm_query and (norm_query in text or text in norm_query):
				if alias.get("item_code") and alias["item_code"] not in hits:
					hits.append(alias["item_code"])
	except Exception as exc:
		_log("alias lookup", exc)
	for code, row in _db_items_by_codes(hits[:limit]).items():
		found[code] = {**row, "via": "alias"}
	for row in _db_items_like(words, limit):
		found.setdefault(row["name"], {**row, "via": "name"})
	codes = list(found)[:limit]
	with_bom = set(_db_default_boms(codes))
	items = [
		{
			"code": c,
			"name": found[c].get("item_name"),
			"stock_uom": found[c].get("stock_uom"),
			"has_bom": c in with_bom,
			"via": found[c]["via"],
		}
		for c in codes
	]
	return {"query": query, "items": items}


def _scaled_lines(bom: dict[str, Any], lines: list[dict[str, Any]], qty: float) -> list[dict[str, Any]]:
	out = []
	for ln in lines:
		stock_qty = _num(ln.get("stock_qty"))
		if not stock_qty:
			stock_qty = _num(ln.get("qty")) * (_num(ln.get("conversion_factor")) or 1.0)
		out.append(
			{
				"item_code": ln["item_code"],
				"item_name": ln.get("item_name"),
				"qty": stock_qty * qty / bom["quantity"],
				"uom": ln.get("stock_uom") or ln.get("uom"),
				"bom_qty": _num(ln.get("qty")) * qty / bom["quantity"],
				"bom_uom": ln.get("uom"),
			}
		)
	return out


def tool_get_recipe(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	code = str(args.get("item_code") or "").strip()
	qty = _num(args.get("qty") if args.get("qty") is not None else 1)
	explode = args.get("explode", True) not in (False, 0, "false", "0")
	if not code:
		return {"error": "item_code is required"}
	if not 0 < qty <= 1_000_000:
		return {"error": "qty must be between 0 and 1,000,000"}
	boms = _db_default_boms([code])
	top = boms.get(code)
	if not top:
		item = _db_items_by_codes([code]).get(code)
		return {"error": "no default active BOM for this item" if item else "item not found", "item_code": code}
	lines = _scaled_lines(top, [x for x in _db_bom_lines([top["name"]])], qty)
	item = _db_items_by_codes([code]).get(code) or {}
	result: dict[str, Any] = {
		"item_code": code,
		"item_name": item.get("item_name"),
		"for_qty": qty,
		"uom": item.get("stock_uom") or top.get("uom"),
		"bom": top["name"],
		"bom_yield": top["quantity"],
		"phantom": top["is_phantom"],
		"lines": [
			{k: (round(v, 6) if isinstance(v, float) else v) for k, v in ln.items() if k != "item_name" or v}
			for ln in lines[:60]
		],
	}
	if not explode:
		return result
	need: dict[str, float] = {}
	for ln in lines:
		need[ln["item_code"]] = need.get(ln["item_code"], 0.0) + ln["qty"]
	leaves: dict[str, float] = {}
	subs: list[dict[str, Any]] = []
	truncated = False
	for depth in range(MAX_RECIPE_DEPTH):
		level_boms = _db_default_boms(list(need))
		if not level_boms:
			for c, q in need.items():
				leaves[c] = leaves.get(c, 0.0) + q
			need = {}
			break
		by_parent: dict[str, list[dict[str, Any]]] = {}
		for ln in _db_bom_lines([b["name"] for b in level_boms.values()]):
			by_parent.setdefault(ln["parent"], []).append(ln)
		nxt: dict[str, float] = {}
		for c, q in need.items():
			b = level_boms.get(c)
			if not b:
				leaves[c] = leaves.get(c, 0.0) + q
				continue
			subs.append({"item_code": c, "qty": round(q, 6), "bom": b["name"]})
			for ln in _scaled_lines(b, by_parent.get(b["name"], []), q):
				nxt[ln["item_code"]] = nxt.get(ln["item_code"], 0.0) + ln["qty"]
		need = nxt
		if not need:
			break
	if need:
		truncated = True
		for c, q in need.items():
			leaves[c] = leaves.get(c, 0.0) + q
	names = _db_items_by_codes(list({*leaves, *(s["item_code"] for s in subs)}))
	for s in subs:
		s["item_name"] = (names.get(s["item_code"]) or {}).get("item_name")
		s["uom"] = (names.get(s["item_code"]) or {}).get("stock_uom")
	result["sub_assemblies"] = subs[:30]
	result["leaves"] = [
		{
			"item_code": c,
			"item_name": (names.get(c) or {}).get("item_name"),
			"qty": round(q, 6),
			"uom": (names.get(c) or {}).get("stock_uom"),
		}
		for c, q in sorted(leaves.items(), key=lambda kv: -kv[1])[:50]
	]
	if truncated:
		result["note"] = f"recipe is deeper than {MAX_RECIPE_DEPTH} levels; the last level is shown as is"
	return result


def tool_get_stock(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	code = str(args.get("item_code") or "").strip()
	if not code:
		return {"error": "item_code is required"}
	item = _db_items_by_codes([code]).get(code)
	if not item:
		return {"error": "item not found", "item_code": code}
	scope = access.stock_scope()
	like = str(args.get("warehouse") or "").strip()[:60] or None
	rows = _db_bins(code, scope, like)
	data = [{"warehouse": r["warehouse"], "qty": round(_num(r["actual_qty"]), 4)} for r in rows]
	return {
		"item_code": code,
		"item_name": item.get("item_name"),
		"uom": item.get("stock_uom"),
		"scope": "all warehouses" if scope is None else "your branches and the factory",
		"rows": data[:40],
		"total": round(sum(r["qty"] for r in data), 4),
	}


def _profile_filter(wanted: Any, profiles: dict[str, str]) -> str | None:
	text = str(wanted or "").strip().casefold()
	if not text:
		return None
	for name, wh in profiles.items():
		if text in (str(name).casefold(), str(wh).casefold()):
			return name
	for name in profiles:
		if text in str(name).casefold():
			return name
	return None


def tool_get_sales(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	try:
		start, end = _range(args)
	except ValueError as exc:
		return {"error": str(exc)}
	profiles = access.profiles()
	branch = str(args.get("branch") or "").strip()
	only = _profile_filter(branch, profiles)
	if branch and not only:
		return {"error": f"unknown branch '{branch}'", "branches": list(profiles)[:30]}
	scope = [only] if only else (None if access.all_branches else list(profiles))
	if scope is not None and not scope:
		return {"error": "no branch is assigned to this account"}
	data = _assistant_fn("sales_report")(start, end, scope)
	rows = sorted(
		(
			{
				"branch": r.get("pos_profile") or "-",
				"net_sales": round(_num(r.get("net")), 2),
				"orders": int(_num(r.get("orders"))),
				"returns": round(_num(r.get("returns")), 2),
			}
			for r in data
		),
		key=lambda r: -r["net_sales"],
	)
	return {
		"date_from": start,
		"date_to": end,
		"branches": rows,
		"total_net_sales": round(sum(r["net_sales"] for r in rows), 2),
		"total_orders": sum(r["orders"] for r in rows),
		"note": "net_sales is net of returns, in EGP",
	}


def tool_get_branch_cash(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	res = _assistant_fn("cash_summary")() or {}
	branches = [
		{"branch": str(b.get("title") or b.get("name")), "balance": round(_num(b.get("balance")), 2)}
		for b in res.get("branches") or []
	]
	if not branches:
		return {"error": "no branch cash is available for this account"}
	return {"branches": branches, "total": round(sum(b["balance"] for b in branches), 2), "currency": "EGP"}


def tool_get_supplier_balance(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	text = str(args.get("supplier") or "").strip()[:80]
	payables = _assistant_fn("_payables")()
	if not text:
		top = sorted(payables.items(), key=lambda kv: -_num(kv[1]))[:15]
		return {
			"suppliers": [{"supplier": k, "owed": round(_num(v), 2)} for k, v in top],
			"total_owed": round(sum(_num(v) for v in payables.values()), 2),
			"supplier_count": len(payables),
		}
	found = _db_suppliers(text)
	if not found:
		return {"error": f"supplier '{text}' not found"}
	exact = [s for s in found if text.casefold() in (str(s["name"]).casefold(), str(s.get("supplier_name") or "").casefold())]
	if len(found) > 1 and len(exact) != 1:
		return {"error": "several suppliers match", "suppliers": [s.get("supplier_name") or s["name"] for s in found]}
	supplier = (exact or found)[0]
	owed = round(_num(payables.get(supplier["name"])), 2)
	invoices = _assistant_fn("outstanding_invoices")(supplier["name"]) if owed > 0 else []
	return {
		"supplier": supplier.get("supplier_name") or supplier["name"],
		"owed": owed,
		"invoice_count": len(invoices),
		"invoices": [
			{"bill_no": i.get("bill_no") or i["name"], "date": i.get("posting_date"), "outstanding": i["outstanding"]}
			for i in invoices[:15]
		],
	}


def tool_get_production(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	try:
		start, end = _range(args)
	except ValueError as exc:
		return {"error": str(exc)}
	code = str(args.get("item_code") or "").strip() or None
	rows = _db_production(code, start, end)
	return {
		"date_from": start,
		"date_to": end,
		"produced": [
			{
				"item_code": r["item_code"],
				"item_name": r.get("item_name"),
				"qty": round(_num(r.get("produced")), 4),
				"uom": r.get("stock_uom"),
				"work_orders": int(_num(r.get("orders"))),
			}
			for r in rows
		],
		"note": "completed Work Orders only",
	}


def tool_get_item_price(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	code = str(args.get("item_code") or "").strip()
	if not code:
		return {"error": "item_code is required"}
	item = _db_items_by_codes([code]).get(code)
	if not item:
		return {"error": "item not found", "item_code": code}
	price_list = str(args.get("price_list") or "").strip()
	if not access.all_branches:
		# Non-managers: only the price lists of their own POS profiles.
		own = _db_profile_price_lists(list(access.profiles()))
		if not own:
			return {"error": "no price list is assigned to your branch"}
		price_list = price_list or own[0]
		if price_list not in own:
			return {"error": "not allowed", "price_lists": own}
	price_list = price_list or _db_selling_price_list()
	if not _db_price_list_exists(price_list):
		return {"error": f"'{price_list}' is not an enabled selling price list"}
	rows = _db_price(code, price_list)
	if not rows:
		return {"item_code": code, "item_name": item.get("item_name"), "price_list": price_list, "rate": None, "note": "no price"}
	top = rows[0]
	return {
		"item_code": code,
		"item_name": item.get("item_name"),
		"price_list": price_list,
		"rate": round(_num(top.get("price_list_rate")), 2),
		"currency": top.get("currency"),
		"uom": top.get("uom") or item.get("stock_uom"),
	}


def tool_calculate(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	return calculate(args.get("expression"))


TOOL_FUNCS = {
	"find_items": tool_find_items,
	"get_recipe": tool_get_recipe,
	"get_stock": tool_get_stock,
	"get_sales": tool_get_sales,
	"get_branch_cash": tool_get_branch_cash,
	"get_supplier_balance": tool_get_supplier_balance,
	"get_production": tool_get_production,
	"get_item_price": tool_get_item_price,
	"calculate": tool_calculate,
}

_STR = {"type": "string"}
_NUM = {"type": "number"}


def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
	return {"type": "object", "properties": props, "required": required or []}


TOOL_DEFS: dict[str, dict[str, Any]] = {
	"find_items": {
		"description": (
			"Find items by code, name or Arabic alias. Item names are mostly English. Returns code, name, "
			"stock_uom, has_bom (the item is made from a recipe)."
		),
		"input_schema": _schema({"query": _STR, "limit": _NUM}, ["query"]),
	},
	"get_recipe": {
		"description": (
			"Default recipe (BOM) of a made item, scaled to `qty` units of the finished item, in stock units. "
			"`lines` are the direct ingredients; with explode=true (default) it also walks sub-assemblies "
			"(`sub_assemblies`) and returns the raw `leaves` totals."
		),
		"input_schema": _schema(
			{"item_code": _STR, "qty": _NUM, "explode": {"type": "boolean"}}, ["item_code"]
		),
	},
	"get_stock": {
		"description": "Stock on hand (Bin actual qty) of an item per warehouse, within what the user may see.",
		"input_schema": _schema({"item_code": _STR, "warehouse": _STR}, ["item_code"]),
	},
	"get_sales": {
		"description": (
			"Net sales (after returns) and order counts per branch between two dates (YYYY-MM-DD, inclusive; "
			"'today' and 'yesterday' are accepted). Optional branch (POS profile name)."
		),
		"input_schema": _schema({"date_from": _STR, "date_to": _STR, "branch": _STR}, ["date_from"]),
	},
	"get_branch_cash": {
		"description": "Cash balance per branch right now.",
		"input_schema": _schema({}),
	},
	"get_supplier_balance": {
		"description": "What Jarz owes a supplier (open purchase invoices). Empty supplier = top suppliers owed.",
		"input_schema": _schema({"supplier": _STR}),
	},
	"get_production": {
		"description": "Quantities produced (completed Work Orders) between two dates, optionally for one item.",
		"input_schema": _schema({"item_code": _STR, "date_from": _STR, "date_to": _STR}, ["date_from"]),
	},
	"get_item_price": {
		"description": "Selling price of an item from the standard selling price list (or a named one).",
		"input_schema": _schema({"item_code": _STR, "price_list": _STR}, ["item_code"]),
	},
	"calculate": {
		"description": (
			"Exact arithmetic. Use it for EVERY calculation. Supports + - * / // % ** ( ) and "
			"round, ceil, floor, min, max, abs. Numbers only."
		),
		"input_schema": _schema({"expression": _STR}, ["expression"]),
	},
}


def run_tool(access: Access, name: str, args: Any) -> dict[str, Any]:
	"""Run one tool for ``access``; never raises (the model gets the error as data)."""
	fn = TOOL_FUNCS.get(name)
	if fn is None:
		return {"error": f"unknown tool '{name}'"}
	if not access.allows(name):
		return {"error": "not allowed"}
	if not isinstance(args, dict):
		args = {}
	try:
		return fn(access, args)
	except frappe.PermissionError:
		return {"error": "not allowed"}
	except Exception as exc:
		_log(f"tool {name}", exc)
		return {"error": f"{name} failed: {type(exc).__name__}"}


def summarize_call(name: str, args: Any, result: dict[str, Any]) -> str:
	"""One short Arabic line describing a tool call, for the 'how I worked it out' list."""
	args = args if isinstance(args, dict) else {}
	if result.get("error"):
		return f"{name}: {result['error']}"
	if name == "find_items":
		return f"دورت على «{args.get('query')}»: {len(result.get('items') or [])} نتيجة"
	if name == "get_recipe":
		return f"وصفة {result.get('item_name') or args.get('item_code')} × {_fmt(result.get('for_qty'), 4)}: {len(result.get('lines') or [])} مكون"
	if name == "get_stock":
		return f"رصيد {result.get('item_name') or args.get('item_code')}: {_fmt(result.get('total'), 3)} {result.get('uom') or ''}".strip()
	if name == "get_sales":
		return f"مبيعات {result.get('date_from')} → {result.get('date_to')}: {_fmt(result.get('total_net_sales'))} ج.م"
	if name == "get_branch_cash":
		return f"كاش الفروع: {_fmt(result.get('total'))} ج.م"
	if name == "get_supplier_balance":
		return f"مستحقات {result.get('supplier') or 'الموردين'}: {_fmt(result.get('owed', result.get('total_owed')))} ج.م"
	if name == "get_production":
		return f"إنتاج {result.get('date_from')} → {result.get('date_to')}: {len(result.get('produced') or [])} صنف"
	if name == "get_item_price":
		return f"سعر {result.get('item_name') or args.get('item_code')}: {_fmt(result.get('rate'))}"
	if name == "calculate":
		return f"{result.get('expression')} = {result.get('result')}"
	return name


# ── the model loop ──────────────────────────────────────────────────────


def _block_dict(block: Any) -> dict[str, Any]:
	if isinstance(block, dict):
		return block
	dump = getattr(block, "model_dump", None)
	if callable(dump):
		try:
			return dump(exclude_none=True)
		except Exception:
			pass
	kind = getattr(block, "type", None)
	out: dict[str, Any] = {"type": kind}
	for key in ("text", "id", "name", "input", "thinking", "signature", "data"):
		if hasattr(block, key):
			out[key] = getattr(block, key)
	return out


def _bget(block: Any, key: str, default: Any = None) -> Any:
	return block.get(key, default) if isinstance(block, dict) else getattr(block, key, default)


def parse_final(text: str) -> dict[str, Any] | None:
	"""The JSON object of the final message, tolerant of fences and surrounding words."""
	text = (text or "").strip()
	if text.startswith("```"):
		text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
	for candidate in (text, text[text.find("{") : text.rfind("}") + 1] if "{" in text else ""):
		if not candidate:
			continue
		try:
			data = json.loads(candidate)
		except ValueError:
			continue
		if isinstance(data, dict):
			return data
	return None


def _clean_rows(rows: Any) -> list[dict[str, str]]:
	out = []
	for r in rows if isinstance(rows, list) else []:
		if not isinstance(r, dict):
			continue
		label, value = _digits(r.get("label")).strip()[:90], _digits(r.get("value")).strip()[:90]
		if label and value:
			out.append({"label": label, "value": value})
		if len(out) >= MAX_ROWS:
			break
	return out


def _first_sentence(text: str, limit: int = 220) -> str:
	text = re.sub(r"\s+", " ", text or "").strip()
	cut = re.split(r"(?<=[.!؟?])\s", text, maxsplit=1)[0]
	return cut[:limit]


def _empty(answer_text: str, model: str = "") -> dict[str, Any]:
	return {
		"answer": answer_text,
		"say": answer_text,
		"rows": [],
		"tools": [],
		"input_tokens": 0,
		"output_tokens": 0,
		"model": model,
	}


def _create(client: Any, **kwargs: Any) -> Any:
	return client.messages.create(**kwargs)


def answer(user: str, question: str, *, lang: str = "ar", context_note: str | None = None) -> dict[str, Any]:
	"""Read-only Q&A with tools; never writes. See the module docstring for the return keys."""
	question = _digits(question).strip()[:MAX_QUESTION_CHARS]
	if not question:
		return _empty("اكتب سؤالك.")
	with _as_user(user):
		access = Access(user)
		names = [n for n in TOOL_NAMES if access.allows(n)]
		try:
			from jarz_pos.services.chat_settings import get_chat_settings

			settings = get_chat_settings() or {}
		except Exception:
			settings = {}
		key = settings.get("anthropic_api_key")
		model = settings.get("draft_model") or DEFAULT_MODEL
		if not key:
			return _empty("خدمة الأسئلة مش متفعلة دلوقتي.", model)
		return _run_loop(key, model, access, names, question, lang, context_note)


def _system_prompt(access: Access, names: list[str], lang: str) -> str:
	today = str(frappe.utils.nowdate())
	text = SYSTEM_PROMPT + f"\nToday is {today}. Tools you may use: {', '.join(names)}.\n"
	if str(lang).lower().startswith("en"):
		text += "Answer in English.\n"
	return text


def _run_loop(
	key: str,
	model: str,
	access: Access,
	names: list[str],
	question: str,
	lang: str,
	context_note: str | None,
) -> dict[str, Any]:
	import anthropic

	started = _now()
	client = anthropic.Anthropic(api_key=key, timeout=60.0, max_retries=0)
	tools = [{"name": n, **TOOL_DEFS[n]} for n in names]
	user_text = question
	if context_note:
		user_text = f"{question}\n\n[context: {str(context_note)[:600]}]"
	messages: list[dict[str, Any]] = [{"role": "user", "content": user_text}]
	system = _system_prompt(access, names, lang)
	used: list[dict[str, str]] = []
	tokens = {"in": 0, "out": 0}
	final_text = ""
	failed = {"stop": False}

	def call(allow_tools: bool) -> Any:
		left = WALL_CLOCK_SECONDS - (_now() - started)
		if hasattr(client, "with_options"):
			try:
				scoped = client.with_options(timeout=max(3.0, min(CALL_TIMEOUT_SECONDS, left)), max_retries=0)
			except Exception:
				scoped = client
		else:
			scoped = client
		kwargs: dict[str, Any] = {
			"model": model,
			"max_tokens": MAX_TOKENS,
			"system": system,
			"messages": messages,
			"tools": tools,
			"tool_choice": {"type": "auto"} if allow_tools else {"type": "none"},
			"extra_body": {"output_config": {"effort": "medium"}},
		}
		try:
			resp = _create(scoped, **kwargs)
		except Exception as exc:
			# Timeout, overload (529), auth, anything: stop and answer with what we have.
			_log("model call", exc)
			failed["stop"] = True
			return None
		usage = getattr(resp, "usage", None)
		tokens["in"] += int(_num(getattr(usage, "input_tokens", 0)))
		tokens["out"] += int(_num(getattr(usage, "output_tokens", 0)))
		return resp

	def texts(resp: Any) -> str:
		return "\n".join(
			str(_bget(b, "text") or "") for b in resp.content if _bget(b, "type") == "text" and _bget(b, "text")
		).strip()

	finished = False
	for _round in range(MAX_ROUNDS):
		if _now() - started >= WALL_CLOCK_SECONDS:
			break
		if tokens["in"] >= MAX_INPUT_TOKENS:
			break
		resp = call(allow_tools=True)
		if resp is None:
			break
		calls = [b for b in resp.content if _bget(b, "type") == "tool_use"]
		final_text = texts(resp) or final_text
		if not calls:
			finished = True
			break
		messages.append({"role": "assistant", "content": [_block_dict(b) for b in resp.content]})
		results = []
		for n, b in enumerate(calls):
			name, args = _bget(b, "name"), _bget(b, "input") or {}
			if n >= MAX_CALLS_PER_ROUND:
				outcome = {"error": f"too many tool calls in one round (max {MAX_CALLS_PER_ROUND}); call again if still needed"}
			else:
				outcome = run_tool(access, str(name), args)
			if len(used) < MAX_SUMMARY_TOOLS:
				used.append({"name": str(name), "summary": summarize_call(str(name), args, outcome)})
			results.append(
				{"type": "tool_result", "tool_use_id": _bget(b, "id"), "content": cap_result(outcome)}
			)
		if tokens["in"] >= MAX_INPUT_TOKENS:
			results.append({"type": "text", "text": "Token budget reached: no more tool calls, answer now."})
		messages.append({"role": "user", "content": results})
	if not finished and not failed["stop"]:
		# Rounds or time ran out: one last call without tools, answering with what it has.
		nudge = {"type": "text", "text": "Answer now with what you have found, as the JSON object."}
		if messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
			messages[-1]["content"].append(nudge)
		else:
			messages.append({"role": "user", "content": [nudge]})
		resp = call(allow_tools=False)
		if resp is not None:
			final_text = texts(resp) or final_text
	return _finish(final_text, used, tokens, model)


def _finish(final_text: str, used: list[dict[str, str]], tokens: dict[str, int], model: str) -> dict[str, Any]:
	data = parse_final(final_text)
	if data:
		answer_text = _digits(data.get("answer")).strip()
		say = _digits(data.get("say")).strip()
		rows = _clean_rows(data.get("rows"))
	else:
		answer_text, say, rows = _digits(final_text).strip(), "", []
	if not answer_text:
		answer_text = "مقدرتش أوصل لإجابة من البيانات المتاحة، جرب تسأل بشكل تاني."
	return {
		"answer": answer_text,
		"say": say or _first_sentence(answer_text),
		"rows": rows,
		"tools": used,
		"input_tokens": tokens["in"],
		"output_tokens": tokens["out"],
		"model": model,
	}


# ── morning briefing ────────────────────────────────────────────────────


def _sales_section(access: Access, day: str, title: str) -> dict[str, Any] | None:
	profiles = access.profiles()
	scope = None if access.all_branches else list(profiles)
	if scope is not None and not scope:
		return None
	data = _assistant_fn("sales_report")(day, day, scope)
	rows = [
		{"label": str(r.get("pos_profile") or "-"), "value": f"{_fmt(r.get('net'))} ج.م ({int(_num(r.get('orders')))} أوردر)"}
		for r in sorted(data, key=lambda r: -_num(r.get("net")))
	]
	total = round(sum(_num(r.get("net")) for r in data), 2)
	orders = sum(int(_num(r.get("orders"))) for r in data)
	if not rows:
		rows = [{"label": "مفيش مبيعات", "value": "0 ج.م"}]
	if len(rows) > 1:
		rows.append({"label": "الإجمالي", "value": f"{_fmt(total)} ج.م ({orders} أوردر)"})
	return {"title": title, "rows": rows, "total": total, "orders": orders}


def _approvals_section() -> dict[str, Any] | None:
	from jarz_pos.api import approvals

	res = approvals.get_pending_approvals() or {}
	if not res.get("eligible"):
		return None
	rows = [
		{"label": QUEUE_LABELS_AR.get(q["key"], q["key"]), "value": str(int(_num(q.get("count"))))}
		for q in res.get("queues") or []
		if int(_num(q.get("count"))) > 0
	]
	total = int(_num(res.get("total")))
	if not rows:
		return {"title": "موافقات مستنياك", "rows": [{"label": "مفيش حاجة مستنية", "value": "0"}], "total": 0}
	return {"title": "موافقات مستنياك", "rows": rows, "total": total}


def _due_months(today: str) -> list[str]:
	"""The board's default month (previous month until the arrears cut-off day) plus the current one."""
	import datetime

	months = [today[:7]]
	try:
		from jarz_pos.api import monthly_expenses

		months = [monthly_expenses._default_board_month(datetime.date.fromisoformat(today)), *months]
	except Exception:
		pass
	return list(dict.fromkeys(months))


def _due_section(today: str) -> dict[str, Any] | None:
	from jarz_pos.api import monthly_expenses

	months = _due_months(today)
	items = []
	for month in months:
		board = monthly_expenses.get_monthly_expenses(month=month) or {}
		tag = f" ({month})" if len(months) > 1 else ""
		for r in board.get("recurring") or []:
			items.append(
				(_num(r.get("remaining")), str(r.get("expense_name") or r.get("expense_account_label") or r.get("name") or "-") + tag)
			)
		for r in (board.get("payroll") or {}).get("rows") or []:
			items.append((_num(r.get("remaining")), f"مرتب {r.get('employee_name') or r.get('employee') or ''}".strip() + tag))
	items = [i for i in items if i[0] > 0.5]
	items.sort(key=lambda i: -i[0])
	rows = [{"label": name, "value": f"{_fmt(amount)} ج.م"} for amount, name in items[:5]]
	if not rows:
		return {"title": "لسه مستحق الشهر ده", "rows": [], "total": 0, "count": 0}
	return {
		"title": "لسه مستحق الشهر ده",
		"rows": rows,
		"total": round(sum(a for a, _ in items), 2),
		"count": len(items),
	}


def _shortage_section() -> dict[str, Any] | None:
	from jarz_pos.api import production

	res = production.get_production_suggestions(include_capacity=0) or {}
	critical = [i for i in res.get("items") or [] if i.get("status") == "critical" and not i.get("stock_is_negative")]
	critical.sort(key=lambda i: _num(i.get("days_of_cover")))
	rows = [
		{
			"label": str(i.get("item_name") or i.get("item_code")),
			"value": f"{_fmt(i.get('on_hand'), 1)} {i.get('stock_uom') or ''} — {_fmt(i.get('days_of_cover'), 1)} يوم".strip(),
		}
		for i in critical[:5]
	]
	return {"title": "نواقص إنتاج", "rows": rows, "total": len(critical), "count": len(critical)}


def _cash_section() -> dict[str, Any] | None:
	res = _assistant_fn("cash_summary")() or {}
	branches = res.get("branches") or []
	if not branches:
		return None
	rows = [
		{"label": str(b.get("title") or b.get("name")), "value": f"{_fmt(b.get('balance'))} ج.م"} for b in branches
	]
	total = round(sum(_num(b.get("balance")) for b in branches), 2)
	if len(rows) > 1:
		rows.append({"label": "الإجمالي", "value": f"{_fmt(total)} ج.م"})
	return {"title": "كاش الفروع", "rows": rows, "total": total}


def briefing(user: str, *, date: str | None = None) -> dict[str, Any]:
	"""Deterministic morning briefing: no model, each section only when the user may see it."""
	started = _now()
	with _as_user(user):
		access = Access(user)
		try:
			import datetime

			today = datetime.date.fromisoformat(str(date)[:10]).isoformat() if date else str(frappe.utils.nowdate())
		except ValueError:
			today = str(frappe.utils.nowdate())
		yesterday = str(frappe.utils.add_days(today, -1))
		sections: list[dict[str, Any]] = []
		tools: list[dict[str, str]] = []
		facts: dict[str, Any] = {}

		def guarded(name: str, allowed: bool, build: Any, budget: float = SLOW_SOURCE_SECONDS) -> dict[str, Any] | None:
			if not allowed:
				return None
			if _now() - started > BRIEFING_BUDGET_SECONDS:
				tools.append({"name": name, "summary": f"{name}: skipped, out of time"})
				return None
			t0 = _now()
			try:
				section = build()
			except frappe.PermissionError:
				return None
			except Exception as exc:
				_log(f"briefing {name}", exc)
				tools.append({"name": name, "summary": f"{name}: unavailable"})
				return None
			took = _now() - t0
			if took > budget:
				tools.append({"name": name, "summary": f"{name}: slow ({took:.0f}s)"})
			if section is not None:
				sections.append({"title": section["title"], "rows": section["rows"]})
				tools.append({"name": name, "summary": f"{section['title']}: {len(section['rows'])}"})
			return section

		sales_y = guarded("sales_yesterday", access.sales, lambda: _sales_section(access, yesterday, "مبيعات امبارح"))
		sales_t = guarded("sales_today", access.sales, lambda: _sales_section(access, today, "مبيعات النهاردة لحد دلوقتي"))
		approvals_s = guarded("approvals", True, _approvals_section)
		due_s = guarded("monthly_due", access.monthly, lambda: _due_section(today))
		short_s = guarded("production_shortages", access.production, _shortage_section)
		cash_s = guarded("branch_cash", access.cash, _cash_section)
		facts.update(
			sales_y=sales_y, sales_t=sales_t, approvals=approvals_s, due=due_s, short=short_s, cash=cash_s
		)
		return _briefing_result(sections, tools, facts)


def _briefing_result(sections: list[dict[str, Any]], tools: list[dict[str, str]], facts: dict[str, Any]) -> dict[str, Any]:
	lines: list[str] = []
	rows: list[dict[str, str]] = []
	say_parts: list[str] = []
	y = facts.get("sales_y")
	if y:
		lines.append(f"مبيعات امبارح: {_fmt(y['total'])} ج.م ({y['orders']} أوردر)")
		rows.append({"label": "مبيعات امبارح", "value": f"{_fmt(y['total'])} ج.م"})
		say_parts.append(f"مبيعات امبارح كانت {_fmt(y['total'])} جنيه في {y['orders']} أوردر")
	t = facts.get("sales_t")
	if t and (t["total"] or t["orders"]):
		lines.append(f"النهاردة لحد دلوقتي: {_fmt(t['total'])} ج.م ({t['orders']} أوردر)")
		rows.append({"label": "مبيعات النهاردة", "value": f"{_fmt(t['total'])} ج.م"})
	a = facts.get("approvals")
	if a:
		if a["total"]:
			lines.append(f"موافقات مستنياك: {a['total']}")
			say_parts.append(f"عندك {a['total']} موافقة مستنياك")
		else:
			lines.append("مفيش موافقات مستنياك")
		rows.append({"label": "موافقات مستنية", "value": str(a["total"])})
	d = facts.get("due")
	if d and d.get("count"):
		lines.append(f"لسه مستحق الشهر ده: {_fmt(d['total'])} ج.م ({d['count']} بند)")
		rows.append({"label": "مستحق الشهر", "value": f"{_fmt(d['total'])} ج.م"})
		say_parts.append(f"لسه مستحق الشهر ده {_fmt(d['total'])} جنيه")
	s = facts.get("short")
	if s and s.get("count"):
		lines.append(f"نواقص إنتاج حرجة: {s['count']} صنف")
		rows.append({"label": "نواقص إنتاج", "value": str(s["count"])})
		say_parts.append(f"فيه {s['count']} صنف ناقص في الإنتاج")
	c = facts.get("cash")
	if c:
		lines.append(f"كاش الفروع: {_fmt(c['total'])} ج.م")
		rows.append({"label": "كاش الفروع", "value": f"{_fmt(c['total'])} ج.م"})
	if not sections:
		text = "مفيش ملخص متاح لحسابك النهاردة."
		return {**_empty(text), "tools": tools, "sections": []}
	say = ("صباح الخير. " + "، ".join(say_parts[:4]) + ".") if say_parts else "صباح الخير. مفيش حاجة مستعجلة النهاردة."
	return {
		"answer": "\n".join(lines),
		"say": say,
		"rows": rows,
		"tools": tools,
		"input_tokens": 0,
		"output_tokens": 0,
		"model": "",
		"sections": sections,
	}
