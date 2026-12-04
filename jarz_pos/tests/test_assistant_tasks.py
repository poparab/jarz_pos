"""Staff Assistant Version 7: the task board (create with subtasks, task_update) and the two speed items.

Mocked: no site, no network. The board's endpoints are fakes that record the calls.
"""

import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from jarz_pos.tests import test_assistant as T

a = T.a
frappe = T.frappe
tm = a.tasks_mod
action, model, r2ctx = T.action, T.model, T.r2ctx

TASKS = [
	{
		"name": "TASK-0001",
		"title": "عد الفريزر",
		"assignee": "ahmed@x",
		"assignee_label": "Ahmed",
		"status": "In Progress",
		"due_date": "2026-12-08",
		"priority": "High",
		"subtasks": [
			{"id": "sub1", "title": "الرف الاول", "done": False, "assigned_to": None},
			{"id": "sub2", "title": "الرف التاني", "done": False, "assigned_to": "mona@x"},
			{"id": "sub3", "title": "تنضيف", "done": True, "assigned_to": None},
		],
	},
	{
		"name": "TASK-0002",
		"title": "طلب كراتين",
		"assignee": "mona@x",
		"assignee_label": "Mona",
		"status": "To Do",
		"due_date": None,
		"priority": "Normal",
		"subtasks": [],
	},
]


def line(title="", person="", said="", due="", qty=0):
	return {
		"source_text": title, "item_code": person, "qty": qty, "uom": due, "rate": 0, "amount": 0,
		"confidence": "high", "batches": 0, "qty_text": said,
	}


def run(act, lines=(), **over):
	act = {**act, "lines": list(lines)}
	ctx = r2ctx(open_tasks=TASKS, **over)
	return a.postprocess(model(act), ctx)


class CreateTest(unittest.TestCase):
	def test_subtasks_branch_and_description(self):
		out = run(
			action("task", title="جرد الفريزر", body="كل الأرفف والتواريخ", ref="mona@x", warehouse="Nasr City", date="2026-12-09"),
			[line("الرف الاول", "ahmed@x", "أحمد", "2026-12-08"), line("تنضيف", "", "", "")],
		)
		d = out["draft"]
		self.assertEqual((d["title"], d["description"], d["assigned_to"]), ("جرد الفريزر", "كل الأرفف والتواريخ", "mona@x"))
		self.assertEqual(d["branch"], "Nasr City")  # a POS Profile NAME, what create_task(branch=) expects
		self.assertEqual(
			d["subtasks"],
			[
				{"title": "الرف الاول", "assigned_to": "ahmed@x", "assigned_label": "Ahmed", "assigned_text": "أحمد", "due_date": "2026-12-08"},
				{"title": "تنضيف", "assigned_to": None, "assigned_label": None, "assigned_text": "", "due_date": None},
			],
		)

	def test_unknown_person_warns_and_stays_null(self):
		out = run(action("task", title="t", ref="mona@x"), [line("x", "", "خالد")])
		self.assertIsNone(out["draft"]["subtasks"][0]["assigned_to"])
		self.assertTrue(any("خالد" in w for w in out["warnings"]))

	def test_no_lines_means_no_subtasks_and_unknown_branch_warns(self):
		out = run(action("task", title="t", ref="mona@x", warehouse="Atlantis"))
		self.assertEqual(out["draft"]["subtasks"], [])
		self.assertIsNone(out["draft"]["branch"])
		self.assertTrue(any("Atlantis" in w for w in out["warnings"]))

	def test_remind_me_is_a_task_for_the_caller(self):
		out = run(action("task", title="أتابع مع المورد"))
		self.assertEqual(out["draft"]["assigned_to"], "ahmed@x")


