"""Units, batches and spoken amounts for the Jarz Staff Assistant (Version 5).

One place that knows: which spoken unit is which UOM of an item, how many stock units it is, whether a
unit is a whole-number one, how big one batch of a recipe is, and what an Egyptian spoken amount means
("ضربة ونص" = 1.5, "اتنين إلا ربع" = 1.75, "ألفين" = 2000).

Everything is server-side truth: the model only writes the words it heard. The public functions of the
contract (``item_units``, ``resolve_uom``, ``to_stock``, ``is_whole``, ``bom_batch``, ``parse_amount``)
read ``frappe.db`` and cache per request in ``frappe.local``; ``units_of`` / ``resolve_with`` are the pure
cores the assistant uses on the catalog it already loaded (no query per line).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import frappe

# ── text normalisation ──────────────────────────────────────────────────

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫", "01234567890123456789.")
_MARKS = re.compile("[ً-ٰٟـ]")  # Arabic diacritics and tatweel
_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})
_JUNK = re.compile(r"[^\w\s./]")
_SPACES = re.compile(r"\s+")


def norm(text: Any) -> str:
	"""Lower-case, Western digits, no diacritics, folded alef / ya / ta-marbuta, single spaces."""
	out = str(text or "").translate(_DIGITS).replace("٬", "")
	out = _MARKS.sub("", out).translate(_FOLD).casefold()
	return _SPACES.sub(" ", _JUNK.sub(" ", out)).strip()


def _build(table: dict[str, tuple[str, ...]]) -> dict[str, str]:
	return {norm(word): key for key, words in table.items() for word in words}


#: normalised spoken / written unit -> canonical key
UNIT_WORDS: dict[str, str] = _build(
	{
		"kg": ("كيلو", "كجم", "كغ", "كيلوجرام", "كيلوغرام", "كيلوجرامات", "كيلوهات", "kg", "kgs", "kilo", "kilos", "kilogram", "kilograms"),
		"gram": ("جرام", "جم", "جرامات", "غرام", "g", "gm", "gms", "gram", "grams"),
		"litre": ("لتر", "لترات", "ليتر", "ل", "l", "lt", "litre", "liter", "litres", "liters"),
		"ml": ("ملي", "مللي", "ميلي", "ملل", "مل", "ml", "milliliter", "millilitre", "milliliters", "millilitres"),
		"carton": ("كرتونة", "كرتونه", "كرتون", "كراتين", "كرتونات", "carton", "cartons", "ctn"),
		"box": ("علبة", "علبه", "علب", "بوكس", "بوكسات", "box", "boxes"),
		"bag": ("شيكارة", "شيكاره", "شكارة", "شكاير", "شيكارات", "جوال", "اجولة", "كيس", "اكياس", "bag", "bags", "sack", "sacks"),
		"piece": ("حبة", "حبه", "حباية", "حبايه", "حبات", "قطعة", "قطعه", "قطع", "عدد", "piece", "pieces", "pcs", "pc", "nos", "no", "unit", "units", "each", "ea"),
		"jar": ("برطمان", "برطمانات", "جار", "جارات", "jar", "jars"),
		"dozen": ("دستة", "دسته", "دست", "دزينة", "dozen", "doz", "dz"),
		"plate": ("طبق", "اطباق", "كرتونة بيض", "كرتونه بيض", "plate", "plates"),
		"sheet": ("شيت", "شيتات", "ورقة", "sheet", "sheets"),
		"palette": ("باليتة", "باليته", "باليتات", "باليت", "palette", "palettes", "pallet", "pallets"),
		"pack": ("باكو", "باكيت", "باكتات", "pack", "packs", "packet", "packets", "pkt"),
	}
)

#: words that are the plural of a unit: they never mean "one"
_PLURAL_UNITS = frozenset(
	norm(w)
	for w in (
		"كراتين", "كرتونات", "علب", "بوكسات", "شكاير", "شيكارات", "اجولة", "اكياس", "حبات", "قطع", "برطمانات",
		"جارات", "اطباق", "شيتات", "باليتات", "كيلوهات", "جرامات", "لترات", "كيلوجرامات", "pieces", "boxes",
		"cartons", "bags", "sacks", "jars", "plates", "sheets", "kgs", "grams", "litres", "liters", "units",
		"pcs", "packs", "pallets", "palettes", "kilos", "gms",
	)
)

#: batch words: one run of a recipe
BATCH_WORDS = frozenset(norm(w) for w in ("ضربة", "ضربه", "حلة", "حله", "دفعة", "دفعه", "عجنة", "عجنه", "باتش", "batch", "وجبة", "وجبه"))
_PLURAL_BATCH = frozenset(norm(w) for w in ("ضربات", "حلل", "دفعات", "عجنات", "باتشات", "batches"))

#: unit keys that count whole things
_COUNT_KEYS = frozenset({"piece", "jar"})

#: UOM names that are whole-number by nature (case-insensitive), whatever the UOM record says
_WHOLE_NAMES = frozenset(norm(n) for n in ("Nos", "piece", "Unit", "Box", "Pair", "Set", "jar"))


def canonical_unit(text: Any) -> str | None:
	"""The canonical unit key of a spoken / written unit (``"كراتين"`` -> ``"carton"``), else ``None``."""
	t = norm(text)
	if not t:
		return None
	if t in UNIT_WORDS:
		return UNIT_WORDS[t]
	if t.startswith("ال") and t[2:] in UNIT_WORDS:
		return UNIT_WORDS[t[2:]]
	return None


def _key_of_uom_name(name: Any) -> str | None:
	"""The unit key a UOM *name* stands for: ``"Carton 10 Kg Flechard"`` -> carton, ``"Box 5 Kg"`` -> box."""
	t = norm(name)
	if not t:
		return None
	if t in UNIT_WORDS:
		return UNIT_WORDS[t]
	first = t.split(" ", 1)[0]
	return UNIT_WORDS.get(first)


# ── per-request cache ───────────────────────────────────────────────────

_CACHE_ATTR = "_jarz_assistant_units_cache"


_FALLBACK: dict[str, Any] = {}  # only where ``frappe.local`` cannot hold an attribute (a siteless stub)


def _cache() -> dict[str, Any]:
	"""A dict that lives as long as the request (``frappe.local``); a module one when there is no such place."""
	try:
		cache = getattr(frappe.local, _CACHE_ATTR, None)
		if not isinstance(cache, dict):
			cache = {}
			setattr(frappe.local, _CACHE_ATTR, cache)
		if getattr(frappe.local, _CACHE_ATTR, None) is cache:
			return cache
	except Exception:
		pass
	return _FALLBACK


def reset_cache() -> None:
	_FALLBACK.clear()
	try:
		setattr(frappe.local, _CACHE_ATTR, {})
	except Exception:
		pass


def _flt(value: Any) -> float | None:
	try:
		out = float(value)
	except (TypeError, ValueError):
		return None
	return out if out == out and abs(out) != float("inf") else None


# ── whole-number units ──────────────────────────────────────────────────


def is_whole(uom: Any) -> bool:
	"""Whether a UOM only takes whole numbers: ``UOM.must_be_whole_number`` or one of the known count units."""
	name = str(uom or "").strip()
	if not name:
		return False
	if norm(name) in _WHOLE_NAMES:
		return True
	cache = _cache().setdefault("whole", {})
	if name not in cache:
		try:
			cache[name] = bool(frappe.db.get_value("UOM", name, "must_be_whole_number"))
		except Exception:
			cache[name] = False
	return cache[name]


# ── item units ──────────────────────────────────────────────────────────


def units_of(info: dict[str, Any]) -> dict[str, Any]:
	"""``{"stock_uom", "whole", "options"}`` from a catalog row (``stock_uom`` + ``uom_options`` rows)."""
	stock = info.get("stock_uom")
	options: list[dict[str, Any]] = [{"uom": stock, "factor": 1.0}] if stock else []
	seen = {str(stock).casefold()} if stock else set()
	for row in info.get("uom_options") or []:
		uom, factor = row.get("uom"), _flt(row.get("factor"))
		if not uom or not factor or factor <= 0 or str(uom).casefold() in seen:
			continue
		seen.add(str(uom).casefold())
		options.append({"uom": uom, "factor": factor})
	return {"stock_uom": stock, "whole": is_whole(stock), "options": options}


def item_units(item_code: str) -> dict[str, Any]:
	"""``{"stock_uom", "whole": bool, "options": [{"uom","factor"}]}``: the stock UOM (factor 1) + the Item's rows."""
	cache = _cache().setdefault("units", {})
	if item_code in cache:
		return cache[item_code]
	try:
		stock = frappe.db.get_value("Item", item_code, "stock_uom")
	except Exception:
		stock = None
	rows: list[dict[str, Any]] = []
	if stock:
		try:
			rows = (
				frappe.get_all(
					"UOM Conversion Detail",
					filters={"parenttype": "Item", "parent": item_code},
					fields=["uom", "conversion_factor"],
					order_by="idx asc",
					limit_page_length=0,
				)
				or []
			)
		except Exception:
			rows = []
	out = units_of(
		{
			"stock_uom": stock,
			"uom_options": [{"uom": r.get("uom"), "factor": r.get("conversion_factor")} for r in rows],
		}
	)
	if stock:
		cache[item_code] = out  # a failed lookup is retried, never remembered
	return out


