frappe.ui.form.on("Jarz WhatsApp Number", {
	refresh(frm) {
		frm.set_intro(
			__(
				"Create this record after onboarding the number in WhatsApp Manager: paste the Phone number ID and the WABA ID, pick the branch and Save. Then press 'Connect & import history' within 24 hours of onboarding, and accept 'Share chat history' on the branch phone."
			),
			"blue"
		);
		if (frm.is_new()) return;
		frm.add_custom_button(__("Connect & import history"), () => {
			frappe.call({
				method: "jarz_pos.api.chat.activate_business_number",
				args: { name: frm.doc.name },
				freeze: true,
				freeze_message: __("Talking to Meta..."),
				callback(r) {
					const m = r.message || {};
					const phone = m.phone || {};
					const lines = [
						`${__("Webhooks subscribed")}: ${m.subscribed ? "yes" : "no"}`,
						`${__("Number")}: ${phone.display_phone_number || "-"} (${phone.verified_name || "-"})`,
						`${__("On the Business app")}: ${phone.is_on_biz_app === undefined || phone.is_on_biz_app === null ? "-" : phone.is_on_biz_app}`,
						`${__("History requested")}: ${m.history_requested ? "yes" : "no"}`,
					];
					if ((m.errors || []).length) {
						lines.push("", `<b>${__("Problems")}</b>`, ...m.errors.map((e) => frappe.utils.escape_html(e)));
					}
					frappe.msgprint({ title: __("Connect & import history"), message: lines.join("<br>") });
					frm.reload_doc();
				},
			});
		});
	},
});