class UpdateDraftTest(unittest.TestCase):
	def test_three_operations(self):
		out = run(
			action(
				"task_update", ref="TASK-0001", target="Done", ref2="mona@x", date="2026-12-10",
				body="متابعة: ارفعوا الصور", archive=False,
			),
			[line("بند جديد", "ahmed@x", "أحمد", "2026-12-09", qty=0), line("الرف الاول", qty=1)],
		)
		d = out["draft"]
		self.assertEqual(out["kind"], "task_update")
		self.assertEqual(d["task"]["name"], "TASK-0001")
		self.assertEqual(d["task"]["subtasks"][1], {"id": "sub2", "title": "الرف التاني", "done": False, "assigned_to": "mona@x", "assignee_label": "Mona"})
		ops = d["ops"]
		self.assertEqual((ops["new_status"], ops["reassign_to"], ops["reassign_label"], ops["due_date"]), ("Done", "mona@x", "Mona", "2026-12-10"))
		self.assertEqual(ops["done_subtasks"], ["sub1"])
		self.assertEqual(ops["add_subtasks"][0]["title"], "بند جديد")
		self.assertEqual(ops["add_subtasks"][0]["assigned_to"], "ahmed@x")
		self.assertEqual(ops["comment"], "متابعة: ارفعوا الصور")
		self.assertEqual(set(ops), {"new_status", "reassign_to", "reassign_label", "due_date", "priority", "add_subtasks", "done_subtasks", "comment", "log", "archive"})

	def test_matched_by_the_words_said(self):
		out = run(action("task_update", ref_text="تاسك الفريزر", body="متابعة"))
		self.assertEqual(out["draft"]["task"]["name"], "TASK-0001")
		self.assertIsNone(out["ask_back"])

	def test_an_unknown_task_asks_which_and_never_invents_a_name(self):
		out = run(action("task_update", ref="TASK-9999", ref_text="حاجة تانية", body="x"))
		self.assertIsNone(out["draft"]["task"]["name"])
		self.assertEqual(out["ask_back"], "أنهي تاسك؟")
		self.assertIn("Pick the task", out["warnings"])

	def test_ambiguous_words_ask_which(self):
		tasks = TASKS + [{**TASKS[1], "name": "TASK-0003", "title": "طلب كراتين تاني"}]
		ctx = r2ctx(open_tasks=tasks)
		out = a.postprocess(model({**action("task_update", ref_text="كراتين", body="x"), "lines": []}), ctx)
		self.assertIsNone(out["draft"]["task"]["name"])
		self.assertEqual(out["ask_back"], "أنهي تاسك؟")
		self.assertTrue(any(w.startswith("Several tasks match") for w in out["warnings"]))

	def test_log_priority_archive_and_unknown_status(self):
		out = run(action("task_update", ref="TASK-0001", next_action="خلصت نص الفريزر", priority="urgent", archive=True, target="Bogus"))
		ops = out["draft"]["ops"]
		self.assertEqual((ops["log"], ops["priority"], ops["archive"], ops["new_status"]), ("خلصت نص الفريزر", "Urgent", True, None))
		self.assertTrue(any("Bogus" in w for w in out["warnings"]))

	def test_unmatched_subtask_words_warn(self):
		out = run(action("task_update", ref="TASK-0001"), [line("حاجة غريبة", qty=1)])
		self.assertEqual(out["draft"]["ops"]["done_subtasks"], [])
		self.assertTrue(any("No open subtask" in w for w in out["warnings"]))

	def test_nothing_to_change_warns(self):
		out = run(action("task_update", ref="TASK-0001"))
		self.assertIn("Nothing to change on the task was said", out["warnings"])

	def test_done_said_by_an_assignee_becomes_in_review(self):
		tb = SimpleNamespace(allowed_transitions=lambda doc, viewer: ["In Review"], needs_reason_for=lambda d, v: [], get_viewer=lambda u: object())
		with mock.patch.object(tm, "_board", return_value=tb), mock.patch.object(frappe, "get_doc", return_value=object(), create=True):
			out = run(action("task_update", ref="TASK-0001", target="Done"))
		self.assertEqual(out["draft"]["ops"]["new_status"], "In Review")
		self.assertTrue(any("review" in w for w in out["warnings"]))

	def test_a_move_the_board_forbids_is_warned_not_refused(self):
		tb = SimpleNamespace(allowed_transitions=lambda doc, viewer: [], needs_reason_for=lambda d, v: [], get_viewer=lambda u: object())
		with mock.patch.object(tm, "_board", return_value=tb), mock.patch.object(frappe, "get_doc", return_value=object(), create=True):
			out = run(action("task_update", ref="TASK-0001", target="To Do"))
		self.assertEqual(out["draft"]["ops"]["new_status"], "To Do")
		self.assertTrue(any("may not move" in w for w in out["warnings"]))

	def test_the_flat_schema_stays_flat_and_in_the_enum(self):
		item = a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]
		self.assertIn("task_update", item["properties"]["kind"]["enum"])
		self.assertEqual(item["properties"]["header"]["properties"]["archive"], {"type": "boolean"})
		self.assertNotIn("anyOf", str(a.ASSISTANT_SCHEMA))
		self.assertLessEqual(len(item["properties"]["header"]["properties"]), 46)

	def test_prompt_and_catalog_carry_the_new_parts(self):
		self.assertIn("task_update", a.SYSTEM_PROMPT)
		self.assertIn("تابع مع X", a.SYSTEM_PROMPT)
		text = a.build_context_text(r2ctx(open_tasks=TASKS))
		self.assertIn("OPEN TASKS", text)
		self.assertIn("TASK-0001 | عد الفريزر | Ahmed | In Progress | 2026-12-08 | subtasks: sub1:الرف الاول ; sub2:الرف التاني ; sub3:تنضيف[x]", text)
		self.assertNotIn("OPEN TASKS", a.build_context_text(r2ctx(kinds={**r2ctx()["kinds"], "task_update": False})))


