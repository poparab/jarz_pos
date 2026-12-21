"""Duplicate-move warning on direct transfers and handover confirms (site-less, mocked).

2026-12-04: 15 jars were moved twice, once by a direct transfer and once by confirming
a pending handover that already covered them. Only clients sending ``check_duplicates=1``
get the check; a hit returns ``needs_confirmation`` and posts nothing.
"""

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from jarz_pos.api import transfer as transfer_api
from jarz_pos.services import stock_handover as svc

DUP = {
	"reference": "HND-2026-00034",
	"doctype": "Jarz Stock Handover",
	"state": "pending",
	"created_at": "2026-12-04T10:00:00",
	"posting_date": None,
	"by": "a@x.com",
	"by_name": "A",
	"items": [{"item_code": "JAR-M", "item_name": "Blueberry Medium", "qty": 15.0}],
}


class TestSubmitTransferCheck(unittest.TestCase):
	def setUp(self):
		self.finder = MagicMock(return_value=[])
		self.build = MagicMock(return_value=SimpleNamespace(name="MAT-1"))
		for p in (
			patch.object(transfer_api, "_", lambda m: m),
			patch.object(transfer_api, "_ensure_transfer_access"),
			patch.object(transfer_api, "can_post_direct", return_value=True),
			patch.object(svc, "touches_branch", return_value=True),
			patch.object(svc, "factory_send_shortage", return_value=None),
			patch.object(svc, "find_possible_duplicates", self.finder),
			patch.object(transfer_api, "_claim_transfer", return_value=object()),
			patch.object(transfer_api, "_record_transfer_claim"),
			patch.object(transfer_api, "_build_material_transfer", self.build),
			patch.object(transfer_api, "_insert_and_submit_stock_entry"),
			patch.object(transfer_api.frappe, "db", MagicMock()),
			patch.object(transfer_api.frappe, "session", SimpleNamespace(user="m@x.com")),
		):
			p.start()
			self.addCleanup(p.stop)
		self.lines = [{"item_code": "JAR-M", "qty": 15}]

	def _go(self, **kw):
		return transfer_api.submit_transfer("Nasr - J", "Dokki - J", self.lines, direct=1, **kw)

	def test_absent_flag_unchanged(self):
		self.finder.return_value = [DUP]
		out = self._go()
		self.assertEqual(out["stock_entry"], "MAT-1")
		self.finder.assert_not_called()

	def test_overlap_needs_confirmation_and_posts_nothing(self):
		self.finder.return_value = [DUP]
		out = self._go(check_duplicates=1)
		self.assertEqual(out, {"ok": False, "needs_confirmation": True, "possible_duplicates": [DUP]})
		self.build.assert_not_called()
		transfer_api._claim_transfer.assert_not_called()

	def test_no_overlap_posts(self):
		out = self._go(check_duplicates=1)
		self.assertTrue(out["ok"])
		self.build.assert_called_once()
		self.assertEqual(self.finder.call_args.args[2], ["JAR-M"])

	def test_resubmit_with_zero_proceeds(self):
		self.finder.return_value = [DUP]
		out = self._go(check_duplicates=0)
		self.assertEqual(out["stock_entry"], "MAT-1")


class TestPendingPathCheck(unittest.TestCase):
	"""2026-12-21: ``check_duplicates=1`` is honoured on the normal (pending handover)
	path too, factory sends included, with the same reply shape as the direct path."""

	def setUp(self):
		self.finder = MagicMock(return_value=[])
		self.create = MagicMock(return_value="HND-NEW")
		self.claim = MagicMock(return_value=object())
		for p in (
			patch.object(transfer_api, "_", lambda m: m),
			patch.object(transfer_api, "cint", lambda v: int(float(v or 0))),
			patch.object(transfer_api, "_ensure_transfer_access"),
			patch.object(transfer_api, "can_post_direct", return_value=False),
			patch.object(svc, "touches_branch", return_value=True),
			patch.object(svc, "factory_send_shortage", return_value=None),
			patch.object(svc, "find_possible_duplicates", self.finder),
			patch.object(svc, "create_manager_handover", self.create),
			patch.object(transfer_api, "_claim_transfer", self.claim),
			patch.object(transfer_api, "_record_transfer_claim"),
			patch.object(transfer_api.frappe, "db", MagicMock()),
			patch.object(transfer_api.frappe, "session", SimpleNamespace(user="m@x.com")),
		):
			p.start()
			self.addCleanup(p.stop)
		self.lines = [{"item_code": "JAR-M", "qty": 15}]

	def _go(self, source="Finished Goods - J", **kw):
		return transfer_api.submit_transfer(source, "Dokki - J", self.lines, **kw)

	def test_absent_flag_is_unchanged_for_old_clients(self):
		self.finder.return_value = [DUP]
		out = self._go()
		self.assertEqual(out, {"ok": True, "stock_entry": None, "handover": "HND-NEW", "pending": True})
		self.finder.assert_not_called()

	def test_factory_send_with_overlap_needs_confirmation_and_creates_nothing(self):
		self.finder.return_value = [DUP]
		out = self._go(check_duplicates=1)
		self.assertEqual(out, {"ok": False, "needs_confirmation": True, "possible_duplicates": [DUP]})
		self.create.assert_not_called()
		self.claim.assert_not_called()

	def test_branch_to_branch_pending_send_is_checked_too(self):
		self.finder.return_value = [DUP]
		out = self._go(source="Nasr - J", check_duplicates=1)
		self.assertFalse(out["ok"])
		self.assertEqual(("Nasr - J", "Dokki - J", ["JAR-M"]), self.finder.call_args.args)
		self.create.assert_not_called()

	def test_no_overlap_creates_the_handover(self):
		out = self._go(check_duplicates=1)
		self.assertEqual("HND-NEW", out["handover"])
		self.create.assert_called_once()

	def test_resend_with_zero_goes_ahead(self):
		self.finder.return_value = [DUP]
		out = self._go(check_duplicates=0)
		self.assertTrue(out["ok"])
		self.create.assert_called_once()


