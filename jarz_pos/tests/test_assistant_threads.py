"""Staff Assistant Version 8: conversations (threads) and multi-input messages (text + voice + up to 4 photos).

Mocked: no site, no network. The thread queries run against an in-memory SQLite table (the SQL is plain
``IFNULL / NULLIF / GROUP BY / HAVING``), the interpret tests against a scripted ``frappe.db.sql``.
"""

import base64
import json
import sqlite3
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from jarz_pos.tests import test_assistant as T

a = T.a
frappe = T.frappe
Thrown = T.Thrown
action, model, v3ctx, V3RequestDoc = T.action, T.model, T.v3ctx, T.V3RequestDoc

from jarz_pos.services import assistant_threads as th  # noqa: E402

COLUMNS = (
	"name", "user", "thread", "kind", "status", "input_text", "transcript", "answer", "draft_json",
	"result_doctype", "result_name", "image_file", "creation",
)


class SqlDb:
	"""``frappe.db`` over SQLite: ``%s`` placeholders, optional dict rows."""

	def __init__(self, rows=()):
		self.conn = sqlite3.connect(":memory:")
		self.conn.execute("CREATE TABLE `tabJarz Assistant Request` (" + ", ".join(f"`{c}`" for c in COLUMNS) + ")")
		for row in rows:
			self.add(**row)
		self.queries = []
		self.commit = mock.Mock()
		self.exists = lambda *args, **kwargs: True

	def __del__(self):
		self.conn.close()

	def add(self, **row):
		row.setdefault("user", "u@x")
		row.setdefault("kind", "ask")
		row.setdefault("status", "Answered")
		values = [row.get(c) for c in COLUMNS]
		self.conn.execute(
			"INSERT INTO `tabJarz Assistant Request` VALUES (" + ",".join("?" * len(COLUMNS)) + ")", values
		)

	def sql(self, query, params=(), as_dict=False):
		self.queries.append((query, tuple(params)))
		cur = self.conn.execute(query.replace("%s", "?"), tuple(params))
		rows = cur.fetchall()
		if as_dict:
			names = [d[0] for d in cur.description]
			return [dict(zip(names, r, strict=True)) for r in rows]
		return rows


def patched_db(db):
	return mock.patch.object(frappe, "db", db, create=True)


def conversation_rows():
	return [
		# a 3-request conversation (new style) + a legacy single row + a stranger's row
		dict(name="AST-1", thread="AST-1", kind="production", status="Confirmed", input_text="عملنا 40 مانجو ميديم\nتاني سطر",
			creation="2026-12-04 10:00:00"),
		dict(name="AST-2", thread="AST-1", kind="ask", answer="باقي 12 جار", input_text="باقي كام", creation="2026-12-04 10:05:00"),
		dict(name="AST-3", thread="AST-1", kind="production", status="Draft", transcript="وامبارح كمان", creation="2026-12-04 18:02:11"),
		dict(name="AST-OLD", thread=None, kind="expense", status="Confirmed", input_text="دفعت ايجار", creation="2026-12-01 09:00:00"),
		dict(name="AST-EMPTY", thread="", kind="ask", answer="كلام عن المانجو", creation="2026-12-02 09:00:00"),
		dict(name="AST-X", user="other@x", thread="AST-X", input_text="مانجو سر", creation="2026-12-04 19:00:00"),
	]