class ConfirmUpdateTest(unittest.TestCase):
	def draft(self, **ops):
		base = {
			"new_status": None, "reassign_to": None, "reassign_label": None, "due_date": None, "priority": None,
			"add_subtasks": [], "done_subtasks": [], "comment": None, "log": None, "archive": False,
		}
		base.update(ops)
		return {"task": {"name": "TASK-0001", "assignee": "ahmed@x", "subtasks": [{"id": "sub1"}, {"id": "sub2"}]}, "ops": base}

	def run_confirm(self, doc, draft, fns):
		def target(module, func):
			return fns[(module, func)]

		db = SimpleNamespace(exists=lambda *x, **k: True, commit=mock.Mock(), savepoint=mock.Mock(), rollback=mock.Mock())
		self.db = db
		with (
			mock.patch.object(a, "_target", side_effect=target),
			mock.patch.object(a, "learn_aliases"),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
			mock.patch.object(frappe, "session", SimpleNamespace(user="boss@x"), create=True),
		):
			return a.confirm("u@x", doc.name, draft)

	def fns(self, calls, fail=None):
		def make(name):
			def fn(**kw):
				calls.append((name, kw))
				if fail == name:
					raise RuntimeError(f"{name} refused")
				return {"task": {"name": kw.get("name")}}

			return fn

		return {("tasks", n): make(n) for n in ("update_task", "add_subtask", "set_subtask_done", "add_entry", "set_status", "archive_task")}

	def test_operations_run_in_the_fixed_order_through_the_endpoints(self):
		calls = []
		doc = T.FakeDoc("task_update")
		draft = self.draft(
			new_status="In Review", reassign_to="mona@x", due_date="2026-12-10", priority="Urgent",
			add_subtasks=[{"title": "بند", "assigned_to": "ahmed@x", "due_date": "2026-12-09"}],
			done_subtasks=["sub1"], comment="متابعة", log="خلصت", archive=True,
		)
		out = self.run_confirm(doc, draft, self.fns(calls))
		self.assertEqual([c[0] for c in calls], ["update_task", "add_subtask", "set_subtask_done", "add_entry", "add_entry", "set_status", "archive_task"])
		self.assertEqual(calls[0][1], {"name": "TASK-0001", "assigned_to": "mona@x", "due_date": "2026-12-10", "priority": "Urgent"})
		self.assertEqual(calls[1][1], {"name": "TASK-0001", "title": "بند", "assigned_to": "ahmed@x", "due_date": "2026-12-09"})
		self.assertEqual(calls[2][1], {"name": "TASK-0001", "subtask_id": "sub1", "done": 1})
		self.assertEqual((calls[3][1]["kind"], calls[3][1]["mentions"]), ("Comment", ["mona@x"]))  # the new assignee hears it
		self.assertEqual((calls[4][1]["kind"], calls[4][1]["mentions"]), ("Log", []))
		self.assertEqual(calls[5][1], {"name": "TASK-0001", "status": "In Review"})
		self.assertEqual((out["result_doctype"], out["result_name"], doc.status), ("Jarz Task", "TASK-0001", "Confirmed"))
		self.db.rollback.assert_not_called()

	def test_a_comment_mentions_the_assignee_by_default_but_never_the_writer(self):
		calls = []
		self.run_confirm(T.FakeDoc("task_update"), self.draft(comment="تابع"), self.fns(calls))
		self.assertEqual(calls[0][1]["mentions"], ["ahmed@x"])
		calls.clear()
		d = self.draft(comment="تابع")
		d["task"]["assignee"] = "boss@x"  # the caller himself: no self-mention
		self.run_confirm(T.FakeDoc("task_update"), d, self.fns(calls))
		self.assertEqual(calls[0][1]["mentions"], [])

	def test_a_failing_operation_rolls_everything_back(self):
		calls = []
		doc = T.FakeDoc("task_update")
		draft = self.draft(due_date="2026-12-10", comment="x", new_status="Done")
		with self.assertRaises(T.Thrown):
			self.run_confirm(doc, draft, self.fns(calls, fail="set_status"))
		self.assertEqual([c[0] for c in calls], ["update_task", "add_entry", "set_status"])
		self.assertEqual(doc.status, "Failed")
		self.assertIn("set_status refused", doc.error)
		self.db.rollback.assert_called()  # to the confirm savepoint: nothing of update_task / add_entry stays
		self.assertNotIn("task_update", a.COMMITTING_KINDS)  # no endpoint commits: the savepoint covers all

	def test_a_draft_without_a_task_or_operations_is_refused_before_any_call(self):
		calls = []
		d = self.draft()
		with self.assertRaises(T.Thrown):
			self.run_confirm(T.FakeDoc("task_update"), d, self.fns(calls))
		self.assertEqual(calls, [])
		d2 = self.draft(comment="x")
		d2["task"]["name"] = ""
		with self.assertRaises(T.Thrown):
			self.run_confirm(T.FakeDoc("task_update"), d2, self.fns(calls))
		self.assertEqual(calls, [])

	def test_a_tick_for_a_subtask_not_on_the_card_is_skipped(self):
		calls = []
		self.run_confirm(T.FakeDoc("task_update"), self.draft(done_subtasks=["sub1", "evil"], comment="x"), self.fns(calls))
		self.assertEqual([c[1].get("subtask_id") for c in calls if c[0] == "set_subtask_done"], ["sub1"])

	def test_create_passes_subtasks_in_the_shape_create_task_expects(self):
		fn = mock.Mock(return_value={"task": {"name": "TASK-5"}})
		draft = {
			"title": "جرد", "description": "تفاصيل", "assigned_to": "mona@x", "due_date": T.TODAY, "priority": "Normal",
			"branch": "Nasr City",
			"subtasks": [
				{"title": "الرف", "assigned_to": "ahmed@x", "assigned_label": "Ahmed", "assigned_text": "أحمد", "due_date": None},
				{"title": "  ", "assigned_to": None},
			],
		}
		doc = T.FakeDoc("task")
		db = SimpleNamespace(exists=lambda *x, **k: True, commit=mock.Mock(), savepoint=mock.Mock(), rollback=mock.Mock())
		with (
			mock.patch.object(a, "_target", return_value=fn),
			mock.patch.object(a, "learn_aliases"),
			mock.patch.object(a, "today", return_value=T.TODAY),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
		):
			a.confirm("u@x", doc.name, draft)
		kw = fn.call_args.kwargs
		self.assertEqual(kw["subtasks"], [{"title": "الرف", "assigned_to": "ahmed@x", "due_date": None}])
		self.assertEqual(kw["branch"], "Nasr City")


