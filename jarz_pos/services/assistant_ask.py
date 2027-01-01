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

from jarz_pos.services import assistant_lang as lang_mod
from jarz_pos.services import owner_loans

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
	"get_top_items",
	"get_low_stock",
	"get_item_cost",
	"get_roster",
	"get_courier_stats",
	"get_customer_stats",
	"get_where_used",
	"convert_units",
	"get_tasks",
	"get_task_detail",
	"get_owner_loans",
	"calculate",
)

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

pick = lang_mod.pick

QUEUE_LABELS_EN = {
	"expenses": "Expenses",
	"employee_advances": "Employee advances",
	"item_requests": "Item requests",
	"payment_receipts": "InstaPay receipts",
	"custom_shipping": "Custom shipping",
	"tasks_assigned": "Tasks for you",
	"tasks_review": "Tasks to review",
	"credit_collections": "Credit collections",
	"branch_counts": "Branch counts",
}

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
- A recipe's `bom_yield` is what ONE batch (one run of the recipe: ضربة / باتش / حلة / عجنة / دفعة) makes, in `bom_uom`. For a jar or finished product it is 1 unit, but for a mix or base it can be many (for example 13.674 Kg of biscuit per batch). `get_recipe` scales it to what you ask: pass `batches` for "N ضربات / N batches" (it multiplies the yield for you) or `qty` for a quantity of the finished item in its stock unit; it already converts units. NEVER pass the number of batches as `qty`. Always say the yield per batch in the answer when the question is about batches. When the user wants to swap one ingredient between two products, get both recipes, work out how much of that ingredient the target needs, and how many units of the other product that is (round UP to whole units, and mention the unit count just below that falls short).
- "How many X can we make" = stock on hand of the limiting ingredient divided by the ingredient per unit (round DOWN); use get_stock and get_recipe. For batches it is the same with batches=1: "عندنا زبدة تكفي كام ضربة بسكويت" = get_stock(butter) divided by the butter line of get_recipe(biscuit, batches=1), rounded down, via `calculate`.
- "How many jars does one batch of a mix make" (الضربة بتطلع كام برطمان) = `get_where_used(mix)`: it lists the recipes that consume the mix with the mix quantity per ONE unit of each product and `parents_per_batch` (batch yield divided by that quantity); show the working with `calculate`. Use `get_where_used` too for "what uses this ingredient".
- The task board: "إيه التاسكات المتأخرة؟" = `get_tasks(overdue_only=true)`; "أحمد عنده إيه؟" = `get_tasks(assigned_to="أحمد")` (a name or part of one is fine); a task asked about by title ("تاسك الفريزر وصل لفين؟") = `get_tasks(search="الفريزر")` to find its `name`, then `get_task_detail(name)` for the status, subtasks and the last log entries. Say the status, who has it and the due date; never invent progress that is not in the entries. If the tool says not allowed, the user has no access to the board.
- Units: stock is kept in the item's stock unit. For "how many cartons / bags / grams" use `convert_units(item_code, qty, from_uom, to_uom)` (or `get_stock` with `uom`), never your own factor; when it says the unit is unknown, say so and ask for the factor. Round purchase counts UP to whole bags / cartons / boxes (`calculate` with ceil).
- Best sellers / "what sells most" = `get_top_items` (a bundle is counted by the items inside it, never twice). "What is running out / what should we buy" = `get_low_stock` (cover = days of average usage left; transfers between warehouses are not usage). Cost, margin or profit of one item = `get_item_cost` (exploded recipe cost against the selling price). Who works / who is off / who checked in = `get_roster`. Couriers' deliveries and cash = `get_courier_stats`. New vs returning customers and top customers = `get_customer_stats`. Ranges, averages and comparisons always come from these tools, never from memory.
- When a result has `truncated: true`, say how many were left out (`total` minus the rows shown), for example "showing 14 of 21"; do not apologise.
- When a figure has a flag (for example `missing_rates`, `complete: false`, `truncated`), say so plainly instead of presenting the number as exact.
- Some tools may be missing for this user (for example recipes); then say you cannot look that up for them.
- When you cannot do something or do not know, write «مقدرش» / «مش هقدر» / «معرفش». NEVER write «مقدر» alone for a "cannot": in Egyptian Arabic it means "I can" and says the opposite (and never «اعرف» for "I don't know"). Call tools in parallel when they are independent (at most 6 per round). Stop calling tools as soon as you can answer.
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
	def owner_loans(self) -> bool:
		"""The owner-loan recorders only (Jarz POS Settings), by their login: no role opens this.

		Fails closed: a lookup error means "not allowed", never "allowed".
		"""
		try:
			return owner_loans.is_recorder(self.user)
		except Exception as exc:
			_log("owner loans gate", exc)
			return False

	@property
	def team(self) -> bool:
		"""``roster_service.has_roster_access`` and the courier board: admin or line-manager tier."""
		from jarz_pos.constants import ROLES

		return self._has(ROLES.ADMIN, ROLES.LINE_MANAGER_TIER)

	@property
	def cost(self) -> bool:
		"""Item cost and margin are sensitive: JARZ Manager or the admin roles only."""
		from jarz_pos.constants import ROLES

		return self._has(ROLES.ADMIN, {ROLES.JARZ_MANAGER})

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

	@property
	def board(self) -> bool:
		"""The task board's own viewer rule: line-manager tier, Administrator, or on the Jarz Task Settings full-access list.

		Only a cheap pre-check so the tool is not offered to people who cannot use it; the board endpoints
		(`api.tasks.get_board` / `get_task`) re-check and a PermissionError becomes ``not allowed``.
		"""
		from jarz_pos.constants import ROLES

		if self._has(ROLES.LINE_MANAGER_TIER) or self.user == ROLES.ADMINISTRATOR:
			return True
		try:
			from jarz_pos.services import task_board

			return self.user in set(task_board.get_full_access_users() or [])
		except Exception:
			return False

	def allows(self, tool: str) -> bool:
		if tool == "calculate":
			return True
		if tool in ("get_tasks", "get_task_detail"):
			return self.board
		if tool in ("find_items", "get_stock"):
			return self.stock
		if tool in ("get_recipe", "get_where_used"):
			# Mirrors recipe_book.get_recipe: _ensure_production_view_access (PRODUCTION_VIEW).
			# get_where_used returns the same recipe lines read the other way round, so it has the same gate.
			return self.production
		if tool == "convert_units":
			# Pure unit arithmetic over Item UOM rows; open to anyone who can use an assistant kind (same union as get_stock).
			return self.stock
		if tool == "get_item_price":
			return self.stock or self.sales
		if tool in ("get_sales", "get_top_items", "get_customer_stats"):
			return self.sales
		if tool == "get_low_stock":
			return self.stock
		if tool == "get_item_cost":
			# The tool returns the exploded recipe, so it also needs the recipe gate (a POS Manager has no production role).
			return self.cost and self.production
		if tool in ("get_roster", "get_courier_stats"):
			return self.team
		if tool == "get_branch_cash":
			return self.cash
		if tool == "get_supplier_balance":
			return self.owed
		if tool == "get_owner_loans":
			return self.owner_loans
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
		fields=["name", "item_name", "stock_uom", "item_group"],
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
	boms = _db_default_boms(codes)
	items = []
	for c in codes:
		row = {
			"code": c,
			"name": found[c].get("item_name"),
			"stock_uom": found[c].get("stock_uom"),
			"has_bom": c in boms,
			"via": found[c]["via"],
		}
		if c in boms:
			row["bom_yield"] = boms[c]["quantity"]
			row["bom_uom"] = boms[c].get("uom")
		items.append(row)
	return {"query": query, "items": items}


def _units() -> Any:
	"""The units service (lazy: B1 owns it; tests replace this function)."""
	from jarz_pos.services import assistant_units

	return assistant_units


def _effective_yield(code: str, top: dict[str, Any]) -> tuple[float, str | None, bool]:
	"""(yield in the item's stock unit, stock uom or None, converted) for a default BOM.

	The BOM quantity is in the BOM's own uom; when that is not the stock uom the units service converts it.
	Falls back to the raw quantity (what every BOM on file has today: uom == stock uom).
	"""
	raw = _num(top.get("quantity")) or 1.0
	try:
		info = _units().bom_batch(code) or {}
	except Exception as exc:
		_log("bom_batch", exc)
		return raw, None, False
	stock_yield = info.get("batch_stock_qty")
	if stock_yield and info.get("bom_uom") and info.get("stock_uom") and info["bom_uom"] != info["stock_uom"]:
		return float(stock_yield), info.get("stock_uom"), True
	return raw, info.get("stock_uom"), False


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
	batches = args.get("batches")
	has_batches = batches not in (None, "") and _num(batches) != 0  # 0 / null = not given
	qty = _num(args.get("qty") if args.get("qty") is not None else 1)
	explode = args.get("explode", True) not in (False, 0, "false", "0")
	if not code:
		return {"error": "item_code is required"}
	if has_batches and not 0 < _num(batches) <= 100_000:
		return {"error": "batches must be between 0 and 100,000"}
	if not has_batches and not 0 < qty <= 1_000_000:
		return {"error": "qty must be between 0 and 1,000,000"}
	boms = _db_default_boms([code])
	top = boms.get(code)
	if not top:
		item = _db_items_by_codes([code]).get(code)
		return {"error": "no default active BOM for this item" if item else "item not found", "item_code": code}
	item = _db_items_by_codes([code]).get(code) or {}
	run_yield, _stock_uom, converted = _effective_yield(code, top)
	run = {**top, "quantity": run_yield}
	if has_batches:
		batches = _num(batches)
		qty = batches * run_yield
		if not 0 < qty <= 1_000_000:
			return {"error": "batches x yield must be between 0 and 1,000,000"}
	else:
		batches = qty / run_yield
	lines = _scaled_lines(run, [x for x in _db_bom_lines([top["name"]])], qty)
	result: dict[str, Any] = {
		"item_code": code,
		"item_name": item.get("item_name"),
		"for_qty": round(qty, 6),
		"batches": round(batches, 6),
		"uom": item.get("stock_uom") or top.get("uom"),
		"bom": top["name"],
		"bom_yield": top["quantity"],
		"bom_uom": top.get("uom"),
		"is_batch": top["quantity"] != 1,
		"phantom": top["is_phantom"],
		"lines": [
			{k: (round(v, 6) if isinstance(v, float) else v) for k, v in ln.items() if k != "item_name" or v}
			for ln in lines[:60]
		],
	}
	if converted:
		result["yield_in_stock_uom"] = round(run_yield, 6)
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
	total = round(sum(r["qty"] for r in data), 4)
	result = {
		"item_code": code,
		"item_name": item.get("item_name"),
		"uom": item.get("stock_uom"),
		"scope": "all warehouses" if scope is None else "your branches and the factory",
		"rows": data[:40],
		"total": total,
	}
	wanted = str(args.get("uom") or "").strip()[:60]
	if wanted:
		res = _resolve(code, wanted)
		if not res:
			result["uom_error"] = f"unit '{wanted}' is not set up for this item; answer in {item.get('stock_uom')}"
		else:
			factor = res["factor"]
			result["in_uom"] = {"uom": res["uom"], "factor": factor}
			for r in result["rows"]:
				r["qty_in_uom"] = round(r["qty"] / factor, 4)
			result["qty_in_uom"] = round(total / factor, 4)
	return result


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


