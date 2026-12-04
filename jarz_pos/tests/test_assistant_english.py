"""Staff Assistant Version 9: English next to Egyptian Arabic -- mocked, no site, no network."""

import re
import unittest
from unittest import mock

from jarz_pos.services import assistant as a
from jarz_pos.services import assistant_ask as ask
from jarz_pos.services import assistant_lang as L
from jarz_pos.services import chat_transcribe
from jarz_pos.tests import test_assistant as ta
from jarz_pos.tests.test_assistant_ask import MANAGER, BriefingTests

ARABIC = re.compile("[؀-ۿ]")


class DetectTest(unittest.TestCase):
	def test_latin_majority_is_english_arabic_is_arabic(self):
		self.assertEqual(L.detect("40 medium mango"), "en")
		self.assertEqual(L.detect("عملنا 40 مانجو"), "ar")
		self.assertEqual(L.detect("عملنا 30 mango medium وبعتنا 10 للدقي"), "ar")
		self.assertEqual(L.detect("make 30 medium mango and send 10 to دقي"), "en")
		# Arabic sentences carrying English item names, links or times stay Arabic (word count, Arabic-weighted)
		self.assertEqual(L.detect("عملنا 40 Blueberry Medium"), "ar")
		self.assertEqual(L.detect("نزلت الستوري، ده اللينك https://www.instagram.com/stories/jarz.eg/1"), "ar")
		self.assertEqual(L.detect("خليها 7pm"), "ar")
		self.assertEqual(L.detect("send 20 Tiramisu Medium to Dokki tomorrow"), "en")
		self.assertIsNone(L.detect("https://example.com #tag @x"))
		self.assertIsNone(L.detect("40"))
		self.assertIsNone(L.detect(""))

	def test_resolve_order_words_then_hint_then_user_then_arabic(self):
		self.assertEqual(L.resolve("hello there", "ar"), "en")
		self.assertEqual(L.resolve(None, "en-US"), "en")
		self.assertEqual(L.resolve("", "fr"), "ar")
		with mock.patch.object(L, "user_language", return_value="en"):
			self.assertEqual(L.resolve(None, None, "u@x"), "en")
			self.assertEqual(L.resolve(None, "ar", "u@x"), "ar")

	def test_use_scopes_the_language(self):
		self.assertEqual(L.current(), "ar")
		with L.use("en"):
			self.assertEqual(L.current(), "en")
		self.assertEqual(L.current(), "ar")


class EnglishReplyTest(unittest.TestCase):
	def run_en(self, act, **over):
		return a.postprocess(ta.model(act), ta.v3ctx(lang="en", **over))

	def test_arabic_stays_identical_without_lang(self):
		out = a.postprocess(ta.model(ta.action("expense", amount=0)), ta.v3ctx())
		self.assertEqual(out["ask_back"], "كام المبلغ؟")
		self.assertEqual(out["lang"], "ar")
		self.assertTrue(a.stock_answer_text([], []).startswith("مفيش"))

	def test_default_ask_back_and_say_are_english(self):
		out = self.run_en(ta.action("expense", amount=0, say="سجلت"))
		self.assertEqual((out["ask_back"], out["say"], out["lang"]), ("How much is the amount?", "How much is the amount?", "en"))

	def test_business_answer_is_english(self):
		cash = a.postprocess(
			ta.model(ta.action("business_question", target="cash")),
			ta.v3ctx(lang="en"),
		)
		self.assertTrue(cash["answer"].startswith("Cash balance now"), cash["answer"])
		self.assertEqual(cash["rows"][-1]["label"], "Total")

	def test_stock_answer_and_capabilities_are_english(self):
		with L.use("en"):
			text = a.stock_answer_text([{"item_code": "M", "item_name": "Milk", "qty": 12, "uom": "Litre", "warehouse": "Dokki"}])
			self.assertEqual(text, "Current stock — Milk: 12 Litre in Dokki")
			self.assertFalse(ARABIC.search(a.capabilities_answer({"expense": True, "task": True})))

	def test_honest_say_english_tail_becomes_review_note(self):
		with L.use("en"):
			out = a.honest_say("I have 10 cartons of milk, shall I confirm it?", ["Line 1: quantity is missing"], None)
		self.assertEqual(out, "I have 10 cartons of milk, there are things to review before confirming")
		with L.use("en"):
			self.assertEqual(
				a.honest_say("10 cartons of milk, shall I confirm it?", [], None), "10 cartons of milk, shall I confirm it?"
			)

	def test_undo_explanations_are_english(self):
		with L.use("en"):
			self.assertIn("cannot be undone", a.UNDO_EXPLAIN_EN["production"])
			self.assertEqual(a._undo_explain("approval"), a.UNDO_EXPLAIN_EN["approval"])
		self.assertEqual(a._undo_explain("approval"), a.UNDO_EXPLAIN["approval"])

	def test_ask_gets_the_reply_language(self):
		seen = []
		fn = a.ask_for("u@x")
		with mock.patch("importlib.import_module") as imp, L.use("en"):
			imp.return_value.answer = lambda user, q, **kw: seen.append(kw["lang"]) or {}
			fn("how much cheese")
		self.assertEqual(seen, ["en"])

	def test_english_item_name_reaches_the_catalog_line(self):
		# the model matches "40 medium mango" to the catalog; the server keeps the person's words as the source
		c = ta.v3ctx(lang="en")
		c["bom_items"] = {"MANGO-M": {"bom": "BOM-1", "item_name": "Mango Medium", "stock_uom": "Nos"}}
		act = ta.action("production", say="Made 40 Mango Medium, shall I confirm it?")
		act["lines"] = [{"source_text": "40 medium mango", "item_code": "MANGO-M", "qty": 40, "uom": "Nos", "rate": 0,
			"amount": 0, "confidence": "high", "qty_text": "", "batches": 0}]
		out = a.postprocess(ta.model(act), c)
		line = out["draft"]["lines"][0]
		self.assertEqual((line["item_code"], line["qty"]), ("MANGO-M", 40))

	def test_task_for_a_person_is_assigned_to_them(self):
		for lang, title in (("ar", "تجهيزات تصوير ريلز المانجو"), ("en", "Mango reel shoot prep")):
			act = ta.action("task", title=title, ref="mona@x", ref_text="Kareem")
			act["lines"] = [
				{"source_text": s, "item_code": "", "qty": 0, "uom": "", "qty_text": "", "rate": 0, "amount": 0,
				 "confidence": "high", "batches": 0}
				for s in ("shoot the mango reels", "buy a white backdrop", "set up the lighting")
			]
			out = a.postprocess(ta.model(act), ta.r2ctx(lang=lang, caller="ahmed@x"))
			d = out["draft"]
			self.assertEqual((d["assigned_to"], d["title"]), ("mona@x", title))
			self.assertEqual([s["title"] for s in d["subtasks"]][0], "shoot the mango reels")
		self.assertIn("SUMMARISES", a.SYSTEM_PROMPT)