# ── global conversions ──────────────────────────────────────────────────

_GLOBAL_NAMES = {
	"gram": ("Gram", "gm", "g"),
	"kg": ("Kg", "Kilogram"),
	"litre": ("Litre", "Liter", "L"),
	"ml": ("ml", "Millilitre", "Milliliter", "MilliLitre"),
}
#: used when the site has no ``UOM Conversion Factor`` row: how many of the second unit one of the first is
_METRIC = {
	("gram", "kg"): 0.001,
	("kg", "gram"): 1000.0,
	("ml", "litre"): 0.001,
	("litre", "ml"): 1000.0,
}
_METRIC_NAME = {"gram": "Gram", "kg": "Kg", "litre": "Litre", "ml": "ml"}


def global_factor(from_key: str, stock_uom: str | None) -> tuple[str, float] | None:
	"""``(uom name, stock units per 1 of it)`` through the global ``UOM Conversion Factor`` table, else the metric table."""
	if not from_key or not stock_uom:
		return None
	names = list(_GLOBAL_NAMES.get(from_key, ()))
	if names:
		try:
			rows = frappe.get_all(
				"UOM Conversion Factor",
				filters={"from_uom": ["in", names], "to_uom": stock_uom},
				fields=["from_uom", "value"],
				limit_page_length=0,
			)
			for r in rows or []:
				value = _flt(r.get("value"))
				if value and value > 0:
					return r["from_uom"], value
			rows = frappe.get_all(
				"UOM Conversion Factor",
				filters={"to_uom": ["in", names], "from_uom": stock_uom},
				fields=["to_uom", "value"],
				limit_page_length=0,
			)
			for r in rows or []:
				value = _flt(r.get("value"))
				if value and value > 0:
					return r["to_uom"], 1.0 / value
		except Exception:
			pass
	stock_key = _key_of_uom_name(stock_uom)
	factor = _METRIC.get((from_key, stock_key or ""))
	if factor:
		return _METRIC_NAME[from_key], factor
	return None


