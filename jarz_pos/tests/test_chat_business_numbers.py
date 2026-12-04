"""WhatsApp branch numbers (several Business numbers behind one Jarz Inbox).

Plain ``unittest.TestCase`` with the database and Meta mocked: no site, no network, no tables.
"""

import datetime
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
	frappe.log_error = lambda *a, **k: None
	frappe.get_traceback = lambda *a, **k: ""
	sys.modules["frappe"] = frappe
	_utils = types.ModuleType("frappe.utils")
	_utils.get_datetime = lambda d=None: d
	_utils.now_datetime = lambda: datetime.datetime(2026, 12, 4, 12, 0)
	_utils.nowdate = lambda: "2026-12-04"
	sys.modules["frappe.utils"] = _utils
	frappe.utils = _utils

from jarz_pos.api import chat as chat_api
from jarz_pos.services import chat_common as cc
from jarz_pos.services import chat_history
from jarz_pos.services import chat_ingest as ing
from jarz_pos.services import chat_meta_client as meta
from jarz_pos.services import chat_metrics
from jarz_pos.services import chat_send
from jarz_pos.services import chat_wa_accounts as wa

MAIN_ID = "1111"
BRANCH_ID = "5555"
CUSTOMER = "201111034268"
SETTINGS = {
	"enabled": True,
	"whatsapp_phone_number_id": MAIN_ID,
	"whatsapp_access_token": "main-token",
	"default_pos_profile": "Main Branch",
}
ROWS = {
	"WAN-00001": {
		"name": "WAN-00001",
		"label": "Dokki branch",
		"phone_number_id": BRANCH_ID,
		"display_phone_number": "+20 100 000 0000",
		"pos_profile": "Dokki",
		"enabled": 1,
	}
}


def _patch_db(name, **kw):
	return mock.patch.object(frappe.db, name, create=True, **kw)


def payload(pnid, *messages, field="messages", display=None, **extra):
	metadata = {"phone_number_id": pnid}
	if display:
		metadata["display_phone_number"] = display
	value = {"messaging_product": "whatsapp", "metadata": metadata, **extra}
	if field == "messages":
		value["contacts"] = [{"wa_id": CUSTOMER, "profile": {"name": "Sara"}}]
		value["messages"] = list(messages)
	return {
		"object": "whatsapp_business_account",
		"entry": [{"id": "WABA", "changes": [{"field": field, "value": value}]}],
	}


def text(wamid="wamid.1"):
	return {"from": CUSTOMER, "id": wamid, "timestamp": "1760608800", "type": "text", "text": {"body": "hi"}}


class Base(unittest.TestCase):
	def setUp(self):
		wa.clear_cache()
		for target in (
			mock.patch.object(wa, "get_chat_settings", lambda *a, **k: SETTINGS),
			mock.patch.object(meta, "get_chat_settings", lambda *a, **k: SETTINGS),
		):
			target.start()
			self.addCleanup(target.stop)
		self.addCleanup(wa.clear_cache)

	def resolve(self, payload_, number_lookup=None):
		"""Parse a payload and resolve each event's account the way process_webhook does."""
		events = ing.parse_webhook(payload_, set())
		with _patch_db("get_value", side_effect=number_lookup or (lambda *a, **k: "WAN-00001")):
			for ev in events:
				ing._resolve_event_account(ev)
		return events