class ThreadsListTest(unittest.TestCase):
	def run_threads(self, **kw):
		db = SqlDb(conversation_rows())
		with patched_db(db):
			return th.list_threads("u@x", **kw), db

	def test_groups_orders_and_summarizes_own_conversations_only(self):
		out, _db = self.run_threads()
		ids = [t["thread"] for t in out["threads"]]
		self.assertEqual(ids, ["AST-1", "AST-EMPTY", "AST-OLD"])  # last activity first; legacy rows are their own; no stranger
		first = out["threads"][0]
		self.assertEqual(
			first,
			{
				"thread": "AST-1",
				"title": "عملنا 40 مانجو ميديم",  # first line of the FIRST request
				"last_at": "2026-12-04 18:02:11",
				"count": 3,
				"last_kind": "production",
				"last_status": "Draft",
				"preview": "وامبارح كمان",  # the last request has no answer: its transcript
			},
		)
		legacy = out["threads"][2]
		self.assertEqual((legacy["count"], legacy["title"], legacy["last_kind"]), (1, "دفعت ايجار", "expense"))
		self.assertEqual(out["threads"][1]["title"], "")  # no input at all: the app shows the kind label
		self.assertEqual(out["threads"][1]["preview"], "كلام عن المانجو")
		self.assertFalse(out["has_more"])

	def test_paging_and_clamp(self):
		out, _ = self.run_threads(limit=2)
		self.assertEqual(([t["thread"] for t in out["threads"]], out["has_more"]), (["AST-1", "AST-EMPTY"], True))
		out, _ = self.run_threads(limit=2, start=2)
		self.assertEqual(([t["thread"] for t in out["threads"]], out["has_more"]), (["AST-OLD"], False))
		out, db = self.run_threads(limit=0)  # clamped to 1
		self.assertEqual(len(out["threads"]), 1)
		out, db = self.run_threads(limit=9999)
		self.assertEqual(db.queries[0][1][-2], 51)  # 50 + 1 to know has_more

	def test_search_matches_any_request_of_the_conversation_and_keeps_the_whole_count(self):
		out, db = self.run_threads(search="  باقي ")
		self.assertEqual([(t["thread"], t["count"]) for t in out["threads"]], [("AST-1", 3)])
		out, _ = self.run_threads(search="مانجو")  # AST-1's title and AST-EMPTY's answer; never the stranger's
		self.assertEqual(sorted(t["thread"] for t in out["threads"]), ["AST-1", "AST-EMPTY"])
		out, _ = self.run_threads(search="nothing like this")
		self.assertEqual(out, {"threads": [], "has_more": False})

	def test_every_value_is_a_parameter_and_search_is_capped(self):
		evil = "x'; DROP TABLE y; --" + "z" * 100
		_out, db = self.run_threads(search=evil)
		for query, params in db.queries:
			self.assertNotIn("DROP", query)
			self.assertEqual(params[0], "u@x")
		like = db.queries[0][1][1]
		self.assertEqual(len(like), 60 + 2 + 0 + 0 + 0 + sum(1 for ch in evil[:60] if ch in "%_\\"))
		self.assertTrue(like.startswith("%x'; DROP") and like.endswith("%"))

	def test_like_wildcards_in_the_search_are_escaped(self):
		_out, db = self.run_threads(search="50%_")
		self.assertEqual(db.queries[0][1][1], "%50\\%\\_%")


class GetThreadTest(unittest.TestCase):
	def run_get(self, thread, user="u@x", rows=None):
		db = SqlDb(rows or conversation_rows())

		def get_doc(doctype, name):
			row = db.sql("SELECT * FROM `tabJarz Assistant Request` WHERE `name` = %s", (name,), as_dict=True)[0]
			row.update(view_json=None, final_json=None, batch=name)
			return SimpleNamespace(**row)

		with patched_db(db), mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True):
			return th.get_thread(user, thread)

	def test_turns_are_oldest_first_and_carry_the_view_fields(self):
		out = self.run_get("AST-1")
		self.assertEqual(out["thread"], "AST-1")
		self.assertEqual([t["request"] for t in out["turns"]], ["AST-1", "AST-2", "AST-3"])
		turn = out["turns"][1]
		for key in ("request", "kind", "status", "answer", "transcript", "thread", "created_at", "input_text", "has_image", "image_count"):
			self.assertIn(key, turn)
		self.assertEqual((turn["thread"], turn["created_at"], turn["input_text"], turn["has_image"]), ("AST-1", "2026-12-04 10:05:00", "باقي كام", False))
		self.assertEqual(turn["answer"], "باقي 12 جار")

	def test_a_legacy_row_is_its_own_conversation(self):
		out = self.run_get("AST-OLD")
		self.assertEqual([t["request"] for t in out["turns"]], ["AST-OLD"])
		self.assertEqual(out["turns"][0]["thread"], "AST-OLD")

	def test_someone_elses_or_unknown_conversation_is_refused(self):
		for thread in ("AST-X", "AST-NOPE", "", None):
			with self.assertRaises(Thrown) as ctx:
				self.run_get(thread)
			self.assertEqual(str(ctx.exception), "Conversation not found")

	def test_only_the_last_forty_turns(self):
		rows = [dict(name=f"N{i:03d}", thread="N000", creation=f"2026-12-04 10:{i // 60:02d}:{i % 60:02d}") for i in range(45)]
		out = self.run_get("N000", rows=rows)
		names = [t["request"] for t in out["turns"]]
		self.assertEqual((len(names), names[0], names[-1]), (40, "N005", "N044"))