# ── resolving a spoken unit ─────────────────────────────────────────────


def resolve_with(
	units: dict[str, Any],
	spoken: Any,
	global_lookup: Callable[[str, str | None], tuple[str, float] | None] | None = global_factor,
) -> dict[str, Any] | None:
	"""Pure core of ``resolve_uom``: ``{"uom", "factor", "how"}`` or ``None`` (unknown / ambiguous unit).

	Order: nothing spoken -> the stock UOM; the exact UOM name of the item (case-insensitive); the spoken
	word's unit key against the item's UOM names (``carton`` finds "Carton 10 Kg Flechard"; several finds
	-> a UOM whose whole name is that word, else ambiguous -> ``None``); the global conversion to the stock
	UOM (Gram -> Kg 0.001); a dozen = 12 and a jar / piece = one of a counted stock UOM.
	"""
	stock = units.get("stock_uom")
	options = [o for o in units.get("options") or [] if o.get("factor")]
	said = " ".join(str(spoken or "").split())
	if not said:
		return {"uom": stock, "factor": 1.0, "how": "exact"} if stock else None
	for o in options:
		if str(o["uom"]).casefold() == said.casefold():
			return {"uom": o["uom"], "factor": float(o["factor"]), "how": "exact"}
	for o in options:
		if norm(o["uom"]) == norm(said):
			return {"uom": o["uom"], "factor": float(o["factor"]), "how": "exact"}
	key = canonical_unit(said)
	if not key:
		return None
	found = [o for o in options if _key_of_uom_name(o["uom"]) == key]
	if len(found) > 1:
		plain = [o for o in found if UNIT_WORDS.get(norm(o["uom"])) == key]
		found = plain if len(plain) == 1 else found
	if len(found) == 1:
		return {"uom": found[0]["uom"], "factor": float(found[0]["factor"]), "how": "item"}
	if len(found) > 1:
		return None  # "Box 5 Kg" and "Box 2.7 Kg": which one?
	if global_lookup is not None:
		glob = global_lookup(key, stock)
		if glob:
			return {"uom": glob[0], "factor": float(glob[1]), "how": "global"}
	stock_key = _key_of_uom_name(stock)
	if stock_key in _COUNT_KEYS:
		if key == "dozen":
			return {"uom": "Dozen", "factor": 12.0, "how": "word"}
		if key in _COUNT_KEYS:
			return {"uom": stock, "factor": 1.0, "how": "word"}
	return None