# ── v4 tools: best sellers, low stock, item cost, roster, couriers, customers ──────────────────


def _branch_scope(access: Access, branch: Any) -> tuple[list[str] | None, dict[str, Any] | None]:
	"""``(profiles, None)`` to filter invoices by (``None`` = every branch) or ``(None, error)``.

	Same rule as ``get_sales``: a named branch must be one of the user's profiles; a user who may not see
	every branch is limited to their own.
	"""
	profiles = access.profiles()
	text = str(branch or "").strip()
	only = _profile_filter(text, profiles)
	if text and not only:
		return None, {"error": f"unknown branch '{text}'", "branches": list(profiles)[:30]}
	scope = [only] if only else (None if access.all_branches else list(profiles))
	if scope is not None and not scope:
		return None, {"error": "no branch is assigned to this account"}
	return scope, None


def _limit(value: Any, default: int) -> int:
	return max(1, min(int(_num(value) or default), MAX_ROWS))


def _chunks(values: list[str], size: int = 400) -> list[list[str]]:
	return [values[i : i + size] for i in range(0, len(values), size)]


def _db_bundle_columns() -> bool:
	try:
		return bool(frappe.db.has_column("Sales Invoice Item", "is_bundle_parent"))
	except Exception:
		return False


def _db_top_items(
	start: str, end: str, profiles: list[str] | None, by: str, bundles: bool
) -> list[dict[str, Any]]:
	"""Item totals of submitted Sales Invoices (returns are negative lines, so the totals are net).

	A Jarz bundle is one parent line (``is_bundle_parent`` = 1, 100% discount, amount 0) plus child lines
	holding the real items and the money: only the children are counted.
	"""
	cond = "and si.pos_profile in %(profiles)s" if profiles is not None else ""
	parent = "and coalesce(sii.is_bundle_parent, 0) = 0" if bundles else ""
	order = "total_amount" if by == "amount" else "total_qty"
	# nosemgrep: frappe-sql-format-injection -- only code-built fragments are interpolated; values are bound
	return frappe.db.sql(
		f"""select sii.item_code, max(sii.item_name) as item_name, max(sii.stock_uom) as uom,
		coalesce(sum(sii.stock_qty), 0) as total_qty, coalesce(sum(sii.base_net_amount), 0) as total_amount
		from `tabSales Invoice Item` sii
		join `tabSales Invoice` si on si.name = sii.parent
		where si.docstatus = 1 and si.posting_date between %(start)s and %(end)s {cond} {parent}
		group by sii.item_code order by {order} desc limit 1000""",
		{"start": start, "end": end, "profiles": tuple(profiles or ())},
		as_dict=True,
	)


def _db_bundles_sold(start: str, end: str, profiles: list[str] | None) -> list[dict[str, Any]]:
	cond = "and si.pos_profile in %(profiles)s" if profiles is not None else ""
	# nosemgrep: frappe-sql-format-injection -- only a code-built fragment is interpolated; values are bound
	return frappe.db.sql(
		f"""select sii.item_code, max(sii.item_name) as item_name, coalesce(sum(sii.qty), 0) as bundle_qty
		from `tabSales Invoice Item` sii
		join `tabSales Invoice` si on si.name = sii.parent
		where si.docstatus = 1 and si.posting_date between %(start)s and %(end)s {cond}
		and coalesce(sii.is_bundle_parent, 0) = 1
		group by sii.item_code order by bundle_qty desc limit 10""",
		{"start": start, "end": end, "profiles": tuple(profiles or ())},
		as_dict=True,
	)