class IngestAccountTest(Base):
	def test_main_number_keeps_the_old_key(self):
		(ev,) = self.resolve(payload(MAIN_ID, text()))
		self.assertEqual(ev["wa_phone_id"], MAIN_ID)
		self.assertIsNone(ev["business_number"])
		self.assertEqual(ing._event_key(ev), f"WhatsApp:{CUSTOMER}")

	def test_missing_metadata_is_main(self):
		(ev,) = self.resolve(payload("", text()))
		self.assertIsNone(ev.get("business_number"))
		self.assertEqual(ing._event_key(ev), f"WhatsApp:{CUSTOMER}")

	def test_branch_number_gets_its_own_key_and_number(self):
		(ev,) = self.resolve(payload(BRANCH_ID, text(), display="+20 100 000 0000"))
		self.assertEqual(ev["business_number"], "WAN-00001")
		self.assertEqual(ev["wa_display"], "+20 100 000 0000")
		self.assertEqual(ing._event_key(ev), f"WhatsApp@{BRANCH_ID}:{CUSTOMER}")

	def test_same_customer_on_two_numbers_is_two_conversations(self):
		(a,) = self.resolve(payload(MAIN_ID, text("wamid.a")))
		(b,) = self.resolve(payload(BRANCH_ID, text("wamid.b")))
		self.assertNotEqual(ing._event_key(a), ing._event_key(b))

	def test_unknown_number_is_auto_created_once_per_request(self):
		created = []

		def lookup(doctype, filters=None, fieldname=None, **kw):
			return None  # nothing exists yet

		def fake_create(pid, display):
			created.append((pid, display))
			return "WAN-00009"

		with mock.patch.object(wa, "_create_number", fake_create), _patch_db("get_value", side_effect=lookup):
			self.assertEqual(wa.resolve_number(BRANCH_ID, "+20 1"), "WAN-00009")
			self.assertEqual(wa.resolve_number(BRANCH_ID, "+20 1"), "WAN-00009")
		self.assertEqual(created, [(BRANCH_ID, "+20 1")])

	def test_main_id_never_creates_a_number(self):
		with mock.patch.object(wa, "_create_number") as create:
			self.assertIsNone(wa.resolve_number(MAIN_ID))
			self.assertIsNone(wa.resolve_number(""))
		create.assert_not_called()

	def test_echo_history_and_status_carry_the_number(self):
		echo = payload(
			BRANCH_ID,
			field="smb_message_echoes",
			message_echoes=[{"to": CUSTOMER, "id": "wamid.e", "timestamp": "1760608800", "type": "text", "text": {"body": "ok"}}],
		)
		history = payload(
			BRANCH_ID,
			field="history",
			history=[
				{
					"threads": [
						{"id": CUSTOMER, "messages": [{"id": "wamid.h", "from": CUSTOMER, "timestamp": "1760608800", "type": "text", "text": {"body": "old"}}]}
					]
				}
			],
		)
		for p in (echo, history):
			evs = [e for e in self.resolve(p) if e["kind"] == "message"]
			self.assertTrue(evs)
			for ev in evs:
				self.assertEqual(ing._event_key(ev), f"WhatsApp@{BRANCH_ID}:{CUSTOMER}")
		status = payload(
			BRANCH_ID,
			field="messages",
			statuses=[
				{"id": "wamid.s", "status": "sent", "recipient_id": CUSTOMER, "timestamp": "1760608800", "conversation": {"origin": {"type": "service"}}}
			],
		)
		status["entry"][0]["changes"][0]["value"]["messages"] = []
		(ev,) = [e for e in self.resolve(status) if e["kind"] == "status"]
		self.assertEqual(ev["business_number"], "WAN-00001")
		reply = ing._status_only_reply_event(ev)
		self.assertEqual(reply["business_number"], "WAN-00001")
		self.assertEqual(ing._event_key(reply), f"WhatsApp@{BRANCH_ID}:{CUSTOMER}")

	def test_status_only_reply_looks_in_the_branch_conversation(self):
		ev = ing._event(
			kind="status", channel=cc.WHATSAPP, external_message_id="wamid.s", status="sent",
			recipient=CUSTOMER, category="service", timestamp=1760608800,
			business_number="WAN-00001", wa_phone_id=BRANCH_ID,
		)
		with mock.patch.object(cc, "is_not_a_reply", lambda *_: False), mock.patch.object(
			ing, "_find_conversation", return_value=None
		) as find:
			ing._record_status_only_reply(ev, SETTINGS, None)
		find.assert_called_once_with(cc.WHATSAPP, CUSTOMER, business_number="WAN-00001", phone_id=BRANCH_ID)

	def test_find_conversation_uses_the_branch_key(self):
		seen = []

		def get_value(doctype, filters=None, *a, **k):
			seen.append(filters)
			return None

		with _patch_db("get_value", side_effect=get_value), mock.patch.object(cc, "summary_fields", lambda: ["name"]):
			ing._find_conversation(cc.WHATSAPP, CUSTOMER, business_number="WAN-00001", phone_id=BRANCH_ID)
			ing._find_conversation(cc.WHATSAPP, CUSTOMER)
		self.assertEqual(seen[0], {"channel_key": f"WhatsApp@{BRANCH_ID}:{CUSTOMER}"})
		self.assertEqual(seen[1], {"channel_key": f"WhatsApp:{CUSTOMER}"})


class ProcessWebhookTest(Base):
	def run_one(self, event, claims):
		persisted = []
		with mock.patch.object(frappe, "set_user", create=True), mock.patch(
			"jarz_pos.services.chat_settings.get_chat_settings", lambda *a, **k: SETTINGS
		), mock.patch.object(ing, "parse_webhook", lambda *a, **k: [event]), mock.patch.object(
			ing, "_site_tz", lambda: None
		), mock.patch.object(ing, "_after_commit", lambda *a, **k: None), mock.patch.object(
			ing, "_persist_message", lambda ev, *a: persisted.append(ev) or None
		), mock.patch.object(ing, "_staff_assistant_claims", claims), _patch_db("savepoint"), _patch_db(
			"commit"
		), _patch_db("get_value", return_value="WAN-00001"):
			ing.process_webhook({})
		return persisted

	def event(self, pnid):
		return ing._event(
			channel=cc.WHATSAPP, external_id=CUSTOMER, external_message_id="wamid.1", body="hi",
			timestamp=1760608800, wa_phone_id=pnid,
		)

	def test_assistant_is_asked_only_for_the_main_number(self):
		claims = mock.Mock(return_value=False)
		self.run_one(self.event(MAIN_ID), claims)
		claims.assert_called_once()
		claims = mock.Mock(return_value=True)  # would swallow the message if it were asked
		persisted = self.run_one(self.event(BRANCH_ID), claims)
		claims.assert_not_called()
		self.assertEqual(len(persisted), 1)
		self.assertEqual(persisted[0]["business_number"], "WAN-00001")