class ContextBlockTest(unittest.TestCase):
	def rows(self, n=8, **over):
		return [
			dict(name=f"R{i}", thread="R0", kind="ask", answer=f"answer {i}", input_text=f"question {i}", creation=f"2026-12-04 10:{i:02d}:00", **over)
			for i in range(n)
		]

	def block(self, rows, thread="R0", exclude=None):
		with patched_db(SqlDb(rows)):
			return th.conversation_block("u@x", thread, exclude)

	def test_last_six_other_requests_oldest_first_one_line_each(self):
		text = self.block(self.rows(8), exclude="R7")
		lines = text.split("\n")
		self.assertEqual(len(lines), 6)
		self.assertTrue(lines[0].startswith("- ask (Answered): user said: question 1 → answer 1"))
		self.assertTrue(lines[-1].endswith("answer 6"))
		self.assertNotIn("question 7", text)

	def test_line_shapes_and_trimming(self):
		rows = [
			dict(name="R0", thread="R0", kind="production", status="Confirmed", input_text="x\ny  " + "a" * 400, result_doctype="Stock Entry", result_name="STE-9", creation="2026-12-04 10:00:00"),
			dict(name="R1", thread="R0", kind="production", status="Draft", transcript="عملنا مانجو", draft_json=json.dumps({"warehouse": "Factory", "lines": [{"item_name": "Mango", "qty": 40, "uom": "Nos"}], "note": None}), creation="2026-12-04 10:01:00"),
			dict(name="R2", thread="R0", kind="task", status="Failed", input_text="t", creation="2026-12-04 10:02:00"),
			dict(name="R3", thread="R0", kind="task", status="Discarded", creation="2026-12-04 10:03:00"),  # no input: left out
			dict(name="R4", thread="R0", kind="ask", answer="b" * 500, input_text="q", creation="2026-12-04 10:04:00"),
		]
		lines = self.block(rows, thread="R0", exclude="R9").split("\n")
		self.assertEqual(len(lines), 4)
		self.assertEqual(lines[0], "- production (Confirmed): user said: x y " + "a" * (240 - 4) + " → Stock Entry STE-9")
		self.assertIn('"warehouse": "Factory"', lines[1])
		self.assertIn("Mango 40 Nos", lines[1])
		self.assertTrue(lines[1].startswith("- production (Draft): user said: عملنا مانجو → {"))
		self.assertEqual(lines[2], "- task (Failed): user said: t → Failed")
		self.assertEqual(lines[3], "- ask (Answered): user said: q → " + "b" * 300)

	def test_total_is_capped_by_dropping_the_oldest_lines(self):
		rows = [dict(name=f"R{i}", thread="R0", kind="ask", answer="b" * 400, input_text="q" * 400, creation=f"2026-12-04 10:{i:02d}:00") for i in range(6)]
		text = self.block(rows, exclude="R99")
		self.assertLessEqual(len(text), th.CONTEXT_MAX_CHARS)
		self.assertTrue(text.count("\n") < 5)  # something was dropped
		self.assertIn("→", text.split("\n")[-1])

	def test_own_requests_only_and_never_raises(self):
		rows = self.rows(2) + [dict(name="Z", user="other@x", thread="R0", input_text="secret", creation="2026-12-04 11:00:00")]
		self.assertNotIn("secret", self.block(rows))
		self.assertEqual(self.block([], thread="R0"), "")
		self.assertEqual(th.conversation_block("u@x", ""), "")
		with mock.patch.object(frappe, "db", SimpleNamespace(), create=True):  # no sql at all
			self.assertEqual(th.conversation_block("u@x", "R0"), "")


