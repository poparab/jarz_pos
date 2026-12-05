"""Notification history: recorder, API and retention (needs a site)."""

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from jarz_pos.api import notification_history as api
from jarz_pos.services import notification_history as svc

A = "nh-test-a@example.com"
B = "nh-test-b@example.com"


def _row(user, key=None, app="pos", sent_at=None, is_read=0, ntype="t", title="T", body="B"):
	doc = frappe.get_doc(
		{
			"doctype": "Jarz Notification",
			"user": user,
			"app": app,
			"notification_type": ntype,
			"title": title,
			"body": body,
			"data": json.dumps({"type": ntype}),
			"notification_key": key or uuid.uuid4().hex[:10],
			"is_read": is_read,
			"sent_at": sent_at or now_datetime(),
		}
	)
	doc.insert(ignore_permissions=True, ignore_links=True)
	return doc.name


def _device(user, token, app=""):
	frappe.get_doc(
		{"doctype": "Jarz Mobile Device", "user": user, "token": token, "platform": "Android", "app": app, "enabled": 1}
	).insert(ignore_permissions=True, ignore_links=True)


class _AsUser:
	def __init__(self, user):
		self.user = user

	def __enter__(self):
		self.prev = frappe.session.user
		frappe.session.user = self.user

	def __exit__(self, *a):
		frappe.session.user = self.prev