class SendTest(Base):
	def conv(self, number=None):
		return frappe._dict(channel="WhatsApp", external_id=CUSTOMER, business_number=number) if hasattr(frappe, "_dict") else SimpleNamespace(
			channel="WhatsApp", external_id=CUSTOMER, business_number=number, get=lambda k, d=None: number if k == "business_number" else d
		)

	def send(self, number, own_token=""):
		doc = SimpleNamespace(get_password=lambda *a, **k: own_token)
		calls = []
		with mock.patch.object(wa, "get_number", lambda n: ROWS.get(n)), mock.patch.object(
			frappe, "get_doc", lambda *a, **k: doc
		), mock.patch.object(meta, "_request", lambda method, path, token, **kw: calls.append((path, token)) or {"messages": [{"id": "wamid.X"}]}):
			chat_send._call_meta(self.conv(number), chat_send.ROUTE_WA, None, "hello")
		return calls[0]

	def test_main_conversation_sends_from_the_main_number(self):
		self.assertEqual(self.send(None), (f"{MAIN_ID}/messages", "main-token"))

	def test_branch_conversation_uses_its_number_and_falls_back_to_the_main_token(self):
		self.assertEqual(self.send("WAN-00001"), (f"{BRANCH_ID}/messages", "main-token"))

	def test_branch_number_own_token_wins(self):
		self.assertEqual(self.send("WAN-00001", own_token="branch-token"), (f"{BRANCH_ID}/messages", "branch-token"))

	def test_disabled_number_refuses(self):
		rows = {"WAN-00001": {**ROWS["WAN-00001"], "enabled": 0}}
		with mock.patch.object(wa, "get_number", lambda n: rows.get(n)):
			with self.assertRaises(meta.MetaApiError) as ctx:
				wa.wa_account_for_conversation(self.conv("WAN-00001"))
			self.assertEqual(ctx.exception.code, "number_disabled")
			with mock.patch.object(frappe, "throw", side_effect=RuntimeError("refused"), create=True):
				with self.assertRaises(RuntimeError):
					wa.assert_conversation_sendable(self.conv("WAN-00001"))

	def test_kill_switch_still_applies_to_a_branch_number(self):
		off = {**SETTINGS, "enabled": False}
		with mock.patch.object(meta, "get_chat_settings", lambda *a, **k: off), mock.patch.object(
			wa, "get_number", lambda n: ROWS.get(n)
		), mock.patch.object(frappe, "get_doc", lambda *a, **k: SimpleNamespace(get_password=lambda *a, **k: "")):
			with self.assertRaises(meta.MetaApiError) as ctx:
				meta.wa_send_text(CUSTOMER, "hi", phone_id=BRANCH_ID, token="t")
		self.assertEqual(ctx.exception.code, "chat_disabled")

	def test_branch_profile_overrides_the_default_branch(self):
		self.assertEqual(wa.conversation_pos_profile({"business_pos_profile": "Dokki"}, SETTINGS), "Dokki")
		self.assertEqual(wa.conversation_pos_profile({}, SETTINGS), "Main Branch")