class ReviewFixTaskTest(unittest.TestCase):
	def tb(self, allowed, needs):
		return SimpleNamespace(allowed_transitions=lambda d, v: allowed, needs_reason_for=lambda d, v: needs, get_viewer=lambda u: object())

	def draft(self, **sec):
		tb = self.tb(["To Do", "In Progress", "Done"], ["In Progress"])
		with mock.patch.object(tm, "_board", return_value=tb), mock.patch.object(frappe, "get_doc", return_value=object(), create=True):
			return run(action("task_update", ref="TASK-0001", **sec))

	def test_wb_send_back_without_a_reason_asks_why(self):
		out = self.draft(target="In Progress")
		out2 = self.draft(target="To Do")
		self.assertEqual(out2["draft"]["ops"]["new_status"], "To Do")
		self.assertTrue(out2["ask_back"] is None)
		tb = self.tb(["In Progress"], ["In Progress"])
		with mock.patch.object(tm, "_board", return_value=tb), mock.patch.object(frappe, "get_doc", return_value=object(), create=True):
			out = run(action("task_update", ref="TASK-0002", target="In Progress"))
		self.assertEqual(out["ask_back"], "إيه السبب؟")
		self.assertTrue(any("A reason is needed" in w for w in out["warnings"]))
		with mock.patch.object(tm, "_board", return_value=tb), mock.patch.object(frappe, "get_doc", return_value=object(), create=True):
			ok = run(action("task_update", ref="TASK-0002", target="In Progress", body="ناقص صور"))
		self.assertIsNone(ok["ask_back"])

	def test_wb_confirm_passes_the_comment_as_the_reason(self):
		calls = []
		fns = {("tasks", n): (lambda n: lambda **kw: calls.append((n, kw)) or {})(n) for n in ("set_status", "add_entry")}
		draft = {"task": {"name": "TASK-0001", "assignee": "ahmed@x", "status": "In Review", "subtasks": []}, "ops": {"new_status": "In Progress", "comment": "ناقص صور"}}
		with mock.patch.object(tm, "reason_required", return_value=True), mock.patch.object(frappe, "db", SimpleNamespace(get_value=lambda *x, **k: "In Review"), create=True):
			a.tasks_mod.confirm_update(draft, "boss@x", lambda m, f: fns[(m, f)])
		self.assertEqual(calls[-1], ("set_status", {"name": "TASK-0001", "status": "In Progress", "reason": "ناقص صور"}))
		draft["ops"]["comment"] = None
		with mock.patch.object(tm, "reason_required", return_value=True), mock.patch.object(frappe, "db", SimpleNamespace(get_value=lambda *x, **k: "In Review"), create=True):
			with self.assertRaises(a.DraftInvalid):
				a.tasks_mod.confirm_update(draft, "boss@x", lambda m, f: fns[(m, f)])

	def test_wc_the_current_status_is_dropped_in_the_draft_and_skipped_at_confirm(self):
		out = self.draft(target="In Progress", body="x")  # TASK-0001 is already In Progress
		self.assertIsNone(out["draft"]["ops"]["new_status"])
		self.assertFalse(any("status" in w.lower() for w in out["warnings"]))
		calls = []
		fns = {("tasks", n): (lambda n: lambda **kw: calls.append((n, kw)) or {})(n) for n in ("set_status", "add_entry")}
		draft = {"task": {"name": "TASK-0001", "assignee": "a@x", "status": "To Do", "subtasks": []}, "ops": {"new_status": "In Progress", "comment": "c"}}
		with mock.patch.object(frappe, "db", SimpleNamespace(get_value=lambda *x, **k: "In Progress"), create=True):
			a.tasks_mod.confirm_update(draft, "boss@x", lambda m, f: fns[(m, f)])
		self.assertEqual([c[0] for c in calls], ["add_entry"])  # the live status already matches

	def test_wa_a_failed_confirm_drops_the_queued_pushes(self):
		cb = SimpleNamespace(reset=mock.Mock())
		db = SimpleNamespace(rollback=mock.Mock(), after_commit=cb, before_commit=SimpleNamespace(reset=mock.Mock()))
		with mock.patch.object(frappe, "db", db, create=True):
			a._undo_target()
		db.rollback.assert_called_once_with(save_point=a.CONFIRM_SAVEPOINT)
		cb.reset.assert_called_once()
		db.before_commit.reset.assert_called_once()

	def test_wa_a_savepoint_that_is_gone_keeps_the_callbacks(self):
		cb = SimpleNamespace(reset=mock.Mock())
		db = SimpleNamespace(rollback=mock.Mock(side_effect=RuntimeError("savepoint gone")), after_commit=cb)
		with mock.patch.object(frappe, "db", db, create=True), mock.patch.object(frappe, "log_error", side_effect=RuntimeError("v16"), create=True):
			a._undo_target()  # neither raises nor clears
		cb.reset.assert_not_called()

	def test_wa_the_failed_task_update_confirm_clears_them_before_the_failed_commit(self):
		order = []
		cb = SimpleNamespace(reset=lambda: order.append("reset"))
		calls = []

		def failing(**kw):
			raise RuntimeError("set_status refused")

		doc = T.FakeDoc("task_update")
		db = SimpleNamespace(exists=lambda *x, **k: True, commit=lambda: order.append("commit"), savepoint=mock.Mock(), rollback=lambda **k: order.append("rollback"), after_commit=cb)
		draft = {"task": {"name": "TASK-0001", "assignee": "a@x", "status": "To Do", "subtasks": []}, "ops": {"due_date": T.TODAY}}
		fns = {("tasks", "update_task"): failing}
		with (
			mock.patch.object(a, "_target", side_effect=lambda m, f: fns[(m, f)]),
			mock.patch.object(a, "learn_aliases"),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
			mock.patch.object(frappe, "session", SimpleNamespace(user="boss@x"), create=True),
		):
			with self.assertRaises(T.Thrown):
				a.confirm("u@x", doc.name, draft)
		self.assertEqual(order, ["rollback", "reset", "commit"])

	def test_wf_a_refused_production_fix_drops_the_clients_block_and_attaches_a_fresh_one(self):
		doc = T.FakeDoc("production")
		doc.status = "Draft"
		draft = {"posting_datetime": "2026-12-03 12:00:00", "shortage_fix": {"enabled": True, "choices": {}, "items": [{"missing": 99999}]}, "lines": [{"item_code": "JAR", "bom_name": "BOM-JAR", "qty": 53}]}
		err = a.DraftInvalid("still short")
		err.shortage = True
		fresh = {"enabled": False, "items": [{"item_code": "BLUE", "missing": 1.5}]}
		from jarz_pos.tests import test_assistant_shortage as TS

		with mock.patch.object(a.shortage, "apply_fix", side_effect=err), mock.patch.object(a, "_failed_shortage_fix", return_value=fresh) as ff, self.assertRaises(T.Thrown):
			TS.ConfirmTest.run_confirm(self, doc, draft, {("manufacturing", "produce_now"): mock.Mock()})
		ff.assert_called_once()
		stored = json.loads(doc.final_json) if doc.final_json else {}
		self.assertNotIn("99999", json.dumps(stored))


