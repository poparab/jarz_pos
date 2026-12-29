"""Tests for the Tiramisu SOPs in ``scripts/seed_recipe_sops.py``.

The recipes are data, but the data carries the kitchen's method, so the tests
render each SOP through the same pure renderer the Production Board uses,
against component maps that match the per-jar BOM figures.  If a token is
mistyped, an item code drifts from the BOM, or a unit stops converting, the
step comes back with a ``{{item:...}}`` still in it and these fail.

``seed_recipe_sops`` imports ``frappe`` at module level, so this module runs on
the bench like the rest of the suite; nothing here touches a database.
"""

import unittest
from unittest.mock import MagicMock, patch

JARS = 10

# Per-jar BOM lines in Kg (the stock UOM), per the owner's 2026-12-06 method:
# liquid coffee Large 31.2 g / Medium 21.6 g = 3 x the grinds, sugar = 20 % of
# the liquid, cream 97 / 70 g = mix + 25 % of the liquid; the savoiardi are
# laid in two layers.  Small is exactly 2/3 of Medium.
MEDIUM = {
	"Coffee beans": 0.0072014,
	"powder sugar": 0.0043208,
	"Cheesecake Mix": 0.0646,
	"Savoiardi": 0.035475,
	"coco powder": 0.002,
}
BOM_PER_JAR = {
	"Tiramisu Large": {
		"Coffee beans": 0.008275,
		"powder sugar": 0.004965,
		"Cheesecake Mix": 0.0892,
		"Savoiardi": 0.038009,
		"coco powder": 0.003,
	},
	"Tiramisu Medium": MEDIUM,
	"Tiramisu Small": {code: qty * 2 / 3 for code, qty in MEDIUM.items()},
	"Carrot cake Large": {"Carrot Cake": 0.070, "Cheesecake Mix": 0.098},
	"Carrot cake Medium": {"Carrot Cake": 0.064, "Cheesecake Mix": 0.079},
}


def render_recipe(item_code, jars=JARS):
	from jarz_pos.scripts import seed_recipe_sops as seed
	from jarz_pos.services.sop_rendering import render_sop

	recipe = next(r for r in seed.RECIPES if r["item_code"] == item_code)
	qty = BOM_PER_JAR[item_code]
	rendered = render_sop(
		recipe,
		batches=jars,
		units=jars,
		component_qty_map=qty,
		uom_map={code: "Kg" for code in qty},
		name_map={code: code for code in qty},
	)
	return recipe, rendered


def step_text(rendered, number):
	step = rendered["steps"][number - 1]
	return f"{step['title']}\n{step['instruction_html']}"


def english(rendered, number):
	return step_text(rendered, number).split("\n")[1]