class ApiTest(Base):
	def list_filters(self, number):
		captured = {}

		def get_all(doctype, **kw):
			if doctype != cc.CONVERSATION:
				return getattr(self, "number_rows", [])
			captured.update(kw)
			return []

		with mock.patch.object(chat_api, "_gate", lambda *a, **k: None), mock.patch.object(
			chat_api.frappe, "get_all", get_all
		), mock.patch.object(cc, "has_business_columns", lambda: True), mock.patch.object(
			cc, "summary_fields", lambda: ["name"]
		), mock.patch.object(cc, "pending_draft_conversations", lambda *_: set()), mock.patch.object(
			chat_api, "_category_counts", lambda: {}
		), mock.patch.object(cc, "now", lambda: datetime.datetime(2026, 12, 4)), mock.patch(
			"jarz_pos.services.chat_notes.open_note_counts", lambda *_: {}
		), _patch_db("count", return_value=0):
			chat_api.get_conversations(status="all", business_number=number)
		return captured["filters"]

	def test_filter_main_name_and_all(self):
		self.assertIn([cc.CONVERSATION, "business_number", "is", "not set"], self.list_filters("main"))
		self.assertIn([cc.CONVERSATION, "business_number", "=", "WAN-00001"], self.list_filters("WAN-00001"))
		for f in (self.list_filters(None), self.list_filters("")):
			self.assertFalse([x for x in f if x[1] == "business_number"])

	def test_summary_keys_for_list_get_and_realtime(self):
		with mock.patch.object(wa, "get_number", lambda n: ROWS.get(n)):
			row = {"name": "CHAT-1", "channel": "WhatsApp", "business_number": "WAN-00001", "business_pos_profile": "Dokki"}
			for build in (
				lambda r: cc.serialize_summary(frappe._dict(r) if hasattr(frappe, "_dict") else SimpleNamespace(get=r.get), False, None, 0),
			):
				out = build(row)
				self.assertEqual(out["business_number"], "WAN-00001")
				self.assertEqual(out["business_number_label"], "Dokki branch")
				self.assertEqual(out["business_branch"], "Dokki")
			main = cc.business_summary(None)
			self.assertEqual(main, {"business_number": None, "business_number_label": None, "business_branch": None})
			# load_summary (get_conversation + every realtime publish) shares serialize_summary.
			with _patch_db("get_value", return_value=frappe._dict(row) if hasattr(frappe, "_dict") else None), mock.patch.object(
				cc, "serialize_summary", wraps=cc.serialize_summary
			) as ser, mock.patch.object(cc, "summary_fields", lambda: list(row)), mock.patch.object(
				cc, "pending_draft_conversations", lambda *_: set()
			), mock.patch("jarz_pos.services.chat_notes.open_note_counts", lambda *_: {}):
				summary = cc.load_summary("CHAT-1")
			ser.assert_called_once()
			self.assertEqual(summary["business_number_label"], "Dokki branch")
			sent = []
			with mock.patch.object(cc, "chat_recipients", lambda: ["a@x"]), mock.patch.object(
				wa, "can_see_number", lambda *a, **k: True
			), mock.patch.object(
				frappe, "publish_realtime", lambda event, body, **kw: sent.append(body), create=True
			):
				cc.publish_chat_update("CHAT-1", "status", summary=summary)
			self.assertEqual(sent[0]["summary"]["business_branch"], "Dokki")

	def test_get_business_numbers_main_first(self):
		rows = [frappe._dict(ROWS["WAN-00001"])] if hasattr(frappe, "_dict") else [SimpleNamespace(**ROWS["WAN-00001"])]
		with mock.patch.object(chat_api, "_gate", lambda *a, **k: None), mock.patch.object(
			wa.frappe, "get_all", lambda *a, **k: rows
		):
			out = chat_api.get_business_numbers()
		self.assertEqual(out[0], {"name": "main", "label": "Main number", "display_phone_number": None, "pos_profile": "Main Branch", "is_main": True, "enabled": True})
		self.assertEqual(out[1]["name"], "WAN-00001")
		self.assertFalse(out[1]["is_main"])
		self.assertTrue(out[1]["enabled"])
		self.assertEqual(out[1]["pos_profile"], "Dokki")

	def test_history_request_goes_through_the_number(self):
		calls = []
		with mock.patch.object(wa, "get_number", lambda n: ROWS.get(n)), mock.patch.object(
			frappe, "get_doc", lambda *a, **k: SimpleNamespace(get_password=lambda *a, **k: "")
		), mock.patch.object(
			meta, "wa_request_app_sync", lambda sync, phone_id=None, token=None: calls.append((sync, phone_id, token)) or {"request_id": "r"}
		), mock.patch.object(chat_history, "_stamp_number", lambda *a: None):
			out = chat_history.request_whatsapp_history("WAN-00001")
		self.assertEqual(calls, [("smb_app_state_sync", BRANCH_ID, "main-token"), ("history", BRANCH_ID, "main-token")])
		self.assertTrue(out["history"]["ok"])


