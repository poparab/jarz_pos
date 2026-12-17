"""The Tiramisu Bowl: its item group, container, finished item and BOM.

WHAT A TIRAMISU BOWL IS
-----------------------
A big tiramisu in a carton-packed bowl, sold ONLY to B2B customers at 750 EGP on
"B2B Selling" (priced by ``setup/b2b_pricing``, guarded against retail by
``services/invoice_creation.PRICE_LIST_ONLY_ITEM_GROUPS``). It can go out from any
POS profile, and branches keep very little stock, so there is no replenishment
wiring. It lives in its OWN item group, "Bowl", so the jar sizes (Large / Medium /
Small) and the morning jar mix plan (``api/daily_plan.FINISHED_GOODS_GROUPS``) are
untouched.

WHERE THE BOM QUANTITIES COME FROM
----------------------------------
Per Medium jar (BOM-Tiramisu Medium-006): coffee grinds 7.201 g, powder sugar
4.321 g, Cheesecake Mix 64.6 g. Sweet coffee is 3.6 x grinds, of which 0.75 x grinds
goes into the cream and 2.85 x grinds soaks the savoiardi.

The bowl is the cream of 17 Medium jars plus the soak of 20 Medium jars:

    coffee factor = (17 x 0.75 + 20 x 2.85) / 3.6 = 19.375 Medium jars
    grinds        = 7.201 g x 19.375 = 139.519 g
    powder sugar  = 4.321 g x 19.375 =  83.719 g
    Cheesecake Mix = 17 x 64.6 g     = 1098.2 g
    Savoiardi     = 480 g fixed (two layers of 240 g)
    Cocoa         = 10 g (owner)

No glass, lid or jar label. The container (a sample was bought at 50 EGP) is one
per bowl. There is deliberately NO carton line: the carton is an open owner
decision (two cartons exist, "B2B Carton" and the standard one).

WHAT IT CREATES (create-only, like every seeder here)
-----------------------------------------------------
1. Item Group ``Bowl`` under ``Finished Goods``.
2. Packaging item ``Tiramisu Bowl Container`` (valuation rate 50 on creation, so the
   BOM costs sensibly before the first purchase).
3. Finished item ``Tiramisu Bowl``.
4. A submitted default BOM, only when every material exists on the site.
   The shipping carton "30*30 carton" is NOT in it: ``services/consumable_deduction``
   deducts one per bowl at Out for Delivery. The item is ensured here (create-only).
5. Once, on the run that creates the item group: ``Bowl`` is added to every enabled
   POS Profile. (The "Finished Goods" warehouse count profile already covers its
   descendants, so no count profile is touched.)

Nothing existing is ever changed. This module must import cleanly with NO
top-level frappe calls.
"""

import logging

import frappe

LOGGER_NAME = "bowl_setup"

BOWL_GROUP = "Bowl"
PARENT_GROUP = "Finished Goods"
PACKAGING_GROUP = "Packaging"

BOWL_ITEM = "Tiramisu Bowl"
CONTAINER_ITEM = "Tiramisu Bowl Container"
#: Owner's sample price for the container, EGP each.
CONTAINER_VALUATION_RATE = 50.0

#: Finished item whose shelf life / negative-stock / commission flags the bowl copies.
SOURCE_ITEM = "Tiramisu Medium"
#: Its default warehouse is also the bowl's, and Glass Jar's the container's.
CONTAINER_WAREHOUSE_SOURCE = "Glass Jar"

#: The shipping carton, deducted per bowl at Out for Delivery by
#: ``services/consumable_deduction`` (NOT a BOM line). Exists on production; ensured
#: create-only here so staging and local match, like small_jar_setup does B2B Carton.
SHIPPING_CARTON_ITEM = "30*30 carton"
CONSUMABLE_GROUP = "Consumable"
CONSUMABLE_WAREHOUSE_SOURCE = "covier"

SAVOIARDI_ITEM = "Savoiardi"
COFFEE_ITEM = "Coffee beans"
SUGAR_ITEM = "powder sugar"
MIX_ITEM = "Cheesecake Mix"
COCOA_ITEM = "coco powder"

#: BOM quantities per bowl, in the item's stock UOM (Kg). See the derivation above.
SAVOIARDI_QTY = 0.48
COFFEE_QTY = 0.139519
SUGAR_QTY = 0.083719
MIX_QTY = 1.0982
COCOA_QTY = 0.01
CONTAINER_QTY = 1


def _logger():
	logger = frappe.logger(LOGGER_NAME, allow_site=True)
	# Off a dev server Frappe's default level is ERROR, which silently drops the
	# created/skipped report this seeder exists to leave behind.
	logger.setLevel(logging.INFO)
	return logger


def _company():
	return frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {}, "name")


def _default_warehouse(item_code, company):
	return frappe.db.get_value("Item Default", {"parent": item_code, "company": company}, "default_warehouse")