# ── interpret ───────────────────────────────────────────────────────────


def b64(data=b"x" * 10):
	return base64.b64encode(data).decode()


class InterpretThreadTest(unittest.TestCase):
	def run_interpret(self, model_data, prior=None, db=None, text="note", media_extra=None, **kw):
		docs, attached = [], []
		db = db or SqlDb()

		def get_doc(*args, **k):
			if isinstance(args[0], dict):
				doc = V3RequestDoc(args[0])
				doc.name = f"AST-2026-0030{len(docs)}"
				doc.thread = args[0].get("thread")
				docs.append(doc)
				# like the real insert + commit: the new row is in the table before the context is read
				db.add(
					name=doc.name,
					user=args[0].get("user") or "u@x",
					thread=doc.thread,
					kind=args[0].get("kind") or "unsupported",
					status="Draft",
					input_text=args[0].get("input_text"),
					creation=f"2026-12-04 23:59:{len(docs):02d}",
				)
				return doc
			return prior

		def attach(request, content, file_name):
			attached.append((request, content, file_name))
			return f"/files/{file_name}"

		settings = types.ModuleType("jarz_pos.services.chat_settings")
		settings.get_chat_settings = lambda: {"anthropic_api_key": "k", "draft_model": "m"}
		media = types.ModuleType("jarz_pos.services.chat_media")
		media.sniff_mime = lambda data: "image/png" if data.startswith(b"PNG") else "image/jpeg"
		media.image_block = lambda data, mime: {"type": "image", "mime": mime, "n": len(data)}
		calls = []

		def claude(*args):
			calls.append(args)
			return {"data": model_data, "latency_ms": 5, "input_tokens": 7, "output_tokens": 9}

		with (
			mock.patch.dict(sys.modules, {"jarz_pos.services.chat_settings": settings, "jarz_pos.services.chat_media": media}),
			mock.patch("jarz_pos.services.chat_settings", settings, create=True),
			mock.patch("jarz_pos.services.chat_media", media, create=True),
			mock.patch.object(a, "load_context", return_value=v3ctx()),
			mock.patch.object(a, "call_claude", side_effect=claude),
			mock.patch.object(a, "_attach", side_effect=attach),
			mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
		):
			out = a.interpret("u@x", text=text, **kw)
		return out, docs, calls, attached

	def test_a_new_conversation_is_named_by_its_first_request_and_a_batch_shares_it(self):
		out, docs, calls, _ = self.run_interpret(model(action("task", title="t"), action("task", title="u")))
		self.assertEqual(docs[0].thread, docs[0].name)
		self.assertEqual(docs[1].thread, docs[0].name)
		self.assertEqual(out["thread"], docs[0].name)
		self.assertEqual(out["more"][0]["thread"], docs[0].name)
		self.assertNotIn("Earlier in this conversation", calls[0][3])

	def test_continuing_tags_every_request_and_adds_the_context_to_the_user_turn_only(self):
		db = SqlDb(
			[
				dict(name="AST-5", thread="AST-5", kind="production", status="Confirmed", input_text="عملنا 40 مانجو", result_doctype="Stock Entry", result_name="STE-1", creation="2026-12-04 10:00:00"),
			]
		)
		out, docs, calls, _ = self.run_interpret(model(action("task", title="t"), action("task", title="u")), db=db, text="وامبارح كمان", thread="AST-5")
		self.assertEqual([d.thread for d in docs], ["AST-5", "AST-5"])
		self.assertEqual((out["thread"], out["more"][0]["thread"]), ("AST-5", "AST-5"))
		context_text, user_text = calls[0][2], calls[0][3]
		self.assertNotIn("عملنا 40 مانجو", context_text)  # the cached catalog block is untouched
		self.assertTrue(user_text.startswith("Earlier in this conversation (context only"))
		self.assertIn("- production (Confirmed): user said: عملنا 40 مانجو → Stock Entry STE-1", user_text)
		self.assertLess(user_text.index("عملنا 40 مانجو"), user_text.index("وامبارح كمان"))  # before the new message

	def test_the_new_message_is_never_its_own_context(self):
		db = SqlDb([dict(name="AST-5", thread="AST-5", kind="ask", answer="باقي 12", input_text="باقي كام", creation="2026-12-04 10:00:00")])
		_out, docs, calls, _ = self.run_interpret(model(action("task", title="t")), db=db, text="الرسالة الجديدة", thread="AST-5")
		user_text = calls[0][3]
		block = user_text.split("</earlier_conversation>")[0]
		self.assertIn("باقي كام", block)
		self.assertNotIn("الرسالة الجديدة", block)
		self.assertNotIn(docs[0].name, block)

	def test_any_own_row_name_resolves_to_its_conversation_root(self):
		db = SqlDb(
			[
				dict(name="AST-5", thread="AST-5", creation="2026-12-04 10:00:00"),
				dict(name="AST-6", thread="AST-5", creation="2026-12-04 10:01:00"),
			]
		)
		out, docs, _calls, _ = self.run_interpret(model(action("task", title="t")), db=db, thread="AST-6")
		self.assertEqual((docs[0].thread, out["thread"]), ("AST-5", "AST-5"))

	def test_a_foreign_or_unknown_thread_is_refused_before_anything_is_created(self):
		db = SqlDb([dict(name="AST-X", user="other@x", thread="AST-X")])
		for thread in ("AST-X", "AST-NOPE"):
			with self.assertRaises(Thrown) as ctx:
				self.run_interpret(model(action("task", title="t")), db=db, thread=thread)
			self.assertEqual(str(ctx.exception), "Conversation not found")

	def test_follow_up_keeps_the_conversation_of_the_prior_and_ignores_thread(self):
		prior = V3RequestDoc({"status": "Draft", "kind": "stock_transfer", "user": "u@x", "input_text": "حول"})
		prior.name, prior.thread, prior.batch, prior.transcript, prior.pos_profile = "AST-7", "AST-5", "AST-7", None, None
		prior.view_json = a._view_meta({"warnings": [], "say": "?", "ask_back": "أي فرع؟", "tools": None, "raw": {"kind": "stock_transfer", "header": {}}})
		prior.draft_json = '{"to_warehouse": null, "lines": []}'
		db = SqlDb([dict(name="AST-5", thread="AST-5", input_text="الاول", answer="تمام", creation="2026-12-04 10:00:00")])
		act = action("stock_transfer", say="x", from_warehouse="Factory - J", to_warehouse="Dokki - J")
		out, docs, calls, _ = self.run_interpret(model(act), prior=prior, db=db, text="الدقي", follow_up_of="AST-7", thread="NOT-MINE")
		self.assertEqual(docs, [])
		self.assertEqual(out["thread"], "AST-5")
		self.assertIn("Earlier in this conversation", calls[0][3])
		self.assertIn("user said: الاول", calls[0][3])
		self.assertIn("REVISION", calls[0][3])

	def test_follow_up_of_a_legacy_request_uses_its_own_name(self):
		prior = V3RequestDoc({"status": "Draft", "kind": "stock_transfer", "user": "u@x", "input_text": "حول"})
		prior.name, prior.thread, prior.batch, prior.transcript, prior.pos_profile = "AST-7", None, "AST-7", None, None
		prior.view_json = a._view_meta({"warnings": [], "say": "?", "ask_back": "?", "tools": None, "raw": {"kind": "stock_transfer", "header": {}}})
		prior.draft_json = '{"to_warehouse": null, "lines": []}'
		out, _docs, calls, _ = self.run_interpret(model(action("stock_transfer", say="x")), prior=prior, text="الدقي", follow_up_of="AST-7")
		self.assertEqual(out["thread"], "AST-7")
		self.assertNotIn("Earlier in this conversation", calls[0][3])  # nothing else in it yet

	def test_ask_questions_get_the_history_through_answer(self):
		seen = []

		def fake_answer(user, question, **kw):
			seen.append(kw)
			return {"answer": "ok", "say": "ok", "rows": [], "tools": []}

		fake_module = types.ModuleType("jarz_pos.services.assistant_ask")
		fake_module.answer = fake_answer
		with mock.patch.dict(sys.modules, {"jarz_pos.services.assistant_ask": fake_module}):
			a.ask_for("u@x", history="- line")("و في الدقي؟")
			a.ask_for("u@x")("plain")
		self.assertEqual(seen, [{"lang": "ar", "history": "- line"}, {"lang": "ar"}])

	def test_interpret_hands_the_block_to_the_ask_kind(self):
		db = SqlDb([dict(name="AST-5", thread="AST-5", input_text="كام مانجو", answer="12", creation="2026-12-04 10:00:00")])
		blocks = []
		with mock.patch.object(a, "ask_for", side_effect=lambda user, history=None: blocks.append(history) or (lambda q: {})):
			self.run_interpret(model(action("ask", body="q")), db=db, thread="AST-5")
		self.assertEqual(len(blocks), 1)
		self.assertIn("user said: كام مانجو", blocks[0])

	def test_interpret_for_user_passes_thread_and_images_only_when_given(self):
		with mock.patch.object(a, "interpret", return_value={}) as fn, mock.patch.object(frappe.session, "user", "u@x"):
			a.interpret_for_user("u@x", text="hi")
			self.assertNotIn("thread", fn.call_args.kwargs)
			a.interpret_for_user("u@x", text="hi", thread="AST-5")
			self.assertEqual(fn.call_args.kwargs["thread"], "AST-5")


