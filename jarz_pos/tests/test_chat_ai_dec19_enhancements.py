"""Chat AI enhancements of 19 Dec 2026: short lines, customer history, nutrition and weights.

Pure functions of ``services/chat_drafts.py``; no site. Plain ``unittest.TestCase``;
a stub ``frappe`` is registered when frappe is not installed.
"""

import datetime
import sys
import types
import unittest
from types import SimpleNamespace

try:  # pragma: no cover - depends on the environment
	import frappe
except ImportError:  # pragma: no cover
	frappe = types.ModuleType("frappe")
	frappe.whitelist = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda fn: fn))
	frappe._ = lambda m: m
	frappe.local = SimpleNamespace()
	frappe.session = SimpleNamespace(user="Administrator")
	frappe.db = SimpleNamespace()
	frappe.log_error = lambda *a, **k: None
	frappe.get_traceback = lambda *a, **k: ""
	sys.modules["frappe"] = frappe
	_utils = types.ModuleType("frappe.utils")
	_utils.get_datetime = lambda d=None: d
	_utils.now_datetime = lambda: datetime.datetime(2026, 12, 19, 12, 0)
	_utils.nowdate = lambda: "2026-12-19"
	sys.modules["frappe.utils"] = _utils
	frappe.utils = _utils

from jarz_pos.Patches.v1_9 import medium_jar_250_facts as medium
from jarz_pos.Patches.v1_9 import nutrition_weights_dec_2026 as nutrition
from jarz_pos.services import chat_drafts as d

NOW = datetime.datetime(2026, 12, 19, 12, 0)
FACTS = medium.apply([{**f, "status": "Approved"} for f in nutrition.NEW_FACTS]) + [
	{
		"topic": "Calories per jar: Mango Cheesecake",
		"fact_ar": "Mango: الوسط 270 سعر حراري، يعني حصتين، كل حصة 135. والكبير 345 سعر حراري، يعني 3 حصص، كل حصة 115",
		"fact_en": "",
	},
	{
		"topic": "Calories per jar: Tiramisu",
		"fact_ar": "Tiramisu: الوسط 300 سعر حراري، يعني حصتين، كل حصة 150. والكبير 390 سعر حراري، يعني 3 حصص، كل حصة 130",
		"fact_en": "",
	},
]
CALORIES = d.calorie_allowances(FACTS)
WEIGHTS = d.weight_allowances(FACTS)
TOPICS = [f["topic"] for f in FACTS] + ["Servings per jar"]


class SplitIntoLinesTest(unittest.TestCase):
	def test_long_arabic_paragraph_becomes_short_lines(self):
		text = "اهلا بحضرتك يافندم 🥰 الأوردر بتاعك اتسجل وهيتجهز دلوقتي. هنوصلك في الميعاد اللي اتفقنا عليه. تحب تضيف حاجة تانية؟"
		out = d.split_into_lines(text)
		self.assertEqual(
			out.split("\n"),
			[
				"اهلا بحضرتك يافندم 🥰",
				"الأوردر بتاعك اتسجل وهيتجهز دلوقتي.",
				"هنوصلك في الميعاد اللي اتفقنا عليه.",
				"تحب تضيف حاجة تانية؟",
			],
		)

	def test_long_english_paragraph(self):
		text = (
			"Hi Sara! Your order is confirmed. We will deliver it tomorrow between 2 and 3 pm. Anything else?"
		)
		self.assertEqual(
			d.split_into_lines(text).split("\n"),
			[
				"Hi Sara!",
				"Your order is confirmed.",
				"We will deliver it tomorrow between 2 and 3 pm.",
				"Anything else?",
			],
		)

	def test_placeholders_urls_and_numbers_are_not_broken(self):
		text = (
			"تمام يافندم. السعر {{price:BB-M}} للوسط. اطلب من https://orderjarz.com/shop.php?a=1. "
			"الحساب 3.5 كيلو و12.30 الساعة. تحب أي نكهة؟"
		)
		lines = d.split_into_lines(text).split("\n")
		self.assertIn("السعر {{price:BB-M}} للوسط.", lines)
		self.assertIn("اطلب من https://orderjarz.com/shop.php?a=1.", lines)
		self.assertIn("الحساب 3.5 كيلو و12.30 الساعة.", lines)
		self.assertEqual(" ".join(lines), text)

	def test_multi_line_short_and_single_sentence_text_is_left_alone(self):
		for text in (
			"اهلا يافندم 🥰\nتحب تطلب ايه؟ وتحب تبعتلي عنوانك وميعاد التوصيل اللي يناسبك والنكهات اللي عايزها؟ اتفضل",
			"اكيد يافندم 🥰 تحب تطلب ايه؟",
			"",
			"{{menu}}",
		):
			self.assertEqual(d.split_into_lines(text), text)
		one = "الأوردر بتاعك هيتجهز وهيوصلك في الميعاد اللي اتفقنا عليه ومعاه كل حاجة طلبتها يافندم"
		self.assertEqual(d.split_into_lines(one), one)

	def test_a_lone_emoji_stays_on_its_line(self):
		text = "تمام يافندم! 🥰 الأوردر هيتجهز دلوقتي وهيوصلك في أقرب وقت ممكن. شكراً ليك."
		lines = d.split_into_lines(text).split("\n")
		self.assertEqual(lines[0], "تمام يافندم! 🥰")
		self.assertTrue(all(line.strip() for line in lines))


