"""Tests for B2B sales-material sharing: the link, the message, the ladder.

The invariants here are the ones whose absence is a *silent* failure -- the rep
presses send, WhatsApp opens, and only the prospect finds out something is
wrong:

* **The MSISDN survives every spelling in the database.** ``wa.me`` needs
  ``201XXXXXXXXX``; ``mobile_no`` holds four other spellings of the same
  subscriber plus the occasional missing trunk zero. Getting this wrong does
  not error -- it opens a chat with a different real person, or a dead end.
* **The link can never go missing from the message.** The rep edits the text
  freely, including deleting the placeholder. A message about a price list that
  does not contain the price list is the one outcome worth defending against
  unconditionally.
* **The tier ladder never upscales.** A 900px photo asked for the 3200px tier
  must be written at 900px, or the viewer's zoom ceiling promises detail that
  was interpolated into existence.
* **A material list arrives whole regardless of transport.** Dio form-encodes a
  Dart list into repeated keys that Frappe flattens to the LAST value only, so
  the app sends JSON -- but tests and bench pass a real list.

Pure ``unittest`` -- no site, no fixtures. The rasteriser is exercised through
Pillow directly, which is a real dependency of Frappe rather than a stub.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from jarz_pos.utils.phone import whatsapp_msisdn


class TestWhatsappMsisdn(unittest.TestCase):
	"""Every stored spelling of one Egyptian mobile -> one wa.me MSISDN."""

	CANONICAL = "201111034268"

	def test_every_stored_spelling_collapses(self):
		for stored in (
			"01111034268",
			"+201111034268",
			"201111034268",
			"00201111034268",
			"+20 111 103 4268",
			"0111 103 4268",
			"1111034268",  # trunk zero omitted at entry
		):
			with self.subTest(stored=stored):
				self.assertEqual(whatsapp_msisdn(stored), self.CANONICAL)

	def test_blank_is_blank_not_a_guess(self):
		for value in (None, "", "   ", "n/a"):
			self.assertEqual(whatsapp_msisdn(value), "")

	def test_foreign_number_is_not_re_prefixed(self):
		"""A Saudi number must not be handed an Egyptian country code."""
		self.assertEqual(whatsapp_msisdn("+966512345678"), "966512345678")

	def test_landline_keeps_its_own_shape(self):
		"""Ten digits that do not start with 1 are not a mobile; do not guess."""
		self.assertEqual(whatsapp_msisdn("0223456789"), "0223456789")


class TestMessageRendering(unittest.TestCase):
	"""``{name}`` and ``{link}`` substitution, including the abuse cases."""

	URL = "https://erp.orderjarz.com/m/AbCdEfGhIjKlMnOp"

	def setUp(self):
		from jarz_pos.services import materials

		self.materials = materials

	def test_default_template_carries_both_placeholders(self):
		template = self.materials.default_message_template()
		self.assertIn(self.materials.NAME_PLACEHOLDER, template)
		self.assertIn(self.materials.LINK_PLACEHOLDER, template)

	def test_default_template_spells_the_brand_in_arabic(self):
		template = self.materials.default_message_template()
		self.assertIn("جارز", template)
		self.assertNotIn("چارز", template)

	def test_placeholders_are_filled(self):
		text = self.materials.render_message(self.materials.default_message_template(), self.URL, "Ahmed")
		self.assertIn(self.URL, text)
		self.assertIn("Ahmed", text)
		self.assertNotIn(self.materials.NAME_PLACEHOLDER, text)
		self.assertNotIn(self.materials.LINK_PLACEHOLDER, text)

	def test_missing_name_falls_back_rather_than_leaving_a_hole(self):
		text = self.materials.render_message("Hi {name}", self.URL, None)
		self.assertIn(self.materials.NAME_FALLBACK, text)
		self.assertNotIn("{name}", text)

	def test_link_is_appended_when_the_rep_deleted_the_placeholder(self):
		text = self.materials.render_message("just some words", self.URL, "Ahmed")
		self.assertTrue(text.endswith(self.URL))

	def test_link_is_not_duplicated_when_pasted_manually(self):
		text = self.materials.render_message(f"see {self.URL} thanks", self.URL)
		self.assertEqual(text.count(self.URL), 1)

	def test_empty_template_falls_back_to_the_default(self):
		text = self.materials.render_message("   ", self.URL, "Ahmed")
		self.assertIn(self.URL, text)
		self.assertIn("Ahmed", text)


class TestWhatsappUrl(unittest.TestCase):
	def setUp(self):
		from jarz_pos.services import materials

		self.materials = materials

	def test_number_and_text_are_encoded(self):
		url = self.materials.whatsapp_url("201111034268", "hello world")
		self.assertTrue(url.startswith("https://wa.me/201111034268?text="))
		self.assertIn("hello%20world", url)

	def test_newlines_survive_as_encoded_text(self):
		url = self.materials.whatsapp_url("201111034268", "a\nb")
		self.assertIn("a%0Ab", url)

	def test_no_number_still_opens_the_composer(self):
		"""A contact with no phone must still produce a usable send action."""
		url = self.materials.whatsapp_url("", "hi")
		self.assertTrue(url.startswith("https://wa.me/?text="))

	def test_formatting_in_the_number_is_stripped(self):
		url = self.materials.whatsapp_url("+20 111 103 4268", "hi")
		self.assertTrue(url.startswith("https://wa.me/201111034268?"))


class TestArgumentCoercion(unittest.TestCase):
	"""``_as_list`` -- one contract, three transports."""

	def setUp(self):
		from jarz_pos.api.materials import _as_list

		self._as_list = _as_list

	def test_json_string_from_the_app(self):
		self.assertEqual(self._as_list('["MAT-00001", "MAT-00002"]'), ["MAT-00001", "MAT-00002"])

	def test_real_list_from_bench_and_tests(self):
		self.assertEqual(self._as_list(["MAT-00001"]), ["MAT-00001"])

	def test_csv_from_a_hand_built_call(self):
		self.assertEqual(self._as_list("MAT-00001, MAT-00002"), ["MAT-00001", "MAT-00002"])

	def test_blanks_and_none_are_dropped_not_passed_through(self):
		self.assertEqual(self._as_list(None), [])
		self.assertEqual(self._as_list(""), [])
		self.assertEqual(self._as_list('["MAT-00001", "", "  "]'), ["MAT-00001"])

	def test_malformed_json_degrades_to_csv_instead_of_raising(self):
		self.assertEqual(self._as_list("[MAT-00001"), ["[MAT-00001"])


class TestTierLadder(unittest.TestCase):
	"""The ladder itself, against real Pillow rather than a mock."""

	def setUp(self):
		from jarz_pos.services import materials

		self.materials = materials
		self.tmp = tempfile.mkdtemp(prefix="jarz-mat-")

	def tearDown(self):
		import shutil

		shutil.rmtree(self.tmp, ignore_errors=True)

	def _image(self, width, height):
		from PIL import Image

		return Image.new("RGB", (width, height), (200, 210, 220))

	def test_large_source_is_downscaled_to_the_tier(self):
		path = os.path.join(self.tmp, "big.jpg")
		size = self.materials._write_tier(self._image(5000, 4000), 3200, 88, path)
		self.assertEqual(size[0], 3200)
		self.assertEqual(size[1], 2560)
		self.assertTrue(os.path.exists(path))

	def test_small_source_is_never_upscaled(self):
		path = os.path.join(self.tmp, "small.jpg")
		size = self.materials._write_tier(self._image(900, 600), 3200, 88, path)
		self.assertEqual(size, (900, 600))

	def test_portrait_orientation_is_measured_on_the_long_edge(self):
		path = os.path.join(self.tmp, "tall.jpg")
		size = self.materials._write_tier(self._image(2400, 4800), 1600, 84, path)
		self.assertEqual(size[1], 1600)
		self.assertEqual(size[0], 800)

	def test_written_file_is_a_readable_progressive_jpeg(self):
		from PIL import Image

		path = os.path.join(self.tmp, "check.jpg")
		self.materials._write_tier(self._image(2000, 1000), 480, 76, path)
		with Image.open(path) as img:
			self.assertEqual(img.format, "JPEG")
			self.assertEqual(img.size, (480, 240))

	def test_no_temp_file_is_left_behind(self):
		"""The write is atomic: rename, never write-in-place."""
		path = os.path.join(self.tmp, "atomic.jpg")
		self.materials._write_tier(self._image(1000, 1000), 480, 76, path)
		self.assertFalse(os.path.exists(path + ".tmp"))

	def test_tier_names_are_the_three_the_viewer_asks_for(self):
		"""``m.html`` indexes the manifest by these exact keys."""
		self.assertEqual(set(self.materials.TIER_NAMES), {"thumb", "screen", "full"})

	def test_full_tier_stays_within_the_memory_budget(self):
		"""3200 long edge -> ~30MB decoded. See the module docstring."""
		largest = max(edge for _, edge, _ in self.materials.TIERS)
		self.assertLessEqual(largest, 3200)


class TestUserAgentParsing(unittest.TestCase):
	"""Device / OS / browser, coarse on purpose.

	The one distinction that carries real sales meaning is whether the prospect
	read it inside WhatsApp's in-app browser or moved it to a real one, so the
	in-app cases are pinned hardest. Order is the whole game: every in-app
	browser also claims to be Safari or Chrome, and Edge/Samsung/Opera all
	claim to be Chrome.
	"""

	def setUp(self):
		from jarz_pos.services.materials import parse_user_agent

		self.parse = parse_user_agent

	def test_iphone_safari(self):
		got = self.parse(
			"Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
			"(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
		)
		self.assertEqual(got["device_type"], "Phone")
		self.assertEqual(got["os"], "iOS")
		self.assertEqual(got["browser"], "Safari")

	def test_android_chrome(self):
		got = self.parse(
			"Mozilla/5.0 (Linux; Android 14; SM-A536E) AppleWebKit/537.36 (KHTML, like Gecko) "
			"Chrome/126.0.0.0 Mobile Safari/537.36"
		)
		self.assertEqual(got["device_type"], "Phone")
		self.assertEqual(got["os"], "Android")
		self.assertEqual(got["browser"], "Chrome")

	def test_whatsapp_in_app_browser_is_not_reported_as_chrome(self):
		"""The signal a rep actually wants: read straight from the message."""
		got = self.parse(
			"Mozilla/5.0 (Linux; Android 13; wv) AppleWebKit/537.36 (KHTML, like Gecko) "
			"Version/4.0 Chrome/120.0.0.0 Mobile Safari/537.36"
		)
		self.assertEqual(got["browser"], "In-app browser")
		self.assertEqual(got["device_type"], "Phone")

	def test_samsung_internet_is_not_chrome(self):
		got = self.parse(
			"Mozilla/5.0 (Linux; Android 13; SAMSUNG SM-G991B) AppleWebKit/537.36 "
			"SamsungBrowser/23.0 Chrome/115.0.0.0 Mobile Safari/537.36"
		)
		self.assertEqual(got["browser"], "Samsung Internet")

	def test_ipad_is_a_tablet(self):
		got = self.parse("Mozilla/5.0 (iPad; CPU OS 17_5 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1")
		self.assertEqual(got["device_type"], "Tablet")

	def test_android_without_mobile_token_is_a_tablet(self):
		got = self.parse(
			"Mozilla/5.0 (Linux; Android 13; SM-X200) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
		)
		self.assertEqual(got["device_type"], "Tablet")

	def test_desktop(self):
		got = self.parse(
			"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
			"Chrome/126.0.0.0 Safari/537.36"
		)
		self.assertEqual(got["device_type"], "Desktop")
		self.assertEqual(got["os"], "Windows")

	def test_blank_is_blank_not_a_guess(self):
		self.assertEqual(self.parse(""), {"device_type": "", "os": "", "browser": ""})
		self.assertEqual(self.parse(None), {"device_type": "", "os": "", "browser": ""})


class TestClientValueSanitising(unittest.TestCase):
	"""Screen/timezone/language come from the page, so they are untrusted."""

	def setUp(self):
		from jarz_pos.services.materials import _clean_client_value

		self.clean = _clean_client_value

	def test_normal_values_survive(self):
		self.assertEqual(self.clean("412x915@3x"), "412x915@3x")
		self.assertEqual(self.clean("Africa/Cairo"), "Africa/Cairo")

	def test_length_is_capped(self):
		self.assertEqual(len(self.clean("x" * 500)), 60)
		self.assertEqual(len(self.clean("y" * 500, 20)), 20)

	def test_control_characters_are_stripped(self):
		self.assertEqual(self.clean("Africa/" + chr(0) + "Cairo" + chr(10)), "Africa/Cairo")

	def test_empty_and_none(self):
		self.assertEqual(self.clean(None), "")
		self.assertEqual(self.clean("   "), "")


class TestPreviewMaterialShare(unittest.TestCase):
	"""The send preview: same items as the public page, and it writes nothing."""

	def _rows(self):
		import frappe

		uploaded = frappe._dict(
			name="M-UP",
			title="Catalogue",
			title_ar="",
			material_type="Catalog",
			attachment="/files/cat.pdf",
			enabled=1,
			source_type="Uploaded",
		)
		generated = frappe._dict(
			name="M-GEN",
			title="Price list",
			title_ar="",
			material_type="Price List",
			attachment=None,
			enabled=1,
			source_type="Generated Price List",
		)
		return uploaded, generated

	def _run(self, names, message="Hi {name} {link}", contact_name="Sara", rows=None):
		from unittest import mock

		import frappe

		from jarz_pos.api import materials as api

		uploaded, generated = self._rows()
		rows = [uploaded, generated] if rows is None else rows
		stored = {"digest": "ab" * 8, "pdf_url": "/files/s.pdf", "pages": [{"thumb": "t"}]}
		patches = [
			mock.patch.object(api, "_ensure_b2b_access"),
			mock.patch.object(api, "_ensure_reference"),
			mock.patch.object(frappe, "get_all", return_value=rows),
			mock.patch.object(api.price_sheet_service, "ensure_snapshot", return_value={"digest": "ab" * 8}),
			mock.patch.object(api.price_sheet_service, "load_snapshot", return_value=stored),
			mock.patch.object(api.materials_service, "manifest_for", return_value={"pages": []}),
			mock.patch.object(api.materials_service, "share_url", side_effect=lambda t: f"https://x/m/{t}"),
			mock.patch.object(frappe, "get_doc"),
		]
		with (
			patches[0] as gate,
			patches[1],
			patches[2],
			patches[3] as ensure,
			patches[4],
			patches[5],
			patches[6],
			patches[7] as get_doc,
		):
			out = api.preview_material_share("LEAD-1", names, "Lead", contact_name, message)
		return out, gate, ensure, get_doc

	def test_shape_message_and_no_writes(self):
		out, gate, ensure, get_doc = self._run('["M-UP", "M-GEN"]')
		gate.assert_called_once()
		get_doc.assert_not_called()  # no share / view / note doc is ever built
		self.assertEqual(out["link_placeholder_url"], "https://x/m/xxxxxxxxxxxxxxxx")
		self.assertEqual(out["message"], "Hi Sara https://x/m/xxxxxxxxxxxxxxxx")
		self.assertEqual(out["greeting_name"], "Sara")
		self.assertEqual(out["material_names"], ["M-UP", "M-GEN"])
		self.assertEqual([i["title"] for i in out["items"]], ["Catalogue", "Price list"])

	def test_generated_uses_snapshot_and_uploaded_falls_back_to_download(self):
		out, _gate, ensure, _doc = self._run(["M-UP", "M-GEN"])
		ensure.assert_called_once_with("M-GEN", "Lead", "LEAD-1")
		upload, sheet = out["items"]
		self.assertEqual(upload["download_url"], "/files/cat.pdf")
		self.assertEqual(upload["pages"], [])
		self.assertEqual(sheet["download_url"], "/files/s.pdf")
		self.assertEqual(sheet["pages"], [{"thumb": "t"}])

	def test_items_equal_the_public_page_helper(self):
		from unittest import mock

		from jarz_pos.api import materials as api

		uploaded, generated = self._rows()
		out, *_ = self._run(["M-UP", "M-GEN"])
		with (
			mock.patch.object(api.materials_service, "manifest_for", return_value={"pages": []}),
			mock.patch.object(
				api.price_sheet_service,
				"load_snapshot",
				return_value={"digest": "d", "pdf_url": "/files/s.pdf", "pages": [{"thumb": "t"}]},
			),
		):
			expected = [api._public_item(uploaded), api._public_item(generated, "ab" * 8)]
		self.assertEqual(out["items"], expected)

	def test_blank_name_uses_fallback_and_greeting_is_null(self):
		out, *_ = self._run(["M-UP"], contact_name="  ", rows=[self._rows()[0]])
		self.assertIsNone(out["greeting_name"])

	def test_unavailable_material_throws(self):
		import frappe

		with self.assertRaises(frappe.ValidationError):
			self._run(["M-UP", "M-GEN"], rows=[self._rows()[0]])

	def test_no_materials_throws(self):
		import frappe

		with self.assertRaises(frappe.ValidationError):
			self._run([])

	def test_gate_refusal_stops_everything(self):
		from unittest import mock

		import frappe

		from jarz_pos.api import materials as api

		with (
			mock.patch.object(api, "_ensure_b2b_access", side_effect=frappe.PermissionError),
			mock.patch.object(frappe, "get_all") as get_all,
		):
			with self.assertRaises(frappe.PermissionError):
				api.preview_material_share("LEAD-1", ["M-UP"])
		get_all.assert_not_called()



class TestLeadOwnedMaterials(unittest.TestCase):
	"""A material with a ``lead`` shows on, and ships to, that lead only."""

	def _row(self, name, lead=None):
		import frappe

		return frappe._dict(
			name=name,
			title=name,
			title_ar="",
			display_title=name,
			material_type="White Label",
			attachment="/files/x.pdf",
			enabled=1,
			is_default=0,
			sort_order=0,
			page_count=1,
			render_status="Ready",
			source_type="Uploaded File",
			lead=lead,
		)

	def _list(self, rows, **kwargs):
		from unittest import mock

		import frappe

		from jarz_pos.api import materials as api

		with (
			mock.patch.object(api, "_ensure_b2b_access"),
			mock.patch.object(api, "_can_edit_sheets", return_value=False),
			mock.patch.object(frappe, "get_all", return_value=rows) as get_all,
		):
			out = api.get_sales_materials(**kwargs)
		return out, get_all.call_args.kwargs

	def test_no_reference_asks_for_the_shared_library_only(self):
		out, call = self._list([self._row("MAT-G")])
		self.assertEqual(call["filters"]["lead"], ["is", "not set"])
		self.assertIsNone(call["or_filters"])
		self.assertIsNone(out["materials"][0]["lead"])

	def test_lead_reference_asks_for_shared_plus_its_own(self):
		out, call = self._list(
			[self._row("MAT-G"), self._row("MAT-L", "LEAD-1")],
			reference_name="LEAD-1",
			reference_doctype="Lead",
		)
		self.assertNotIn("lead", call["filters"])
		self.assertEqual(call["or_filters"], [["lead", "is", "not set"], ["lead", "=", "LEAD-1"]])
		self.assertEqual([m["lead"] for m in out["materials"]], [None, "LEAD-1"])

	def test_reference_doctype_defaults_to_lead(self):
		_, call = self._list([], reference_name="LEAD-9")
		self.assertEqual(call["or_filters"][1], ["lead", "=", "LEAD-9"])

	def test_lead_is_resolved_from_opportunity_and_customer(self):
		from unittest import mock

		import frappe

		from jarz_pos.api import materials as api

		def get_value(doctype, name, fields, as_dict=False):
			if doctype == "Opportunity":
				return frappe._dict(opportunity_from="Lead", party_name="LEAD-2")
			return "LEAD-3"

		with mock.patch.object(frappe, "db", mock.Mock(get_value=get_value), create=True):
			self.assertEqual(api._resolve_lead("Opportunity", "OPP-1"), "LEAD-2")
			self.assertEqual(api._resolve_lead("Customer", "C-1"), "LEAD-3")
			self.assertEqual(api._resolve_lead("Lead", "LEAD-1"), "LEAD-1")
			self.assertIsNone(api._resolve_lead("Lead", ""))

	def test_opportunity_not_from_a_lead_has_no_lead(self):
		from unittest import mock

		import frappe

		from jarz_pos.api import materials as api

		row = frappe._dict(opportunity_from="Customer", party_name="C-1")
		with mock.patch.object(frappe, "db", mock.Mock(get_value=lambda *a, **k: row), create=True):
			self.assertIsNone(api._resolve_lead("Opportunity", "OPP-1"))

	def test_share_refused_for_another_leads_material(self):
		from unittest import mock

		import frappe

		from jarz_pos.api import materials as api

		rows = [self._row("MAT-G"), self._row("MAT-L", "LEAD-1")]
		with (
			mock.patch.object(api, "_ensure_b2b_access"),
			mock.patch.object(api, "_ensure_reference"),
			mock.patch.object(frappe, "get_all", return_value=rows),
			mock.patch.object(frappe, "db", mock.Mock(), create=True),
		):
			for fn in (api.create_material_share, api.preview_material_share):
				with self.subTest(fn=fn.__name__):
					with self.assertRaises(frappe.ValidationError) as ctx:
						fn("LEAD-2", ["MAT-G", "MAT-L"], "Lead")
					self.assertIn("MAT-L", str(ctx.exception))

	def test_own_and_shared_materials_pass_the_check(self):
		from jarz_pos.api import materials as api

		found = {"MAT-G": self._row("MAT-G"), "MAT-L": self._row("MAT-L", "LEAD-1")}
		api._ensure_materials_for_lead(found, "Lead", "LEAD-1")

	def test_customer_of_another_lead_is_refused(self):
		from unittest import mock

		import frappe

		from jarz_pos.api import materials as api

		found = {"MAT-L": self._row("MAT-L", "LEAD-1")}
		db = mock.Mock(get_value=lambda *a, **k: "LEAD-2")
		with mock.patch.object(frappe, "db", db, create=True):
			with self.assertRaises(frappe.ValidationError):
				api._ensure_materials_for_lead(found, "Customer", "C-1")


if __name__ == "__main__":
	unittest.main()