def resolve_uom(item_code: str, spoken: str | None) -> dict[str, Any] | None:
	"""``{"uom", "factor", "how": "exact|item|global|word"}`` for what was said about an item, else ``None``."""
	return resolve_with(item_units(item_code), spoken)


def to_stock_with(units: dict[str, Any], qty: Any, spoken_uom: Any) -> dict[str, Any] | None:
	got = resolve_with(units, spoken_uom)
	value = _flt(qty)
	if not got or value is None:
		return None
	return {
		"qty": value,
		"uom": got["uom"],
		"factor": got["factor"],
		"stock_qty": round(value * got["factor"], 6),
		"stock_uom": units.get("stock_uom"),
	}


def to_stock(item_code: str, qty: float, spoken_uom: str | None) -> dict[str, Any] | None:
	"""``{"qty", "uom", "factor", "stock_qty", "stock_uom"}`` or ``None`` when the unit is unknown."""
	return to_stock_with(item_units(item_code), qty, spoken_uom)


# ── recipe batches ──────────────────────────────────────────────────────


def batch_info(
	item_code: str | None, quantity: Any, bom_uom: Any, stock_uom: Any, bom: str | None = None
) -> dict[str, Any]:
	"""One recipe's batch from its row: the BOM quantity and its size in the item's stock UOM."""
	batch = _flt(quantity)
	batch = batch if batch and batch > 0 else 1.0
	stock = str(stock_uom or "") or None
	uom = str(bom_uom or "") or stock
	stock_qty: float | None = batch
	if uom and stock and uom != stock:
		stock_qty = None
		if item_code:
			got = to_stock(item_code, batch, uom)
			stock_qty = got["stock_qty"] if got else None
	return {
		"bom": bom,
		"batch_qty": batch,
		"bom_uom": uom,
		"stock_uom": stock,
		"batch_stock_qty": stock_qty,
		"is_batch": abs(batch - 1.0) > 1e-9,
	}


