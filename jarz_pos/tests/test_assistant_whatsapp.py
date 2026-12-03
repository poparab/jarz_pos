"""Staff AI assistant over WhatsApp (services/assistant_whatsapp.py). Mocked: no sends, no model calls."""

import unittest
from unittest import mock

import frappe

from jarz_pos.services import assistant
from jarz_pos.services import assistant_whatsapp as aw
from jarz_pos.services import chat_ingest as ing

ROWS = [
	{"name": "HR-EMP-1", "cell_number": "0100 123-4567", "user_id": "bilal@example.com"},
	{"name": "HR-EMP-2", "cell_number": "+20 111 222 3333", "user_id": "mona@example.com"},
	{"name": "HR-EMP-3", "cell_number": "01099998888", "user_id": "a@example.com"},
	{"name": "HR-EMP-4", "cell_number": "201099998888", "user_id": "b@example.com"},
]


def event(**kw):
	base = {
		"kind": "message",
		"channel": "WhatsApp",
		"direction": "Inbound",
		"history": False,
		"external_id": "201001234567",
		"phone": "201001234567",
		"external_message_id": "wamid.AAA1",
		"message_type": "text",
		"body": "مبيعات النهاردة كام",
		"media_id": None,
		"media_mime": None,
	}
	base.update(kw)
	return base


class FakeCache:
	def __init__(self):
		self.store = {}

	def make_key(self, key):
		return "k:" + key

	def get(self, key):
		return self.store.get(key)

	def set(self, key, value, ex=None, nx=False):
		if nx and key in self.store:
			return None
		self.store[key] = value
		return True

	def incr(self, key):
		self.store[key] = int(self.store.get(key) or 0) + 1
		return self.store[key]

	def expire(self, key, seconds):
		pass

	def delete(self, key):
		self.store.pop(key, None)


class TestPhones(unittest.TestCase):
	def test_normalise_formats(self):
		for raw in (
			"01001234567",
			"201001234567",
			"+201001234567",
			"+20 100 123 4567",
			"0100-123-4567",
			"00201001234567",
			"1001234567",
		):
			self.assertEqual(aw.normalise_phone(raw), "01001234567", raw)

	def test_normalise_rejects_non_mobile(self):
		for raw in ("", None, "abc", "02 2345 6789", "447911123456", "12345"):
			self.assertEqual(aw.normalise_phone(raw), "", raw)

	def test_mask(self):
		self.assertEqual(aw.mask_phone("01001234567"), "0100****567")


class TestMatch(unittest.TestCase):
	def _match(self, number, enabled=True, kinds=True):
		with (
			mock.patch.object(aw, "_user_enabled", return_value=enabled),
			mock.patch.object(aw, "_user_has_kinds", return_value=kinds),
		):
			return aw.match_staff(number, ROWS)

	def test_matches_any_format_on_both_sides(self):
		self.assertEqual(self._match("201001234567"), (aw.MATCHED, "bilal@example.com"))
		self.assertEqual(self._match("01112223333"), (aw.MATCHED, "mona@example.com"))

	def test_customer_number_is_not_staff(self):
		self.assertEqual(self._match("201555000111"), (aw.NO_EMPLOYEE, None))
		self.assertEqual(self._match("some-bsuid-123"), (aw.NO_EMPLOYEE, None))

	def test_ambiguous(self):
		self.assertEqual(self._match("01099998888"), (aw.AMBIGUOUS, None))

	def test_disabled_user_and_no_kinds(self):
		self.assertEqual(self._match("201001234567", enabled=False), (aw.NO_USER, None))
		self.assertEqual(self._match("201001234567", kinds=False), (aw.NO_KINDS, None))

	def test_employee_without_user(self):
		rows = [{"name": "E", "cell_number": "01001234567", "user_id": None}]
		self.assertEqual(aw.match_staff("01001234567", rows), (aw.NO_USER, None))


