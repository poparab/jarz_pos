"""Jarz Staff Assistant units (Version 5) -- mocked, no site, no network.

Pins ``assistant_units``: spoken amounts, spoken unit -> the item's real UOM, global conversions, whole-number
units and recipe batches. Plain ``unittest.TestCase``; a stub ``frappe`` is registered when frappe is not installed.
"""

import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

try:  # pragma: no cover - depends on the environment
	import frappe
except ImportError:  # pragma: no cover
	frappe = types.ModuleType("frappe")
	frappe.whitelist = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda fn: fn))
	frappe._ = lambda m: m
	frappe.local = SimpleNamespace()
	frappe.session = SimpleNamespace(user="Guest")
	frappe.db = SimpleNamespace()
	frappe.get_all = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db"))
	sys.modules["frappe"] = frappe

from jarz_pos.services import assistant_units as u

BUTTER = {
	"stock_uom": "Kg",
	"uom_options": [
		{"uom": "Carton 10 Kg Flechard", "factor": 10.0},
		{"uom": "Gram", "factor": 0.001},
		{"uom": "Box 5 Kg", "factor": 5.0},
		{"uom": "Box 2.7 Kg", "factor": 2.7},
	],
}
MILK = {"stock_uom": "Litre", "uom_options": [{"uom": "Carton", "factor": 12.0}, {"uom": "Box", "factor": 6.0}, {"uom": "Box 5 Litre", "factor": 5.0}]}
JAR = {"stock_uom": "Nos", "uom_options": [{"uom": "Palette", "factor": 960.0}]}


def no_global(key, stock):
	return None


class ParseAmountTest(unittest.TestCase):
	def check(self, text, want):
		got = u.parse_amount(text)
		if want is None:
			self.assertIsNone(got, text)
		else:
			self.assertIsNotNone(got, text)
			self.assertAlmostEqual(got, want, places=5, msg=text)

	def test_fractions(self):
		for text, want in (("نص", 0.5), ("نصف", 0.5), ("ربع", 0.25), ("تلت", 1 / 3), ("ثلث", 1 / 3), ("تلتين", 2 / 3)):
			self.check(text, want)

	def test_noun_plus_and_a_half(self):
		self.check("ضربة ونص", 1.5)
		self.check("كيلو ونص", 1.5)
		self.check("ضربة وربع", 1.25)
		self.check("نص ضربة", 0.5)
		self.check("ربع كيلو", 0.25)
		self.check("تلاتة ونص", 3.5)

	def test_minus_a_fraction(self):
		self.check("اتنين الا ربع", 1.75)
		self.check("اتنين إلا ربع", 1.75)
		self.check("تلاتة الا تلت", 3 - 1 / 3)

	def test_dozen(self):
		self.check("دستة", 12)
		self.check("دستتين", 24)
		self.check("نص دستة", 6)
		self.check("دستة ونص", 18)
		self.check("3 دستة", 36)

	def test_dual_and_plain_counts(self):
		self.check("ضربتين", 2)
		self.check("علبتين", 2)
		self.check("تلات ضربات", 3)
		self.check("اتنين كيلو", 2)
		self.check("خمسة وعشرين", 25)

	def test_spoken_thousands_and_hundreds(self):
		self.check("ألف", 1000)
		self.check("ألفين", 2000)
		self.check("ميت", 100)
		self.check("مية", 100)
		self.check("ميتين", 200)
		self.check("تلتميت", 300)
		self.check("تلتمية", 300)
		self.check("خمسميت", 500)
		self.check("ألفين ونص", 2500)
		self.check("ألف وربع", 1250)
		self.check("ميتين وخمسين", 250)
		self.check("تلات تلاف", 3000)
		self.check("خمسين ألف", 50000)
		self.check("ألف وخمسميت", 1500)

	def test_digits(self):
		self.check("2.5", 2.5)
		self.check("٢٫٥", 2.5)
		self.check("٣", 3)
		self.check("1/2", 0.5)
		self.check("3 ربع", 0.75)
		self.check(7, 7)
		self.check(1.25, 1.25)

	def test_thousands_separators(self):
		for text in ("1,500", "1،500", "1٬500", "٢,٥٠٠"):
			self.check(text, 1500 if text[0] in "1" else 2500)
		self.check("1,500,000", 1500000)
		self.check("2,5", None)  # not a thousands group

	def test_two_units_or_a_number_after_the_unit_is_none(self):
		self.check("3 كيلو و200 جرام", None)
		self.check("2 كيلو و200", None)
		self.check("3 كيلو", 3)
		self.check("كيلو ونص", 1.5)

	def test_minus_a_quarter_of_a_hundred_or_a_thousand(self):
		self.check("ألف إلا ربع", 750)
		self.check("مية إلا ربع", 75)
		self.check("ألفين إلا ربع", 1750)
		self.check("اتنين إلا ربع", 1.75)

	def test_dual_unit_words(self):
		for word in ("جرامين", "كيلوين", "لترين", "كرتونتين"):
			self.check(word, 2)

	def test_dozen_can_be_counted_without_the_twelve(self):
		self.assertEqual(u.parse_amount("3 دستة", dozen_multiplier=False), 3)
		self.assertEqual(u.parse_amount("دستة", dozen_multiplier=False), 1)
		self.assertEqual(u.parse_amount("دستتين", dozen_multiplier=False), 2)
		self.assertEqual(u.parse_amount("3 دستة"), 36)

	def test_numbers_and_unit_words_in_a_sentence(self):
		self.assertEqual(u.numbers_in("3 ضربات ريد فيلفت"), [3.0])
		self.assertEqual(sorted(u.numbers_in("ضربتين يعني 27 كيلو")), [2.0, 27.0])
		self.assertEqual(u.unit_words_in("3 كرتونة زبدة"), [("carton", "كرتونه")])
		self.assertEqual(u.unit_words_in("كرتونة بيض")[0][0], "plate")
		self.assertEqual(u.unit_words_in("زبدة ل 3"), [])

	def test_unknown_is_none(self):
		for text in (None, "", "   ", "بكرة", "زبدة", True, "ضربات"):
			self.check(text, None)

	def test_batch_words(self):
		self.assertTrue(u.has_batch_word("ضربتين"))
		self.assertTrue(u.has_batch_word("ضربة ونص"))
		self.assertTrue(u.has_batch_word("تلات ضربات"))
		self.assertTrue(u.has_batch_word("2 باتش"))
		self.assertFalse(u.has_batch_word("20 كيلو"))
		self.assertFalse(u.has_batch_word(None))