def bom_batch(item_code: str) -> dict[str, Any] | None:
	"""The default active submitted BOM of an item as a batch, else ``None``."""
	cache = _cache().setdefault("bom", {})
	if item_code in cache:
		return cache[item_code]
	try:
		row = frappe.db.get_value(
			"BOM",
			{"item": item_code, "is_default": 1, "is_active": 1, "docstatus": 1},
			["name", "quantity", "uom"],
			as_dict=True,
		)
		stock = frappe.db.get_value("Item", item_code, "stock_uom")
	except Exception:
		row, stock = None, None
	out = None
	if row:
		out = batch_info(item_code, row.get("quantity"), row.get("uom"), stock, bom=row.get("name"))
	if out:
		cache[item_code] = out
	return out


#: a spoken per-batch ingredient amount within this share of the recipe's is the recipe (no scaling)
SCALE_TOLERANCE = 0.02


def bom_ingredient_qty(bom: str | None, ingredient: str | None) -> float | None:
	"""What one BOM batch uses of ``ingredient`` in the ingredient's stock unit (summed over its rows), else ``None``."""
	if not bom or not ingredient:
		return None
	try:
		rows = frappe.get_all(
			"BOM Item",
			filters={"parent": bom, "item_code": ingredient},
			fields=["stock_qty", "qty", "conversion_factor"],
		)
	except Exception:
		return None
	total = 0.0
	for r in rows or []:
		stock = _flt(r.get("stock_qty"))
		if not stock:
			stock = (_flt(r.get("qty")) or 0.0) * (_flt(r.get("conversion_factor")) or 1.0)
		total += stock or 0.0
	return round(total, 6) if total > 0 else None


def batch_scale(item_code: str | None, ingredient: str | None, said: Any) -> dict[str, Any] | None:
	"""How much bigger (or smaller) than the recipe a spoken batch is, read from ONE ingredient's amount per batch.

	"Every batch with 45 eggs" when the recipe's batch has 30 eggs is a batch 1.5 times the recipe. Returns
	``{"scale", "bom", "bom_qty" (the ingredient per recipe batch), "said", "batch_stock_qty"}``; ``None`` when
	the item has no usable batch recipe, the ingredient is not in it, or nothing positive was said. Server-side
	and pure given the BOM: the confirm recomputes it, the card's numbers are never trusted.
	"""
	amount = _flt(said)
	if not item_code or not ingredient or not amount or amount <= 0:
		return None
	got = bom_batch(item_code)
	if not got or not got.get("bom") or not got.get("is_batch") or not got.get("batch_stock_qty"):
		return None
	in_bom = bom_ingredient_qty(got["bom"], ingredient)
	if not in_bom:
		return None
	return {
		"scale": amount / in_bom,
		"bom": got["bom"],
		"bom_qty": in_bom,
		"said": amount,
		"batch_stock_qty": float(got["batch_stock_qty"]),
		"stock_uom": got.get("stock_uom"),
	}


def scale_applies(scale: Any) -> bool:
	"""A real scale (more than ``SCALE_TOLERANCE`` away from the recipe), not noise in a spoken round number."""
	value = _flt(scale)
	return bool(value) and value > 0 and abs(value - 1) > SCALE_TOLERANCE


# ── spoken amounts ──────────────────────────────────────────────────────