class AskHistoryTest(unittest.TestCase):
	def test_history_is_rendered_before_the_question_and_context_note_still_works(self):
		from jarz_pos.tests import test_assistant_ask as AT

		client = AT.FakeClient([AT.response([AT.text_block(AT.FINAL)])])
		ask = AT.ask
		with AT.fake_anthropic(client):
			ask._run_loop("k", "m", AT.access(AT.MANAGER), [], "كام جار؟", "ar", "note", "- line one\n" + "z" * 3000)
		content = client.calls[0]["messages"][0]["content"]
		self.assertTrue(content.startswith("[earlier in this conversation]\n- line one"))
		self.assertIn("\n\n[new question]\nكام جار؟\n\n[context: note]", content)
		self.assertLessEqual(content.index("[new question]"), 2500 + 40)
		client = AT.FakeClient([AT.response([AT.text_block(AT.FINAL)])])
		with AT.fake_anthropic(client):
			ask._run_loop("k", "m", AT.access(AT.MANAGER), [], "كام جار؟", "ar", None)
		self.assertEqual(client.calls[0]["messages"][0]["content"], "كام جار؟")

	def test_answer_accepts_history(self):
		from jarz_pos.tests import test_assistant_ask as AT

		with (
			mock.patch.object(AT.ask, "_run_loop", return_value={}) as loop,
			mock.patch.object(AT.ask, "Access"),
			mock.patch.object(AT.ask, "_as_user"),
			mock.patch.object(AT.ask, "TOOL_NAMES", []),
			mock.patch.dict(sys.modules, {"jarz_pos.services.chat_settings": SimpleNamespace(get_chat_settings=lambda: {"anthropic_api_key": "k"})}),
		):
			AT.ask.answer("u@x", "سؤال", history="- h")
		self.assertEqual(loop.call_args.args[-1], "- h")