class ResolveTest(unittest.TestCase):
	def resolve(self, info, spoken, glob=no_global):
		return u.resolve_with(u.units_of(info), spoken, glob)

	def test_nothing_said_is_the_stock_uom(self):
		self.assertEqual(self.resolve(BUTTER, None), {"uom": "Kg", "factor": 1.0, "how": "exact"})
		self.assertEqual(self.resolve(BUTTER, "  ")["uom"], "Kg")

	def test_exact_name_ignores_case(self):
		got = self.resolve(MILK, "carton")
		self.assertEqual((got["uom"], got["factor"], got["how"]), ("Carton", 12.0, "exact"))
		self.assertEqual(self.resolve(BUTTER, "kg")["factor"], 1.0)

	def test_spoken_arabic_word_finds_the_items_own_unit(self):
		got = self.resolve(BUTTER, "كرتونة")
		self.assertEqual((got["uom"], got["factor"], got["how"]), ("Carton 10 Kg Flechard", 10.0, "item"))
		self.assertEqual(self.resolve(BUTTER, "كراتين")["uom"], "Carton 10 Kg Flechard")
		self.assertEqual(self.resolve(MILK, "كرتونه")["uom"], "Carton")

	def test_kilo_is_the_stock_kg(self):
		got = self.resolve(BUTTER, "كيلو")
		self.assertEqual((got["uom"], got["factor"]), ("Kg", 1.0))

	def test_gram_row_of_the_item_beats_the_global_table(self):
		got = self.resolve(BUTTER, "جرام", glob=lambda k, s: ("Gram", 0.5))
		self.assertEqual((got["uom"], got["factor"], got["how"]), ("Gram", 0.001, "item"))

	def test_two_boxes_is_ambiguous(self):
		self.assertIsNone(self.resolve(BUTTER, "علبة"))

	def test_a_plain_box_beats_boxes_with_a_size(self):
		got = self.resolve(MILK, "علبة")
		self.assertEqual((got["uom"], got["factor"]), ("Box", 6.0))

	def test_unit_the_item_does_not_have_is_none(self):
		self.assertIsNone(self.resolve(JAR, "كرتونة"))
		self.assertIsNone(self.resolve({"stock_uom": "Kg", "uom_options": []}, "كرتونة"))
		self.assertIsNone(self.resolve(BUTTER, "ما_بيعرفش"))

	def test_global_gram_to_kg(self):
		info = {"stock_uom": "Kg", "uom_options": []}
		got = self.resolve(info, "جرام", glob=u.global_factor)  # no site: the metric table answers
		self.assertEqual((got["uom"], got["factor"], got["how"]), ("Gram", 0.001, "global"))
		got = self.resolve({"stock_uom": "Litre", "uom_options": []}, "ملي", glob=u.global_factor)
		self.assertEqual((got["factor"], got["how"]), (0.001, "global"))

	def test_global_table_row_wins_over_the_metric_table(self):
		rows = [{"from_uom": "Gram", "value": 0.00099}]
		with mock.patch.object(frappe, "get_all", return_value=rows, create=True):
			got = self.resolve({"stock_uom": "Kg", "uom_options": []}, "جرام", glob=u.global_factor)
		self.assertEqual((got["uom"], got["factor"]), ("Gram", 0.00099))

	def test_global_reverse_row_is_inverted(self):
		calls = []

		def get_all(doctype, filters=None, **kw):
			calls.append(filters)
			return [] if "from_uom" in filters and filters["from_uom"] != "Kg" else [{"to_uom": "Gram", "value": 1000.0}]

		with mock.patch.object(frappe, "get_all", side_effect=get_all, create=True):
			got = u.global_factor("gram", "Kg")
		self.assertEqual((got[0], round(got[1], 6)), ("Gram", 0.001))

	def test_dozen_of_a_counted_item_is_twelve(self):
		got = self.resolve(JAR, "دستة")
		self.assertEqual((got["uom"], got["factor"], got["how"]), ("Dozen", 12.0, "word"))

	def test_jar_and_piece_are_the_counted_stock_uom(self):
		for word in ("برطمان", "حبة", "قطعة", "جار"):
			got = self.resolve(JAR, word)
			self.assertEqual((got["uom"], got["factor"]), ("Nos", 1.0), word)

	def test_dozen_of_a_weighed_item_is_unknown(self):
		self.assertIsNone(self.resolve({"stock_uom": "Kg", "uom_options": []}, "دستة"))

	def test_options_without_a_factor_are_ignored(self):
		info = {"stock_uom": "Litre", "uom_options": [{"uom": "Carton", "factor": None}]}
		self.assertIsNone(self.resolve(info, "كرتونة"))

	def test_egg_carton_is_a_plate(self):
		info = {"stock_uom": "piece", "uom_options": [{"uom": "plate", "factor": 30.0}]}
		self.assertEqual(self.resolve(info, "كرتونة بيض")["uom"], "plate")
		self.assertIsNone(self.resolve(info, "كرتونة"))

	def test_canonical_unit(self):
		self.assertEqual(u.canonical_unit("كيلو"), "kg")
		self.assertEqual(u.canonical_unit("الكرتونة"), "carton")
		self.assertEqual(u.canonical_unit("شكاير"), "bag")
		self.assertEqual(u.canonical_unit("جم"), "gram")
		self.assertIsNone(u.canonical_unit("ضربة"))