class TestRespondCheck(unittest.TestCase):
	def setUp(self):
		self.doc = MagicMock()
		self.doc.status = svc.STATUS_PENDING
		self.doc.name = "HND-1"
		self.doc.kind = "Handover"
		self.doc.declared_side = svc.SIDE_FROM
		self.doc.from_warehouse, self.doc.to_warehouse = "Nasr - J", "Dokki - J"
		self.doc.declared_at = datetime(2026, 12, 4, 10, 0)
		self.doc.items = [SimpleNamespace(item_code="JAR-M")]
		self.doc.last_proposed_by = "other"
		self.doc.get.return_value = None
		actor = MagicMock(user="me", switched=False, sides=MagicMock())
		actor.can_act_for.return_value = True
		self.finder = MagicMock(return_value=[])
		self.confirm = MagicMock()
		for p in (
			patch.object(svc, "_", lambda m: m),
			patch.object(svc, "_build_actor", return_value=actor),
			patch.object(svc, "_lock_with_group", return_value=(self.doc, False)),
			patch.object(svc, "_is_dispatch", return_value=False),
			patch.object(svc, "_side_warehouse", return_value="Dokki - J"),
			patch.object(svc, "_refuse_other_side"),
			patch.object(svc, "_append_actor_log"),
			patch.object(svc, "_confirm", self.confirm),
			patch.object(svc, "_enqueue_push"),
			patch.object(svc, "_serialize_doc", return_value={}),
			patch.object(svc, "find_possible_duplicates", self.finder),
		):
			p.start()
			self.addCleanup(p.stop)

	def test_overlap_blocks_confirm_until_resent(self):
		se = {**DUP, "doctype": "Stock Entry", "state": "posted", "reference": "MAT-9"}
		self.finder.return_value = [se]
		out = svc.respond("HND-1", "confirm", check_duplicates=1)
		self.assertEqual(out, {"ok": False, "needs_confirmation": True, "possible_duplicates": [se]})
		self.confirm.assert_not_called()
		self.assertEqual(self.finder.call_args.kwargs["exclude_handovers"], ["HND-1"])
		out = svc.respond("HND-1", "confirm", check_duplicates=0)
		self.assertTrue(out["ok"])
		self.confirm.assert_called_once()

	def test_absent_flag_unchanged(self):
		self.finder.return_value = [DUP]
		self.assertTrue(svc.respond("HND-1", "confirm")["ok"])
		self.finder.assert_not_called()

	def test_window_is_12h_before_the_handover_was_sent(self):
		# 2026-12-06: a 3-day window flagged HND-2026-00040 against the 3 and 5 Dec
		# deliveries to the same branch; daily restocks must not warn.
		svc.respond("HND-1", "confirm", check_duplicates=1)
		self.assertEqual(self.finder.call_args.kwargs["since"], datetime(2026, 12, 3, 22, 0))


class TestFinder(unittest.TestCase):
	def test_merges_pending_and_posted_newest_first(self):
		pend = [{"name": "HND-1", "creation": datetime(2026, 12, 4, 10, 0), "declared_by": "a", "owner": "a"}]
		se = [
			{"name": "MAT-1", "creation": datetime(2026, 12, 4, 10, 4), "owner": "m", "posting_date": "2026-12-04",
			 "item_code": "JAR-M", "item_name": "Blue", "qty": 15},
			{"name": "MAT-2", "creation": datetime(2026, 12, 4, 9, 0), "owner": "m", "posting_date": "2026-12-04",
			 "item_code": "JAR-M", "item_name": "Blue", "qty": 3},
		]
		item = {"HND-1": [{"item_code": "JAR-M", "item_name": "Blue", "qty": 15}, {"item_code": "X", "qty": 1}]}
		db = MagicMock()
		db.sql.side_effect = [pend, se, []]
		with (
			patch.object(svc.frappe, "db", db),
			patch.object(svc, "_doctype_ready", return_value=True),
			patch.object(svc, "_has_intended_column", return_value=True),
			patch.object(svc, "_load_items", return_value=item),
			patch.object(svc, "_user_names", return_value={"m": "Manager"}),
			patch.object(svc, "_now", return_value=datetime(2026, 12, 4, 11, 0)),
		):
			out = svc.find_possible_duplicates("S", "T", ["JAR-M"], exclude_entries=["MAT-2"])
		self.assertEqual([d["reference"] for d in out], ["MAT-1", "HND-1"])
		self.assertEqual(out[0]["by_name"], "Manager")
		self.assertEqual(out[1]["state"], "pending")
		self.assertEqual([i["item_code"] for i in out[1]["items"]], ["JAR-M"])

	def test_default_window_is_last_12_hours(self):
		db = MagicMock()
		db.sql.side_effect = [[], [], []]
		with (
			patch.object(svc.frappe, "db", db),
			patch.object(svc, "_doctype_ready", return_value=True),
			patch.object(svc, "_has_intended_column", return_value=True),
			patch.object(svc, "_load_items", return_value={}),
			patch.object(svc, "_now", return_value=datetime(2026, 12, 6, 15, 0)),
		):
			self.assertEqual(svc.find_possible_duplicates("S", "T", ["JAR-M"]), [])
		posted_query_params = db.sql.call_args_list[1].args[1]
		self.assertEqual(posted_query_params["since"], datetime(2026, 12, 6, 3, 0))


if __name__ == "__main__":
	unittest.main()