class PromptTest(unittest.TestCase):
	def test_short_lines_rule(self):
		self.assertIn("short sentences, one idea per line", d.SYSTEM_PROMPT)
		self.assertIn("Never a block", d.SYSTEM_PROMPT)

	def test_history_rule(self):
		p = " ".join(d.SYSTEM_PROMPT.split())
		self.assertIn("زي المرة اللي فاتت", p)
		self.assertIn("gives an order number", p)
		self.assertIn("and earlier orders", p)

	def test_weights_and_calories_are_opened_for_approved_facts(self):
		p = d.SYSTEM_PROMPT
		self.assertIn('the "Net weight per jar" fact', p)
		self.assertIn("a flavour with no such fact", p)
		self.assertNotIn("gram weights", p)


class NutritionTest(unittest.TestCase):
	def test_every_flavour_has_an_approved_calorie_fact(self):
		names = {c["flavour"] for c in CALORIES}
		self.assertEqual(
			names,
			{
				"Mango Cheesecake",
				"Tiramisu",
				"Blueberry Cheesecake",
				"Strawberry Cheesecake",
				"Chocolate Hazelnut",
				"Pistachio",
				"Red Velvet",
				"Molten Cake",
			},
		)

	def test_figures_and_servings_per_jar(self):
		by = {c["flavour"]: c["figures"] for c in CALORIES}
		for figure in (550, 275, 760, 253):
			self.assertIn(figure, by["Blueberry Cheesecake"])
		for figure in (685, 343, 900, 300):
			self.assertIn(figure, by["Chocolate Hazelnut"])
		for figure in (695, 910, 525, 700, 725, 730):
			self.assertTrue(any(figure in v for v in by.values()))

	def test_each_flavour_passes_with_its_figures_in_arabic_and_english(self):
		for text in (
			"بلوبيري الوسط 550 سعر حراري، يعني حصتين، كل حصة 275",
			"Strawberry Large: 760 kcal",
			"شوكولاتة بندق الوسط 685 سعر حراري",
			"شوكولاتة بندق الكبير 900 سعر حراري",
			"بيستاشيو الكبير 910 سعر حراري",
			"ريد فيلفت الوسط 525 سعر حراري",
			"ريدفلفت الكبير 700 سعر حراري",
			"مولتن كيك الوسط 725 سعر حراري",
			"مولتين الكبير 730 سعر حراري",
			"المانجو الوسط 270 سعر حراري",
		):
			self.assertEqual(d.claim_warnings(text, TOPICS, CALORIES, None, WEIGHTS), [], text)

	def test_wrong_or_borrowed_figures_still_warn(self):
		out = d.claim_warnings("بيستاشيو الوسط 550 سعر حراري", TOPICS, CALORIES, None, WEIGHTS)
		self.assertTrue(any(w.startswith("calorie figure not approved") for w in out), out)
		out = d.claim_warnings("كونافة الوسط 550 سعر حراري", TOPICS, CALORIES, None, WEIGHTS)
		self.assertIn(d.NUTRITION_WARNING, out)

	def test_net_weight_wording_passes_other_grams_do_not(self):
		for text in (
			"الوزن الصافي: الوسط 170 جرام والكبير 234 جرام",
			"ما عدا مانجو 156 و204 جرام، تيراميسو 129 و170 جرام، ومولتن كيك 180 جرام للحجمين",
			"Net weight: Medium 170 g, Large 234 g; Mango 156 g / 204 g",
			"الوسط ١٧٠ جرام",
		):
			self.assertEqual(d.claim_warnings(text, TOPICS, CALORIES, None, WEIGHTS), [], text)
		for text in (
			"الوسط 200 جرام",
			"الوسط 170 جرام وطبقة الكريمة 40 جرام",
			"Medium is 300 g",
			"الوسط 170 كيلو",
			"بالجرام",
		):
			out = d.claim_warnings(text, TOPICS, CALORIES, None, WEIGHTS)
			self.assertIn("banned wording (gram weight): rewrite without it", out, text)

	def test_without_the_weight_fact_every_gram_figure_warns(self):
		out = d.claim_warnings("الوسط 170 جرام", TOPICS, CALORIES, None, [])
		self.assertIn("banned wording (gram weight): rewrite without it", out)

	def test_weight_figures_and_built_in_facts(self):
		self.assertEqual(WEIGHTS, [129, 156, 170, 176, 180, 204, 234])
		self.assertEqual(d.claim_warnings("الوزن الصافي: الوسط 170 جرام والكبير 234 جرام"), [])
		self.assertIn("banned wording (gram weight): rewrite without it", d.claim_warnings("الوسط 99 جرام"))

	def test_gram_figures_are_not_typed_prices(self):
		self.assertEqual(d.typed_number_warnings("الوسط 170 جرام والكبير 234 جرام، مانجو 156 و204 جرام"), [])
		self.assertEqual(d.typed_number_warnings("Medium 170 g, Large 234 g"), [])

	def test_held_row_is_renamed_in_place(self):
		old = nutrition.NARROWED[0][0]
		rows = nutrition.apply([{"topic": old, "status": "On Hold", "fact_ar": ""}])
		self.assertEqual(
			rows[0]["topic"],
			"Nutrition beyond calories and net weight (protein, fat, sugar numbers, health benefits)",
		)
		self.assertEqual(rows[0]["status"], "On Hold")
		again = nutrition.apply(rows)
		self.assertEqual(again, rows)
		self.assertIn(rows[0]["topic"], d.DEFAULT_NOT_APPROVED)

	def test_context_cache_key_is_bumped(self):
		import inspect

		self.assertIn("v14", inspect.getsource(d.build_context))