class AccessTest(Base):
	"""Branch-number chats are managers' monitoring logs."""

	USERS = {
		"mod@x": ["Moderator"],
		"lm@x": ["JARZ line manager"],
		"mgr@x": ["JARZ Manager"],
		"sys@x": ["System Manager"],
		"Administrator": ["Administrator"],
	}
	NUMBERS = {
		"WAN-00001": {**ROWS["WAN-00001"]},
		"WAN-00002": {**ROWS["WAN-00001"], "name": "WAN-00002", "label": "Zamalek", "pos_profile": "Zamalek"},
		"WAN-00003": {**ROWS["WAN-00001"], "name": "WAN-00003", "label": "No branch", "pos_profile": None},
	}

	def setUp(self):
		super().setUp()
		rows = self.number_rows = [SimpleNamespace(name=n, pos_profile=r["pos_profile"]) for n, r in self.NUMBERS.items()]
		patches = [
			mock.patch.object(frappe, "get_roles", lambda user=None: self.USERS.get(user or self.user, [])),
			mock.patch.object(wa, "get_number", lambda n: self.NUMBERS.get(n)),
			mock.patch.object(wa.frappe, "get_all", lambda *a, **k: rows),
			mock.patch("jarz_pos.utils.access_control.get_user_pos_profiles", lambda user=None: ["Dokki"]),
			mock.patch.object(cc, "has_business_columns", lambda: True),
		]
		if not hasattr(frappe, "PermissionError"):  # pragma: no cover - stub frappe
			frappe.PermissionError = type("PermissionError", (Exception,), {})
		if not callable(getattr(frappe, "throw", None)) or "stub" in repr(getattr(frappe, "throw", "")):
			pass
		for p in patches:
			p.start()
			self.addCleanup(p.stop)
		self.user = "mod@x"

	def test_hidden_numbers_per_tier(self):
		self.assertEqual(wa.hidden_numbers("mod@x"), ["WAN-00001", "WAN-00002", "WAN-00003"])
		self.assertEqual(wa.hidden_numbers("lm@x"), ["WAN-00002", "WAN-00003"])  # only Dokki's own number
		for manager in ("mgr@x", "sys@x", "Administrator"):
			self.assertEqual(wa.hidden_numbers(manager), [])

	def test_moderator_cannot_open_a_branch_conversation_but_can_open_main(self):
		row = {"name": "CHAT-1", "business_number": "WAN-00001"}
		with mock.patch.object(frappe, "session", SimpleNamespace(user="mod@x")):
			with self.assertRaises(frappe.PermissionError):
				wa.assert_can_access(row)
			wa.assert_can_access({"name": "CHAT-2", "business_number": None})
			with _patch_db("get_value", return_value="WAN-00001"), self.assertRaises(frappe.PermissionError):
				wa.assert_can_access("CHAT-1")

	def test_line_manager_sees_only_their_branch(self):
		with mock.patch.object(frappe, "session", SimpleNamespace(user="lm@x")):
			wa.assert_can_access({"business_number": "WAN-00001"})
			for hidden in ("WAN-00002", "WAN-00003"):
				with self.assertRaises(frappe.PermissionError):
					wa.assert_can_access({"business_number": hidden})

	def test_manager_sees_everything(self):
		for user in ("mgr@x", "sys@x", "Administrator"):
			with mock.patch.object(frappe, "session", SimpleNamespace(user=user)):
				for n in self.NUMBERS:
					wa.assert_can_access({"business_number": n})

	def test_list_is_filtered_in_sql_by_tier(self):
		def filters_for(user):
			with mock.patch.object(frappe, "session", SimpleNamespace(user=user)):
				return ApiTest.list_filters(self, None)

		hidden_filter = lambda f: [x for x in f if x[1] == "business_number" and x[2] == "not in"]
		self.assertEqual(hidden_filter(filters_for("mod@x"))[0][3], ["WAN-00001", "WAN-00002", "WAN-00003"])
		self.assertEqual(hidden_filter(filters_for("lm@x"))[0][3], ["WAN-00002", "WAN-00003"])
		self.assertEqual(hidden_filter(filters_for("mgr@x")), [])

	def test_business_numbers_list_by_tier(self):
		rows = [SimpleNamespace(**{k: v for k, v in r.items() if k != "phone_number_id"}) for r in self.NUMBERS.values()]
		out = {}
		for user in ("mod@x", "lm@x", "mgr@x"):
			with mock.patch.object(frappe, "session", SimpleNamespace(user=user)), mock.patch.object(
				chat_api, "_gate", lambda *a, **k: None
			), mock.patch.object(wa, "list_numbers", lambda: [{"name": "main"}, *[{"name": r.name} for r in rows]]):
				out[user] = [r["name"] for r in chat_api.get_business_numbers()]
		self.assertEqual(out["mod@x"], ["main"])
		self.assertEqual(out["lm@x"], ["main", "WAN-00001"])
		self.assertEqual(out["mgr@x"], ["main", "WAN-00001", "WAN-00002", "WAN-00003"])

	def test_realtime_audience_is_tier_filtered(self):
		users = ["mod@x", "lm@x", "mgr@x"]
		self.assertEqual(wa.filter_recipients(users, None), users)
		self.assertEqual(wa.filter_recipients(users, "WAN-00001"), ["lm@x", "mgr@x"])
		self.assertEqual(wa.filter_recipients(users, "WAN-00002"), ["mgr@x"])

	def test_publish_sends_a_branch_summary_only_to_the_tier(self):
		sent = []
		summary = {"name": "CHAT-1", "business_number": "WAN-00002"}
		with mock.patch.object(cc, "chat_recipients", lambda: ["mod@x", "lm@x", "mgr@x"]), mock.patch.object(
			frappe, "publish_realtime", lambda event, body, user=None, **kw: sent.append(user), create=True
		):
			cc.publish_chat_update("CHAT-1", "message", summary=summary)
		self.assertEqual(sent, ["mgr@x"])

	def test_branch_chats_raise_no_push_or_draft(self):
		src = open(ing.__file__, encoding="utf-8").read()
		self.assertIn("and not stop and not number", src)
		self.assertIn('inbound and mtype != "reaction" and not stop and not number', src)