class DbBackedTest(unittest.TestCase):
	def setUp(self):
		u.reset_cache()

	def tearDown(self):
		u.reset_cache()

	def fake(self, stock="Kg", rows=(), whole=None, bom=None):
		def get_value(doctype, name, field=None, *a, **k):
			if doctype == "Item":
				return stock
			if doctype == "UOM":
				return (whole or {}).get(name, 0)
			if doctype == "BOM":
				return bom
			return None

		def get_all(doctype, **kw):
			if doctype == "UOM Conversion Detail":
				return list(rows)
			raise RuntimeError("no table")

		return (
			mock.patch.object(frappe, "db", SimpleNamespace(get_value=get_value), create=True),
			mock.patch.object(frappe, "get_all", side_effect=get_all, create=True),
		)

	def test_item_units_reads_the_stock_uom_and_the_rows_once(self):
		rows = [{"uom": "Carton", "conversion_factor": 12}, {"uom": "Kg", "conversion_factor": 1}, {"uom": "Bad", "conversion_factor": 0}]
		p1, p2 = self.fake(stock="Kg", rows=rows)
		with p1, p2 as get_all:
			got = u.item_units("BUTTER")
			again = u.item_units("BUTTER")
		self.assertIs(got, again)
		self.assertEqual(get_all.call_count, 1)
		self.assertEqual(got["stock_uom"], "Kg")
		self.assertEqual([o["uom"] for o in got["options"]], ["Kg", "Carton"])
		self.assertEqual(got["options"][1]["factor"], 12.0)

	def test_resolve_uom_and_to_stock(self):
		rows = [{"uom": "Carton 10 Kg Flechard", "conversion_factor": 10}]
		p1, p2 = self.fake(stock="Kg", rows=rows)
		with p1, p2:
			self.assertEqual(u.resolve_uom("BUTTER", "كرتونة")["uom"], "Carton 10 Kg Flechard")
			got = u.to_stock("BUTTER", 3, "كرتونة")
			self.assertEqual((got["stock_qty"], got["stock_uom"], got["factor"]), (30.0, "Kg", 10.0))
			half = u.to_stock("BUTTER", 500, "جرام")
			self.assertEqual((half["stock_qty"], half["uom"]), (0.5, "Gram"))
			self.assertIsNone(u.to_stock("BUTTER", 3, "شيكارة"))
			self.assertEqual(u.to_stock("BUTTER", 2, None)["stock_qty"], 2.0)

	def test_unreadable_item_gives_no_stock_uom(self):
		p1, p2 = self.fake(stock=None)
		with p1, p2:
			self.assertIsNone(u.item_units("NOPE")["stock_uom"])
			self.assertIsNone(u.resolve_uom("NOPE", "كيلو"))

	def test_is_whole(self):
		p1, p2 = self.fake(whole={"Tray": 1})
		with p1, p2:
			for name in ("Nos", "nos", "piece", "Unit", "Box", "Pair", "Set", "jar"):
				self.assertTrue(u.is_whole(name), name)
			self.assertTrue(u.is_whole("Tray"))
			self.assertFalse(u.is_whole("Kg"))
			self.assertFalse(u.is_whole(None))
			self.assertFalse(u.is_whole(""))

	def test_is_whole_survives_a_missing_db(self):
		with mock.patch.object(frappe, "db", SimpleNamespace(), create=True):
			self.assertFalse(u.is_whole("Kg"))

	def test_bom_batch_in_the_stock_uom(self):
		bom = {"name": "BOM-Butter Biscuit-004", "quantity": 13.674, "uom": "Kg"}
		p1, p2 = self.fake(stock="Kg", bom=bom)
		with p1, p2:
			got = u.bom_batch("BUTTER-BISCUIT")
		self.assertEqual(got["bom"], "BOM-Butter Biscuit-004")
		self.assertEqual((got["batch_qty"], got["batch_stock_qty"], got["is_batch"]), (13.674, 13.674, True))
		self.assertEqual((got["bom_uom"], got["stock_uom"]), ("Kg", "Kg"))

	def test_bom_batch_of_one_is_not_a_batch(self):
		p1, p2 = self.fake(stock="Nos", bom={"name": "B", "quantity": 1, "uom": "Nos"})
		with p1, p2:
			got = u.bom_batch("TIRA")
		self.assertEqual((got["batch_stock_qty"], got["is_batch"]), (1.0, False))

	def test_bom_in_another_unit_is_converted(self):
		rows = [{"uom": "Gram", "conversion_factor": 0.001}]
		p1, p2 = self.fake(stock="Kg", rows=rows, bom={"name": "B", "quantity": 500, "uom": "Gram"})
		with p1, p2:
			got = u.bom_batch("MIX")
		self.assertEqual((got["batch_stock_qty"], got["is_batch"]), (0.5, True))

	def test_bom_in_an_unconvertible_unit_has_no_stock_yield(self):
		p1, p2 = self.fake(stock="Kg", bom={"name": "B", "quantity": 4, "uom": "Tray"})
		with p1, p2:
			got = u.bom_batch("MIX")
		self.assertIsNone(got["batch_stock_qty"])

	def test_no_bom_is_none(self):
		p1, p2 = self.fake(stock="Kg", bom=None)
		with p1, p2:
			self.assertIsNone(u.bom_batch("RAW"))


if __name__ == "__main__":  # pragma: no cover
	unittest.main()