# ── Addendum A: one message = text + voice + several photos ─────────────


class MultiInputTest(unittest.TestCase):
	run = InterpretThreadTest.run_interpret

	def interpret(self, **kw):
		db = SqlDb()
		db.sql_count = 2
		real = db.sql

		def sql(query, params=(), as_dict=False):
			if "COUNT(*)" in query:
				return [(db.sql_count,)]
			return real(query, params, as_dict)

		db.sql = sql
		return InterpretThreadTest.run_interpret(self, model(action("task", title="t")), db=db, **kw)

	def test_photos_parsing_and_limits(self):
		self.assertEqual(a._photo_inputs(None, None), [])
		self.assertEqual(a._photo_inputs("A", [{"data": "B", "mime": "image/png"}, {"data": "C"}]), ["A", "B", "C"])
		self.assertEqual(a._photo_inputs(None, json.dumps([{"data": "B"}])), ["B"])
		self.assertEqual(a._photo_inputs("A", ""), ["A"])
		with self.assertRaises(Thrown) as ctx:
			a._photo_inputs("A", [{"data": x} for x in "BCDE"])
		self.assertEqual(str(ctx.exception), "Up to 4 photos")
		for bad in ("{not json", {"data": "x"}, [{"nodata": 1}], [""], 5):
			with self.assertRaises(Thrown):
				a._photo_inputs(None, bad)

	def test_every_photo_is_attached_and_reaches_the_model_as_blocks(self):
		imgs = [{"data": b64(b"PNGaaa"), "mime": "image/png"}, {"data": b64(b"JPGbbbb"), "mime": "image/jpeg"}]
		out, docs, calls, attached = self.interpret(images=imgs, image_data=b64(b"JPGfirst"), text="القائمة")
		self.assertEqual([x[2] for x in attached], ["AST-2026-03000.jpeg", "AST-2026-03000-2.png", "AST-2026-03000-3.jpeg"])
		self.assertEqual(docs[0].image_file, "/files/AST-2026-03000.jpeg")
		blocks = calls[0][4]
		self.assertEqual([(b["type"], b["n"]) for b in blocks], [("image", 8), ("image", 6), ("image", 7)])
		self.assertIn("3 photos are attached (read them all, in order).", calls[0][3])
		self.assertEqual((out["has_image"], out["image_count"]), (True, 2))  # what the (scripted) COUNT says

	def test_a_single_photo_keeps_the_old_wording_and_one_block(self):
		_out, _docs, calls, attached = self.interpret(image_data=b64(b"JPGfirst"), text=None)
		self.assertEqual(len(attached), 1)
		self.assertIn("A photo is attached (read it fully).", calls[0][3])
		self.assertEqual(len(calls[0][4]), 1)

	def test_no_photo_means_no_blocks(self):
		_out, _docs, calls, attached = self.interpret()
		self.assertEqual((calls[0][4], attached), (None, []))

	def test_more_than_four_or_too_many_bytes_is_refused(self):
		with self.assertRaises(Thrown) as ctx:
			self.interpret(image_data=b64(), images=[{"data": b64()}] * 4)
		self.assertEqual(str(ctx.exception), "Up to 4 photos")
		big = b64(b"JPG" + b"0" * (7 * 1024 * 1024))
		with self.assertRaises(Thrown) as ctx:
			self.interpret(images=[{"data": big}, {"data": big}, {"data": big}])
		self.assertEqual(str(ctx.exception), "The photos are too big")

	def test_a_correction_still_refuses_photos(self):
		prior = V3RequestDoc({"status": "Draft", "kind": "stock_transfer", "user": "u@x"})
		prior.name, prior.thread = "AST-7", None
		with self.assertRaises(Thrown):
			self.interpret(prior=prior, follow_up_of="AST-7", images=[{"data": b64()}])

	def test_photos_alone_count_as_input(self):
		_out, docs, _c, _a = self.interpret(text=None, images=[{"data": b64()}])
		self.assertEqual(len(docs), 1)

	def test_prompt_text_guidance_only_when_inputs_are_mixed(self):
		guidance = a.MULTI_INPUT_GUIDANCE
		self.assertIn("The inputs are ONE message.", guidance)
		self.assertIn("one subtask per list item", guidance)
		self.assertIn("the voice wins and add a warning", guidance)
		self.assertNotIn(guidance, a.user_prompt_text("hello", None, None, False))
		self.assertNotIn(guidance, a.user_prompt_text(None, None, None, 2))
		self.assertNotIn(guidance, a.user_prompt_text(None, None, "transcript", False))
		for args in (("list", None, "make it a task", False), ("list", None, None, 1), (None, None, "voice", 3), ("a", None, "b", 2)):
			self.assertIn(guidance, a.user_prompt_text(*args), args)
		text = a.user_prompt_text("list", None, "make it a task", 2)
		self.assertIn("2 photos are attached (read them all, in order).", text)
		self.assertTrue(text.rstrip().endswith("Answer with the JSON object only."))

	def test_has_image_true_is_still_one_photo(self):
		self.assertIn("A photo is attached (read it fully).", a.user_prompt_text(None, None, None, True))