class CatalogAndRefsTest(unittest.TestCase):
	def board(self):
		cards = [
			{"name": "TASK-1", "title": "قديم", "status": "To Do", "priority": "Normal", "assigned_to": "a@x", "assigned_to_name": "A", "due_date": None, "archived": False, "modified": "2026-12-01 10:00:00"},
			{"name": "TASK-2", "title": "عاجل", "status": "In Progress", "priority": "Urgent", "assigned_to": "b@x", "assigned_to_name": "B", "due_date": "2026-12-05", "archived": False, "modified": "2026-11-30 10:00:00"},
			{"name": "TASK-3", "title": "مؤرشف", "status": "To Do", "priority": "High", "assigned_to": "b@x", "assigned_to_name": "B", "archived": True, "modified": "2026-12-03 10:00:00"},
			{"name": "TASK-4", "title": "خلص", "status": "Done", "priority": "Urgent", "assigned_to": "b@x", "assigned_to_name": "B", "archived": False, "modified": "2026-12-03 10:00:00"},
			{"name": "TASK-5", "title": "جديد", "status": "To Do", "priority": "Normal", "assigned_to": "a@x", "assigned_to_name": "A", "archived": False, "modified": "2026-12-03 10:00:00"},
		]
		return {"columns": {"To Do": cards[:1] + cards[2:3] + cards[4:], "In Progress": cards[1:2], "Done": cards[3:4]}}

	def load(self, **kw):
		api = SimpleNamespace(get_board=mock.Mock(return_value=self.board()))
		rows = [{"parent": "TASK-2", "name": "s1", "title": "خطوة", "is_done": 1, "assigned_to": None}]
		db = SimpleNamespace(sql=mock.Mock(return_value=rows))
		with mock.patch.object(tm, "_api", return_value=api), mock.patch.object(frappe, "db", db, create=True):
			return tm.load_open_tasks(**kw), api

	def test_open_tasks_skip_archived_and_sort_urgent_first_done_last(self):
		tasks, api = self.load()
		api.get_board.assert_called_once_with(view="all", done_days=7)
		self.assertEqual([t["name"] for t in tasks], ["TASK-2", "TASK-5", "TASK-1", "TASK-4"])
		self.assertEqual(tasks[0]["subtasks"], [{"id": "s1", "title": "خطوة", "done": True, "assigned_to": None}])

	def test_the_catalog_is_capped(self):
		tasks, _api = self.load(limit=2)
		self.assertEqual(len(tasks), 2)

	def test_a_board_that_refuses_gives_an_empty_catalog(self):
		api = SimpleNamespace(get_board=mock.Mock(side_effect=PermissionError("no")))
		with mock.patch.object(tm, "_api", return_value=api), mock.patch.object(frappe, "log_error", create=True):
			self.assertEqual(tm.load_open_tasks(), [])

	def test_search_refs_task_rows(self):
		roles = {"Jarz Manager"}
		with (
			mock.patch.object(frappe, "get_roles", return_value=list(roles), create=True),
			mock.patch.object(a, "compute_kinds", return_value={"task_update": True}),
			mock.patch.object(a, "can_create_task", return_value=True),
			mock.patch.object(a, "can_use_board", return_value=True),
			mock.patch.object(tm, "load_open_tasks", return_value=TASKS[:1]) as lot,
			mock.patch.object(a, "today", return_value=T.TODAY),
			mock.patch("jarz_pos.api.expenses", SimpleNamespace(_current_user_pos_profile_names=lambda: []), create=True),
			mock.patch.dict("sys.modules", {"jarz_pos.api.expenses": SimpleNamespace(_current_user_pos_profile_names=lambda: [])}),
		):
			res = a.search_refs("u@x", kind="task", query="فريزر")["results"]
		lot.assert_called_once_with(search="فريزر")  # I-9: the board searches, not only the top-40 catalog
		self.assertEqual(res, [{"value": "TASK-0001", "label": "عد الفريزر", "sub": "Ahmed · In Progress", "description": "Ahmed · In Progress"}])

	def test_kind_gate_follows_the_boards_own_gate(self):
		k = a.compute_kinds({"Sales User"}, [], False, False, True)
		self.assertTrue(k["task_update"])
		self.assertFalse(k["task"])
		k = a.compute_kinds({"Sales User"}, [], False, True, False)
		self.assertFalse(k["task_update"])
		self.assertIn("task_update", a.ACTION_KINDS)
		self.assertIn("cash_transfer"+chr(92)+"ntask_update"+chr(92)+"n", open(_doctype_path(), encoding="utf8").read())


