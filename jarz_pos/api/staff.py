"""Jarz Staff app API (feature ``staff-app``, module B).

Thin transport over :mod:`jarz_pos.services.staff_self_service`. Every function
resolves the employee from the SESSION USER; none takes an employee id.
Refusals are returned as ``{"ok": False, "code", "message"}`` (see the service).

Checklists are not here: the app calls ``jarz_pos.api.checklists`` unchanged.
"""

from __future__ import annotations

from typing import Any

import frappe

from jarz_pos.services import staff_self_service as svc


@frappe.whitelist()
def get_staff_bootstrap() -> dict[str, Any]:
	return svc.get_staff_bootstrap()


@frappe.whitelist()
def get_my_schedule(from_date: str, to_date: str) -> dict[str, Any]:
	return svc.get_my_schedule(from_date, to_date)


# Tasks (assignee side) ------------------------------------------------------


@frappe.whitelist()
def get_my_tasks(status: str | None = None) -> dict[str, Any]:
	return svc.get_my_tasks(status)


@frappe.whitelist()
def get_my_task(name: str) -> dict[str, Any]:
	return svc.get_my_task(name)


@frappe.whitelist(methods=["POST"])
def set_my_task_status(name: str, status: str) -> dict[str, Any]:
	return svc.set_my_task_status(name, status)


@frappe.whitelist(methods=["POST"])
def add_my_task_entry(name: str, text: str) -> dict[str, Any]:
	return svc.add_my_task_entry(name, text)


# Requests -------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def request_advance(amount: Any, reason: str, salary_month: str | None = None) -> dict[str, Any]:
	return svc.request_advance(amount, reason, salary_month)


@frappe.whitelist()
def get_my_advances() -> dict[str, Any]:
	return svc.get_my_advances()


@frappe.whitelist(methods=["POST"])
def cancel_my_advance_request(name: str) -> dict[str, Any]:
	return svc.cancel_my_advance_request(name)


@frappe.whitelist(methods=["POST"])
def request_day_off(
	from_date: str, to_date: str, kind: str = "Vacation", reason: str | None = None
) -> dict[str, Any]:
	return svc.request_day_off(from_date, to_date, kind, reason)


@frappe.whitelist()
def get_my_requests() -> dict[str, Any]:
	return svc.get_my_requests()


@frappe.whitelist(methods=["POST"])
def cancel_request(doctype: str, name: str) -> dict[str, Any]:
	return svc.cancel_request(doctype, name)


# Approvals (JARZ Manager / Administrator) -----------------------------------


@frappe.whitelist()
def get_pending_requests() -> dict[str, Any]:
	return svc.get_pending_requests()


@frappe.whitelist(methods=["POST"])
def decide_request(
	doctype: str,
	name: str,
	approve: Any,
	note: str | None = None,
	paying_account: str | None = None,
) -> dict[str, Any]:
	return svc.decide_request(doctype, name, approve, note, paying_account)


@frappe.whitelist()
def get_paying_accounts() -> dict[str, Any]:
	return svc.get_paying_accounts()