class TestHandleInbound(unittest.TestCase):
	def setUp(self):
		self.cache = FakeCache()
		self.enqueue = mock.Mock()
		for p in (
			mock.patch.object(aw, "_setting_on", return_value=True),
			mock.patch.object(aw, "_employee_rows", return_value=ROWS),
			mock.patch.object(aw, "_user_enabled", return_value=True),
			mock.patch.object(aw, "_user_has_kinds", return_value=True),
			mock.patch.object(frappe, "cache", return_value=self.cache),
			mock.patch.object(frappe, "enqueue", self.enqueue),
		):
			p.start()
			self.addCleanup(p.stop)

	def test_setting_off_not_handled(self):
		with mock.patch.object(aw, "_setting_on", return_value=False):
			self.assertFalse(aw.handle_inbound(event()))
		self.enqueue.assert_not_called()

	def test_customer_number_not_handled(self):
		self.assertFalse(aw.handle_inbound(event(external_id="201555000111", phone="201555000111")))
		self.enqueue.assert_not_called()

	def test_ambiguous_not_handled(self):
		self.assertFalse(aw.handle_inbound(event(external_id="201099998888", phone="201099998888")))
		self.enqueue.assert_not_called()

	def test_hidden_number_never_matched_on_external_id(self):
		self.assertFalse(aw.handle_inbound(event(phone=None, external_id="201001234567")))
		self.enqueue.assert_not_called()

	def test_staff_image_gets_app_pointer_not_customer_inbox(self):
		for kind in ("image", "sticker", "location", "document"):
			self.enqueue.reset_mock()
			self.cache.store.clear()
			with mock.patch.object(frappe.utils, "get_url", lambda *a, **k: "https://erp.example.com"):
				self.assertTrue(aw.handle_inbound(event(message_type=kind, body="", media_id="M")))
			args, kwargs = self.enqueue.call_args
			self.assertEqual(args[0].rsplit(".", 1)[1], "send_notice")
			self.assertEqual(kwargs["text"], "ابعت الصور من التطبيق: https://erp.example.com/pos/#/assistant")

	def test_customer_image_not_handled(self):
		self.assertFalse(
			aw.handle_inbound(event(message_type="image", phone="201555000111", external_id="201555000111"))
		)

	def test_rate_limit_notice_once_then_silent(self):
		for i in range(30):
			self.assertTrue(aw.handle_inbound(event(external_message_id=f"w{i}")))
		self.assertEqual(self.enqueue.call_count, 30)
		self.assertTrue(aw.handle_inbound(event(external_message_id="w30")))
		self.assertEqual(self.enqueue.call_args.args[0].rsplit(".", 1)[1], "send_notice")
		self.assertEqual(self.enqueue.call_args.kwargs["text"], aw.SLOW_DOWN)
		self.assertTrue(aw.handle_inbound(event(external_message_id="w31")))
		self.assertEqual(self.enqueue.call_count, 31)

	def test_other_channels_types_and_history_not_handled(self):
		self.assertFalse(aw.handle_inbound(event(channel="Instagram")))
		self.assertFalse(aw.handle_inbound(event(message_type="unsupported")))
		self.assertFalse(aw.handle_inbound(event(direction="Outbound")))
		self.assertFalse(aw.handle_inbound(event(history=True)))
		self.assertFalse(aw.handle_inbound(event(body="  ")))
		self.assertFalse(aw.handle_inbound(event(message_type="audio", media_id=None)))
		self.enqueue.assert_not_called()

	def test_staff_text_enqueued(self):
		self.assertTrue(aw.handle_inbound(event()))
		self.enqueue.assert_called_once()
		args, kwargs = self.enqueue.call_args
		self.assertEqual(args[0], "jarz_pos.services.assistant_whatsapp.process_message")
		self.assertEqual(kwargs["queue"], "short")
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertEqual(kwargs["user"], "bilal@example.com")
		self.assertEqual(kwargs["to"], "201001234567")
		self.assertEqual(args[0].rsplit(".", 1)[1], "process_message")
		self.assertEqual(kwargs["text"], "مبيعات النهاردة كام")

	def test_staff_audio_enqueued(self):
		self.assertTrue(
			aw.handle_inbound(
				event(message_type="audio", body="", media_id="MID1", media_mime="audio/ogg; codecs=opus")
			)
		)
		kwargs = self.enqueue.call_args.kwargs
		self.assertEqual(kwargs["message_type"], "audio")
		self.assertEqual(kwargs["media_id"], "MID1")

	def test_redelivery_processed_once(self):
		self.assertTrue(aw.handle_inbound(event()))
		self.assertTrue(aw.handle_inbound(event()))  # claimed again, not queued again
		self.assertEqual(self.enqueue.call_count, 1)

	def test_enqueue_failure_clears_dedupe_and_raises(self):
		self.enqueue.side_effect = RuntimeError("redis down")
		with self.assertRaises(RuntimeError):
			aw.handle_inbound(event())
		self.assertFalse([k for k in self.cache.store if "assistant_wa:" in k and "rate" not in k])


