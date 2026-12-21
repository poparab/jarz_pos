"""Tests for the mobile release floor and the request gate that enforces it.

Runs against a stubbed ``frappe`` so it works on the CI logic gate, which
executes before ``bench migrate`` and therefore cannot see the new
``mobile_minimum_android_build`` field in the database.

The bias under test is "fail open": every unreadable setting, unparseable
header and missing build number must let the request through. A version check
that wrongly blocks is worse than one that wrongly allows, because the blocked
device has no way to fix itself.
"""

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock


class _Headers(dict):
	"""Werkzeug-ish headers: ``get`` is case-insensitive."""

	def get(self, key, default=None):
		for existing, value in self.items():
			if existing.lower() == str(key).lower():
				return value
		return default


class AppReleaseTestCase(unittest.TestCase):
	def _load_module(self, settings=None, url="https://erp.example.com", app_rows=None):
		"""Import ``app_release`` against a stub frappe wired to ``settings``."""
		values = dict(settings or {})
		rows = {name: dict(row) for name, row in (app_rows or {}).items()}

		fake_frappe = types.ModuleType("frappe")
		fake_frappe.whitelist = lambda *args, **kwargs: (lambda fn: fn)
		fake_frappe.log_error = MagicMock()
		fake_frappe.get_traceback = MagicMock(return_value="traceback")
		fake_frappe.db = SimpleNamespace(
			get_single_value=MagicMock(side_effect=lambda _dt, field: values.get(field)),
			set_single_value=MagicMock(
				side_effect=lambda _dt, field, value: values.__setitem__(field, value)
			),
			commit=MagicMock(),
			get_value=MagicMock(side_effect=lambda _dt, name, _fields, as_dict=False: rows.get(name)),
			set_value=MagicMock(side_effect=lambda _dt, name, vals: rows[name].update(vals)),
		)
		fake_frappe.app_rows = rows

		def _get_doc(data):
			doc = MagicMock()
			doc.insert.side_effect = lambda **_kw: rows.__setitem__(
				data["app"], {k: v for k, v in data.items() if k != "doctype"}
			)
			return doc

		fake_frappe.get_doc = MagicMock(side_effect=_get_doc)
		fake_frappe.utils = SimpleNamespace(get_url=MagicMock(return_value=url))
		fake_frappe.local = SimpleNamespace(request=None, form_dict={}, response={})

		class _ValidationError(Exception):
			pass

		fake_frappe.exceptions = SimpleNamespace(ValidationError=_ValidationError)

		original = sys.modules.get("frappe")
		sys.modules["frappe"] = fake_frappe
		try:
			sys.modules.pop("jarz_pos.api.app_release", None)
			module = importlib.import_module("jarz_pos.api.app_release")
			module = importlib.reload(module)
		finally:
			if original is not None:
				sys.modules["frappe"] = original
			else:
				sys.modules.pop("frappe", None)
		return module

	@staticmethod
	def _request(module, build=None, platform="android", path="/api/method/jarz_pos.api.pos.create_order"):
		headers = _Headers()
		if build is not None:
			headers[module.BUILD_HEADER] = build
		if platform is not None:
			headers[module.PLATFORM_HEADER] = platform
		module.frappe.local.request = SimpleNamespace(headers=headers, path=path)
		module.frappe.local.form_dict = {}
		module.frappe.local.response = {}