class TestNotificationHistory(IntegrationTestCase):
	def setUp(self):
		frappe.db.delete("Jarz Notification", {"user": ["in", [A, B]]})
		self._prev_flag = frappe.flags.get("record_notification_history")
		frappe.flags.record_notification_history = True

	def tearDown(self):
		frappe.flags.record_notification_history = self._prev_flag
		frappe.db.rollback()

	# ---- recorder ----
	def test_fcm_maps_token_to_user_and_app(self):
		tok = "tok-" + uuid.uuid4().hex
		_device(A, tok, app="studio")
		n = svc.record_fcm_send([tok], {"type": "ofd_negative_stock", "title": "Hi", "body": "Line1\nLine2", "invoice_id": "ACC-SINV-1"})
		self.assertEqual(n, 1)
		row = frappe.get_all("Jarz Notification", filters={"user": A}, fields=["*"])[0]
		self.assertEqual(row.app, "studio")
		self.assertEqual(row.notification_type, "ofd_negative_stock")
		self.assertEqual(row.body, "Line1\nLine2")
		self.assertEqual(row.reference_doctype, "Sales Invoice")
		self.assertEqual(row.reference_name, "ACC-SINV-1")
		self.assertEqual(row.notification_key, "ofd_negative_stock:ACC-SINV-1")
		self.assertFalse(row.is_read)

	def test_notification_id_wins_and_fallback_hash(self):
		self.assertEqual(svc.build_key({"notification_id": "N1", "type": "x"}, "t", "b"), "N1")
		k = svc.build_key({"type": "x"}, "t", "b")
		self.assertEqual(len(k), 16)

	def test_fcm_and_vapid_dedupe_to_one_row(self):
		tok = "tok-" + uuid.uuid4().hex
		ep = "https://push.example/" + uuid.uuid4().hex
		_device(A, tok, app="pos")
		frappe.get_doc(
			{"doctype": "Jarz Web Push Subscription", "user": A, "endpoint": ep, "subscription_json": json.dumps({"endpoint": ep, "keys": {"p256dh": "x", "auth": "y"}}), "enabled": 1}
		).insert(ignore_permissions=True, ignore_links=True)
		data = {"type": "x", "notification_id": "dup-" + uuid.uuid4().hex, "title": "T", "body": "B"}
		svc.record_fcm_send([tok], data)
		svc.record_vapid_send([json.dumps({"endpoint": ep})], data)
		self.assertEqual(frappe.db.count("Jarz Notification", {"user": A}), 1)

	def test_vapid_records_as_pos(self):
		ep = "https://push.example/" + uuid.uuid4().hex
		frappe.get_doc(
			{"doctype": "Jarz Web Push Subscription", "user": B, "endpoint": ep, "subscription_json": json.dumps({"endpoint": ep, "keys": {"p256dh": "x", "auth": "y"}}), "enabled": 1}
		).insert(ignore_permissions=True, ignore_links=True)
		svc.record_vapid_send([json.dumps({"endpoint": ep})], {"type": "x", "notification_id": uuid.uuid4().hex})
		self.assertEqual(frappe.get_all("Jarz Notification", filters={"user": B}, pluck="app"), ["pos"])

	def test_never_raises(self):
		with patch.object(svc.frappe, "get_all", side_effect=RuntimeError("db down")):
			self.assertEqual(svc.record_fcm_send(["t"], {"type": "x"}), 0)
			self.assertEqual(svc.record_vapid_send(['{"endpoint": "e"}'], {"type": "x"}), 0)

	def test_skipped_in_tests_unless_flag(self):
		tok = "tok-" + uuid.uuid4().hex
		_device(A, tok)
		frappe.flags.record_notification_history = False
		prev = frappe.flags.in_test
		frappe.flags.in_test = True
		try:
			self.assertEqual(svc.record_fcm_send([tok], {"type": "x", "notification_id": "skip1"}), 0)
		finally:
			frappe.flags.in_test = prev
		self.assertEqual(frappe.db.count("Jarz Notification", {"user": A}), 0)

	def test_sender_wrappers_never_raise(self):
		from jarz_pos.api import notifications

		with patch.object(notifications, "_send_fcm_notifications_impl", return_value={"ok": True}), patch(
			"jarz_pos.services.notification_history.record_fcm_send", side_effect=RuntimeError("boom")
		):
			self.assertEqual(notifications._send_fcm_notifications(["t"], {"type": "x"}), {"ok": True})
		with patch.object(notifications, "_send_vapid_notifications_impl", return_value={"ok": True}), patch(
			"jarz_pos.services.notification_history.record_vapid_send", side_effect=RuntimeError("boom")
		):
			self.assertEqual(notifications._send_vapid_notifications(["s"], {"type": "x"}), {"ok": True})

	# ---- API ----
	def test_push_to_staff_and_pos_phones_is_a_pos_row(self):
		staff_tok, pos_tok = "tok-" + uuid.uuid4().hex, "tok-" + uuid.uuid4().hex
		_device(A, pos_tok, app="pos")
		_device(A, staff_tok, app="staff")  # modified later: listed first
		svc.record_fcm_send([staff_tok, pos_tok], {"type": "x", "title": "T", "body": "B"})
		self.assertEqual(frappe.get_all("Jarz Notification", filters={"user": A}, pluck="app"), ["pos"])

	def test_own_rows_only_and_staff_excluded(self):
		mine = _row(A)
		legacy = _row(A, app="")
		_row(A, app="staff")
		_row(A, app="studio")
		_row(B)
		with _AsUser(A):
			res = api.get_notifications()
		self.assertEqual(sorted(i["name"] for i in res["items"]), sorted([mine, legacy]))
		self.assertEqual(res["unread_count"], 2)
		frappe.db.delete("Jarz Notification", {"name": legacy})
		with _AsUser(A):
			res = api.get_notifications()
		self.assertEqual([i["name"] for i in res["items"]], [mine])
		self.assertEqual(res["unread_count"], 1)
		self.assertFalse(res["has_more"])
		item = res["items"][0]
		for k in ("name", "cursor", "type", "title", "body", "sent_at", "is_read", "reference_doctype", "reference_name", "data"):
			self.assertIn(k, item)

	def test_guest_refused(self):
		with _AsUser("Guest"), self.assertRaises(frappe.PermissionError):
			api.get_notifications()

	def test_cursor_paging_newest_first(self):
		base = now_datetime()
		names = [_row(A, sent_at=base - timedelta(minutes=i)) for i in range(5)]
		with _AsUser(A):
			p1 = api.get_notifications(limit=2)
			self.assertEqual([i["name"] for i in p1["items"]], names[:2])
			self.assertTrue(p1["has_more"])
			p2 = api.get_notifications(limit=2, before=p1["items"][-1]["cursor"])
			self.assertEqual([i["name"] for i in p2["items"]], names[2:4])
			p3 = api.get_notifications(limit=2, before=p2["items"][-1]["cursor"])
			self.assertEqual([i["name"] for i in p3["items"]], names[4:])
			self.assertFalse(p3["has_more"])

	def test_unread_only_and_counts(self):
		_row(A, is_read=1)
		u = _row(A)
		with _AsUser(A):
			res = api.get_notifications(unread_only=1)
			self.assertEqual([i["name"] for i in res["items"]], [u])
			self.assertEqual(api.get_unread_count(), {"unread_count": 1})

	def test_mark_read_only_touches_own_rows(self):
		mine = _row(A)
		theirs = _row(B)
		with _AsUser(A):
			res = api.mark_read(json.dumps([mine, theirs]))
		self.assertEqual(res, {"updated": 1, "unread_count": 0})
		self.assertEqual(frappe.db.get_value("Jarz Notification", theirs, "is_read"), 0)
		self.assertEqual(frappe.db.get_value("Jarz Notification", mine, "is_read"), 1)
		self.assertTrue(frappe.db.get_value("Jarz Notification", mine, "read_at"))

	def test_mark_all_read(self):
		_row(A)
		_row(A)
		theirs = _row(B)
		_row(A, app="staff")
		with _AsUser(A):
			res = api.mark_all_read()
		self.assertEqual(res["updated"], 2)
		self.assertEqual(res["unread_count"], 0)
		self.assertEqual(frappe.db.get_value("Jarz Notification", theirs, "is_read"), 0)

	# ---- retention ----
	def test_retention_cutoff(self):
		old = _row(A, sent_at=add_days(now_datetime(), -91))
		edge = _row(A, sent_at=add_days(now_datetime(), -89))
		new = _row(A)
		svc.purge_old_notifications()
		self.assertFalse(frappe.db.exists("Jarz Notification", old))
		self.assertTrue(frappe.db.exists("Jarz Notification", edge))
		self.assertTrue(frappe.db.exists("Jarz Notification", new))