class CallClaudeTest(unittest.TestCase):
	def call(self, image):
		seen = {}

		class Client:
			def __init__(self, **kw):
				self.messages = SimpleNamespace(create=self.create)

			def create(self, **kw):
				seen.update(kw)
				return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"actions": []}')], usage=SimpleNamespace(input_tokens=1, output_tokens=1))

		with mock.patch.dict(sys.modules, {"anthropic": SimpleNamespace(Anthropic=Client)}):
			a.call_claude("k", "m", "CATALOG", "the text", image)
		return seen

	def test_a_list_of_blocks_goes_before_the_text_and_the_cached_blocks_do_not_change(self):
		blocks = [{"type": "image", "n": 1}, {"type": "image", "n": 2}]
		seen = self.call(blocks)
		self.assertEqual(seen["messages"][0]["content"], [*blocks, {"type": "text", "text": "the text"}])
		self.assertEqual(seen["system"][1], {"type": "text", "text": "CATALOG", "cache_control": {"type": "ephemeral"}})
		self.assertEqual(seen["extra_body"]["output_config"]["effort"], "medium")

	def test_one_block_none_and_empty_list_still_work(self):
		self.assertEqual(self.call({"type": "image"})["messages"][0]["content"], [{"type": "image"}, {"type": "text", "text": "the text"}])
		for empty in (None, []):
			seen = self.call(empty)
			self.assertEqual(seen["messages"][0]["content"], "the text")
			self.assertEqual(seen["extra_body"]["output_config"]["effort"], "low")