def _group_like(item_code, preferred):
	"""``preferred`` when that group exists, else the group ``item_code`` is in."""
	if frappe.db.exists("Item Group", preferred):
		return preferred
	return frappe.db.get_value("Item", item_code, "item_group") or preferred


def _ensure_item_group(log):
	"""Returns True when this run created the group."""
	if frappe.db.exists("Item Group", BOWL_GROUP):
		return False
	parent = PARENT_GROUP if frappe.db.exists("Item Group", PARENT_GROUP) else "All Item Groups"
	frappe.get_doc(
		{
			"doctype": "Item Group",
			"item_group_name": BOWL_GROUP,
			"parent_item_group": parent,
			"is_group": 0,
		}
	).insert(ignore_permissions=True)
	log["created"].append(f"Item Group: {BOWL_GROUP} (under {parent})")
	return True


def _ensure_material(item_code, item_group, description, company, warehouse, log, valuation_rate=None):
	"""Create a purchased stock material (packaging) when missing."""
	if frappe.db.exists("Item", item_code):
		return
	doc = {
		"doctype": "Item",
		"item_code": item_code,
		"item_name": item_code,
		"item_group": item_group,
		"description": description,
		"stock_uom": "Nos",
		"is_stock_item": 1,
		"is_purchase_item": 1,
		"is_sales_item": 0,
		"include_item_in_manufacturing": 1,
		"valuation_method": "Moving Average",
		"default_material_request_type": "Purchase",
	}
	if valuation_rate is not None:
		doc["valuation_rate"] = valuation_rate
	if company and warehouse:
		doc["item_defaults"] = [{"company": company, "default_warehouse": warehouse}]
	frappe.get_doc(doc).insert(ignore_permissions=True)
	log["created"].append(f"Item: {item_code} ({item_group})")


def _ensure_bowl_item(company, log):
	"""Create the finished ``Tiramisu Bowl`` item when missing."""
	if frappe.db.exists("Item", BOWL_ITEM):
		return
	doc = {
		"doctype": "Item",
		"item_code": BOWL_ITEM,
		"item_name": BOWL_ITEM,
		"item_group": BOWL_GROUP,
		"description": "Tiramisu bowl (B2B)",
		"stock_uom": "Nos",
		"is_stock_item": 1,
		"is_sales_item": 1,
		"is_purchase_item": 0,
		"include_item_in_manufacturing": 1,
		"valuation_method": "Moving Average",
		"default_material_request_type": "Manufacture",
		# No retail price: invoice_creation refuses a Bowl line unless a price list
		# backs it (B2B Selling does, at 750).
		"standard_rate": 0,
	}
	source = frappe.db.get_value(
		"Item",
		SOURCE_ITEM,
		["shelf_life_in_days", "allow_negative_stock", "grant_commission"],
		as_dict=True,
	)
	if source:
		doc["shelf_life_in_days"] = source.get("shelf_life_in_days")
		doc["allow_negative_stock"] = source.get("allow_negative_stock")
		doc["grant_commission"] = source.get("grant_commission")
	warehouse = _default_warehouse(SOURCE_ITEM, company)
	if company and warehouse:
		doc["item_defaults"] = [{"company": company, "default_warehouse": warehouse}]
	frappe.get_doc(doc).insert(ignore_permissions=True)
	log["created"].append(f"Item: {BOWL_ITEM}")


def _has_active_default_bom(item_code):
	return bool(frappe.db.exists("BOM", {"item": item_code, "is_active": 1, "is_default": 1, "docstatus": 1}))


def bowl_bom_materials():
	"""``(item_code, qty, uom, do_not_explode)`` for every BOM line, in order."""
	return [
		(SAVOIARDI_ITEM, SAVOIARDI_QTY, "Kg", 1),
		(COFFEE_ITEM, COFFEE_QTY, "Kg", 0),
		(SUGAR_ITEM, SUGAR_QTY, "Kg", 0),
		(MIX_ITEM, MIX_QTY, "Kg", 0),
		(COCOA_ITEM, COCOA_QTY, "Kg", 0),
		(CONTAINER_ITEM, CONTAINER_QTY, "Nos", 0),
	]