_NUM = {
	"واحد": 1, "واحده": 1, "اتنين": 2, "اثنين": 2, "اتنان": 2, "اثنان": 2, "تلاته": 3, "تلات": 3, "ثلاثه": 3,
	"ثلاث": 3, "اربعه": 4, "اربع": 4, "خمسه": 5, "خمس": 5, "سته": 6, "ست": 6, "سبعه": 7, "سبع": 7, "تمانيه": 8,
	"تمنيه": 8, "ثمانيه": 8, "تماني": 8, "تمان": 8, "ثمان": 8, "تمن": 8, "تسعه": 9, "تسع": 9, "عشره": 10,
	"عشر": 10, "احداشر": 11, "احدعشر": 11, "اتناشر": 12, "اثناعشر": 12, "تلتاشر": 13, "تلاتاشر": 13,
	"اربعتاشر": 14, "خمستاشر": 15, "ستاشر": 16, "سبعتاشر": 17, "تمنتاشر": 18, "تسعتاشر": 19, "عشرين": 20,
	"تلاتين": 30, "ثلاثين": 30, "اربعين": 40, "خمسين": 50, "ستين": 60, "سبعين": 70, "تمانين": 80, "ثمانين": 80,
	"تسعين": 90, "ميه": 100, "ميت": 100, "مايه": 100, "مائه": 100, "مئه": 100, "ميتين": 200, "ميتان": 200,
	"مئتين": 200, "مائتين": 200, "الفين": 2000, "الفان": 2000, "مليون": 1000000,
}
for _stem, _n in (
	("تلت", 3), ("تلات", 3), ("ثلاث", 3), ("ربع", 4), ("اربع", 4), ("خمس", 5), ("ست", 6), ("سبع", 7),
	("تمن", 8), ("ثمان", 8), ("تسع", 9),
):
	for _suffix in ("ميه", "ميت", "مايه", "مائه"):
		_NUM[_stem + _suffix] = _n * 100
_FRACTIONS = {"نص": 0.5, "نصف": 0.5, "ربع": 0.25, "تلت": 1 / 3, "ثلث": 1 / 3, "تلتين": 2 / 3, "ثلثين": 2 / 3}
_MULTIPLIED = frozenset({"ربع", "تلت", "ثلث"})  # "تلات ربع" = 3 quarters
_QUARTERS = frozenset({"ارباع", "تربع"})
_THOUSANDS = frozenset({"الاف", "تلاف", "الف"})
_MINUS = frozenset({"الا", "غير"})
_FILLER = frozenset({"تقريبا", "حوالي", "نحو", "يعني", "كده", "بس", "تقريبي", "حوالين", "من"})
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_FRACTION_RE = re.compile(r"(\d+)/(\d+)")
_THOUSANDS_SEP = re.compile(r"(?<=\d)[,،٬](?=\d{3}(?!\d))")


def _dual(token: str) -> bool:
	"""``ضربتين`` / ``علبتين`` / ``كيلوين``: two of a batch word or a unit."""
	for suffix in ("تين", "ين", "ان"):
		if token.endswith(suffix) and len(token) > len(suffix) + 1:
			stem = token[: -len(suffix)]
			for stem_ in (stem + "ه", stem, stem + "ا"):
				if stem_ in BATCH_WORDS or (stem_ in UNIT_WORDS and stem_ not in _PLURAL_UNITS):
					return True
	return False


def _split(token: str) -> list[str]:
	"""``ونص`` -> ``["و", "نص"]`` when the rest is a number word."""
	known = token in _NUM or token in _FRACTIONS or token in UNIT_WORDS or token in BATCH_WORDS
	if known or not token.startswith("و") or len(token) < 3:
		return [token]
	rest = token[1:]
	if rest in _NUM or rest in _FRACTIONS or rest in UNIT_WORDS or rest in BATCH_WORDS or _NUMBER_RE.fullmatch(rest) or rest in _MINUS:
		return ["و", rest]
	if rest.startswith("ال") and rest[2:] in _NUM:
		return ["و", rest[2:]]
	return [token]