class RequestViewTest(unittest.TestCase):
	def doc(self, **over):
		doc = V3RequestDoc({"status": "Draft", "kind": "task", "user": "u@x", "input_text": "نص"})
		doc.name, doc.thread, doc.transcript = "AST-9", None, "صوت"
		for k, v in over.items():
			setattr(doc, k, v)
		return doc

	def test_new_keys_and_the_ones_that_already_existed(self):
		import datetime

		view = a.request_view(self.doc(creation=datetime.datetime(2026, 12, 4, 18, 2, 11, 555)))
		self.assertEqual(
			(view["thread"], view["created_at"], view["input_text"], view["has_image"], view["image_count"], view["transcript"]),
			("AST-9", "2026-12-04 18:02:11", "نص", False, 0, "صوت"),
		)
		self.assertEqual(a.request_view(self.doc(thread="AST-1", creation="2026-12-04 18:02:11.123456"))["thread"], "AST-1")
		self.assertIsNone(a.request_view(self.doc())["created_at"])

	def test_image_count_reads_the_attachments_and_never_fails(self):
		db = SimpleNamespace(sql=lambda q, p=(): [(3,)])
		with mock.patch.object(frappe, "db", db, create=True):
			view = a.request_view(self.doc(image_file="/files/x.jpg"))
		self.assertEqual((view["has_image"], view["image_count"]), (True, 3))
		with mock.patch.object(frappe, "db", SimpleNamespace(), create=True):
			self.assertEqual(a.request_view(self.doc(image_file="/files/x.jpg"))["image_count"], 1)


if __name__ == "__main__":
	unittest.main()