class ReviewFixesTest(AccessTest):
	"""Second-round fixes: Desk/REST permission hooks, fail-closed, main-only figures, tokens."""

	def test_permission_hooks_are_registered_for_all_four_doctypes(self):
		src = open(chat_api.__file__.replace("api/chat.py", "hooks.py").replace("api\\chat.py", "hooks.py"), encoding="utf-8").read()
		for doctype in ("Jarz Chat Conversation", "Jarz Chat Message", "Jarz Chat Draft", "Jarz Chat Note"):
			self.assertEqual(src.count(f'"{doctype}": "jarz_pos.permissions.chat.'), 2, doctype)

	def test_query_conditions_by_tier(self):
		from jarz_pos.permissions import chat as perm

		with _patch_db("escape", side_effect=lambda v: f"'{v}'"):
			mod = perm.conversation_conditions("mod@x")
			self.assertIn("not in ('WAN-00001', 'WAN-00002', 'WAN-00003')", mod)
			self.assertIn("business_number", mod)
			msg = perm.message_conditions("lm@x")
			self.assertIn("select name from `tabJarz Chat Conversation`", msg)
			self.assertIn("'WAN-00002'", msg)
			self.assertNotIn("'WAN-00001'", msg)
			for user in ("mgr@x", "sys@x", "Administrator"):
				self.assertEqual(perm.conversation_conditions(user), "")
				self.assertEqual(perm.note_conditions(user), "")

	def test_query_conditions_fail_closed(self):
		from jarz_pos.permissions import chat as perm

		with mock.patch.object(wa, "hidden_numbers", side_effect=RuntimeError("db down")):
			self.assertEqual(perm.draft_conditions("mod@x"), "1 = 0")
			with mock.patch.object(wa, "can_see_number", side_effect=RuntimeError("x")):
				self.assertFalse(perm.conversation_has_permission({"business_number": "WAN-00001"}, "read", "mod@x"))

	def test_has_permission_hooks(self):
		from jarz_pos.permissions import chat as perm

		self.assertFalse(perm.conversation_has_permission({"business_number": "WAN-00001"}, "read", "mod@x"))
		self.assertTrue(perm.conversation_has_permission({"business_number": None}, "read", "mod@x"))
		self.assertTrue(perm.conversation_has_permission({"business_number": "WAN-00001"}, "read", "lm@x"))
		self.assertTrue(perm.conversation_has_permission({"business_number": "WAN-00001"}, "read", "mgr@x"))
		with _patch_db("get_value", return_value="WAN-00002"):  # the message's conversation is on Zamalek
			self.assertFalse(perm.child_has_permission({"conversation": "CHAT-9"}, "read", "lm@x"))
			self.assertTrue(perm.child_has_permission({"conversation": "CHAT-9"}, "read", "mgr@x"))
			self.assertFalse(perm.child_has_permission({"conversation": "CHAT-9"}, "read", "mod@x"))

	def test_hidden_numbers_fails_closed(self):
		with mock.patch.object(wa.frappe, "get_all", side_effect=RuntimeError("db down")):
			with self.assertRaises(RuntimeError):
				wa.hidden_numbers("mod@x")
			self.assertEqual(wa.hidden_numbers("mgr@x"), [])  # managers never need the table

	def test_fact_overrides_filters_hidden_chats(self):
		captured = {}

		def get_all(doctype, **kw):
			if doctype == cc.DRAFT:
				captured["filters"] = kw["filters"]
			return []

		def count(doctype, filters=None, **kw):
			captured["count_filters"] = filters
			return 0

		fa = types.SimpleNamespace(approved_indexes=lambda names: {}, can_approve=lambda: False)
		with mock.patch.object(frappe, "session", SimpleNamespace(user="mod@x")), mock.patch.object(
			chat_api, "_gate", lambda *a, **k: None
		), mock.patch.object(chat_api.frappe, "get_all", get_all), mock.patch.object(
			wa, "hidden_conversation_names", lambda user=None: ["CHAT-7"]
		), mock.patch.dict(sys.modules, {"jarz_pos.services.chat_fact_approval": fa}), _patch_db(
			"count", side_effect=count
		), mock.patch.object(cc, "now", lambda: datetime.datetime(2026, 12, 4)):
			chat_api.get_fact_overrides()
		self.assertIn([cc.DRAFT, "conversation", "not in", ["CHAT-7"]], captured["filters"])
		self.assertIn([cc.DRAFT, "conversation", "not in", ["CHAT-7"]], captured["count_filters"])

	def test_main_inbox_figures_count_main_chats_only_for_everyone(self):
		for user in ("mgr@x", "mod@x"):
			with mock.patch.object(frappe, "session", SimpleNamespace(user=user)):
				self.assertEqual(
					chat_api._visible_filters({"status": "Open"}),
					{"status": "Open", "business_number": ["is", "not set"]},
				)
				self.assertIn("business_number is null", chat_api._hidden_clause({}))

	def test_top_level_metrics_exclude_every_branch_chat(self):
		queries = []

		def sql(query, params=None, **kw):
			queries.append(query)
			return []

		with _patch_db("sql", side_effect=sql), mock.patch.object(
			chat_metrics, "get_chat_settings", lambda *a, **k: SETTINGS, create=True
		), mock.patch("jarz_pos.services.chat_settings.get_chat_settings", lambda *a, **k: SETTINGS), mock.patch.object(
			chat_metrics, "_by_number", lambda params: []
		):
			chat_metrics.get_metrics("2026-12-01", "2026-12-04", hidden=[])
		message_queries = [q for q in queries if "tabJarz Chat Message" in q or "tabJarz Chat Draft" in q]
		self.assertTrue(message_queries)
		for q in message_queries:
			self.assertIn("business_number is not null", q)
		open_q = [q for q in queries if "from `tabJarz Chat Conversation`" in q and "waiting_since" in q]
		self.assertIn("business_number is null", open_q[0])

	def test_get_conversation_sends_no_read_receipt_for_a_branch_chat(self):
		enqueued = []
		msgs = [SimpleNamespace(direction="Inbound", external_message_id="wamid.1")]

		def run(number):
			conv = SimpleNamespace(
				name="CHAT-1", unread_count=2, channel="WhatsApp", customer=None, business_number=number,
				get=lambda k, d=None: number if k == "business_number" else d,
			)
			ms = types.SimpleNamespace(can_send_media=lambda c: False, reaction_choices=lambda c: [])
			fa = types.SimpleNamespace(can_approve=lambda: False)
			with mock.patch.object(chat_api, "_gate", lambda *a, **k: None), mock.patch.object(
				chat_api, "_conversation_or_throw", lambda n: conv
			), mock.patch.object(chat_api.frappe, "get_all", lambda *a, **k: msgs), mock.patch.object(
				cc, "message_fields", lambda: ["name"]
			), mock.patch.object(cc, "publish_chat_update", lambda *a, **k: None), mock.patch.object(
				cc, "load_summary", lambda n: {}
			), mock.patch.object(cc, "serialize_message", lambda r, c=None: {}), mock.patch.object(
				cc, "pending_draft", lambda n: None
			), mock.patch.object(cc, "customer_card", lambda c: None), mock.patch.object(
				chat_api, "_customer_suggestion", lambda c: None
			), mock.patch.object(chat_api.chat_notes, "list_notes", lambda n: []), mock.patch.dict(
				sys.modules,
				{"jarz_pos.services.chat_media_send": ms, "jarz_pos.services.chat_fact_approval": fa},
			), _patch_db("set_value"), mock.patch.object(
				chat_api.frappe, "enqueue", lambda *a, **k: enqueued.append((a, k)), create=True
			):
				chat_api.get_conversation("CHAT-1")

		run("WAN-00001")
		self.assertEqual(enqueued, [])  # monitoring only: no blue ticks
		run(None)
		self.assertEqual(len(enqueued), 1)
		self.assertEqual(enqueued[0][0][0], "jarz_pos.services.chat_meta_client.wa_mark_read")

	def test_inbound_media_uses_the_branch_number_token(self):
		from jarz_pos.services import chat_ingest as ing_

		with _patch_db("get_value", return_value=None), mock.patch.object(cc, "has_business_columns", lambda: True):
			self.assertIsNone(ing_._media_token("CHAT-1"))
		with _patch_db("get_value", return_value="WAN-00001"), mock.patch.object(
			wa, "number_token", lambda n: "branch-token"
		):
			self.assertEqual(ing_._media_token("CHAT-1"), "branch-token")

	def test_profile_falls_back_to_the_numbers_current_branch(self):
		self.assertEqual(wa.conversation_pos_profile({"business_number": "WAN-00001"}, SETTINGS), "Dokki")
		self.assertEqual(wa.conversation_pos_profile({"business_number": "WAN-00003"}, SETTINGS), "Main Branch")
		self.assertEqual(
			wa.conversation_pos_profile({"business_number": "WAN-00001", "business_pos_profile": "Old"}, SETTINGS), "Old"
		)

	def test_new_numbers_are_registered_and_committed_before_any_event_savepoint(self):
		order = []
		event = ing._event(
			channel=cc.WHATSAPP, external_id=CUSTOMER, external_message_id="wamid.1", body="hi",
			timestamp=1760608800, wa_phone_id=BRANCH_ID,
		)

		def resolve(pid, display=None, create=True):
			order.append("resolve")
			return "WAN-00001"

		with mock.patch.object(frappe, "set_user", create=True), mock.patch(
			"jarz_pos.services.chat_settings.get_chat_settings", lambda *a, **k: SETTINGS
		), mock.patch.object(ing, "parse_webhook", lambda *a, **k: [event]), mock.patch.object(
			ing, "_site_tz", lambda: None
		), mock.patch.object(ing, "_after_commit", lambda *a, **k: None), mock.patch.object(
			ing, "_persist_message", lambda *a: None
		), mock.patch.object(ing, "_staff_assistant_claims", lambda e: False), mock.patch.object(
			wa, "resolve_number", resolve
		), _patch_db("savepoint", side_effect=lambda n: order.append("savepoint")), _patch_db(
			"commit", side_effect=lambda: order.append("commit")
		):
			ing.process_webhook({})
		self.assertEqual(order[:3], ["resolve", "commit", "savepoint"])