class TestTiramisuRecipes(unittest.TestCase):
	def test_the_three_jar_sizes_are_seeded_and_the_old_single_recipe_is_gone(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		codes = [r["item_code"] for r in seed.RECIPES if r["item_code"].startswith("Tiramisu")]
		self.assertEqual(["Tiramisu Bowl", "Tiramisu Large", "Tiramisu Medium", "Tiramisu Small"], sorted(codes))
		self.assertFalse(hasattr(seed, "TIRAMISU_ASSEMBLY"))

	def test_versions_were_bumped_so_the_old_per_size_sops_stay_on_file(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		versions = {
			r["item_code"]: r["version"] for r in seed.RECIPES if r["item_code"].startswith("Tiramisu")
		}
		self.assertEqual({"Tiramisu Bowl": 1, "Tiramisu Large": 6, "Tiramisu Medium": 7, "Tiramisu Small": 5}, versions)

	def test_all_sizes_share_the_same_steps_word_for_word(self):
		# The recipe sheet merges SOPs whose steps are identical; the sizes are
		# made together, so one difference would split the sheet in three.
		from jarz_pos.scripts import seed_recipe_sops as seed

		large, medium, small = (
			next(r for r in seed.RECIPES if r["item_code"] == code)["steps"]
			for code in ("Tiramisu Large", "Tiramisu Medium", "Tiramisu Small")
		)
		self.assertEqual(large, medium)
		self.assertEqual(large, small)
		self.assertEqual(5, len(large))

	def test_no_recipe_leaves_a_token_unresolved(self):
		for item_code in BOM_PER_JAR:
			_, rendered = render_recipe(item_code)
			self.assertEqual([], rendered["unresolved_tokens"], item_code)
			for step in rendered["steps"]:
				self.assertNotIn("{{", step["title"] + step["instruction_html"], item_code)

	def test_the_bom_matches_the_jar_spec(self):
		# The spec derives every figure from the liquid target; the BOM lines
		# production gets must agree with it line for line.
		from jarz_pos.scripts import seed_recipe_sops as seed

		for item_code, portions in seed.TIRAMISU_JAR_PORTIONS.items():
			spec = seed.tiramisu_jar_spec(portions)
			bom = BOM_PER_JAR[item_code]
			self.assertAlmostEqual(spec["grinds"], bom["Coffee beans"] * 1000, places=3, msg=item_code)
			self.assertAlmostEqual(spec["sugar"], bom["powder sugar"] * 1000, places=3, msg=item_code)
			self.assertAlmostEqual(spec["mix"], bom["Cheesecake Mix"] * 1000, places=2, msg=item_code)
			self.assertAlmostEqual(spec["savoiardi"], bom["Savoiardi"] * 1000, places=3, msg=item_code)
			self.assertAlmostEqual(spec["cocoa"], bom["coco powder"] * 1000, places=3, msg=item_code)

	def test_large_run_of_ten_jars(self):
		_, rendered = render_recipe("Tiramisu Large")

		self.assertEqual(
			"Brew 82.7 g of coffee grinds with 413.7 g of water (1 to 5). It gives "
			"248.2 g of liquid coffee. Weigh the liquid: if it is short brew a little "
			"more, if it is over keep only 248.2 g.",
			english(rendered, 1),
		)
		self.assertEqual(
			"When the coffee is done, dissolve 49.6 g of powder sugar in it (20% of "
			"the liquid), then let it cool.",
			english(rendered, 2),
		)
		self.assertEqual(
			"Mix 78 g of the sweet coffee into 892 g of "
			"cheesecake mix = 970 g of cream. The rest of the sweet coffee (219.9 g) "
			"is for the savoiardi.",
			english(rendered, 3),
		)

	def test_medium_run_of_ten_jars(self):
		_, rendered = render_recipe("Tiramisu Medium")

		self.assertIn("72 g of coffee grinds with 360.1 g of water", english(rendered, 1))
		self.assertIn("216 g of liquid coffee", english(rendered, 1))
		self.assertIn("dissolve 43.2 g of powder sugar", english(rendered, 2))
		self.assertIn("Mix 54 g of the sweet coffee", english(rendered, 3))
		self.assertIn("646 g of cheesecake mix = 700 g of cream", english(rendered, 3))
		self.assertIn("(205.2 g) is for the savoiardi", english(rendered, 3))

	def test_small_run_of_ten_jars(self):
		_, rendered = render_recipe("Tiramisu Small")

		self.assertIn("48 g of coffee grinds with 240 g of water", english(rendered, 1))
		self.assertIn("144 g of liquid coffee", english(rendered, 1))
		self.assertIn("dissolve 28.8 g of powder sugar", english(rendered, 2))
		self.assertIn("Mix 36 g of the sweet coffee", english(rendered, 3))
		self.assertIn("430.7 g of cheesecake mix = 466.7 g of cream", english(rendered, 3))
		self.assertIn("(136.8 g) is for the savoiardi", english(rendered, 3))

	def test_sweet_coffee_splits_exactly_into_cream_and_savoiardi(self):
		# liquid + sugar = cream share + savoiardi share, per jar, every size.
		from jarz_pos.scripts import seed_recipe_sops as seed

		for item_code, portions in seed.TIRAMISU_JAR_PORTIONS.items():
			spec = seed.tiramisu_jar_spec(portions)
			self.assertAlmostEqual(
				spec["liquid"] + spec["sugar"], spec["cream_coffee"] + spec["savoiardi_coffee"], msg=item_code
			)
			self.assertAlmostEqual(spec["liquid"] * 0.2, spec["sugar"], msg=item_code)
			self.assertAlmostEqual(spec["savoiardi"] * 16.2 / 28, spec["savoiardi_coffee"], msg=item_code)
			self.assertAlmostEqual(spec["grinds"] * 5, spec["water"], msg=item_code)

	def test_run_totals_scale_with_the_jar_count(self):
		_, one = render_recipe("Tiramisu Medium", jars=1)
		_, ten = render_recipe("Tiramisu Medium", jars=10)

		self.assertIn("7.2 g of coffee grinds with 36 g of water", english(one, 1))
		self.assertIn("21.6 g of liquid coffee", english(one, 1))
		self.assertIn("72 g of coffee grinds with 360.1 g of water", english(ten, 1))
		self.assertIn("216 g of liquid coffee", english(ten, 1))

	def test_the_jar_step_quotes_one_jar_whatever_the_run(self):
		expectations = {
			"Tiramisu Large": ("19 g", "11 g", "97 g", "3 g"),
			"Tiramisu Medium": ("17.7 g", "10.3 g", "70 g", "2 g"),
			"Tiramisu Small": ("11.8 g", "6.8 g", "46.7 g", "1.3 g"),
		}
		for item_code, (savoiardi, syrup, cream, cocoa) in expectations.items():
			for jars in (1, 10):
				_, rendered = render_recipe(item_code, jars=jars)
				self.assertEqual(
					f"Two layers, each {savoiardi} savoiardi + {syrup} coffee, then {cream} cream, "
					f"then {cocoa} cocoa on top.",
					english(rendered, 4),
					(item_code, jars),
				)

	def test_arabic_lines_carry_the_same_figures(self):
		_, rendered = render_recipe("Tiramisu Large")
		arabic = step_text(rendered, 1).split("\n")[2]
		for figure in ("82.7 g", "413.7 g", "248.2 g"):
			self.assertIn(figure, arabic)
		arabic = step_text(rendered, 3).split("\n")[2]
		for figure in ("78 g", "892 g", "970 g", "219.9 g"):
			self.assertIn(figure, arabic)

	def test_notes_keep_the_per_jar_spec(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		recipe = next(r for r in seed.RECIPES if r["item_code"] == "Tiramisu Small")
		self.assertIn("grinds 4.8 g, water 24 g, liquid coffee 14.4 g, sugar 2.9 g", recipe["notes"])
		self.assertIn("into the cream 3.6 g, sweet coffee onto the savoiardi 13.7 g", recipe["notes"])
		self.assertIn("cheesecake mix 43.1 g, cream 46.7 g, savoiardi 23.6 g, cocoa 1.3 g", recipe["notes"])

	def test_the_liquid_coffee_weigh_in_has_no_fixed_bounds(self):
		# The figure scales with the run, so a min/max would reject real runs.
		recipe, rendered = render_recipe("Tiramisu Large")
		raw = recipe["steps"][0]
		self.assertEqual("Number", raw["capture_type"])
		self.assertEqual("Liquid coffee weighed (g)", raw["capture_label"])
		self.assertNotIn("capture_min", raw)
		self.assertNotIn("capture_max", raw)

	def test_every_step_is_bilingual_and_needs_confirmation(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		for recipe in seed.TIRAMISU_SOPS:
			for step in recipe["steps"]:
				english_text, _, arabic = step["instruction"].partition("\n")
				self.assertTrue(english_text.strip() and arabic.strip(), step["title"])
				self.assertEqual(english_text.count("{{"), arabic.count("{{"), step["title"])
				self.assertEqual(1, step["requires_confirmation"])

	def test_bowl_steps_are_fixed_and_jar_steps_per_unit(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		modes = [s["scaling_mode"] for s in seed.TIRAMISU_STEPS]
		self.assertEqual(["Fixed", "Fixed", "Fixed", "Per Unit", "Per Unit"], modes)

	def test_each_sop_gets_its_own_copy_of_the_steps(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		first, second = seed.TIRAMISU_SOPS[0]["steps"], seed.TIRAMISU_SOPS[1]["steps"]
		self.assertIsNot(first[0], second[0])

	def test_notes_record_the_owner_method_date(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		for recipe in seed.TIRAMISU_SOPS:
			self.assertIn("2026-12-06", recipe["notes"])
			self.assertIn("2026-11-07", recipe["notes"])
			self.assertIn("2026-10-08", recipe["notes"])


# One BOM batch per base, as on production 2026-10-08 (eggs in piece, the rest
# in Kg), with the batch yield in Kg.
BASE_BOMS = {
	"Cheesecake Mix": (
		9.52,
		{
			"Remas cheese": 2.5,
			"milkana cheese": 2.5,
			"powder sugar": 1.5,
			"kamina vanilla": 0.02,
			"dr baker cream": 3.0,
		},
	),
	# Original Fudge Cake recipe (BOM-Fudge Cake-004) scaled 1.5x to 45 eggs -> 13.887 Kg.
	"Fudge Cake": (
		13.887,
		{
			"eggs": 45,
			"sugar": 3.75,
			"kamina vanilla": 0.027,
			"flour": 2.7,
			"coco powder": 0.57,
			"baking powder": 0.12,
			"oil": 2.25,
			"Water (tap)": 2.25,
		},
	),
	"Red Velvet Cake": (
		9.278,
		{
			"sugar": 2.5,
			"eggs": 30,
			"kamina vanilla": 0.018,
			"flour": 2.1,
			"baking powder": 0.08,
			"coco powder": 0.05,
			"red color": 0.03,
			"oil": 1.5,
			"Water (tap)": 1.5,
		},
	),
	"Savoiardi": (
		2.5,
		{
			"eggs": 30,
			"sugar": 0.9,
			"kamina vanilla": 0.012,
			"Salt": 0.004,
			"flour": 0.48,
			"Cornstarch": 0.2,
			"baking powder": 0.003,
			"Glucose honey": 0.025,
		},
	),
	"Sponge Cake": (
		4.0,
		{
			"eggs": 45,
			"sugar": 1.26,
			"Salt": 0.005,
			"kamina vanilla": 0.05,
			"flour": 1.05,
			"Cornstarch": 0.21,
			"baking powder": 0.009,
			"oil": 0.18,
		},
	),
	# BOM-Chocolate ganache-005 (ganache B, owner 2026-11-05): 7.074 Kg.
	"Chocolate ganache": (
		7.074,
		{
			"Belcolade Belgian chocolate 60%": 2.0,
			"Belcolade Milk Chocolate": 1.0,
			"dr baker cream": 3.0,
			"fresh milk": 0.75,
			"Glucose honey": 0.283,
			"Salt": 0.007,
			"kamina vanilla": 0.034,
		},
	),
	# BOM-Cocoa soak syrup-001 (S1-L, owner 2026-11-07): 1.824 Kg.
	"Cocoa soak syrup": (
		1.824,
		{
			"Water (tap)": 1.26,
			"sugar": 0.36,
			"Glucose honey": 0.12,
			"coco powder": 0.072,
			"Salt": 0.006,
			"kamina vanilla": 0.006,
		},
	),
}


def render_base(item_code, batches=1):
	from jarz_pos.scripts import seed_recipe_sops as seed
	from jarz_pos.services.sop_rendering import render_sop

	recipe = next(r for r in seed.RECIPES if r["item_code"] == item_code)
	_, qty = BASE_BOMS[item_code]
	return render_sop(
		recipe,
		batches=batches,
		units=batches,
		component_qty_map=qty,
		uom_map={code: ("piece" if code == "eggs" else "Kg") for code in qty},
		name_map={code: code for code in qty},
	)


class TestBaseRecipes(unittest.TestCase):
	def test_bases_were_bumped_to_version_two(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		versions = {r["item_code"]: r["version"] for r in seed.RECIPES if r["item_code"] in BASE_BOMS}
		# Fudge Cake is v5 (reverted to the original 5-step recipe, scaled 1.5x to 45 eggs).
		# The ganache had no SOP before ganache B, so it starts at v1.
		self.assertEqual(
			{
				**{code: 2 for code in BASE_BOMS},
				"Fudge Cake": 5,
				"Chocolate ganache": 1,
				"Cocoa soak syrup": 1,
			},
			versions,
		)

	def test_no_base_leaves_a_token_unresolved(self):
		for item_code in BASE_BOMS:
			for batches in (1, 1.5):
				rendered = render_base(item_code, batches)
				self.assertEqual([], rendered["unresolved_tokens"], item_code)
				for step in rendered["steps"]:
					self.assertNotIn("{{", step["title"] + step["instruction_html"], item_code)

	def test_every_bom_line_is_quoted_somewhere(self):
		# A BOM line the steps never mention is an ingredient the bench is not
		# told when to add.
		from jarz_pos.scripts import seed_recipe_sops as seed

		for item_code, (_, lines) in BASE_BOMS.items():
			recipe = next(r for r in seed.RECIPES if r["item_code"] == item_code)
			text = " ".join(s["instruction"] for s in recipe["steps"])
			for code in lines:
				self.assertIn("{{item:" + code + "|", text, (item_code, code))

	def test_no_static_batch_figure_survived(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		stale = ("2.5 kg", "1.5 kg", "3.750", "2.700", "2.250", "3.150", "450 g", "1050 g", "1260 g")
		for recipe in seed.RECIPES:
			if recipe["item_code"] not in BASE_BOMS:
				continue
			for step in recipe["steps"]:
				for figure in stale:
					self.assertNotIn(figure, step["instruction"], (recipe["item_code"], figure))

	def test_cheesecake_mix_one_batch(self):
		rendered = render_base("Cheesecake Mix")
		first = rendered["steps"][0]["instruction_html"]
		self.assertIn("2500 g Milkana + 2500 g Remas, 1500 g powder sugar, 20 g vanilla", first)
		self.assertIn("6520 g in the bowl", first)
		self.assertIn("3000 g dr baker cream", rendered["steps"][2]["instruction_html"])

	def test_cheesecake_mix_scales_with_the_run(self):
		# 19.04 Kg typed on the Bases tab = two batches.
		rendered = render_base("Cheesecake Mix", batches=2)
		self.assertIn("13040 g in the bowl", rendered["steps"][0]["instruction_html"])
		self.assertIn("6000 g dr baker cream", rendered["steps"][2]["instruction_html"])

	def test_the_weigh_in_capture_has_no_fixed_bounds(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		step = next(r for r in seed.RECIPES if r["item_code"] == "Cheesecake Mix")["steps"][0]
		self.assertEqual("Total weighed into bowl (g)", step["capture_label"])
		self.assertNotIn("capture_min", step)
		self.assertNotIn("capture_max", step)

	def test_cakes_follow_the_bom_not_the_manual_batch(self):
		fudge = render_base("Fudge Cake")
		self.assertEqual(5, len(fudge["steps"]))
		self.assertIn("beat 45 eggs + 3750 g sugar + 27 g vanilla", fudge["steps"][0]["instruction_html"])
		self.assertIn(
			"2700 g flour, 120 g baking powder, 570 g cocoa powder", fudge["steps"][1]["instruction_html"]
		)
		self.assertIn("Mix 2250 g oil with 2250 g boiling water", fudge["steps"][2]["instruction_html"])
		self.assertNotIn("baking soda", " ".join(s["instruction_html"] for s in fudge["steps"]))

		velvet = render_base("Red Velvet Cake", batches=1.5)
		self.assertIn("beat 45 eggs + 3750 g sugar", velvet["steps"][0]["instruction_html"])
		self.assertIn("45 g red colour", velvet["steps"][1]["instruction_html"])

	def test_savoiardi_splits_the_sugar_in_half(self):
		rendered = render_base("Savoiardi")
		self.assertIn("Separate 30 eggs", rendered["steps"][0]["instruction_html"])
		self.assertIn("900 g sugar into two halves of 450 g", rendered["steps"][0]["instruction_html"])
		self.assertIn(
			"add 450 g sugar, 25 g glucose honey and 12 g vanilla", rendered["steps"][1]["instruction_html"]
		)
		self.assertIn("other 450 g sugar", rendered["steps"][3]["instruction_html"])
		self.assertIn("4 g salt", rendered["steps"][7]["instruction_html"])

	def test_sponge_quotes_eggs_as_a_count(self):
		rendered = render_base("Sponge Cake", batches=0.5)
		self.assertIn("Whip 22.5 eggs with 630 g sugar", rendered["steps"][2]["instruction_html"])
		self.assertIn("90 g oil", rendered["steps"][4]["instruction_html"])

	def test_every_base_step_is_bilingual_with_figures_in_both(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		for recipe in seed.RECIPES:
			if recipe["item_code"] not in BASE_BOMS:
				continue
			for step in recipe["steps"]:
				english, _, arabic = step["instruction"].partition("\n")
				self.assertTrue(english.strip() and arabic.strip(), step["title"])
				self.assertEqual(english.count("{{"), arabic.count("{{"), step["title"])

	def test_ganache_one_batch(self):
		rendered = render_base("Chocolate ganache")
		first = rendered["steps"][0]["instruction_html"]
		self.assertIn("2000 g dark chocolate 60% + 1000 g milk chocolate = 3000 g", first)
		self.assertIn(
			"3000 g cream, 750 g fresh milk and 283 g glucose", rendered["steps"][1]["instruction_html"]
		)
		self.assertIn("34 g vanilla and 7 g salt", rendered["steps"][3]["instruction_html"])
		blend = rendered["steps"][4]
		self.assertEqual((35, 40), (blend["capture_min"], blend["capture_max"]))

	def test_ganache_scales_with_the_run(self):
		# 3.537 Kg typed on the Bases tab = half a batch.
		rendered = render_base("Chocolate ganache", batches=0.5)
		self.assertIn("= 1500 g", rendered["steps"][0]["instruction_html"])
		self.assertIn("375 g fresh milk", rendered["steps"][1]["instruction_html"])

	def test_soak_syrup_one_batch(self):
		rendered = render_base("Cocoa soak syrup")
		second = rendered["steps"][1]["instruction_html"]
		self.assertIn("Mix 72 g cocoa into 360 g sugar", second)
		self.assertIn("1260 g water, 120 g glucose and 6 g salt", second)
		self.assertIn("until the syrup weighs 1824 g plus the pot", rendered["steps"][3]["instruction_html"])
		cool = rendered["steps"][4]
		self.assertEqual((40, 50), (cool["capture_min"], cool["capture_max"]))

	def test_shared_cake_steps_are_separate_copies(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		self.assertIsNot(seed.FUDGE_CAKE["steps"][1], seed.RED_VELVET_CAKE["steps"][0])


# Molten jar BOM lines in Kg with the 15% soak (owner, 2026-11-07): soak =
# 0.15 x the cake line, ganache unchanged.
MOLTEN_BOMS = {
	"Molten Large": {"Fudge Cake": 0.105, "Cocoa soak syrup": 0.01575, "Chocolate ganache": 0.075},
	"Molten Medium": {"Fudge Cake": 0.075, "Cocoa soak syrup": 0.01125, "Chocolate ganache": 0.045},
	"Molten Small": {"Fudge Cake": 0.05, "Cocoa soak syrup": 0.0075, "Chocolate ganache": 0.03},
}


def render_molten(item_code, jars=10):
	from jarz_pos.scripts import seed_recipe_sops as seed
	from jarz_pos.services.sop_rendering import render_sop

	recipe = next(r for r in seed.RECIPES if r["item_code"] == item_code)
	qty = MOLTEN_BOMS[item_code]
	return recipe, render_sop(
		recipe,
		batches=jars,
		units=jars,
		component_qty_map=qty,
		uom_map={code: "Kg" for code in qty},
		name_map={code: code for code in qty},
	)


class TestMoltenSoak(unittest.TestCase):
	def test_three_sizes_share_the_steps_word_for_word(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		steps = [next(r for r in seed.RECIPES if r["item_code"] == code)["steps"] for code in MOLTEN_BOMS]
		self.assertEqual(steps[0], steps[1])
		self.assertEqual(steps[0], steps[2])
		self.assertIsNot(steps[0][0], steps[1][0])

	def test_every_token_resolves(self):
		for code in MOLTEN_BOMS:
			_, rendered = render_molten(code)
			self.assertEqual([], rendered["unresolved_tokens"], code)

	def test_ten_medium_jars(self):
		_, rendered = render_molten("Molten Medium")
		tray = rendered["steps"][0]["instruction_html"]
		self.assertIn("Spread 750 g cake", tray)
		self.assertIn("Pour half of 112.5 g syrup", tray)

	def test_one_jar_line_per_size(self):
		for code, soaked, ganache in (
			("Molten Large", "120.8 g", "75 g"),
			("Molten Medium", "86.2 g", "45 g"),  # 86.25 in binary floating point
			("Molten Small", "57.5 g", "30 g"),
		):
			_, rendered = render_molten(code)
			fill = rendered["steps"][2]["instruction_html"]
			self.assertIn(f"Each jar: {soaked} soaked cake, then {ganache} ganache", fill, code)

	def test_soak_is_fifteen_percent_of_the_cake(self):
		for lines in MOLTEN_BOMS.values():
			self.assertAlmostEqual(0.15, lines["Cocoa soak syrup"] / lines["Fudge Cake"])

	def test_every_step_is_bilingual_with_equal_tokens(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		for step in seed.MOLTEN_STEPS:
			english, _, arabic = step["instruction"].partition("\n")
			self.assertTrue(english.strip() and arabic.strip(), step["title"])
			self.assertEqual(english.count("{{"), arabic.count("{{"), step["title"])

	def test_molten_needs_the_soak_line(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		for code in MOLTEN_BOMS:
			recipe = next(r for r in seed.RECIPES if r["item_code"] == code)
			self.assertEqual(["Cocoa soak syrup"], recipe["requires_bom_lines"])


MANGO_MEDIUM = {"Mango mix": 0.0735, "Cheesecake Mix": 0.0495, "Savoiardi": 0.022}
MANGO_BOMS = {
	"Mango Large": {"Mango mix": 0.107, "Cheesecake Mix": 0.065, "Savoiardi": 0.032},
	"Mango Medium": MANGO_MEDIUM,
	"Mango Small": {code: qty * 2 / 3 for code, qty in MANGO_MEDIUM.items()},
}


def render_mango(item_code, jars=JARS):
	from jarz_pos.scripts import seed_recipe_sops as seed
	from jarz_pos.services.sop_rendering import render_sop

	recipe = next(r for r in seed.RECIPES if r["item_code"] == item_code)
	qty = MANGO_BOMS[item_code]
	return render_sop(
		recipe,
		batches=jars,
		units=jars,
		component_qty_map=qty,
		uom_map={code: "Kg" for code in qty},
		name_map={code: code for code in qty},
	)


BOWL_BOM = {
	"Savoiardi": 0.48,
	"Coffee beans": 0.139519,
	"powder sugar": 0.083719,
	"Cheesecake Mix": 1.0982,
	"coco powder": 0.01,
}


def render_bowl(bowls):
	from jarz_pos.scripts import seed_recipe_sops as seed
	from jarz_pos.services.sop_rendering import render_sop

	return render_sop(
		seed.TIRAMISU_BOWL_SOP,
		batches=bowls,
		units=bowls,
		component_qty_map=BOWL_BOM,
		uom_map={code: "Kg" for code in BOWL_BOM},
		name_map={code: code for code in BOWL_BOM},
	)


class TestTiramisuBowl(unittest.TestCase):
	def test_registered_with_its_own_steps(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		bowl = next(r for r in seed.RECIPES if r["item_code"] == "Tiramisu Bowl")
		medium = next(r for r in seed.RECIPES if r["item_code"] == "Tiramisu Medium")
		# Different steps, so the recipe sheet never merges it into the jars.
		self.assertNotEqual(bowl["steps"], medium["steps"])

	def test_coffee_shares_use_all_the_sweet_coffee(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		self.assertAlmostEqual(
			seed.BOWL_CREAM_COFFEE_FACTOR + seed.BOWL_SAVOIARDI_COFFEE_FACTOR, 3.6, places=6
		)

	def test_every_token_resolves(self):
		self.assertEqual([], render_bowl(1)["unresolved_tokens"])

	def test_one_bowl_is_17_jars_of_cream_and_20_jars_of_soak(self):
		steps = render_bowl(1)["steps"]
		self.assertIn("Brew 139.5 g of coffee grinds", steps[0]["instruction_html"])
		cream = steps[2]["instruction_html"]
		self.assertIn("Mix 91.8 g of the sweet coffee into 1098.2 g of cheesecake mix = 1190 g of cream", cream)
		self.assertIn("(410.5 g) is for the savoiardi", cream)
		build = steps[3]["instruction_html"]
		self.assertIn("Layer 1: 240 g savoiardi soaked with 205.2 g coffee, then 595 g cream", build)
		self.assertIn("Dust 10 g cocoa on top", build)

	def test_build_step_is_per_bowl_whatever_the_run(self):
		build = render_bowl(3)["steps"][3]["instruction_html"]
		self.assertIn("Layer 1: 240 g savoiardi soaked with 205.2 g coffee, then 595 g cream", build)
		self.assertIn("Mix 275.4 g", render_bowl(3)["steps"][2]["instruction_html"])


class TestMangoOneBowl(unittest.TestCase):
	def test_three_sizes_share_the_steps_word_for_word(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		steps = [next(r for r in seed.RECIPES if r["item_code"] == code)["steps"] for code in MANGO_BOMS]
		self.assertEqual(steps[0], steps[1])
		self.assertEqual(steps[0], steps[2])
		self.assertIsNot(steps[0][0], steps[1][0])

	def test_every_token_resolves(self):
		for code in MANGO_BOMS:
			self.assertEqual([], render_mango(code)["unresolved_tokens"], code)

	def test_ten_medium_jars_make_one_bowl(self):
		bowl = render_mango("Mango Medium")["steps"][0]["instruction_html"]
		self.assertIn("Weigh 735 g of mango mix", bowl)
		self.assertIn("Stir 135 g of it into 495 g of cheesecake mix = 630 g of mango cream", bowl)
		self.assertIn("(600 g) for the mango layers", bowl)

	def test_one_jar_line_per_size(self):
		for code, layers, layer, cream, savoiardi in (
			# Medium and Small exactly as the owner wrote them.
			("Mango Medium", "60 g", "30 g", "63 g", "22 g"),
			("Mango Small", "40 g", "20 g", "42 g", "14.7 g"),
			# Large at the one-bowl ratio: 17.7 g in the cream, not 17.
			("Mango Large", "89.3 g", "44.6 g", "82.7 g", "32 g"),
		):
			fill = render_mango(code)["steps"][1]["instruction_html"]
			self.assertIn(
				f"{savoiardi} savoiardi (two layers), {layers} mango mix (two layers of "
				f"{layer}), {cream} mango cream",
				fill,
				code,
			)

	def test_the_jar_keeps_its_bom_mango(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		for lines in MANGO_BOMS.values():
			stirred = lines["Cheesecake Mix"] * seed.MANGO_CREAM_SHARE
			self.assertGreater(lines["Mango mix"] - stirred, 0)
		self.assertAlmostEqual(0.0495 * seed.MANGO_CREAM_SHARE, 0.0135)

	def test_every_step_is_bilingual_and_needs_confirmation(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		for step in seed.MANGO_STEPS:
			english_line, arabic_line = step["instruction"].split("\n")
			self.assertEqual(english_line.count("{{"), arabic_line.count("{{"), step["title"])
			self.assertEqual(1, step["requires_confirmation"])


HOT_CHOCOLATE_BOMS = {
	"Hot Chocolate Base": {
		"Belcolade Belgian chocolate 60%": 0.96,
		"Belcolade Milk Chocolate": 0.64,
		"Almarai cream": 0.8,
		"fresh milk": 0.64,
		"coco powder": 0.128,
		"Cornstarch": 0.096,
		"Salt": 0.01,
		"kamina vanilla": 0.016,
	},
	"Hot Chocolate Classic": {"Hot Chocolate Base": 0.102, "Marshmallow": 0.015},
}


class TestHotChocolate(unittest.TestCase):
	def _render(self, item_code, batches=1):
		from jarz_pos.scripts import seed_recipe_sops as seed
		from jarz_pos.services.sop_rendering import render_sop

		qty = HOT_CHOCOLATE_BOMS[item_code]
		return render_sop(
			next(r for r in seed.RECIPES if r["item_code"] == item_code),
			batches=batches,
			units=batches,
			component_qty_map=qty,
			uom_map={code: "Kg" for code in qty},
			name_map={code: code for code in qty},
		)

	def test_every_token_resolves(self):
		for item_code in HOT_CHOCOLATE_BOMS:
			self.assertEqual([], self._render(item_code, 2)["unresolved_tokens"], item_code)

	def test_one_batch_fills_thirty_cups(self):
		base = sum(HOT_CHOCOLATE_BOMS["Hot Chocolate Base"].values()) * 0.93
		self.assertEqual(30, round(base / HOT_CHOCOLATE_BOMS["Hot Chocolate Classic"]["Hot Chocolate Base"], 1))
		self.assertIn("Chop 960 g dark chocolate", self._render("Hot Chocolate Base")["steps"][0]["instruction_html"])

	def test_the_fill_weight_stays_per_cup(self):
		steps = self._render("Hot Chocolate Classic", 30)["steps"]
		self.assertIn("Pipe 102 g of base", steps[0]["instruction_html"])
		self.assertIn("15 g marshmallow", steps[3]["instruction_html"])


class TestItemsFilter(unittest.TestCase):
	def test_parse_items(self):
		from jarz_pos.scripts.seed_recipe_sops import _parse_items

		self.assertIsNone(_parse_items(None))
		self.assertIsNone(_parse_items(""))
		self.assertIsNone(_parse_items([]))
		self.assertEqual(["A", "B"], _parse_items("A, B ,,A"))
		self.assertEqual(["A", "B"], _parse_items(["A", " B", "A"]))

	def _run(self, bom="BOM-X", bom_lines=True, **kwargs):
		from jarz_pos.scripts import seed_recipe_sops as seed

		with (
			patch.object(seed, "frappe") as mock_frappe,
			patch.object(seed, "_default_bom", return_value=bom),
		):
			mock_frappe.db.exists.side_effect = lambda doctype, *a, **k: doctype != "BOM Item" or bom_lines
			mock_frappe.db.get_value.return_value = None
			mock_frappe.new_doc.return_value = MagicMock(name="doc")
			result = seed.run(dry_run=True, **kwargs)
		return result, mock_frappe

	def test_default_seeds_every_recipe(self):
		from jarz_pos.scripts import seed_recipe_sops as seed

		result, _ = self._run()
		self.assertEqual(len(seed.RECIPES) + len(seed.BOOK_RECIPES), len(result["created"]))

	def test_comma_separated_string_restricts_the_run(self):
		result, _ = self._run(items="Tiramisu Large,Tiramisu Small")
		self.assertEqual(["Tiramisu Large", "Tiramisu Small"], sorted(result["created"]))

	def test_a_list_restricts_the_run(self):
		result, _ = self._run(items=["Savoiardi"])
		self.assertEqual(["Savoiardi"], result["created"])

	def test_an_unknown_code_is_reported_not_silently_ignored(self):
		result, _ = self._run(items="Tiramisu Large,Nope")
		self.assertEqual(["Tiramisu Large"], result["created"])
		self.assertEqual(["Nope"], result["unmatched"])

	def test_molten_waits_for_the_soak_line_on_the_jar_bom(self):
		result, _ = self._run(bom_lines=False, items="Molten Medium,Cocoa soak syrup")
		self.assertEqual(["Cocoa soak syrup"], result["created"])
		self.assertEqual(
			[{"item_code": "Molten Medium", "reason": "default BOM has no Cocoa soak syrup line yet"}],
			result["skipped"],
		)

	def test_molten_seeds_once_the_soak_line_is_there(self):
		result, _ = self._run(items="Molten Large,Molten Medium,Molten Small")
		self.assertEqual(["Molten Large", "Molten Medium", "Molten Small"], result["created"])

	def test_no_default_bom_also_holds_molten_back(self):
		result, _ = self._run(bom=None, items="Molten Small")
		self.assertEqual([], result["created"])
		self.assertEqual("Molten Small", result["skipped"][0]["item_code"])



class TestCarrotJars(unittest.TestCase):
	def _layers(self, item_code):
		import re

		_recipe, rendered = render_recipe(item_code)
		grams = []
		for step in rendered["steps"][:-1]:
			self.assertNotIn("{{", step["instruction_html"])
			grams.append(re.findall(r"\d+(?:\.\d+)?", step["instruction_html"].split("\n")[0])[0])
		return grams

	def test_large_layers(self):
		self.assertEqual(["12", "35", "43", "35", "43"], self._layers("Carrot cake Large"))

	def test_medium_layers(self):
		self.assertEqual(["9", "32", "35", "32", "35"], self._layers("Carrot cake Medium"))


if __name__ == "__main__":
	unittest.main()