def _doctype_path():
	import os

	here = os.path.dirname(os.path.dirname(__file__))
	return os.path.join(here, "doctype", "jarz_assistant_request", "jarz_assistant_request.json")


class SpeedTest(unittest.TestCase):
	def chat_transcribe(self, run, prepare=None):
		import types as _types

		tr = _types.ModuleType("jarz_pos.services.chat_transcribe")
		tr.prepare_gemini = prepare or (lambda content, mime, file_name=None, instruction=None: {"content": content, "mime": mime})
		tr.run_gemini_chain = run
		tr.log_problems = mock.Mock()
		return tr

	def test_transcription_runs_while_the_context_loads(self):
		"""Each side waits for the other to have started: a sequential interpret would time out."""
		started_t, started_c = threading.Event(), threading.Event()
		seen = {}

		def run(prepared, problems=None):
			seen["thread"] = threading.get_ident()
			seen["prepared"] = prepared
			started_t.set()
			seen["ctx_started_first"] = started_c.wait(2)
			problems.append("Gemini returned no text")
			return "عملنا 30 مانجو", "gemini-x"

		def load_context(user, profile):
			started_c.set()
			seen["transcribe_started_first"] = started_t.wait(2)
			return r2ctx()

		docs = []

		def get_doc(data):
			d = T.FakeRequestDoc(data)
			d.name = "AST-2026-00200"
			docs.append(d)
			return d

		import types as _types

		settings = _types.ModuleType("jarz_pos.services.chat_settings")
		settings.get_chat_settings = lambda: {"anthropic_api_key": "k", "draft_model": "m"}
		media = _types.ModuleType("jarz_pos.services.chat_media")
		tr = self.chat_transcribe(run)
		with (
			mock.patch.dict("sys.modules", {"jarz_pos.services.chat_settings": settings, "jarz_pos.services.chat_media": media, "jarz_pos.services.chat_transcribe": tr}),
			mock.patch("jarz_pos.services.chat_settings", settings, create=True),
			mock.patch("jarz_pos.services.chat_media", media, create=True),
			mock.patch("jarz_pos.services.chat_transcribe", tr, create=True),
			mock.patch.object(a, "load_context", side_effect=load_context),
			mock.patch.object(a, "_attach", return_value="/files/x.ogg"),
			mock.patch.object(a, "call_claude", return_value={"data": model(action("task", title="t", ref="mona@x")), "latency_ms": 5, "input_tokens": 1, "output_tokens": 1}),
			mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(commit=mock.Mock()), create=True),
		):
			import base64

			main = threading.get_ident()
			out = a.interpret("u@x", audio_data=base64.b64encode(b"OGGDATA").decode(), audio_mime="audio/ogg")
		self.assertTrue(seen["ctx_started_first"] and seen["transcribe_started_first"])
		self.assertNotEqual(seen["thread"], main)
		self.assertEqual((seen["prepared"]["content"], seen["prepared"]["mime"]), (b"OGGDATA", "audio/ogg"))
		self.assertEqual(out["transcript"], "عملنا 30 مانجو")
		self.assertEqual(docs[0].transcription_model, "gemini-x")
		tr.log_problems.assert_called_once_with(["Gemini returned no text"])  # written by the request thread

	def test_no_frappe_call_happens_inside_the_thread(self):
		main = threading.get_ident()
		offenders = []

		class Guard:
			def __getattr__(self, name):
				if threading.get_ident() != main:
					offenders.append(name)
				raise AttributeError(name)

		def run(prepared, problems=None):
			return "نص", "m"

		tr = self.chat_transcribe(run)
		with (
			mock.patch.dict("sys.modules", {"jarz_pos.services.chat_transcribe": tr}),
			mock.patch("jarz_pos.services.chat_transcribe", tr, create=True),
			mock.patch.object(a, "frappe", Guard()),
		):
			job = a._Transcription(b"x", "audio/ogg", "v.ogg", "i")
			self.assertEqual(job.result(), ("نص", "m"))
		self.assertEqual(offenders, [])
		self.assertNotEqual(job.thread_id, main)

	def test_preparation_errors_surface_at_the_join_with_the_same_text(self):
		def prepare(*x, **k):
			raise RuntimeError("No Gemini API key in Jarz Chat Settings")

		tr = self.chat_transcribe(lambda p, problems=None: ("t", "m"), prepare)
		with mock.patch.dict("sys.modules", {"jarz_pos.services.chat_transcribe": tr}), mock.patch("jarz_pos.services.chat_transcribe", tr, create=True):
			job = a._Transcription(b"x", "audio/ogg", "v.ogg", "i")
			self.assertIsNone(job.thread)
			with self.assertRaisesRegex(RuntimeError, "No Gemini API key"):
				job.result()

	def test_a_network_failure_is_raised_by_result_and_logs_are_still_written(self):
		def run(prepared, problems=None):
			problems.append("blocked")
			raise RuntimeError("gemini-a: 503 | gemini-b: 503")

		tr = self.chat_transcribe(run)
		with mock.patch.dict("sys.modules", {"jarz_pos.services.chat_transcribe": tr}), mock.patch("jarz_pos.services.chat_transcribe", tr, create=True):
			job = a._Transcription(b"x", "audio/ogg", "v.ogg", "i")
			with self.assertRaisesRegex(RuntimeError, "503"):
				job.result()
		tr.log_problems.assert_called_once_with(["blocked"])

	def test_i6_no_gemini_for_a_user_without_assistant_access(self):
		import base64
		import types as _types

		settings = _types.ModuleType("jarz_pos.services.chat_settings")
		settings.get_chat_settings = lambda: {"anthropic_api_key": "k", "draft_model": "m"}
		media = _types.ModuleType("jarz_pos.services.chat_media")
		started = []
		with (
			mock.patch.dict("sys.modules", {"jarz_pos.services.chat_settings": settings, "jarz_pos.services.chat_media": media}),
			mock.patch("jarz_pos.services.chat_settings", settings, create=True),
			mock.patch("jarz_pos.services.chat_media", media, create=True),
			mock.patch.object(a, "_may_use_assistant", return_value=False),
			mock.patch.object(a, "_Transcription", side_effect=lambda *x, **k: started.append(x)),
			mock.patch.object(a, "load_context", return_value=r2ctx(kinds={"task": False})),
			mock.patch.object(frappe, "throw", side_effect=PermissionError("no"), create=True),
		):
			with self.assertRaises(PermissionError):
				a.interpret("stranger@x", audio_data=base64.b64encode(b"x").decode(), audio_mime="audio/ogg")
		self.assertEqual(started, [])

	def test_monthly_board_is_cached_per_user_for_60_seconds(self):
		a.clear_board_cache()
		n = []

		def board(month):
			n.append(month)
			return {"month": month, "recurring": [1]}

		clock = {"t": 100.0}
		with mock.patch.object(a.time, "monotonic", side_effect=lambda: clock["t"]):
			first = a.cached_monthly_board("u@x", "2026-12", board)
			clock["t"] = 110.0
			again = a.cached_monthly_board("u@x", "2026-12", board)
			other_user = a.cached_monthly_board("v@x", "2026-12", board)
			clock["t"] = 190.0
			expired = a.cached_monthly_board("u@x", "2026-12", board)
		self.assertEqual((first, again), (again, first))
		self.assertEqual(n, ["2026-12", "2026-12", "2026-12"])  # u (once), v, u again after 60 s
		self.assertIs(other_user is first, False)
		self.assertEqual(expired["month"], "2026-12")

	def test_a_failed_board_read_is_not_cached_and_a_payment_clears_the_cache(self):
		a.clear_board_cache()
		reads = []
		with mock.patch.object(a.time, "monotonic", return_value=5.0):
			self.assertEqual(a.cached_monthly_board("u@x", "2026-12", lambda m: reads.append(m) or None), {})
			self.assertEqual(a.cached_monthly_board("u@x", "2026-12", lambda m: reads.append(m) or {"x": 1}), {"x": 1})
			self.assertEqual(len(reads), 2)
			a.clear_board_cache()
			a.cached_monthly_board("u@x", "2026-12", lambda m: reads.append(m) or {"x": 2})
		self.assertEqual(len(reads), 3)

	def test_a_new_month_is_not_served_from_the_old_months_cache(self):
		a.clear_board_cache()
		with mock.patch.object(a.time, "monotonic", return_value=5.0):
			a.cached_monthly_board("u@x", "2026-11", lambda m: {"month": m})
			self.assertEqual(a.cached_monthly_board("u@x", "2026-12", lambda m: {"month": m})["month"], "2026-12")


if __name__ == "__main__":  # pragma: no cover
	unittest.main()