def tool_get_top_items(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	try:
		start, end = _range(args)
	except ValueError as exc:
		return {"error": str(exc)}
	scope, error = _branch_scope(access, args.get("branch"))
	if error:
		return error
	by = "amount" if str(args.get("by") or "qty").strip().lower() in ("amount", "value", "sales") else "qty"
	limit = _limit(args.get("limit"), 10)
	bundles = _db_bundle_columns()
	rows = [r for r in _db_top_items(start, end, scope, by, bundles) if _num(r.get("total_qty")) > 0 or _num(r.get("total_amount")) > 0]
	total_qty = sum(max(_num(r.get("total_qty")), 0.0) for r in rows)
	total_amount = sum(max(_num(r.get("total_amount")), 0.0) for r in rows)
	denominator = total_amount if by == "amount" else total_qty
	key = "total_amount" if by == "amount" else "total_qty"
	rows.sort(key=lambda r: -_num(r.get(key)))
	items = [
		{
			"item_code": r["item_code"],
			"item_name": r.get("item_name"),
			"qty": round(_num(r.get("total_qty")), 3),
			"uom": r.get("uom"),
			"net_amount": round(_num(r.get("total_amount")), 2),
			"share_pct": round(_num(r.get(key)) / denominator * 100, 1) if denominator > 0 else None,
		}
		for r in rows[:limit]
	]
	result: dict[str, Any] = {
		"date_from": start,
		"date_to": end,
		"ranked_by": by,
		"items": items,
		"distinct_items": len(rows),
		"total": len(rows),
		"truncated": len(rows) > limit,
		"total_qty": round(total_qty, 3),
		"total_net_amount": round(total_amount, 2),
		"note": "net of returns; a bundle is counted by the items inside it (its parent line is left out); amounts in EGP",
	}
	if bundles:
		try:
			result["bundles_sold"] = [
				{"bundle": r.get("item_name") or r["item_code"], "qty": round(_num(r.get("bundle_qty")), 3)}
				for r in _db_bundles_sold(start, end, scope)[:5]
			]
		except Exception as exc:
			_log("top items bundles", exc)
	return result


# -- low stock --

#: Stock Entry purposes that USE stock up. Material Transfer / Send to Warehouse are deliberately absent:
#: moving stock between warehouses is not consumption. ``Material Transfer for Manufacture`` is the draw
#: on the store when a Work Order pulls its ingredients into WIP.
CONSUMING_ENTRY_PURPOSES = (
	"Material Issue",
	"Manufacture",
	"Repack",
	"Material Consumption for Manufacture",
	"Material Transfer for Manufacture",
)
CONSUMING_SALES_VOUCHERS = ("Sales Invoice", "POS Invoice", "Delivery Note")


def _factory_warehouses() -> list[str]:
	"""The factory raw-material store (ERPNext's default) and the finished-goods store."""
	out: list[str] = []
	try:
		from jarz_pos.utils.warehouse_utils import default_stock_warehouse

		default = default_stock_warehouse(
			frappe.db.get_single_value("Global Defaults", "default_company")
		)
		if default:
			out.append(str(default))
	except Exception:
		pass
	try:
		from jarz_pos.api import transfer

		fg = transfer._get_default_fg_warehouse()
		if fg:
			out.append(str(fg))
	except Exception:
		pass
	return list(dict.fromkeys(out))


_FACTORY_WORDS = ("factory", "raw", "المصنع", "مصنع", "خامات", "الخامات", "مواد خام")


def _is_factory_word(text: str) -> bool:
	needle = _digits(text).casefold()
	return any(w in needle for w in _FACTORY_WORDS)


def _factory_scope(scope: list[str] | None) -> list[str]:
	"""Factory raw-material warehouse(s) (name holds "raw material") + the factory stores, within ``scope``."""
	try:
		raw = _db_warehouses_like("raw material")
	except Exception:
		raw = []
	found = list(dict.fromkeys([*raw, *_factory_warehouses()]))
	return [w for w in found if scope is None or w in scope]


def _db_excluded_warehouses() -> set[str]:
	"""Transit-type warehouses and the company WIP store: stock passing through, never "low"."""
	out: set[str] = set()
	try:
		out.update(frappe.get_all("Warehouse", filters={"warehouse_type": "Transit"}, pluck="name", limit_page_length=0))
		company = frappe.db.get_single_value("Global Defaults", "default_company")
		wip = frappe.db.get_value("Company", company, "default_wip_warehouse") if company else None
		if wip:
			out.add(str(wip))
	except Exception:
		pass
	return out


def _db_warehouses_like(text: str) -> list[str]:
	needle = text.casefold()
	rows = frappe.get_all("Warehouse", filters={"disabled": 0, "is_group": 0}, pluck="name", limit_page_length=0)
	return [w for w in rows if needle in str(w).casefold()]


def _db_usage(start: str, end: str, warehouses: list[str] | None) -> list[dict[str, Any]]:
	"""Quantity taken out of each (item, warehouse) by consumption only: sales, issues, manufacture."""
	if warehouses is not None and not warehouses:
		return []
	cond = "and sle.warehouse in %(warehouses)s" if warehouses is not None else ""
	# nosemgrep: frappe-sql-format-injection -- only a code-built fragment is interpolated; values are bound
	return frappe.db.sql(
		f"""select sle.item_code, sle.warehouse, sum(-sle.actual_qty) as used
		from `tabStock Ledger Entry` sle
		left join `tabStock Entry` se on sle.voucher_type = 'Stock Entry' and se.name = sle.voucher_no
		where coalesce(sle.is_cancelled, 0) = 0 and sle.actual_qty < 0
		and sle.posting_date between %(start)s and %(end)s {cond}
		and (sle.voucher_type in %(vouchers)s
			or (sle.voucher_type = 'Stock Entry' and se.purpose in %(purposes)s))
		group by sle.item_code, sle.warehouse having used > 0""",
		{
			"start": start,
			"end": end,
			"warehouses": tuple(warehouses or ()),
			"vouchers": CONSUMING_SALES_VOUCHERS,
			"purposes": CONSUMING_ENTRY_PURPOSES,
		},
		as_dict=True,
	)


def _db_reorder_levels() -> list[dict[str, Any]]:
	return frappe.get_all(
		"Item Reorder",
		filters={"parenttype": "Item", "warehouse_reorder_level": [">", 0]},
		fields=["parent", "warehouse", "warehouse_reorder_level"],
		limit_page_length=0,
	)


def _db_bins_of(codes: list[str]) -> list[dict[str, Any]]:
	out: list[dict[str, Any]] = []
	for chunk in _chunks(codes):
		out.extend(
			frappe.get_all(
				"Bin",
				filters={"item_code": ["in", chunk]},
				fields=["item_code", "warehouse", "actual_qty", "valuation_rate"],
				limit_page_length=0,
			)
		)
	return out


def _items_of(codes: list[str]) -> dict[str, dict[str, Any]]:
	out: dict[str, dict[str, Any]] = {}
	for chunk in _chunks(codes):
		out.update(_db_items_by_codes(chunk))
	return out


def _low_stock_warehouses(access: Access, args: dict[str, Any]) -> tuple[list[str] | None, dict[str, Any] | None]:
	"""Warehouses to look at: the one asked for, else the factory stores + the user's branches.

	``None`` = no filter (a manager with no hint reads every warehouse; only items that are USED or carry a
	reorder level can show up, so unused stores do not flood the answer). Never wider than ``stock_scope``.
	"""
	scope = access.stock_scope()
	like = str(args.get("warehouse") or "").strip()[:60]
	if like:
		found = _factory_scope(scope) if _is_factory_word(like) else _db_warehouses_like(like)
		if scope is not None:
			found = [w for w in found if w in scope]
		if not found:
			return None, {"error": f"no warehouse of yours matches '{like}'"}
		return found, None
	# No warehouse named: the factory (raw-material store + factory stores), not the branches' finished jars.
	factory = _factory_scope(scope)
	if factory:
		return factory, None
	if args.get("factory_only"):
		return [], None
	return scope, None


def tool_get_low_stock(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	days = max(1, min(int(_num(args.get("days")) or 14), 90))
	cover_limit = max(0.5, min(_num(args.get("cover_days")) or 7.0, 60.0))
	limit = _limit(args.get("limit"), 10)
	whs, error = _low_stock_warehouses(access, args)
	if error:
		return error
	today = str(frappe.utils.nowdate())
	start = str(frappe.utils.add_days(today, -days))
	allowed = None if whs is None else set(whs)
	excluded = _db_excluded_warehouses()

	def ok(wh: Any) -> bool:
		return bool(wh) and wh not in excluded and (allowed is None or wh in allowed)

	usage = {(r["item_code"], r["warehouse"]): _num(r.get("used")) for r in _db_usage(start, today, whs) if ok(r.get("warehouse"))}
	reorder: dict[tuple[str, str], float] = {}
	try:
		for r in _db_reorder_levels():
			if ok(r.get("warehouse")):
				key = (r["parent"], r["warehouse"])
				reorder[key] = max(reorder.get(key, 0.0), _num(r.get("warehouse_reorder_level")))
	except Exception as exc:
		_log("low stock reorder levels", exc)
	pairs = set(usage) | set(reorder)
	codes = sorted({c for c, _w in pairs})
	if not codes:
		return {"items": [], "days": days, "cover_days": cover_limit, "flagged": 0, "note": "no usage or reorder level found"}
	qty = {(b["item_code"], b["warehouse"]): _num(b.get("actual_qty")) for b in _db_bins_of(codes)}
	names = _items_of(codes)
	flagged: list[dict[str, Any]] = []
	for code, wh in pairs:
		item = names.get(code)
		if not item or _made_to_order(item):
			continue
		on_hand = qty.get((code, wh), 0.0)
		avg_daily = usage.get((code, wh), 0.0) / days
		cover = (max(on_hand, 0.0) / avg_daily) if avg_daily > 0 else None
		level = reorder.get((code, wh))
		below_cover = cover is not None and cover < cover_limit
		below_reorder = bool(level) and on_hand <= level
		if not (below_cover or below_reorder):
			continue
		flagged.append(
			{
				"item_code": code,
				"item_name": item.get("item_name"),
				"warehouse": wh,
				"qty": round(on_hand, 3),
				"uom": item.get("stock_uom"),
				"avg_daily": round(avg_daily, 3),
				"cover_days": round(cover, 1) if cover is not None else None,
				"reorder_level": level,
				"below_reorder_level": below_reorder,
				"negative_stock": on_hand < 0,
			}
		)
	flagged.sort(key=lambda r: (r["cover_days"] if r["cover_days"] is not None else 10**9, r["qty"]))
	return {
		"items": flagged[:limit],
		"flagged": len(flagged),
		"total": len(flagged),
		"truncated": len(flagged) > limit,
		"days": days,
		"cover_days": cover_limit,
		"note": (
			f"cover_days = on hand / average daily usage over the last {days} days; usage = sales, issues and "
			"manufacture only (transfers between warehouses are not usage)"
		),
	}


# -- item cost --


def _db_cost_bins(codes: list[str], scope: list[str] | None) -> list[dict[str, Any]]:
	rows = _db_bins_of(codes)
	if scope is not None:
		rows = [r for r in rows if r["warehouse"] in scope]
	return rows


def _db_item_rates(codes: list[str]) -> dict[str, dict[str, Any]]:
	out: dict[str, dict[str, Any]] = {}
	for chunk in _chunks(codes):
		for r in frappe.get_all(
			"Item",
			filters={"name": ["in", chunk]},
			fields=["name", "valuation_rate", "last_purchase_rate"],
			limit_page_length=0,
		):
			out[r["name"]] = r
	return out


def _cost_rates(codes: list[str], scope: list[str] | None) -> dict[str, tuple[float | None, str]]:
	"""``{item: (rate, source)}``: Bin valuation weighted by qty over the warehouses holding stock, then
	Item valuation rate, then last purchase rate; ``(None, "missing")`` when none is set."""
	weighted: dict[str, list[float]] = {}
	for b in _db_cost_bins(codes, scope):
		q, rate = _num(b.get("actual_qty")), _num(b.get("valuation_rate"))
		if q > 0 and rate > 0:
			acc = weighted.setdefault(b["item_code"], [0.0, 0.0])
			acc[0] += q * rate
			acc[1] += q
	fallback = _db_item_rates(codes)
	out: dict[str, tuple[float | None, str]] = {}
	for code in codes:
		if code in weighted and weighted[code][1] > 0:
			out[code] = (weighted[code][0] / weighted[code][1], "bin_valuation")
			continue
		row = fallback.get(code) or {}
		if _num(row.get("valuation_rate")) > 0:
			out[code] = (_num(row["valuation_rate"]), "item_valuation_rate")
		elif _num(row.get("last_purchase_rate")) > 0:
			out[code] = (_num(row["last_purchase_rate"]), "last_purchase_rate")
		else:
			out[code] = (None, "missing")
	return out


def tool_get_item_cost(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	code = str(args.get("item_code") or "").strip()
	qty = _num(args.get("qty") if args.get("qty") is not None else 1)
	if not code:
		return {"error": "item_code is required"}
	if not 0 < qty <= 100_000:
		return {"error": "qty must be between 0 and 100,000"}
	recipe = tool_get_recipe(access, {"item_code": code, "qty": qty, "explode": True})
	if recipe.get("error"):
		return recipe
	leaves = recipe.get("leaves") or []
	# get_recipe stops at MAX_RECIPE_DEPTH (says so in `note`) and lists at most 50 leaves.
	truncated = bool(recipe.get("note")) or len(leaves) >= 50
	rates = _cost_rates([lf["item_code"] for lf in leaves], access.stock_scope())
	lines: list[dict[str, Any]] = []
	total = 0.0
	missing: list[str] = []
	for lf in leaves:
		rate, source = rates.get(lf["item_code"], (None, "missing"))
		cost = _num(lf.get("qty")) * rate if rate is not None else None
		if rate is None:
			missing.append(lf.get("item_name") or lf["item_code"])
		else:
			total += cost or 0.0
		lines.append(
			{
				"item_code": lf["item_code"],
				"item_name": lf.get("item_name"),
				"qty": lf.get("qty"),
				"uom": lf.get("uom"),
				"rate": round(rate, 4) if rate is not None else None,
				"rate_source": source,
				"cost": round(cost, 4) if cost is not None else None,
			}
		)
	lines.sort(key=lambda r: -(r["cost"] or 0.0))
	unit_cost = total / qty
	price_res = tool_get_item_price(access, {"item_code": code})
	price = price_res.get("rate") if not price_res.get("error") else None
	price = _num(price) if price else None
	margin = (price - unit_cost) if price else None
	return {
		"item_code": code,
		"item_name": recipe.get("item_name"),
		"for_qty": qty,
		"bom": recipe.get("bom"),
		"lines": lines[:50],
		"total_cost": round(total, 2),
		"unit_cost": round(unit_cost, 2),
		"selling_price": round(price, 2) if price else None,
		"price_list": price_res.get("price_list"),
		"margin": round(margin, 2) if margin is not None else None,
		"margin_pct": round(margin / price * 100, 1) if margin is not None and price else None,
		"missing_rates": missing,
		"complete": not missing and not truncated,
		"truncated": truncated,
		"note": (
			"ingredient cost only (no labour, packaging not in the recipe, or overhead); rate = stock valuation, "
			"else item valuation rate, else last purchase rate"
			+ ("; cost is UNDER-stated because some ingredients have no rate" if missing else "")
			+ (f"; INCOMPLETE: {recipe.get('note') or 'the recipe has 50+ ingredients and only the first 50 are priced'}" if truncated else "")
		),
	}


# -- roster --


def _db_roster_month(month: str, location: str | None) -> dict[str, Any]:
	"""The roster screen's own month read (it applies the caller's branch scope itself)."""
	from jarz_pos.services import roster as roster_service

	roster_service.ensure_roster_access()
	return roster_service.get_month(month=month, shift_location=location)


def _db_shift_location(branch: str, profiles: dict[str, str]) -> tuple[str | None, bool]:
	"""``(shift_location, found)`` for a branch given as a POS profile or a Shift Location name."""
	only = _profile_filter(branch, profiles)
	if only:
		try:
			loc = frappe.db.get_value("POS Profile", only, "custom_shift_location")
		except Exception:
			loc = None
		if loc:
			return str(loc), True
	needle = branch.casefold()
	for name in frappe.get_all("Shift Location", pluck="name", limit_page_length=0):
		if needle in str(name).casefold():
			return str(name), True
	return None, False


def _db_checkins(employees: list[str], day: str) -> dict[str, dict[str, Any]]:
	"""Check-ins of the roster day = 04:00 that day to 04:00 the next (a 00:35 punch is the previous
	night's shift, or this day's late shift going out; it never counts as this day's first IN)."""
	out: dict[str, dict[str, Any]] = {}
	for chunk in _chunks(employees):
		rows = frappe.db.sql(
			"""select employee, min(case when log_type = 'IN' then time end) as first_in,
			max(case when log_type = 'OUT' then time end) as last_out
			from `tabEmployee Checkin` where employee in %(employees)s
			and time >= %(from_time)s and time < %(to_time)s
			group by employee""",
			{
				"employees": tuple(chunk),
				"from_time": f"{day} 04:00:00",
				"to_time": f"{frappe.utils.add_days(day, 1)} 04:00:00",
			},
			as_dict=True,
		)
		out.update({r["employee"]: r for r in rows})
	return out


def _hhmm(value: Any) -> str | None:
	text = str(value or "")
	return text[11:16] if len(text) >= 16 else (text or None)


def tool_get_roster(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	try:
		day = _date_arg(args.get("date"), "date")
	except ValueError as exc:
		return {"error": str(exc)}
	branch = str(args.get("branch") or "").strip()[:60]
	location = None
	if branch:
		location, found = _db_shift_location(branch, access.profiles())
		if not found:
			return {"error": f"unknown branch '{branch}'"}
	data = _db_roster_month(day[:7], location)
	if not data.get("hrms_available", True):
		return {"error": str(data.get("notice") or "no roster on this site")}
	groups: dict[str, dict[str, Any]] = {}
	employees = data.get("employees") or []
	for emp in employees:
		cell = (emp.get("days") or {}).get(day) or {}
		off = cell.get("day_off")
		if not off and not cell.get("shift_type"):
			continue
		place = cell.get("shift_location") or (emp.get("shift_locations") or ["-"])[0]
		# The screen's location filter keeps anyone with ANY shift at that location in the month, so a
		# colleague covering elsewhere today would otherwise show up under the other branch.
		if location and str(place).casefold() != location.casefold():
			continue
		group = groups.setdefault(place, {"branch": place, "working": [], "off": []})
		name = emp.get("employee_name") or emp.get("employee")
		if off:
			group["off"].append(
				{
					"name": name,
					"off_type": off.get("off_type"),
					"covered_by": off.get("covered_by_name") or off.get("covered_by"),
					"cover_shift": off.get("cover_shift_type"),
					"_employee": emp.get("employee"),
				}
			)
		else:
			group["working"].append(
				{
					"name": name,
					"shift": cell.get("shift_type"),
					"hours": cell.get("hours"),
					"courier": bool(emp.get("is_courier")),
					"_employee": emp.get("employee"),
				}
			)
	checkins: dict[str, dict[str, Any]] | None
	try:
		working = [w["_employee"] for g in groups.values() for w in g["working"]]
		checkins = _db_checkins(working, day) if working else {}
	except Exception as exc:
		_log("roster checkins", exc)
		checkins = None
	rows = []
	for place in sorted(groups)[:12]:
		group = groups[place]
		for w in group["working"]:
			emp = w.pop("_employee", None)
			if checkins is not None:
				got = checkins.get(emp)
				w["checked_in"] = bool(got and got.get("first_in"))
				if got and got.get("first_in"):
					w["first_in"] = _hhmm(got["first_in"])
		for o in group["off"]:
			o.pop("_employee", None)
		rows.append(
			{
				"branch": place,
				"working_count": len(group["working"]),
				"off_count": len(group["off"]),
				"checked_in_count": sum(1 for w in group["working"] if w.get("checked_in")) if checkins is not None else None,
				"working": group["working"][:25],
				"off": group["off"][:15],
				"truncated": len(group["working"]) > 25 or len(group["off"]) > 15,
			}
		)
	return {
		"date": day,
		"branches": rows,
		"total": len(groups),
		"truncated": len(groups) > 12,
		"checkins_available": checkins is not None,
		"note": "from the shift roster; 'off' = day off recorded (with who covers), checked_in = an Employee Checkin exists that day",
	}


# -- couriers --


def _db_state_column() -> str | None:
	for field in ("custom_sales_invoice_state", "sales_invoice_state"):
		try:
			if frappe.db.has_column("Sales Invoice", field):
				return field
		except Exception:
			continue
	return None


def _db_courier_rows(start: str, end: str, profiles: list[str] | None, state: str | None) -> list[dict[str, Any]]:
	cond = "and si.pos_profile in %(profiles)s" if profiles is not None else ""
	delivered = f"coalesce(si.`{state}`, '') = 'Delivered'" if state else "si.custom_delivered_at is not null"
	failed = "and coalesce(si.custom_delivery_failure_reason, '') <> ''"
	# nosemgrep: frappe-sql-format-injection -- the state column is one of two code-side names; values are bound
	return frappe.db.sql(
		f"""select si.custom_courier_party_type as party_type, si.custom_courier_party as party,
		coalesce(max(e.employee_name), max(s.supplier_name), si.custom_courier_party) as courier,
		count(*) as assigned,
		coalesce(sum(case when {delivered} then 1 else 0 end), 0) as delivered,
		coalesce(sum(case when not ({delivered}) {failed} then 1 else 0 end), 0) as failed,
		coalesce(sum(case when {delivered} then coalesce(ct.amount, 0) else 0 end), 0) as collected,
		coalesce(sum(case when {delivered} then coalesce(ct.unsettled, 0) else 0 end), 0) as unsettled
		from `tabSales Invoice` si
		left join `tabEmployee` e on si.custom_courier_party_type = 'Employee' and e.name = si.custom_courier_party
		left join `tabSupplier` s on si.custom_courier_party_type = 'Supplier' and s.name = si.custom_courier_party
		left join (
			select reference_invoice, sum(amount) as amount,
			sum(case when status = 'Unsettled' then amount else 0 end) as unsettled
			from `tabCourier Transaction` group by reference_invoice
		) ct on ct.reference_invoice = si.name
		where si.docstatus = 1 and si.is_return = 0 and coalesce(si.custom_courier_party, '') <> ''
		and si.posting_date between %(start)s and %(end)s {cond}
		group by si.custom_courier_party_type, si.custom_courier_party
		order by delivered desc limit 60""",
		{"start": start, "end": end, "profiles": tuple(profiles or ())},
		as_dict=True,
	)


def tool_get_courier_stats(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	try:
		start, end = _range(args)
	except ValueError as exc:
		return {"error": str(exc)}
	scope, error = _branch_scope(access, args.get("branch"))
	if error:
		return error
	state = _db_state_column()
	rows = _db_courier_rows(start, end, scope, state)
	couriers = [
		{
			"courier": r.get("courier") or r.get("party"),
			"type": r.get("party_type"),
			"orders": int(_num(r.get("assigned"))),
			"delivered": int(_num(r.get("delivered"))),
			"failed": int(_num(r.get("failed"))),
			"collected_amount": round(_num(r.get("collected")), 2),
			"unsettled_amount": round(_num(r.get("unsettled")), 2),
		}
		for r in rows
	]
	couriers.sort(key=lambda r: -r["delivered"])
	return {
		"date_from": start,
		"date_to": end,
		"couriers": couriers[:MAX_ROWS],
		"courier_count": len(couriers),
		"total": len(couriers),
		"truncated": len(couriers) > MAX_ROWS,
		"total_delivered": sum(c["delivered"] for c in couriers),
		"total_failed": sum(c["failed"] for c in couriers),
		"total_collected": round(sum(c["collected_amount"] for c in couriers), 2),
		"note": (
			"orders are grouped by invoice date; collected_amount = the order cash the courier carries "
			"(Courier Transaction) on delivered orders, prepaid orders carry 0; unsettled_amount = part of it "
			"not yet handed in; failed = a delivery failure reason is recorded and it is not delivered"
		),
	}


# -- customers --


def _db_customers_in_period(start: str, end: str, profiles: list[str] | None) -> list[dict[str, Any]]:
	cond = "and pos_profile in %(profiles)s" if profiles is not None else ""
	# nosemgrep: frappe-sql-format-injection -- only a code-built fragment is interpolated; values are bound
	return frappe.db.sql(
		f"""select customer, max(customer_name) as customer_name,
		coalesce(sum(case when is_return = 0 then 1 else 0 end), 0) as orders,
		coalesce(sum(base_net_total), 0) as amount
		from `tabSales Invoice`
		where docstatus = 1 and posting_date between %(start)s and %(end)s {cond}
		group by customer having orders > 0 limit 20000""",
		{"start": start, "end": end, "profiles": tuple(profiles or ())},
		as_dict=True,
	)


def _db_first_order_dates(customers: list[str]) -> dict[str, str]:
	"""First submitted non-return invoice date ever, per customer (all branches)."""
	out: dict[str, str] = {}
	for chunk in _chunks(customers, 500):
		rows = frappe.db.sql(
			"""select customer, min(posting_date) as first_date from `tabSales Invoice`
			where docstatus = 1 and is_return = 0 and customer in %(customers)s group by customer""",
			{"customers": tuple(chunk)},
			as_dict=True,
		)
		out.update({r["customer"]: str(r["first_date"])[:10] for r in rows})
	return out


def tool_get_customer_stats(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	try:
		start, end = _range(args)
	except ValueError as exc:
		return {"error": str(exc)}
	scope, error = _branch_scope(access, args.get("branch"))
	if error:
		return error
	limit = _limit(args.get("limit"), 10)
	rows = [r for r in _db_customers_in_period(start, end, scope) if int(_num(r.get("orders"))) > 0]
	first = _db_first_order_dates([r["customer"] for r in rows]) if rows else {}
	new = [r for r in rows if start <= first.get(r["customer"], "") <= end]
	rows.sort(key=lambda r: -_num(r.get("amount")))
	return {
		"date_from": start,
		"date_to": end,
		"customers": len(rows),
		"total": len(rows),
		"truncated": len(rows) > limit,
		"new_customers": len(new),
		"returning_customers": len(rows) - len(new),
		"orders": sum(int(_num(r.get("orders"))) for r in rows),
		"net_amount": round(sum(_num(r.get("amount")) for r in rows), 2),
		"top_customers": [
			{
				"customer": r.get("customer_name") or r["customer"],
				"orders": int(_num(r.get("orders"))),
				"net_amount": round(_num(r.get("amount")), 2),
				"is_new": r in new,
			}
			for r in rows[:limit]
		],
		"note": "new = the customer's first ever order falls inside the period (any branch); amounts net of returns, EGP",
	}


def _resolve(code: str, spoken: str | None) -> dict[str, Any] | None:
	"""``{uom, factor, how}`` (stock units per one of ``spoken``) or None when the item has no such unit."""
	try:
		res = _units().resolve_uom(code, spoken)
	except Exception as exc:
		_log("resolve_uom", exc)
		return None
	if not res or not _num(res.get("factor")):
		return None
	return res


def tool_convert_units(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	code = str(args.get("item_code") or "").strip()
	from_uom = str(args.get("from_uom") or "").strip()[:60] or None
	to_uom = str(args.get("to_uom") or "").strip()[:60] or None
	if not code:
		return {"error": "item_code is required"}
	if args.get("qty") in (None, ""):
		return {"error": "qty is required"}
	qty = _num(args.get("qty"))
	if not 0 <= qty <= 1_000_000_000:
		return {"error": "qty is out of range"}
	item = _db_items_by_codes([code]).get(code)
	if not item:
		return {"error": "item not found", "item_code": code}
	stock_uom = item.get("stock_uom")
	src = _resolve(code, from_uom)
	if not src:
		return {
			"error": f"unit '{from_uom}' is not set up for this item",
			"item_code": code,
			"stock_uom": stock_uom,
			"hint": "tell the user the unit is not set up and ask how many "
			f"{stock_uom} are in one {from_uom}",
		}
	dst = _resolve(code, to_uom)
	if not dst:
		return {
			"error": f"unit '{to_uom}' is not set up for this item",
			"item_code": code,
			"stock_uom": stock_uom,
			"hint": f"ask how many {stock_uom} are in one {to_uom}",
		}
	stock_qty = qty * _num(src["factor"])
	out = stock_qty / _num(dst["factor"])
	result = {
		"item_code": code,
		"item_name": item.get("item_name"),
		"qty": qty,
		"from_uom": src["uom"],
		"from_factor": _num(src["factor"]),
		"stock_qty": round(stock_qty, 6),
		"stock_uom": stock_uom,
		"to_uom": dst["uom"],
		"to_factor": _num(dst["factor"]),
		"result": round(out, 6),
	}
	if src.get("how") in ("word", "global") or dst.get("how") in ("word", "global"):
		result["note"] = "unit matched by word or the global conversion table, not an exact Item unit row"
	try:
		if _units().is_whole(dst["uom"]):
			result["rounded_up"] = math.ceil(round(out, 6))
			result["rounded_down"] = math.floor(round(out, 6))
	except Exception as exc:
		_log("is_whole", exc)
	return result


def _db_parents_using(code: str) -> list[dict[str, Any]]:
	"""BOM Item rows of the default active submitted BOMs that consume ``code``."""
	rows = frappe.get_all(
		"BOM Item",
		filters={"item_code": code, "parenttype": "BOM"},
		fields=["parent", "qty", "uom", "stock_qty", "stock_uom", "conversion_factor"],
		limit_page_length=0,
	)
	names = list(dict.fromkeys(r["parent"] for r in rows))
	if not names:
		return []
	boms = frappe.get_all(
		"BOM",
		filters={"name": ["in", names], "is_default": 1, "is_active": 1, "docstatus": 1},
		fields=["name", "item", "quantity", "uom"],
		limit_page_length=0,
	)
	by_name = {b["name"]: b for b in boms}
	out = []
	for r in rows:
		b = by_name.get(r["parent"])
		if b:
			out.append({**r, "bom": b["name"], "parent_item": b["item"], "bom_quantity": b["quantity"], "bom_uom": b.get("uom")})
	return out


def tool_get_where_used(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	code = str(args.get("item_code") or "").strip()
	if not code:
		return {"error": "item_code is required"}
	item = _db_items_by_codes([code]).get(code)
	if not item:
		return {"error": "item not found", "item_code": code}
	own = _db_default_boms([code]).get(code)
	own_yield = None
	if own:
		own_yield = _effective_yield(code, own)[0]
	rows = _db_parents_using(code)
	parents = _db_items_by_codes(list(dict.fromkeys(r["parent_item"] for r in rows)))
	used = []
	for r in rows:
		parent = parents.get(r["parent_item"])
		if not parent:
			continue  # a disabled product no longer matters
		bom_qty = _num(r.get("bom_quantity")) or 1.0
		line_stock = _num(r.get("stock_qty")) or _num(r.get("qty")) * (_num(r.get("conversion_factor")) or 1.0)
		per_unit = line_stock / bom_qty
		entry = {
			"parent_code": r["parent_item"],
			"parent_name": parent.get("item_name"),
			"parent_uom": parent.get("stock_uom"),
			"bom": r["bom"],
			"parent_yield": bom_qty,
			"qty_per_run": round(line_stock, 6),
			"qty_per_unit": round(per_unit, 6),
			"uom": r.get("stock_uom") or item.get("stock_uom"),
		}
		if own_yield and per_unit > 0:
			# one batch of this item feeds this many units of the parent
			entry["parents_per_batch"] = round(own_yield / per_unit, 4)
		used.append(entry)
	used.sort(key=lambda e: (str(e["parent_name"] or ""), e["parent_code"]))
	shown = used[:MAX_ROWS]
	result: dict[str, Any] = {
		"item_code": code,
		"item_name": item.get("item_name"),
		"uom": item.get("stock_uom"),
		"used_in": shown,
		"total": len(used),
		"truncated": len(used) > len(shown),
	}
	if own:
		result["batch_yield"] = own_yield
		result["batch_uom"] = item.get("stock_uom")
	return result


def _tasks_api() -> Any:
	"""The task board endpoints, called in-process (their own permission checks apply)."""
	from jarz_pos.api import tasks

	return tasks


def _clip(value: Any, limit: int) -> str:
	text = " ".join(str(value or "").split())
	return text if len(text) <= limit else text[: limit - 1] + "…"


def tool_get_tasks(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	assigned = str(args.get("assigned_to") or "").strip()[:80]
	status = str(args.get("status") or "").strip()[:30]
	search = str(args.get("search") or "").strip()[:80]
	overdue_only = args.get("overdue_only") in (True, 1, "1", "true", "True")
	limit = max(1, min(int(_num(args.get("limit")) or 15), 20))
	call: dict[str, Any] = {"view": "all", "overdue_only": 1 if overdue_only else 0, "search": search or None}
	if "@" in assigned:
		call["assigned_to"] = assigned
	board = _tasks_api().get_board(**call)
	columns = board.get("columns") or {}
	if status:
		wanted = [k for k in columns if k.casefold() == status.casefold()]
		if not wanted:
			return {"error": f"unknown status '{status}'", "statuses": list(columns)}
		columns = {k: columns[k] for k in wanted}
	needle = assigned.casefold() if assigned and "@" not in assigned else ""
	rows: list[dict[str, Any]] = []
	for col, cards in columns.items():
		for c in cards:
			if needle and needle not in f"{c.get('assigned_to_name') or ''} {c.get('assigned_to') or ''}".casefold():
				continue
			rows.append(
				{
					"name": c.get("name"),
					"title": c.get("title"),
					"assignee": c.get("assigned_to_name") or c.get("assigned_to"),
					"status": c.get("status") or col,
					"priority": c.get("priority"),
					"due": c.get("due_date"),
					"overdue": bool(c.get("is_overdue")),
					"subtasks_done": int(_num(c.get("subtasks_done"))),
					"subtasks_total": int(_num(c.get("subtasks_total"))),
				}
			)
	rows.sort(key=lambda r: (not r["overdue"], r["due"] or "9999-99-99", str(r["title"] or "")))
	shown = rows[:limit]
	by_status: dict[str, int] = {}
	for r in rows:
		by_status[r["status"]] = by_status.get(r["status"], 0) + 1
	return {
		"tasks": shown,
		"total": len(rows),
		"truncated": len(rows) > len(shown),
		"by_status": by_status,
		"overdue": sum(1 for r in rows if r["overdue"]),
		"note": "Done tasks are shown for the last 30 days only; archived tasks are not included.",
	}


def tool_get_task_detail(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	name = str(args.get("name") or "").strip()[:140]
	if not name:
		return {"error": "name is required (find it with get_tasks)"}
	try:
		data = _tasks_api().get_task(name)
	except frappe.PermissionError:
		raise
	except Exception as exc:
		if type(exc).__name__ in ("DoesNotExistError", "DoesNotExist"):
			return {"error": "task not found", "name": name}
		raise
	t = data.get("task") or {}
	subs = data.get("subtasks") or []
	entries = data.get("entries") or []
	return {
		"name": t.get("name") or name,
		"title": t.get("title"),
		"status": t.get("status"),
		"priority": t.get("priority"),
		"assignee": t.get("assigned_to_name") or t.get("assigned_to"),
		"created_by": t.get("created_by_name") or t.get("created_by"),
		"due": t.get("due_date"),
		"overdue": bool(t.get("is_overdue")),
		"branch": t.get("branch"),
		"description": _clip(t.get("description"), 600),
		"started_on": t.get("started_on"),
		"completed_on": t.get("completed_on"),
		"archived": bool(t.get("archived")),
		"subtasks_done": sum(1 for x in subs if x.get("is_done")),
		"subtasks_total": len(subs),
		"subtasks": [
			{
				"title": _clip(x.get("title"), 120),
				"assignee": x.get("assigned_to_name") or x.get("assigned_to"),
				"done": bool(x.get("is_done")),
				"due": x.get("due_date"),
				"overdue": bool(x.get("is_overdue")),
			}
			for x in subs[:MAX_ROWS]
		],
		"entries_total": len(entries),
		"last_entries": [
			{
				"kind": e.get("kind"),
				"by": e.get("author_name") or e.get("author"),
				"at": e.get("creation"),
				"event": e.get("event"),
				"text": _clip(e.get("content"), 300),
			}
			for e in entries[-5:]
		],
	}


def tool_get_owner_loans(access: Access, args: dict[str, Any]) -> dict[str, Any]:
	"""What the company owes the owner (short / long term) and the latest movements. Recorders only."""
	from jarz_pos.api import owner_loans as owner_loans_api

	owner_loans.require_recorder(access.user)
	lender_en, _ar = owner_loans.lender_names()
	by_term = {o["term"]: o for o in owner_loans.payment_options()}
	short = _num((by_term.get("short") or {}).get("balance"))
	long_ = _num((by_term.get("long") or {}).get("balance"))
	rows, total = owner_loans_api.statement_rows(limit=10)
	return {
		"lender": lender_en,
		"short_term_owed": round(short, 2),
		"long_term_owed": round(long_, 2),
		"total_owed": round(short + long_, 2),
		"currency": "EGP",
		"recent": [
			{
				"date": r.get("posting_date"),
				"term": r.get("term"),
				"kind": r.get("kind"),
				"borrowed": r.get("borrowed"),
				"repaid": r.get("repaid"),
				"note": r.get("remarks"),
			}
			for r in rows
		],
		"movements_total": total,
		"note": "owed = what the company owes the owner; borrowed adds to it, repaid reduces it",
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
	"get_top_items": tool_get_top_items,
	"get_low_stock": tool_get_low_stock,
	"get_item_cost": tool_get_item_cost,
	"get_roster": tool_get_roster,
	"get_courier_stats": tool_get_courier_stats,
	"get_customer_stats": tool_get_customer_stats,
	"get_where_used": tool_get_where_used,
	"convert_units": tool_convert_units,
	"get_tasks": tool_get_tasks,
	"get_task_detail": tool_get_task_detail,
	"get_owner_loans": tool_get_owner_loans,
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
			"Default recipe (BOM) of a made item, scaled to `qty` units of the finished item in its stock unit, "
			"OR to `batches` runs of the recipe (batches wins when both are given; use it for ضربة / دفعة / "
			"N batches). `bom_yield` + `bom_uom` = what ONE batch makes (13.674 Kg for a biscuit batch, 1 for a "
			"jar); the result also shows `for_qty` and `batches`. `lines` are the direct ingredients; with "
			"explode=true (default) it also walks sub-assemblies (`sub_assemblies`) and returns the raw `leaves` totals."
		),
		"input_schema": _schema(
			{"item_code": _STR, "qty": _NUM, "batches": _NUM, "explode": {"type": "boolean"}}, ["item_code"]
		),
	},
	"get_stock": {
		"description": (
			"Stock on hand (Bin actual qty) of an item per warehouse, within what the user may see, in the item's "
			"stock unit. Pass `uom` (carton, bag, Gram, ...) to also get `qty_in_uom` in that unit."
		),
		"input_schema": _schema({"item_code": _STR, "warehouse": _STR, "uom": _STR}, ["item_code"]),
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
	"get_top_items": {
		"description": (
			"Best-selling items between two dates (YYYY-MM-DD, inclusive; 'today'/'yesterday' accepted), net of "
			"returns, ranked by quantity (by='qty', default) or net sales amount (by='amount'), with each item's "
			"share %. A bundle is counted by the items inside it, not twice. Optional branch (POS profile name)."
		),
		"input_schema": _schema(
			{
				"date_from": _STR,
				"date_to": _STR,
				"branch": _STR,
				"by": {"type": "string", "enum": ["qty", "amount"]},
				"limit": _NUM,
			},
			["date_from"],
		),
	},
	"get_low_stock": {
		"description": (
			"Items whose stock covers fewer than `cover_days` (default 7) days of average daily usage over the "
			"last `days` (default 14), plus items at or below their reorder level. Usage = sales, issues and "
			"manufacture, NOT transfers between warehouses. Default warehouses: the factory stores and the user's "
			"branches; `warehouse` narrows by name. Returns qty, uom, avg_daily, cover_days per item and warehouse."
		),
		"input_schema": _schema({"warehouse": _STR, "days": _NUM, "cover_days": _NUM, "limit": _NUM}),
	},
	"get_item_cost": {
		"description": (
			"Cost of making `qty` (default 1) of an item: its default recipe exploded to raw ingredients, each "
			"priced at stock valuation (else item valuation rate, else last purchase rate). Returns the lines, "
			"unit cost, selling price, margin and margin %, and `missing_rates` for ingredients without a rate "
			"(then the cost is understated). Managers only."
		),
		"input_schema": _schema({"item_code": _STR, "qty": _NUM}, ["item_code"]),
	},
	"get_roster": {
		"description": (
			"Who is scheduled to work on a day (default today) per branch: shift, who is off and who covers, "
			"and who has checked in. Optional branch (POS profile or shift location name)."
		),
		"input_schema": _schema({"date": _STR, "branch": _STR}),
	},
	"get_courier_stats": {
		"description": (
			"Deliveries per courier between two dates: orders, delivered, failed, and the order cash collected "
			"(and still unsettled). Optional branch (POS profile name)."
		),
		"input_schema": _schema({"date_from": _STR, "date_to": _STR, "branch": _STR}, ["date_from"]),
	},
	"get_customer_stats": {
		"description": (
			"Customers who bought between two dates: how many, new (first ever order in the period) vs "
			"returning, and the top customers by spend. Optional branch (POS profile name)."
		),
		"input_schema": _schema({"date_from": _STR, "date_to": _STR, "branch": _STR, "limit": _NUM}, ["date_from"]),
	},
	"get_where_used": {
		"description": (
			"Which products' default recipes consume this item (usually a mix or base): per parent the quantity "
			"of this item per ONE unit of the parent (`qty_per_unit`), the parent's own batch yield, and "
			"`parents_per_batch` = how many units of the parent ONE batch of this item makes. "
			"Use it for 'الضربة بتطلع كام برطمان'. Also returns this item's own `batch_yield`."
		),
		"input_schema": _schema({"item_code": _STR}, ["item_code"]),
	},
	"convert_units": {
		"description": (
			"Convert a quantity of an item between its units using its Item unit rows (and the global table "
			"for Gram/Kg, ml/Litre), both ways via the stock unit: convert_units('BUTTER', 3, 'carton', 'Kg'). "
			"An error says the unit is not set up for the item. Whole-number units also return rounded_up / rounded_down."
		),
		"input_schema": _schema({"item_code": _STR, "qty": _NUM, "from_uom": _STR, "to_uom": _STR}, ["item_code", "qty", "from_uom", "to_uom"]),
	},
	"get_tasks": {
		"description": (
			"Tasks on the team task board (cards), most urgent first: overdue, then by due date. Filters: "
			"`assigned_to` (a person's name or part of it, or their user id), `status` (To Do / In Progress / "
			"In Review / Done), `overdue_only`, `search` (title, description or task id). Returns name (id), title, "
			"assignee, status, priority, due, overdue and subtasks done/total, plus total and per-status counts. "
			"Only managers and line managers can read the board."
		),
		"input_schema": _schema(
			{
				"assigned_to": _STR,
				"status": _STR,
				"overdue_only": {"type": "boolean"},
				"search": _STR,
				"limit": _NUM,
			}
		),
	},
	"get_task_detail": {
		"description": (
			"One task by its `name` (id from get_tasks): status, assignee, due date, description, its subtasks "
			"(done or not, who) and the last 5 log entries / comments / status changes with who and when."
		),
		"input_schema": _schema({"name": _STR}, ["name"]),
	},
	"get_owner_loans": {
		"description": (
			"What the company owes the owner for money he paid from his own pocket: the short-term and "
			"long-term balances, the total, and the latest movements. Only the owner-loan recorders can use it."
		),
		"input_schema": _schema({}),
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


def _summarize_call_en(name: str, args: dict[str, Any], result: dict[str, Any]) -> str:
	item = result.get("item_name") or args.get("item_code")
	span = f"{result.get('date_from')} → {result.get('date_to')}"
	if name == "find_items":
		return f"Looked up “{args.get('query')}”: {len(result.get('items') or [])} results"
	if name == "get_recipe":
		return (
			f"Recipe {item} × {_fmt(result.get('for_qty'), 4)} ({_fmt(result.get('batches'), 3)} batches): "
			f"{len(result.get('lines') or [])} ingredients"
		)
	if name == "get_stock":
		return f"Stock of {item}: {_fmt(result.get('total'), 3)} {result.get('uom') or ''}".strip()
	if name == "get_sales":
		return f"Sales {span}: {_fmt(result.get('total_net_sales'))} EGP"
	if name == "get_branch_cash":
		return f"Branch cash: {_fmt(result.get('total'))} EGP"
	if name == "get_supplier_balance":
		return f"Owed to {result.get('supplier') or 'suppliers'}: {_fmt(result.get('owed', result.get('total_owed')))} EGP"
	if name == "get_production":
		return f"Production {span}: {len(result.get('produced') or [])} items"
	if name == "get_item_price":
		return f"Price of {item}: {_fmt(result.get('rate'))}"
	if name == "get_top_items":
		top = (result.get("items") or [{}])[0]
		return f"Best sellers {span}: {top.get('item_name') or '-'} ({len(result.get('items') or [])} items)"
	if name == "get_low_stock":
		return f"Running out: {int(_num(result.get('flagged')))} items"
	if name == "get_item_cost":
		tail = " (rates missing)" if result.get("missing_rates") else ""
		return f"Cost of {item}: {_fmt(result.get('unit_cost'))} EGP{tail}"
	if name == "get_roster":
		working = sum(int(_num(b.get("working_count"))) for b in result.get("branches") or [])
		return f"Roster {result.get('date')}: {working} working"
	if name == "get_courier_stats":
		return f"Couriers {span}: {int(_num(result.get('total_delivered')))} deliveries"
	if name == "get_customer_stats":
		return (
			f"Customers {span}: {int(_num(result.get('customers')))} "
			f"({int(_num(result.get('new_customers')))} new)"
		)
	if name == "get_where_used":
		return f"Used in {item}: {int(_num(result.get('total')))} products"
	if name == "convert_units":
		return (
			f"Convert {_fmt(result.get('qty'), 4)} {result.get('from_uom') or ''} → "
			f"{_fmt(result.get('result'), 4)} {result.get('to_uom') or ''}"
		).strip()
	if name == "get_tasks":
		return f"Tasks: {int(_num(result.get('total')))} ({int(_num(result.get('overdue')))} overdue)"
	if name == "get_task_detail":
		return f"Task {result.get('title') or args.get('name')}: {result.get('status') or '-'}"
	if name == "get_owner_loans":
		return f"Owed to {result.get('lender') or 'the owner'}: {_fmt(result.get('total_owed'))} EGP"
	if name == "calculate":
		return f"{result.get('expression')} = {result.get('result')}"
	return name


def summarize_call(name: str, args: Any, result: dict[str, Any]) -> str:
	"""One short line describing a tool call (Arabic, or English in an English reply), for the 'how I worked it out' list."""
	args = args if isinstance(args, dict) else {}
	if lang_mod.is_en() and not result.get("error"):
		return _summarize_call_en(name, args, result)
	if result.get("error"):
		return f"{name}: {result['error']}"
	if name == "find_items":
		return f"دورت على «{args.get('query')}»: {len(result.get('items') or [])} نتيجة"
	if name == "get_recipe":
		return f"وصفة {result.get('item_name') or args.get('item_code')} × {_fmt(result.get('for_qty'), 4)} ({_fmt(result.get('batches'), 3)} ضربة): {len(result.get('lines') or [])} مكون"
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
	if name == "get_top_items":
		top = (result.get("items") or [{}])[0]
		return f"أكتر مبيعا {result.get('date_from')} → {result.get('date_to')}: {top.get('item_name') or '-'} ({len(result.get('items') or [])} صنف)"
	if name == "get_low_stock":
		return f"قرب يخلص: {int(_num(result.get('flagged')))} صنف"
	if name == "get_item_cost":
		tail = " (ناقص أسعار)" if result.get("missing_rates") else ""
		return f"تكلفة {result.get('item_name') or args.get('item_code')}: {_fmt(result.get('unit_cost'))} ج.م{tail}"
	if name == "get_roster":
		return f"الجدول {result.get('date')}: {sum(int(_num(b.get('working_count'))) for b in result.get('branches') or [])} شغالين"
	if name == "get_courier_stats":
		return f"مناديب {result.get('date_from')} → {result.get('date_to')}: {int(_num(result.get('total_delivered')))} توصيلة"
	if name == "get_customer_stats":
		return f"عملاء {result.get('date_from')} → {result.get('date_to')}: {int(_num(result.get('customers')))} ({int(_num(result.get('new_customers')))} جدد)"
	if name == "get_where_used":
		return f"بيدخل في {result.get('item_name') or args.get('item_code')}: {int(_num(result.get('total')))} منتج"
	if name == "convert_units":
		return f"تحويل {_fmt(result.get('qty'), 4)} {result.get('from_uom') or ''} → {_fmt(result.get('result'), 4)} {result.get('to_uom') or ''}".strip()
	if name == "get_tasks":
		return f"التاسكات: {int(_num(result.get('total')))} ({int(_num(result.get('overdue')))} متأخرة)"
	if name == "get_task_detail":
		return f"تاسك {result.get('title') or args.get('name')}: {result.get('status') or '-'}"
	if name == "get_owner_loans":
		return f"مستحق لـ {result.get('lender') or 'المالك'}: {_fmt(result.get('total_owed'))} ج.م"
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


def answer(
	user: str,
	question: str,
	*,
	lang: str = "ar",
	context_note: str | None = None,
	history: str | None = None,
) -> dict[str, Any]:
	"""Read-only Q&A with tools; never writes. See the module docstring for the return keys."""
	lang = lang_mod.normalize(lang) or lang_mod.resolve(question, None, user)
	question = _digits(question).strip()[:MAX_QUESTION_CHARS]
	with lang_mod.use(lang):
		return _answer(user, question, lang, context_note, history)


def _answer(user: str, question: str, lang: str, context_note: str | None, history: str | None) -> dict[str, Any]:
	if not question:
		return _empty(pick("اكتب سؤالك.", "Type your question."))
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
			return _empty(pick("خدمة الأسئلة مش متفعلة دلوقتي.", "The question service is not enabled right now."), model)
		return _run_loop(key, model, access, names, question, lang, context_note, history)


def _system_prompt(access: Access, names: list[str], lang: str) -> str:
	today = str(frappe.utils.nowdate())
	text = SYSTEM_PROMPT + f"\nToday is {today}. Tools you may use: {', '.join(names)}.\n"
	if lang_mod.normalize(lang) == "en":
		text += lang_mod.ASK_EN + "\n"
	return text


def _run_loop(
	key: str,
	model: str,
	access: Access,
	names: list[str],
	question: str,
	lang: str,
	context_note: str | None,
	history: str | None = None,
) -> dict[str, Any]:
	import anthropic

	started = _now()
	client = anthropic.Anthropic(api_key=key, timeout=60.0, max_retries=0)
	tools = [{"name": n, **TOOL_DEFS[n]} for n in names]
	user_text = question
	if context_note:
		user_text = f"{question}\n\n[context: {str(context_note)[:600]}]"
	if history:
		# Version 8: the earlier requests of this conversation, before the new question (per-call text only)
		user_text = f"[earlier in this conversation]\n{str(history)[:2500]}\n\n[new question]\n{user_text}"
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
		answer_text = pick(
			"مقدرتش أوصل لإجابة من البيانات المتاحة، جرب تسأل بشكل تاني.",
			"I could not reach an answer from the available data, try asking it another way.",
		)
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
		{"label": str(r.get("pos_profile") or "-"), "value": pick(
			f"{_fmt(r.get('net'))} ج.م ({int(_num(r.get('orders')))} أوردر)",
			f"{_fmt(r.get('net'))} EGP ({int(_num(r.get('orders')))} orders)",
		)}
		for r in sorted(data, key=lambda r: -_num(r.get("net")))
	]
	total = round(sum(_num(r.get("net")) for r in data), 2)
	orders = sum(int(_num(r.get("orders"))) for r in data)
	if not rows:
		rows = [{"label": pick("مفيش مبيعات", "No sales"), "value": pick("0 ج.م", "0 EGP")}]
	if len(rows) > 1:
		rows.append(
			{
				"label": pick("الإجمالي", "Total"),
				"value": pick(f"{_fmt(total)} ج.م ({orders} أوردر)", f"{_fmt(total)} EGP ({orders} orders)"),
			}
		)
	return {"title": title, "rows": rows, "total": total, "orders": orders}


def _approvals_section() -> dict[str, Any] | None:
	from jarz_pos.api import approvals

	res = approvals.get_pending_approvals() or {}
	if not res.get("eligible"):
		return None
	rows = [
		{
			"label": (QUEUE_LABELS_EN if lang_mod.is_en() else QUEUE_LABELS_AR).get(q["key"], q["key"]),
			"value": str(int(_num(q.get("count")))),
		}
		for q in res.get("queues") or []
		if int(_num(q.get("count"))) > 0
	]
	total = int(_num(res.get("total")))
	if not rows:
		return {
			"title": pick("موافقات مستنياك", "Approvals waiting for you"),
			"rows": [{"label": pick("مفيش حاجة مستنية", "Nothing waiting"), "value": "0"}],
			"total": 0,
		}
	return {"title": pick("موافقات مستنياك", "Approvals waiting for you"), "rows": rows, "total": total}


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
			items.append((_num(r.get("remaining")), f"{pick('مرتب', 'Salary')} {r.get('employee_name') or r.get('employee') or ''}".strip() + tag))
	items = [i for i in items if i[0] > 0.5]
	items.sort(key=lambda i: -i[0])
	rows = [{"label": name, "value": f"{_fmt(amount)} {pick('ج.م', 'EGP')}"} for amount, name in items[:5]]
	if not rows:
		return {"title": pick("لسه مستحق الشهر ده", "Still due this month"), "rows": [], "total": 0, "count": 0}
	return {
		"title": pick("لسه مستحق الشهر ده", "Still due this month"),
		"rows": rows,
		"total": round(sum(a for a, _ in items), 2),
		"count": len(items),
	}


# Item groups made to order, never to stock: an empty shelf there is normal, not a shortage. Small (147 ml)
# jars are B2B samples produced when an order comes in (owner, 2026-12-04).
MADE_TO_ORDER_ITEM_GROUPS = frozenset({"Small"})


def _made_to_order(item: dict[str, Any]) -> bool:
	return str(item.get("item_group") or "") in MADE_TO_ORDER_ITEM_GROUPS


def _shortage_section() -> dict[str, Any] | None:
	from jarz_pos.api import production

	res = production.get_production_suggestions(include_capacity=0) or {}
	critical = [
		i
		for i in res.get("items") or []
		if i.get("status") == "critical" and not i.get("stock_is_negative") and not _made_to_order(i)
	]
	critical.sort(key=lambda i: _num(i.get("days_of_cover")))
	rows = [
		{
			"label": str(i.get("item_name") or i.get("item_code")),
			"value": f"{_fmt(i.get('on_hand'), 1)} {i.get('stock_uom') or ''} — {_fmt(i.get('days_of_cover'), 1)} {pick('يوم', 'days')}".strip(),
		}
		for i in critical[:5]
	]
	return {
		"title": pick("نواقص إنتاج", "Production shortages"),
		"rows": rows,
		"total": len(critical),
		"count": len(critical),
	}


def _low_stock_section(access: Access) -> dict[str, Any] | None:
	"""Top 5 factory items about to run out (the same read ``get_low_stock`` answers with)."""
	res = tool_get_low_stock(access, {"limit": 5, "factory_only": True})
	if res.get("error"):
		return None
	items = res.get("items") or []
	if not items:
		return None
	rows = [
		{
			"label": str(i.get("item_name") or i.get("item_code")),
			"value": (
				f"{_fmt(i.get('qty'), 2)} {i.get('uom') or ''} — {_fmt(i.get('cover_days'), 1)} {pick('يوم', 'days')}".strip()
				if i.get("cover_days") is not None
				else f"{_fmt(i.get('qty'), 2)} {i.get('uom') or ''} — {pick('تحت حد الطلب', 'below the reorder level')}".strip()
			),
		}
		for i in items
	]
	return {
		"title": pick("قرب يخلص", "Running out"),
		"rows": rows,
		"total": int(_num(res.get("flagged"))),
		"count": int(_num(res.get("flagged"))),
	}


def _cash_section() -> dict[str, Any] | None:
	res = _assistant_fn("cash_summary")() or {}
	branches = res.get("branches") or []
	if not branches:
		return None
	rows = [
		{"label": str(b.get("title") or b.get("name")), "value": f"{_fmt(b.get('balance'))} {pick('ج.م', 'EGP')}"}
		for b in branches
	]
	total = round(sum(_num(b.get("balance")) for b in branches), 2)
	if len(rows) > 1:
		rows.append({"label": pick("الإجمالي", "Total"), "value": f"{_fmt(total)} {pick('ج.م', 'EGP')}"})
	return {"title": pick("كاش الفروع", "Branch cash"), "rows": rows, "total": total}


def briefing(user: str, *, date: str | None = None, lang: str | None = None) -> dict[str, Any]:
	"""Deterministic morning briefing: no model, each section only when the user may see it.

	``lang`` (``en`` / ``ar``; none = the user's profile language, else Arabic) is the language of every title,
	row and the spoken line; the result carries it.
	"""
	language = lang_mod.resolve(None, lang, user)
	with lang_mod.use(language):
		return {**_briefing(user, date), "lang": language}


def _briefing(user: str, date: str | None) -> dict[str, Any]:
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

		sales_y = guarded(
			"sales_yesterday",
			access.sales,
			lambda: _sales_section(access, yesterday, pick("مبيعات امبارح", "Yesterday's sales")),
		)
		sales_t = guarded(
			"sales_today",
			access.sales,
			lambda: _sales_section(access, today, pick("مبيعات النهاردة لحد دلوقتي", "Today's sales so far")),
		)
		approvals_s = guarded("approvals", True, _approvals_section)
		due_s = guarded("monthly_due", access.monthly, lambda: _due_section(today))
		short_s = guarded("production_shortages", access.production, _shortage_section)
		low_s = guarded("low_stock", access.stock, lambda: _low_stock_section(access))
		cash_s = guarded("branch_cash", access.cash, _cash_section)
		facts.update(
			sales_y=sales_y,
			sales_t=sales_t,
			approvals=approvals_s,
			due=due_s,
			short=short_s,
			low=low_s,
			cash=cash_s,
		)
		return _briefing_result(sections, tools, facts)


def _briefing_result(sections: list[dict[str, Any]], tools: list[dict[str, str]], facts: dict[str, Any]) -> dict[str, Any]:
	en = lang_mod.is_en()
	egp = "EGP" if en else "ج.م"
	lines: list[str] = []
	rows: list[dict[str, str]] = []
	say_parts: list[str] = []
	y = facts.get("sales_y")
	if y:
		lines.append(
			pick(
				f"مبيعات امبارح: {_fmt(y['total'])} ج.م ({y['orders']} أوردر)",
				f"Yesterday's sales: {_fmt(y['total'])} EGP ({y['orders']} orders)",
			)
		)
		rows.append({"label": pick("مبيعات امبارح", "Yesterday's sales"), "value": f"{_fmt(y['total'])} {egp}"})
		say_parts.append(
			pick(
				f"مبيعات امبارح كانت {_fmt(y['total'])} جنيه في {y['orders']} أوردر",
				f"yesterday's sales were {_fmt(y['total'])} pounds in {y['orders']} orders",
			)
		)
	t = facts.get("sales_t")
	if t and (t["total"] or t["orders"]):
		lines.append(
			pick(
				f"النهاردة لحد دلوقتي: {_fmt(t['total'])} ج.م ({t['orders']} أوردر)",
				f"Today so far: {_fmt(t['total'])} EGP ({t['orders']} orders)",
			)
		)
		rows.append({"label": pick("مبيعات النهاردة", "Today's sales"), "value": f"{_fmt(t['total'])} {egp}"})
	a = facts.get("approvals")
	if a:
		if a["total"]:
			lines.append(pick(f"موافقات مستنياك: {a['total']}", f"Approvals waiting for you: {a['total']}"))
			say_parts.append(
				pick(f"عندك {a['total']} موافقة مستنياك", f"you have {a['total']} approvals waiting")
			)
		else:
			lines.append(pick("مفيش موافقات مستنياك", "No approvals waiting for you"))
		rows.append({"label": pick("موافقات مستنية", "Approvals waiting"), "value": str(a["total"])})
	d = facts.get("due")
	if d and d.get("count"):
		lines.append(
			pick(
				f"لسه مستحق الشهر ده: {_fmt(d['total'])} ج.م ({d['count']} بند)",
				f"Still due this month: {_fmt(d['total'])} EGP ({d['count']} items)",
			)
		)
		rows.append({"label": pick("مستحق الشهر", "Due this month"), "value": f"{_fmt(d['total'])} {egp}"})
		say_parts.append(
			pick(
				f"لسه مستحق الشهر ده {_fmt(d['total'])} جنيه",
				f"{_fmt(d['total'])} pounds are still due this month",
			)
		)
	s = facts.get("short")
	if s and s.get("count"):
		lines.append(pick(f"نواقص إنتاج حرجة: {s['count']} صنف", f"Critical production shortages: {s['count']} items"))
		rows.append({"label": pick("نواقص إنتاج", "Production shortages"), "value": str(s["count"])})
		say_parts.append(
			pick(f"فيه {s['count']} صنف ناقص في الإنتاج", f"{s['count']} items are short for production")
		)
	low = facts.get("low")
	if low and low.get("count"):
		lines.append(pick(f"قرب يخلص: {low['count']} صنف", f"Running out: {low['count']} items"))
		rows.append({"label": pick("قرب يخلص", "Running out"), "value": str(low["count"])})
		say_parts.append(pick(f"فيه {low['count']} صنف قرب يخلص", f"{low['count']} items are running out"))
	c = facts.get("cash")
	if c:
		lines.append(pick(f"كاش الفروع: {_fmt(c['total'])} ج.م", f"Branch cash: {_fmt(c['total'])} EGP"))
		rows.append({"label": pick("كاش الفروع", "Branch cash"), "value": f"{_fmt(c['total'])} {egp}"})
	if not sections:
		text = pick("مفيش ملخص متاح لحسابك النهاردة.", "There is no summary available for your account today.")
		return {**_empty(text), "tools": tools, "sections": []}
	if en:
		say = ("Good morning. " + _en_join(say_parts[:4]) + ".") if say_parts else "Good morning. Nothing urgent today."
	else:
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


def _en_join(parts: list[str]) -> str:
	"""``a, b and c`` with the first letter of the sentence upper-cased."""
	text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1] if parts else ""
	return text[:1].upper() + text[1:]