class TestProcess(unittest.TestCase):
	def setUp(self):
		self.sent = []
		self.interpret = mock.Mock()
		self.log_error = mock.Mock()
		self.cache = FakeCache()
		self.real_send = aw._send
		self.sender = mock.patch.object(aw, "_send", lambda to, text: self.sent.append((to, text)))
		for p in (
			mock.patch.object(frappe, "cache", return_value=self.cache),
			self.sender,
			mock.patch.object(frappe, "set_user", lambda u: None),
			mock.patch.object(frappe.db, "rollback", lambda *a, **k: None),
			mock.patch.object(frappe, "log_error", self.log_error),
			mock.patch.object(frappe.utils, "get_url", lambda *a, **k: "https://erp.example.com"),
			mock.patch.object(assistant, "interpret_for_user", self.interpret, create=True),
		):
			p.start()
			self.addCleanup(p.stop)

	def test_text_reply_has_say_and_link(self):
		self.interpret.return_value = {
			"request": "AST-0001",
			"kind": "expense",
			"say": "هسجل مصروف 200 جنيه",
			"warnings": ["الرصيد قليل"],
			"draft": {"amount": 200},
			"more": [{"request": "AST-0002", "say": "وتاسك لبكرة", "draft": {"x": 1}}],
		}
		reply = aw.process_message("bilal@example.com", "201001234567", "text", "ادفع 200")
		self.interpret.assert_called_once_with("bilal@example.com", text="ادفع 200", source="whatsapp")
		self.assertEqual(self.sent, [("201001234567", reply)])
		self.assertIn("هسجل مصروف 200 جنيه", reply)
		self.assertIn("وتاسك لبكرة", reply)
		self.assertIn(aw.LINK_HINT, reply)
		self.assertIn("https://erp.example.com/pos/#/assistant?request=AST-0001", reply)
		self.assertIn("https://erp.example.com/pos/#/assistant?request=AST-0002", reply)

	def test_answer_without_draft_has_no_link(self):
		self.interpret.return_value = {"request": "AST-3", "answer": "المبيعات 5000", "draft": None}
		reply = aw.process_message("u@example.com", "201001234567", "text", "مبيعات")
		self.assertEqual(reply, "المبيعات 5000")
		self.assertNotIn("assistant?request", reply)

	def test_audio_is_transcribed_then_interpreted(self):
		self.interpret.return_value = {"request": "AST-4", "say": "تمام", "draft": {"a": 1}}
		with (
			mock.patch.object(aw, "_download_audio", return_value=(b"OGG", "audio/ogg")) as dl,
			mock.patch(
				"jarz_pos.services.chat_transcribe.transcribe_bytes", return_value=("عدينا 30 مانجو", "m")
			) as tr,
		):
			reply = aw.process_message(
				"u@example.com", "201001234567", "audio", "", media_id="MID9", media_mime="audio/ogg"
			)
		dl.assert_called_once_with("MID9")
		tr.assert_called_once_with(b"OGG", "audio/ogg")
		self.interpret.assert_called_once_with("u@example.com", text="عدينا 30 مانجو", source="whatsapp")
		self.assertIn("سمعت: عدينا 30 مانجو", reply)
		self.assertIn("request=AST-4", reply)

	def test_error_sends_apology_and_logs(self):
		self.interpret.side_effect = RuntimeError("boom")
		reply = aw.process_message("u@example.com", "201001234567", "text", "x")
		self.assertEqual(reply, aw.APOLOGY)
		self.assertEqual(self.sent, [("201001234567", aw.APOLOGY)])
		self.assertEqual(self.log_error.call_args.kwargs["title"], "assistant whatsapp: failed")

	def test_download_error_sends_apology(self):
		with mock.patch.object(aw, "_download_audio", side_effect=RuntimeError("no file")):
			reply = aw.process_message("u@example.com", "201001234567", "audio", "", media_id="M")
		self.assertEqual(reply, aw.APOLOGY)
		self.interpret.assert_not_called()

	def test_answer_preferred_and_rows_listed(self):
		self.interpret.return_value = {
			"request": "AST-5",
			"say": "قصير",
			"answer": "الأرصدة",
			"rows": [{"branch": "الدقي", "cash": 100}, {"branch": "نصر", "cash": 50}],
			"draft": None,
		}
		reply = aw.process_message("u@example.com", "201001234567", "text", "كاش")
		self.assertEqual(reply, "الأرصدة\n- الدقي - 100\n- نصر - 50")

	def test_ask_back_is_remembered_and_used_by_next_message(self):
		def interpret(user, *, text=None, source="whatsapp", follow_up_of=None):
			calls.append(follow_up_of)
			if len(calls) == 1:
				return {"request": "AST-9", "ask_back": "أي فرع؟", "draft": None}
			return {"request": "AST-10", "say": "تمام", "draft": {"a": 1}}

		calls = []
		with mock.patch.object(assistant, "interpret_for_user", interpret, create=True):
			aw.process_message("u@example.com", "201001234567", "text", "كاش")
			aw.process_message("u@example.com", "201001234567", "text", "الدقي")
			aw.process_message("u@example.com", "201001234567", "text", "تاني")
		self.assertEqual(calls, [None, "AST-9", None])

	def test_ask_back_skipped_when_signature_has_no_follow_up(self):
		self.interpret.side_effect = [
			{"request": "AST-9", "ask_back": "أي فرع؟"},
			{"request": "AST-10", "say": "تمام", "draft": {"a": 1}},
		]
		aw.process_message("u@example.com", "201001234567", "text", "كاش")
		aw.process_message("u@example.com", "201001234567", "text", "الدقي")
		self.assertEqual(self.interpret.call_args.kwargs, {"text": "الدقي", "source": "whatsapp"})

	def test_every_sent_message_is_marked_not_a_reply(self):
		from jarz_pos.services import chat_common as cc
		from jarz_pos.services import chat_meta_client as meta

		with (
			mock.patch.object(meta, "wa_send_text", return_value="wamid.OUT1") as send,
			mock.patch.object(cc, "remember_not_a_reply") as remember,
			mock.patch.object(aw, "_send", self.real_send),
		):
			aw._send("201001234567", "hi")
			aw.send_notice("201001234567", "pointer")
		self.assertEqual(send.call_count, 2)
		self.assertEqual(remember.call_args_list, [mock.call("wamid.OUT1")] * 2)

	def test_apology_also_goes_through_send(self):
		self.interpret.side_effect = RuntimeError("boom")
		with mock.patch.object(aw, "_send") as send:
			aw.process_message("u@example.com", "201001234567", "text", "x")
		send.assert_called_once_with("201001234567", aw.APOLOGY)

	def test_empty_result_is_apology(self):
		self.assertEqual(aw.build_reply({}), aw.APOLOGY)


class TestIngestHook(unittest.TestCase):
	def test_hook_exception_falls_back_to_customer_flow(self):
		with (
			mock.patch.object(aw, "handle_inbound", side_effect=RuntimeError("bug")),
			mock.patch("jarz_pos.services.chat_common.safe_log_error") as log,
		):
			self.assertFalse(ing._staff_assistant_claims(event()))
		log.assert_called_once()

	def test_hook_result_passes_through(self):
		with mock.patch.object(aw, "handle_inbound", return_value=False):
			self.assertFalse(ing._staff_assistant_claims(event()))
		with mock.patch.object(aw, "handle_inbound", return_value=True):
			self.assertTrue(ing._staff_assistant_claims(event()))

	def test_setting_off_does_no_matching(self):
		with (
			mock.patch.object(aw, "_setting_on", return_value=False),
			mock.patch.object(aw, "match_staff") as m,
		):
			self.assertFalse(aw.handle_inbound(event()))
		m.assert_not_called()