class ActivateTest(Base):
	def activate(self, subscribe, history=None, row=None):
		row = row if row is not None else frappe._dict(name="WAN-00001", phone_number_id=BRANCH_ID, waba_id="W1", display_phone_number="") if hasattr(frappe, "_dict") else SimpleNamespace(name="WAN-00001", phone_number_id=BRANCH_ID, waba_id="W1", display_phone_number="")
		history = history or {"smb_app_state_sync": {"ok": True}, "history": {"ok": True}}
		with _patch_db("get_value", return_value=row), _patch_db("set_value") as set_value, mock.patch.object(
			wa, "number_token", lambda n: "tok"
		), mock.patch.object(meta, "wa_subscribe_app", subscribe), mock.patch.object(
			meta, "wa_phone_info", lambda pid, token=None: {"display_phone_number": "+20 100", "verified_name": "Jarz", "is_on_biz_app": True, "platform_type": "CLOUD_API"}
		), mock.patch.object(chat_history, "request_whatsapp_history", lambda n: history):
			return wa.activate_number("WAN-00001"), set_value

	def test_happy_path(self):
		sub = mock.Mock(return_value={"success": True})
		out, set_value = self.activate(sub)
		sub.assert_called_once_with("W1", "tok")
		self.assertTrue(out["subscribed"])
		self.assertTrue(out["history_requested"])
		self.assertEqual(out["phone"]["display_phone_number"], "+20 100")
		self.assertEqual(out["errors"], [])
		set_value.assert_called()  # stored the empty display number

	def test_already_subscribed_is_success(self):
		out, _ = self.activate(mock.Mock(side_effect=meta.MetaApiError("App is already subscribed", 100)))
		self.assertTrue(out["subscribed"])
		self.assertEqual(out["errors"], [])

	def test_partial_failures_are_collected_not_raised(self):
		history = {"smb_app_state_sync": {"ok": False, "error": "too late"}, "history": {"ok": False, "error": "too late"}}
		out, _ = self.activate(mock.Mock(side_effect=meta.MetaApiError("no permission", 200)), history)
		self.assertFalse(out["subscribed"])
		self.assertFalse(out["history_requested"])
		self.assertEqual(len(out["errors"]), 3)

	def test_missing_waba_is_reported(self):
		row = SimpleNamespace(name="WAN-00001", phone_number_id=BRANCH_ID, waba_id="", display_phone_number="x")
		sub = mock.Mock()
		out, _ = self.activate(sub, row=row)
		sub.assert_not_called()
		self.assertTrue(any("WABA" in e for e in out["errors"]))