class TestResolveRequirement(AppReleaseTestCase):
	def test_unset_floor_never_blocks(self):
		"""An untouched Single reads 0 for both Ints - the disabled state."""
		module = self._load_module(settings={})

		result = module.get_app_requirement(platform="android", build_number="900")

		self.assertFalse(result["update_required"])
		self.assertFalse(result["update_available"])
		self.assertEqual(result["minimum_build"], 0)

	def test_build_below_floor_is_blocked(self):
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})

		result = module.get_app_requirement(platform="android", build_number="1199")

		self.assertTrue(result["update_required"])
		self.assertEqual(result["current_build"], 1199)
		self.assertEqual(result["minimum_build"], 1200)

	def test_build_exactly_at_floor_is_allowed(self):
		"""The floor is inclusive: the build named in the setting still runs."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})

		result = module.get_app_requirement(platform="android", build_number="1200")

		self.assertFalse(result["update_required"])

	def test_non_android_platform_is_never_gated(self):
		"""Web is whatever the server just served; it has no APK to install."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})

		result = module.get_app_requirement(platform="web", build_number="1")

		self.assertFalse(result["gated"])
		self.assertFalse(result["update_required"])

	def test_missing_build_number_fails_open(self):
		"""Builds predating this feature report nothing and must not be blocked."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})

		result = module.get_app_requirement(platform="android", build_number=None)

		self.assertIsNone(result["current_build"])
		self.assertFalse(result["update_required"])

	def test_garbage_build_number_fails_open(self):
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})

		for value in ("1.0.0+42", "", "  ", "abc", "-5", "0"):
			with self.subTest(value=value):
				result = module.get_app_requirement(platform="android", build_number=value)
				self.assertIsNone(result["current_build"])
				self.assertFalse(result["update_required"])

	def test_latest_build_drives_the_soft_nudge_only(self):
		module = self._load_module(
			settings={"mobile_minimum_android_build": 1000, "mobile_latest_android_build": 1300}
		)

		result = module.get_app_requirement(platform="android", build_number="1200")

		self.assertTrue(result["update_available"])
		self.assertFalse(result["update_required"])

	def test_download_url_falls_back_to_site_download_page(self):
		module = self._load_module(settings={}, url="https://erp.example.com/")

		result = module.get_app_requirement(platform="android", build_number="1")

		self.assertEqual(result["download_url"], "https://erp.example.com/pos/download/")

	def test_configured_download_url_wins(self):
		module = self._load_module(settings={"mobile_apk_download_url": "https://cdn.example.com/app.apk"})

		result = module.get_app_requirement(platform="android", build_number="1")

		self.assertEqual(result["download_url"], "https://cdn.example.com/app.apk")

	def test_settings_read_failure_fails_open(self):
		"""A broken settings read must not be the reason the POS will not open."""
		module = self._load_module(settings={"mobile_minimum_android_build": 9999})
		module.frappe.db.get_single_value.side_effect = RuntimeError("db down")

		result = module.get_app_requirement(platform="android", build_number="1")

		self.assertTrue(result["ok"])
		self.assertFalse(result["update_required"])
		self.assertEqual(result["minimum_build"], 0)


class TestBeforeRequestGate(AppReleaseTestCase):
	def test_stale_android_build_is_refused_with_426(self):
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(module, build="1100")

		with self.assertRaises(module.AppUpgradeRequired) as caught:
			module.before_request()

		# The attribute, not the response dict, is what Frappe's
		# handle_exception reads to pick the status it actually sends.
		self.assertEqual(caught.exception.http_status_code, 426)

		response = module.frappe.local.response
		self.assertEqual(response["http_status_code"], 426)
		self.assertTrue(response["update_required"])
		self.assertEqual(response["minimum_build"], 1200)
		self.assertEqual(response["download_url"], "https://erp.example.com/pos/download/")

	def test_current_build_passes_through(self):
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(module, build="1200")

		module.before_request()

		self.assertEqual(module.frappe.local.response, {})

	def test_request_without_build_header_passes_through(self):
		"""Desk, Woo webhooks and the deploy verifier send no build header."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(module, build=None, platform=None)

		module.before_request()

		self.assertEqual(module.frappe.local.response, {})

	def test_non_android_build_header_passes_through(self):
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(module, build="1", platform="web")

		module.before_request()

		self.assertEqual(module.frappe.local.response, {})

	def test_the_version_check_itself_is_exempt(self):
		"""A blocked client must still be able to ask why it is blocked."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(
			module,
			build="1100",
			path="/api/method/jarz_pos.api.app_release.get_app_requirement",
		)

		module.before_request()

		self.assertEqual(module.frappe.local.response, {})

	def test_exempt_method_resolved_from_cmd_form_key(self):
		"""Frappe's older ``?cmd=`` calling convention resolves the same way."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(module, build="1100", path="/")
		module.frappe.local.form_dict = {"cmd": "logout"}

		module.before_request()

		self.assertEqual(module.frappe.local.response, {})

	def test_no_request_context_passes_through(self):
		"""Background jobs and bench console have no request to inspect."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		module.frappe.local.request = None

		module.before_request()

	def test_gate_failure_never_blocks_the_site(self):
		"""This runs ahead of every request; a bug here must not take the site down."""
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(module, build="1100")
		module.frappe.db.get_single_value.side_effect = RuntimeError("db down")

		module.before_request()

		self.assertEqual(module.frappe.local.response, {})


if __name__ == "__main__":
	unittest.main()


class TestPublishAndroidRelease(AppReleaseTestCase):
	"""The release-time floor raise: the published APK becomes the required build."""

	def test_raises_floor_and_latest_to_the_published_build(self):
		module = self._load_module({"mobile_minimum_android_build": 440})

		result = module.publish_android_release(449, download_url="https://erp.example.com/pos/download/")

		self.assertTrue(result["ok"])
		self.assertTrue(result["changed"])
		self.assertEqual(result["previous_minimum_build"], 440)
		self.assertEqual(
			module.frappe.db.get_single_value("Jarz POS Settings", "mobile_minimum_android_build"), 449
		)
		self.assertEqual(
			module.frappe.db.get_single_value("Jarz POS Settings", "mobile_latest_android_build"), 449
		)
		self.assertEqual(
			module.frappe.db.get_single_value("Jarz POS Settings", "mobile_apk_download_url"),
			"https://erp.example.com/pos/download/",
		)
		module.frappe.db.commit.assert_called_once()

		# And the gate now enforces it, from the same settings.
		self.assertTrue(module.resolve_requirement("android", 448)["update_required"])
		self.assertFalse(module.resolve_requirement("android", 449)["update_required"])

	def test_accepts_a_string_build_number_from_the_command_line(self):
		module = self._load_module()
		module.publish_android_release("449")
		self.assertEqual(
			module.frappe.db.get_single_value("Jarz POS Settings", "mobile_minimum_android_build"), 449
		)

	def test_republishing_the_current_build_is_a_noop(self):
		module = self._load_module({"mobile_minimum_android_build": 449, "mobile_latest_android_build": 449})
		result = module.publish_android_release(449)
		self.assertTrue(result["ok"])
		self.assertFalse(result["changed"])

	def test_refuses_a_floor_below_the_first_gated_build(self):
		module = self._load_module()
		with self.assertRaises(module.ReleasePublishRefused):
			module.publish_android_release(module.FIRST_GATED_BUILD - 1)
		module.frappe.db.set_single_value.assert_not_called()

	def test_refuses_garbage(self):
		module = self._load_module()
		for bad in (None, "", "abc", 0, -3, "12.0"):
			with self.subTest(bad=bad):
				with self.assertRaises(module.ReleasePublishRefused):
					module.publish_android_release(bad)
		module.frappe.db.set_single_value.assert_not_called()

	def test_refuses_to_lower_the_floor_by_default(self):
		module = self._load_module({"mobile_minimum_android_build": 449})
		with self.assertRaises(module.ReleasePublishRefused):
			module.publish_android_release(445)
		module.frappe.db.set_single_value.assert_not_called()

	def test_lowering_is_allowed_when_asked_for(self):
		module = self._load_module({"mobile_minimum_android_build": 449})
		result = module.publish_android_release(445, allow_lower="true")
		self.assertEqual(result["minimum_build"], 445)
		self.assertEqual(
			module.frappe.db.get_single_value("Jarz POS Settings", "mobile_minimum_android_build"), 445
		)

	def test_download_url_is_left_alone_when_not_given(self):
		module = self._load_module({"mobile_apk_download_url": "https://custom.example/apk"})
		result = module.publish_android_release(449)
		self.assertEqual(
			module.frappe.db.get_single_value("Jarz POS Settings", "mobile_apk_download_url"),
			"https://custom.example/apk",
		)
		self.assertEqual(result["download_url"], "https://custom.example/apk")

	def test_commit_can_be_left_to_the_caller(self):
		module = self._load_module()
		module.publish_android_release(449, commit=False)
		module.frappe.db.commit.assert_not_called()


class TestPerAppRelease(AppReleaseTestCase):
	"""Staff / Studio / Courier: judged against their own row, never the POS floor."""

	STAFF_ROW = {
		"staff": {
			"minimum_android_build": 10,
			"latest_android_build": 10,
			"first_gated_build": 5,
			"apk_download_url": "",
			"force_update_message": "",
		}
	}

	@staticmethod
	def _app_request(module, app="staff", build="9", platform="android", path="/api/method/x.y"):
		headers = _Headers()
		if app is not None:
			headers[module.APP_HEADER] = app
		if build is not None:
			headers[module.APP_BUILD_HEADER] = build
		if platform is not None:
			headers[module.PLATFORM_HEADER] = platform
		module.frappe.local.request = SimpleNamespace(headers=headers, path=path)
		module.frappe.local.form_dict = {}
		module.frappe.local.response = {}

	# --- pos path unchanged -------------------------------------------------
	def test_pos_path_unchanged_with_and_without_app(self):
		module = self._load_module(
			settings={"mobile_minimum_android_build": 1200}, app_rows=self.STAFF_ROW
		)
		for app in (None, "", "pos", " POS "):
			with self.subTest(app=app):
				result = module.get_app_requirement(platform="android", build_number="1100", app=app)
				self.assertTrue(result["update_required"])
				self.assertEqual(result["minimum_build"], 1200)
				self.assertEqual(result["app"], "pos")
				self.assertEqual(result["download_url"], "https://erp.example.com/pos/download/")

	def test_pos_headers_still_gate_when_app_header_is_pos(self):
		module = self._load_module(settings={"mobile_minimum_android_build": 1200})
		self._request(module, build="1100")
		module.frappe.local.request.headers[module.APP_HEADER] = "pos"
		with self.assertRaises(module.AppUpgradeRequired):
			module.before_request()

	def test_no_app_header_behaves_as_before_even_with_app_rows(self):
		module = self._load_module(
			settings={"mobile_minimum_android_build": 1200}, app_rows=self.STAFF_ROW
		)
		self._request(module, build="1100")
		with self.assertRaises(module.AppUpgradeRequired):
			module.before_request()
		self.assertNotIn("app", module.frappe.local.response)

	# --- isolation from the POS floor --------------------------------------
	def test_staff_build_5_is_not_judged_against_pos_floor(self):
		module = self._load_module(
			settings={"mobile_minimum_android_build": 901},
			app_rows={"staff": {**self.STAFF_ROW["staff"], "minimum_android_build": 0}},
		)
		self._app_request(module, app="staff", build="5")
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})

		result = module.get_app_requirement(platform="android", build_number="5", app="staff")
		self.assertFalse(result["update_required"])
		self.assertEqual(result["app"], "staff")

	def test_app_build_header_is_not_confused_with_pos_build_header(self):
		"""A staff request that also carries X-Jarz-Build is still judged as staff."""
		module = self._load_module(settings={"mobile_minimum_android_build": 901})
		self._app_request(module, app="staff", build="5")
		module.frappe.local.request.headers[module.BUILD_HEADER] = "5"
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})

	# --- row floor ----------------------------------------------------------
	def test_staff_below_row_floor_is_refused_with_426(self):
		module = self._load_module(app_rows=self.STAFF_ROW)
		self._app_request(module, build="9")

		with self.assertRaises(module.AppUpgradeRequired) as caught:
			module.before_request()

		self.assertEqual(caught.exception.http_status_code, 426)
		response = module.frappe.local.response
		self.assertEqual(response["http_status_code"], 426)
		self.assertTrue(response["update_required"])
		self.assertEqual(response["minimum_build"], 10)
		self.assertEqual(response["current_build"], 9)
		self.assertEqual(response["app"], "staff")
		self.assertEqual(response["download_url"], "https://erp.example.com/staff/download/")

	def test_staff_at_row_floor_passes(self):
		module = self._load_module(app_rows=self.STAFF_ROW)
		self._app_request(module, build="10")
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})

	def test_requirement_endpoint_for_staff(self):
		module = self._load_module(app_rows=self.STAFF_ROW)
		below = module.get_app_requirement(platform="android", build_number="9", app="staff")
		at = module.get_app_requirement(platform="android", build_number="10", app="staff")
		self.assertTrue(below["update_required"])
		self.assertEqual(below["minimum_build"], 10)
		self.assertEqual(below["download_url"], "https://erp.example.com/staff/download/")
		self.assertFalse(at["update_required"])

	def test_row_download_url_and_message_win(self):
		rows = {"staff": {**self.STAFF_ROW["staff"], "apk_download_url": "https://cdn/x.apk", "force_update_message": "Update now"}}
		module = self._load_module(app_rows=rows)
		self._app_request(module, build="9")
		with self.assertRaises(module.AppUpgradeRequired):
			module.before_request()
		self.assertEqual(module.frappe.local.response["download_url"], "https://cdn/x.apk")
		self.assertEqual(module.frappe.local.response["message"], "Update now")

	def test_exempt_method_is_not_refused_for_apps(self):
		module = self._load_module(app_rows=self.STAFF_ROW)
		self._app_request(
			module, build="9", path="/api/method/jarz_pos.api.app_release.get_app_requirement"
		)
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})

	# --- fail open ----------------------------------------------------------
	def test_missing_row_is_ungated(self):
		module = self._load_module(app_rows={})
		self._app_request(module, app="courier", build="1")
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})
		result = module.get_app_requirement(platform="android", build_number="1", app="courier")
		self.assertFalse(result["update_required"])
		self.assertEqual(result["minimum_build"], 0)

	def test_unknown_app_is_ungated(self):
		module = self._load_module(
			settings={"mobile_minimum_android_build": 901}, app_rows=self.STAFF_ROW
		)
		self._app_request(module, app="bogus", build="1")
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})
		result = module.get_app_requirement(platform="android", build_number="1", app="bogus")
		self.assertTrue(result["ok"])
		self.assertFalse(result["gated"])
		self.assertFalse(result["update_required"])

	def test_row_read_failure_is_ungated(self):
		module = self._load_module(app_rows=self.STAFF_ROW)
		module.frappe.db.get_value.side_effect = RuntimeError("table missing")
		self._app_request(module, build="1")
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})

	def test_web_and_ios_are_never_gated(self):
		module = self._load_module(app_rows=self.STAFF_ROW)
		for platform in ("web", "ios", None):
			with self.subTest(platform=platform):
				self._app_request(module, build="1", platform=platform)
				module.before_request()
				self.assertEqual(module.frappe.local.response, {})
		for platform in ("web", "ios"):
			result = module.get_app_requirement(platform=platform, build_number="1", app="staff")
			self.assertFalse(result["gated"])
			self.assertFalse(result["update_required"])

	def test_garbage_or_missing_app_build_fails_open(self):
		module = self._load_module(app_rows=self.STAFF_ROW)
		for build in (None, "", "abc", "0", "-1"):
			with self.subTest(build=build):
				self._app_request(module, build=build)
				module.before_request()
				self.assertEqual(module.frappe.local.response, {})


class TestPublishPerApp(AppReleaseTestCase):
	def test_first_publish_creates_row_and_sets_first_gated_build(self):
		module = self._load_module(settings={"mobile_minimum_android_build": 901})

		result = module.publish_android_release(7, app="staff")

		self.assertTrue(result["ok"])
		self.assertEqual(result["app"], "staff")
		self.assertEqual(result["minimum_build"], 7)
		self.assertEqual(result["first_gated_build"], 7)
		self.assertTrue(result["changed"])
		self.assertEqual(result["download_url"], "https://erp.example.com/staff/download/")
		row = module.frappe.app_rows["staff"]
		self.assertEqual(row["minimum_android_build"], 7)
		self.assertEqual(row["latest_android_build"], 7)
		self.assertEqual(row["first_gated_build"], 7)
		module.frappe.db.commit.assert_called_once()
		# POS settings untouched.
		module.frappe.db.set_single_value.assert_not_called()
		self.assertEqual(module.frappe.db.get_single_value("Jarz POS Settings", "mobile_minimum_android_build"), 901)

	def test_second_publish_raises_floor_and_keeps_first_gated_build(self):
		module = self._load_module()
		module.publish_android_release(7, app="studio")
		result = module.publish_android_release(12, download_url="https://cdn/s.apk", app="studio")

		self.assertEqual(result["previous_minimum_build"], 7)
		self.assertEqual(result["first_gated_build"], 7)
		row = module.frappe.app_rows["studio"]
		self.assertEqual(row["minimum_android_build"], 12)
		self.assertEqual(row["first_gated_build"], 7)
		self.assertEqual(row["apk_download_url"], "https://cdn/s.apk")

	def test_refuses_lowering_without_allow_lower(self):
		module = self._load_module()
		module.publish_android_release(7, app="staff")
		module.publish_android_release(12, app="staff")
		with self.assertRaises(module.ReleasePublishRefused):
			module.publish_android_release(9, app="staff")
		self.assertEqual(module.frappe.app_rows["staff"]["minimum_android_build"], 12)

	def test_allow_lower_works_down_to_first_gated_build(self):
		module = self._load_module()
		module.publish_android_release(7, app="staff")
		module.publish_android_release(12, app="staff")
		result = module.publish_android_release(9, allow_lower="true", app="staff")
		self.assertEqual(result["minimum_build"], 9)
		self.assertEqual(module.frappe.app_rows["staff"]["minimum_android_build"], 9)

	def test_refuses_below_first_gated_build_even_with_allow_lower(self):
		module = self._load_module()
		module.publish_android_release(7, app="staff")
		module.publish_android_release(12, app="staff")
		with self.assertRaises(module.ReleasePublishRefused):
			module.publish_android_release(6, allow_lower=True, app="staff")
		self.assertEqual(module.frappe.app_rows["staff"]["minimum_android_build"], 12)

	def test_republish_same_build_is_noop(self):
		module = self._load_module()
		module.publish_android_release(7, app="courier")
		result = module.publish_android_release(7, app="courier")
		self.assertTrue(result["ok"])
		self.assertFalse(result["changed"])

	def test_refuses_garbage_and_unknown_app(self):
		module = self._load_module()
		for bad in (None, "", "abc", 0, -3):
			with self.subTest(bad=bad):
				with self.assertRaises(module.ReleasePublishRefused):
					module.publish_android_release(bad, app="staff")
		with self.assertRaises(module.ReleasePublishRefused):
			module.publish_android_release(7, app="bogus")
		self.assertEqual(module.frappe.app_rows, {})

	def test_pos_publish_result_gains_app_key_only(self):
		module = self._load_module({"mobile_minimum_android_build": 440})
		result = module.publish_android_release(449)
		self.assertEqual(result["app"], "pos")
		self.assertEqual(
			module.frappe.db.get_single_value("Jarz POS Settings", "mobile_minimum_android_build"), 449
		)
		self.assertEqual(module.frappe.app_rows, {})

	def test_published_floor_is_enforced_by_the_gate(self):
		module = self._load_module()
		module.publish_android_release(10, app="staff")
		self.assertTrue(module.resolve_requirement("android", 9, "staff")["update_required"])
		self.assertFalse(module.resolve_requirement("android", 10, "staff")["update_required"])


class TestIosGate(AppReleaseTestCase):
	"""iOS has its own floor; 0/empty means iOS is never blocked."""

	STORE = "https://apps.apple.com/app/id123"

	def _staff_row(self, **extra):
		row = {
			"minimum_android_build": 10,
			"latest_android_build": 10,
			"first_gated_build": 5,
			"apk_download_url": "",
			"force_update_message": "",
		}
		row.update(extra)
		return {"staff": row}

	@staticmethod
	def _app_request(module, app="staff", build="1", platform="ios"):
		headers = _Headers()
		headers[module.APP_HEADER] = app
		headers[module.APP_BUILD_HEADER] = build
		headers[module.PLATFORM_HEADER] = platform
		module.frappe.local.request = SimpleNamespace(headers=headers, path="/api/method/x.y")
		module.frappe.local.form_dict = {}
		module.frappe.local.response = {}

	# --- POS (Jarz POS Settings) ---------------------------------------------
	def test_pos_ios_not_gated_when_minimum_is_zero_or_empty(self):
		for settings in ({}, {"mobile_minimum_ios_build": 0}, {"mobile_minimum_ios_build": None}):
			with self.subTest(settings=settings):
				# Android floor is high: it must not leak onto iOS.
				module = self._load_module(settings={"mobile_minimum_android_build": 1200, **settings})
				result = module.get_app_requirement(platform="ios", build_number="1")
				self.assertFalse(result["update_required"])
				self.assertFalse(result["gated"])
				self._request(module, build="1", platform="ios")
				module.before_request()
				self.assertEqual(module.frappe.local.response, {})

	def test_pos_ios_below_floor_is_gated_and_gets_ios_link(self):
		module = self._load_module(
			settings={
				"mobile_minimum_android_build": 1200,
				"mobile_apk_download_url": "https://cdn/pos.apk",
				"mobile_minimum_ios_build": 50,
				"mobile_ios_download_url": self.STORE,
			}
		)
		result = module.get_app_requirement(platform="ios", build_number="49")
		self.assertTrue(result["update_required"])
		self.assertTrue(result["gated"])
		self.assertEqual(result["minimum_build"], 50)
		self.assertEqual(result["download_url"], self.STORE)

		self._request(module, build="49", platform="ios")
		with self.assertRaises(module.AppUpgradeRequired) as caught:
			module.before_request()
		self.assertEqual(caught.exception.http_status_code, 426)
		self.assertEqual(module.frappe.local.response["download_url"], self.STORE)
		self.assertEqual(module.frappe.local.response["minimum_build"], 50)

		self._request(module, build="50", platform="ios")
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})

	def test_pos_android_unchanged_when_ios_fields_set(self):
		module = self._load_module(
			settings={
				"mobile_minimum_android_build": 1200,
				"mobile_minimum_ios_build": 50,
				"mobile_ios_download_url": self.STORE,
			}
		)
		result = module.get_app_requirement(platform="android", build_number="1100")
		self.assertTrue(result["update_required"])
		self.assertEqual(result["minimum_build"], 1200)
		self.assertEqual(result["download_url"], "https://erp.example.com/pos/download/")
		self.assertFalse(module.get_app_requirement(platform="android", build_number="1200")["update_required"])

	# --- Staff / Studio / Courier (Jarz Mobile App Release) ---------------------
	def test_app_ios_not_gated_when_minimum_is_zero_or_empty(self):
		for extra in ({}, {"minimum_ios_build": 0}, {"minimum_ios_build": None}):
			with self.subTest(extra=extra):
				module = self._load_module(app_rows=self._staff_row(**extra))
				result = module.get_app_requirement(platform="ios", build_number="1", app="staff")
				self.assertFalse(result["update_required"])
				self._app_request(module)
				module.before_request()
				self.assertEqual(module.frappe.local.response, {})

	def test_app_ios_below_floor_is_gated_and_gets_ios_link(self):
		module = self._load_module(
			app_rows=self._staff_row(minimum_ios_build=20, ios_download_url=self.STORE)
		)
		result = module.get_app_requirement(platform="ios", build_number="19", app="staff")
		self.assertTrue(result["update_required"])
		self.assertEqual(result["minimum_build"], 20)
		self.assertEqual(result["download_url"], self.STORE)
		self.assertEqual(result["app"], "staff")

		self._app_request(module, build="19")
		with self.assertRaises(module.AppUpgradeRequired):
			module.before_request()
		response = module.frappe.local.response
		self.assertEqual(response["download_url"], self.STORE)
		self.assertEqual(response["app"], "staff")

		self._app_request(module, build="20")
		module.before_request()
		self.assertEqual(module.frappe.local.response, {})

	def test_app_android_unchanged_when_ios_fields_set(self):
		module = self._load_module(
			app_rows=self._staff_row(minimum_ios_build=20, ios_download_url=self.STORE)
		)
		result = module.get_app_requirement(platform="android", build_number="9", app="staff")
		self.assertTrue(result["update_required"])
		self.assertEqual(result["minimum_build"], 10)
		self.assertEqual(result["download_url"], "https://erp.example.com/staff/download/")

	def test_android_publish_never_touches_ios_fields(self):
		module = self._load_module(
			settings={"mobile_minimum_ios_build": 50},
			app_rows=self._staff_row(minimum_ios_build=20, ios_download_url=self.STORE),
		)
		module.publish_android_release(12, app="staff")
		row = module.frappe.app_rows["staff"]
		self.assertEqual(row["minimum_ios_build"], 20)
		self.assertEqual(row["ios_download_url"], self.STORE)
		self.assertNotIn("latest_ios_build", row)

		module.publish_android_release(900)
		self.assertEqual(module.frappe.db.get_single_value("Jarz POS Settings", "mobile_minimum_ios_build"), 50)