def _ensure_bowl_bom(company, log):
	if _has_active_default_bom(BOWL_ITEM):
		return
	materials = bowl_bom_materials()
	missing = [code for code, *_ in materials if not frappe.db.exists("Item", code)]
	if missing:
		log["skipped"].append(f"BOM for {BOWL_ITEM}: missing item(s) {', '.join(missing)}")
		return

	mix_bom = frappe.db.get_value("Item", MIX_ITEM, "default_bom")
	rows = []
	for code, qty, uom, do_not_explode in materials:
		rows.append(
			{
				"item_code": code,
				"qty": qty,
				"uom": uom,
				"conversion_factor": 1,
				"bom_no": (mix_bom or "") if code == MIX_ITEM else "",
				"do_not_explode": do_not_explode,
			}
		)

	# Header fields come from the Medium tiramisu's BOM so the bowl costs the same way.
	template = None
	medium_bom_name = frappe.db.get_value("Item", SOURCE_ITEM, "default_bom")
	if medium_bom_name:
		template = frappe.get_doc("BOM", medium_bom_name)
	header = {
		"doctype": "BOM",
		"item": BOWL_ITEM,
		"company": (template.company if template else None) or company,
		"quantity": 1,
		"uom": "Nos",
		"is_active": 1,
		"is_default": 1,
		"with_operations": 0,
		"items": rows,
	}
	if template:
		header["currency"] = template.currency
		header["rm_cost_as_per"] = template.rm_cost_as_per
		header["buying_price_list"] = template.buying_price_list
		header["set_rate_of_sub_assembly_item_based_on_bom"] = template.set_rate_of_sub_assembly_item_based_on_bom
	bom = frappe.get_doc(header)
	bom.insert(ignore_permissions=True)
	bom.submit()
	log["created"].append(f"BOM: {bom.name}")


def _wire_profiles(log):
	"""Put Bowl on every enabled POS Profile (a bowl can go out from any profile)."""
	for profile in frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name"):
		# One profile failing to save must not leave the others unwired.
		try:
			doc = frappe.get_doc("POS Profile", profile)
			if any(r.item_group == BOWL_GROUP for r in doc.get("item_groups") or []):
				continue
			doc.append("item_groups", {"item_group": BOWL_GROUP})
			doc.save(ignore_permissions=True)
			log["created"].append(f"POS Profile {profile}: + {BOWL_GROUP}")
		except Exception as exc:
			log["failed"].append(f"POS Profile {profile}: {exc}")
			_logger().error(f"Bowl wiring failed for POS Profile {profile}", exc_info=True)


def _bowl_on_any_profile():
	return bool(frappe.db.exists("POS Item Group", {"item_group": BOWL_GROUP, "parenttype": "POS Profile"}))


def ensure_bowl_setup():
	"""after_migrate entry point. Never raises: a seeder must not break a migrate."""
	log = {"created": [], "skipped": [], "failed": []}
	logger = _logger()
	try:
		company = _company()
		group_created = _ensure_item_group(log)

		# Each material on its own: one that cannot be created must not stop the
		# rest (the BOM step then skips itself while the container is missing).
		try:
			# The container lives next to the glass jars: same group, same store.
			_ensure_material(
				CONTAINER_ITEM,
				_group_like(CONTAINER_WAREHOUSE_SOURCE, PACKAGING_GROUP),
				"Container (bowl) for the Tiramisu Bowl",
				company,
				_default_warehouse(CONTAINER_WAREHOUSE_SOURCE, company),
				log,
				valuation_rate=CONTAINER_VALUATION_RATE,
			)
		except Exception as exc:
			log["failed"].append(f"{CONTAINER_ITEM}: {exc}")
			logger.error("Bowl container setup failed", exc_info=True)

		try:
			_ensure_material(
				SHIPPING_CARTON_ITEM,
				_group_like(CONSUMABLE_WAREHOUSE_SOURCE, CONSUMABLE_GROUP),
				SHIPPING_CARTON_ITEM,
				company,
				_default_warehouse(CONSUMABLE_WAREHOUSE_SOURCE, company),
				log,
			)
		except Exception as exc:
			log["failed"].append(f"{SHIPPING_CARTON_ITEM}: {exc}")
			logger.error("Bowl carton setup failed", exc_info=True)

		# One savepoint for item + BOM: a BOM that cannot be built must not leave
		# a half-made bowl behind.
		frappe.db.savepoint("bowl_item")
		try:
			_ensure_bowl_item(company, log)
			_ensure_bowl_bom(company, log)
		except Exception as exc:
			frappe.db.rollback(save_point="bowl_item")
			log["failed"].append(f"{BOWL_ITEM}: {exc}")
			logger.error("Bowl item/BOM setup failed", exc_info=True)

		# Wire on the creating run, or on a later run when no profile carries Bowl
		# yet (the creating run failed before wiring). Once any profile has it, a
		# manager who takes Bowl off a profile is not overruled by the next migrate.
		if group_created or not _bowl_on_any_profile():
			try:
				_wire_profiles(log)
			except Exception as exc:
				log["failed"].append(f"profiles: {exc}")
				logger.error("Bowl profile wiring failed", exc_info=True)

		if log["created"]:
			logger.info("Bowl setup created: " + "; ".join(log["created"]))
		if log["skipped"]:
			logger.warning("Bowl setup skipped: " + "; ".join(log["skipped"]))
		if log["failed"]:
			frappe.log_error(title="Bowl setup: some steps failed", message="\n".join(log["failed"]))
	except Exception as exc:
		log["failed"].append(f"setup aborted: {exc}")
		logger.error("ensure_bowl_setup failed unexpectedly", exc_info=True)
		try:
			frappe.log_error(title="Bowl setup aborted", message=frappe.get_traceback())
		except Exception:
			pass
	return log