class MetricsTest(unittest.TestCase):
	def test_by_number_rows(self):
		t = datetime.datetime(2026, 12, 4, 10, 0)
		msgs = [
			{"conversation": "c1", "direction": "Inbound", "message_type": "text", "timestamp": t, "number": "WAN-1"},
			{"conversation": "c1", "direction": "Outbound", "message_type": "text", "timestamp": t + datetime.timedelta(minutes=4), "number": "WAN-1"},
		]
		counts = [
			{"number": "WAN-1", "conversations": 1, "inbound": 1, "outbound_app": 0, "outbound_phone": 1},
			{"number": "main", "conversations": 2, "inbound": 3, "outbound_app": 2, "outbound_phone": 0},
		]
		out = chat_metrics.by_number_rows(counts, msgs, [{"number": "WAN-1", "unanswered": 1}], {"WAN-1": "Dokki"})
		self.assertEqual([r["business_number"] for r in out], ["main", "WAN-1"])
		self.assertEqual(out[1]["label"], "Dokki")
		self.assertEqual(out[1]["outbound_phone"], 1)
		self.assertEqual(out[1]["unanswered"], 1)
		self.assertEqual(out[1]["median_first_response_minutes"], 4.0)
		self.assertIsNone(out[0]["median_first_response_minutes"])


if __name__ == "__main__":  # pragma: no cover
	unittest.main()