class CustomerHistoryTest(unittest.TestCase):
	LAST = {
		"name": "ACC-SINV-0001",
		"order_ref": "24129",
		"posting_date": datetime.date(2026, 12, 17),
		"posting_time": "18:42:10",
		"custom_sales_invoice_state": "Out for Delivery",
		"custom_payment_method": "Instapay",
		"outstanding_amount": 0,
		"status": "Paid",
		"custom_delivery_date": datetime.date(2026, 12, 18),
		"custom_delivery_time_from": datetime.timedelta(hours=14),
		"custom_delivery_duration": 120,
		"custom_kanban_profile": "Dokki",
		"lines": [{"item": "Blueberry Medium", "qty": 2.0}, {"item": "Mango Large", "qty": 1.0}],
	}
	PREV = {
		"name": "ACC-SINV-0000",
		"order_ref": "23990",
		"posting_date": datetime.date(2026, 12, 1),
		"custom_sales_invoice_state": "Delivered",
		"lines": [{"item": "Tiramisu Large", "qty": 3.0}],
	}

	def profile(self, **extra):
		return {
			"total_orders": 7,
			"last_order_date": datetime.datetime(2026, 12, 17, 18, 42),
			"last_order": self.LAST,
			"last_order_items": ["Blueberry Medium", "Mango Large"],
			"last_order_state": "Out for Delivery",
			"previous_orders": [self.PREV],
			**extra,
		}

	def test_last_order_is_detailed_even_when_not_recent(self):
		text = d.render_customer_profile(self.profile(), NOW)
		self.assertIn("LAST ORDER: #24129, placed Thu 17 Dec 2026 18:42", text)
		self.assertIn("Items: Blueberry Medium x 2, Mango Large x 1.", text)
		self.assertIn("Board state now: «Out for Delivery».", text)
		self.assertIn("Delivery slot: Fri 18 Dec 14:00-16:00.", text)
		self.assertIn("Payment: paid (Instapay).", text)
		self.assertIn("Branch: Dokki.", text)
		self.assertIn("#23990 | Tue 01 Dec 2026 | Tiramisu Large x 3 | Delivered", text)

	def test_unpaid_order_and_no_money_amounts(self):
		last = {**self.LAST, "outstanding_amount": 450.0, "status": "Unpaid", "custom_payment_method": ""}
		text = d.render_customer_profile(self.profile(last_order=last), NOW)
		self.assertIn("Payment: unpaid.", text)
		self.assertNotIn("450", text)

	def test_profile_without_detail_keeps_the_old_wording(self):
		text = d.render_customer_profile(
			{
				"total_orders": 2,
				"last_order_date": datetime.datetime(2026, 12, 17, 18, 42),
				"last_order_items": ["Mango Medium"],
			},
			NOW,
		)
		self.assertIn("Orders so far: 2; last on 17 Dec 2026 (2 days ago): Mango Medium.", text)
		self.assertNotIn("LAST ORDER", text)

	def test_order_ref_falls_back_to_the_invoice_name(self):
		last = {k: v for k, v in self.LAST.items() if k != "order_ref"}
		self.assertIn("#ACC-SINV-0001", d.render_customer_profile(self.profile(last_order=last), NOW))

	def test_qty_text_and_slot_helpers(self):
		self.assertEqual(d._qty_text(2.0), "2")
		self.assertEqual(d._qty_text(1.5), "1.5")
		self.assertEqual(d._order_slot({}), "")
		self.assertEqual(d._order_slot({"custom_delivery_date": datetime.date(2026, 12, 18)}), "Fri 18 Dec")


if __name__ == "__main__":
	unittest.main()