def parse_amount(text: Any, dozen_multiplier: bool = True) -> float | None:
	"""A spoken or written amount as a number, else ``None``. Pure.

	"نص" 0.5, "ربع" 0.25, "تلت" 1/3, "ضربة ونص" 1.5, "اتنين الا ربع" 1.75, "دستة" 12, "نص دستة" 6, "ألفين"
	2000, "ألفين ونص" 2500, "ميتين وخمسين" 250, "تلات تلاف" 3000, "٢٫٥" 2.5. A fraction after "و" is added to
	what was said (to the hundreds / thousands when the number was one: "ألف وربع" = 1250).
	"""
	if isinstance(text, bool) or text is None:
		return None
	if isinstance(text, (int, float)):
		value = float(text)
		return value if value == value and abs(value) != float("inf") else None
	t = _THOUSANDS_SEP.sub("", str(text).translate(_DIGITS))
	t = norm(t).replace(",", "")
	if not t:
		return None
	if _NUMBER_RE.fullmatch(t):
		return float(t)
	tokens: list[str] = []
	for raw in t.split(" "):
		if not raw:
			continue
		for piece in _split(raw):
			tokens.append(piece)
	comps: list[list[float]] = []  # [sign, value, is_integer_word]
	and_flag = minus = noun_one = dozen = False
	unit_key: str | None = None
	unit_seen = prev_num = False
	for tok in tokens:
		if tok == "و":
			and_flag = True
			continue
		if tok in _MINUS:
			minus = True
			continue
		if tok in _FILLER:
			continue
		sign = -1.0 if minus else 1.0
		numeric = _NUMBER_RE.fullmatch(tok)
		frac_text = _FRACTION_RE.fullmatch(tok)
		key = UNIT_WORDS.get(tok) or UNIT_WORDS.get(tok[2:] if tok.startswith("ال") else tok)
		if key and key != "dozen":
			if unit_key and key != unit_key:
				return None  # "3 كيلو و200 جرام": two different units are not one amount
			unit_key = key
		if (numeric or tok in _NUM or tok in _THOUSANDS) and unit_seen:
			return None  # a number after the unit ("2 كيلو و200"): not one amount
		if (numeric or tok in _NUM) and prev_num and not and_flag:
			return None  # two numbers side by side ("2 5") are not one amount
		if numeric or tok in _NUM:
			value = float(tok) if numeric else float(_NUM[tok])
			comps.append([sign, value, 0.0 if numeric and "." in tok else 1.0])
		elif frac_text and float(frac_text.group(2)):
			comps.append([sign, int(frac_text.group(1)) / int(frac_text.group(2)), 0.0])
		elif tok in _THOUSANDS and comps and not and_flag and comps[-1][1] < 1000 and comps[-1][0] > 0:
			comps[-1][1] *= 1000.0
		elif tok == "الف":
			comps.append([sign, 1000.0, 1.0])
		elif tok in _THOUSANDS:
			return None
		elif tok in _QUARTERS and comps:
			comps[-1][1] *= 0.25
			comps[-1][2] = 0.0
		elif tok in _FRACTIONS:
			frac = _FRACTIONS[tok]
			if comps and not and_flag and not minus and tok in _MULTIPLIED and comps[-1][2]:
				comps[-1][1] *= frac  # "تلات ربع"
				comps[-1][2] = 0.0
			elif and_flag or minus or comps:
				if not comps and noun_one:
					comps.append([1.0, 1.0, 1.0])
				scale = 1.0
				last = comps[-1] if comps else None
				if last and last[2] and last[1] >= 100 and last[1] % 100 == 0:
					scale = 1000.0 if last[1] % 1000 == 0 else 100.0
				comps.append([sign, frac * scale, 0.0])
			else:
				comps.append([sign, frac, 0.0])
		elif tok == "دسته" or tok == "دست" or tok == "دزينه":
			dozen = noun_one = unit_seen = True
		elif tok in ("دستتين", "دزينتين"):
			dozen = unit_seen = True
			comps.append([1.0, 2.0, 1.0])
		elif tok in BATCH_WORDS or (tok in UNIT_WORDS and tok not in _PLURAL_UNITS):
			noun_one = unit_seen = True
		elif tok in _PLURAL_BATCH or tok in _PLURAL_UNITS or (tok.startswith("ال") and tok[2:] in UNIT_WORDS):
			unit_seen = True
			continue
		elif _dual(tok):
			unit_seen = True
			comps.append([1.0, 2.0, 1.0])
		else:
			return None
		and_flag = minus = False
		prev_num = bool(numeric or tok in _NUM)
	if not comps:
		if not noun_one:
			return None
		comps.append([1.0, 1.0, 1.0])
	total = sum(c[0] * c[1] for c in comps)
	if dozen and dozen_multiplier:
		total *= 12.0
	return round(total, 6) if total >= 0 else None