class MessagesTest(unittest.TestCase):
	def test_shortage_fix_and_task_questions_follow_the_language(self):
		from jarz_pos.services import assistant_shortage as sh
		from jarz_pos.services import assistant_tasks as tk

		fixes = {"work_orders": [{"qty": 2.5, "uom": "Kg", "item_name": "Mix", "work_order": "WO-1"}], "counted": []}
		self.assertEqual(sh.fix_message(fixes), "اتعمل 2.5 كيلو Mix (WO-1)")
		with L.use("en"):
			self.assertEqual(sh.fix_message(fixes), "Made 2.5 Kg Mix (WO-1)")
			self.assertEqual(tk.default_ask_back({}), "Which task?")
		self.assertEqual(tk.default_ask_back({}), "أنهي تاسك؟")


class PromptAndTranscriptionTest(unittest.TestCase):
	def test_english_directive_only_for_english(self):
		en = a.user_prompt_text("40 medium mango", None, None, 0, lang="en")
		ar = a.user_prompt_text("عملنا 40 مانجو", None, None, 0, lang="ar")
		self.assertIn("Reply language: ENGLISH", en)
		self.assertNotIn("Reply language", ar)
		self.assertEqual(ar, a.user_prompt_text("عملنا 40 مانجو", None, None, 0))

	def test_staff_instruction_allows_english_and_a_mix(self):
		text = a.STAFF_INSTRUCTION
		for needle in ("Egyptian Arabic, English, or a mix", "script it was said in", "Western digits"):
			self.assertIn(needle, text)

	def test_customer_chat_instruction_is_untouched(self):
		with open(chat_transcribe.__file__, encoding="utf-8") as fh:
			src = fh.read()
		self.assertNotIn("Egyptian Arabic, English, or a mix", src)


class LangParamTest(unittest.TestCase):
	def test_request_view_carries_lang(self):
		doc = mock.Mock(status="Answered", kind="ask", name="R1", view_json='{"lang": "en", "say": "ok"}',
			draft_json="[]", transcript=None, answer="ok", batch=None, thread=None, creation=None, input_text=None)
		doc.name = "R1"
		with mock.patch.object(a, "_image_count", return_value=0):
			self.assertEqual(a.request_view(doc)["lang"], "en")
			doc.view_json = "{}"
			doc.answer = "تمام"
			self.assertEqual(a.request_view(doc, "en")["lang"], "ar")
			doc.answer = "123"
			doc.view_json = '{"say": "123"}'
			self.assertEqual(a.request_view(doc, "en")["lang"], "en")

	def test_run_briefing_passes_and_returns_lang(self):
		with mock.patch("importlib.import_module") as imp:
			imp.return_value.briefing = lambda user, **kw: {"say": kw["lang"]}
			self.assertEqual(a.run_briefing("u@x", lang="en")["lang"], "en")
			self.assertEqual(a.run_briefing("u@x", lang="xx")["lang"], "ar")


class EnglishBriefingTest(BriefingTests):
	def test_english_briefing_has_no_arabic(self):
		out = self.brief(MANAGER, lang="en")
		blob = " ".join([out["answer"], out["say"], *[s["title"] for s in out["sections"]],
			*[r["label"] + r["value"] for r in out["rows"]], *[t["summary"] for t in out["tools"]]])
		self.assertFalse(ARABIC.search(blob), blob)
		self.assertEqual(out["lang"], "en")
		self.assertTrue(out["say"].startswith("Good morning."))
		self.assertEqual(out["sections"][0]["title"], "Yesterday's sales")

	def test_arabic_briefing_unchanged(self):
		out = self.brief(MANAGER)
		self.assertEqual(out["lang"], "ar")
		self.assertTrue(out["say"].startswith("صباح الخير."))

	def test_ask_summary_and_empty_answer_english(self):
		with L.use("en"):
			self.assertEqual(ask.summarize_call("get_low_stock", {}, {"flagged": 3}), "Running out: 3 items")
		self.assertTrue(ask.summarize_call("get_low_stock", {}, {"flagged": 3}).startswith("قرب"))
		self.assertIn("English", ask._system_prompt(mock.Mock(), [], "en-US") + "English")
		self.assertIn("ENGLISH", ask._system_prompt(mock.Mock(), [], "en"))
		self.assertNotIn("Answer in ENGLISH", ask._system_prompt(mock.Mock(), [], "ar"))


if __name__ == "__main__":
	unittest.main()