def has_batch_word(text: Any) -> bool:
	"""Whether the words say batches (ضربة / ضربتين / ضربات / باتش / حلة ...): the count is of batches, not of a weight."""
	for tok in norm(text).replace(" و", " ").split(" "):
		tok = tok[1:] if tok.startswith("و") and tok[1:] in BATCH_WORDS else tok
		if tok in BATCH_WORDS or tok in _PLURAL_BATCH:
			return True
		for suffix in ("تين", "ين"):
			if tok.endswith(suffix) and (tok[: -len(suffix)] + "ه") in BATCH_WORDS:
				return True
	return False


def uom_key(name: Any) -> str | None:
	"""The unit key a UOM name stands for (``"Box 5 Kg"`` -> box), else ``None``."""
	return _key_of_uom_name(name)


def same_unit_key(a: str | None, b: str | None) -> bool:
	"""Equal unit keys; a jar and a piece are the same thing for a counted item."""
	if a == b:
		return True
	return a in _COUNT_KEYS and b in _COUNT_KEYS


def unit_words_in(text: Any) -> list[tuple[str, str]]:
	"""``[(key, word)]`` for the unit words of a sentence, in order (a carton of eggs is a plate)."""
	toks = norm(text).split(" ")
	out: list[tuple[str, str]] = []
	i = 0
	while i < len(toks):
		tok = toks[i]
		if len(tok) < 2 or tok in ("no", "ea"):
			i += 1
			continue
		if tok in ("كرتونه", "كرتون") and i + 1 < len(toks) and toks[i + 1] == "بيض":
			out.append(("plate", f"{tok} بيض"))
			i += 2
			continue
		key = UNIT_WORDS.get(tok) or (UNIT_WORDS.get(tok[2:]) if tok.startswith("ال") else None)
		if not key:
			for suffix in ("تين", "ين"):
				if tok.endswith(suffix):
					for stem in (tok[: -len(suffix)] + "ه", tok[: -len(suffix)]):
						if stem in UNIT_WORDS and stem not in _PLURAL_UNITS:
							key = UNIT_WORDS[stem]
		if key:
			out.append((key, tok))
		i += 1
	return out


def numbers_in(text: Any) -> list[float]:
	"""The distinct positive numbers a sentence says, as digits or as words ("3 ضربات" -> 3, "ضربتين" -> 2)."""
	t = norm(_THOUSANDS_SEP.sub("", str(text or "").translate(_DIGITS)))
	out = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", t)]
	toks = t.split(" ")
	bare = False
	for i in range(len(toks)):
		for j in range(i + 1, min(len(toks), i + 3) + 1):
			window = toks[i:j]
			value = parse_amount(" ".join(window), dozen_multiplier=False)
			if value and all(w in UNIT_WORDS or w in BATCH_WORDS for w in window):
				bare = bare or value == 1.0
				continue  # a bare "ضربة" / "كيلو" says one only when nothing else is counted
			if value and value > 0 and not any(abs(value - x) < 1e-9 for x in out):
				out.append(value)
	if bare and not out:
		out.append(1.0)
	return out
