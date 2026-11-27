// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Billing Settings", {
	refresh: function (frm) {
		frm.trigger("update_cycle_description");
		frappe.call({
			method: "qota.billing.utils.get_next_cycle_defaults",
			callback: function (r) {
				const data = r.message || {};
				const locked = Boolean(data.has_existing_cycles);
				frm.set_df_property("cycle_start_day", "read_only", locked ? 1 : 0);
				if (locked) {
					frm.set_df_property(
						"cycle_start_day",
						"description",
						__(
							"Locked because Billing Cycles already exist. Use Change Cycle Start Day to transition cleanly.",
						),
					);
					if (
						frappe.user_roles.includes("System Manager") ||
						frappe.user_roles.includes("Billing Manager")
					) {
						frm.add_custom_button(__("Change Cycle Start Day"), () => {
							open_cycle_change_dialog(frm);
						});
					}
				}
			},
		});
	},

	cycle_start_day: function (frm) {
		if (frm.doc.cycle_start_day && (frm.doc.cycle_start_day < 1 || frm.doc.cycle_start_day > 28)) {
			frappe.msgprint(__("Cycle Start Day must be between 1 and 28 to support all months."));
		}
		frm.trigger("update_cycle_description");
	},

	update_cycle_description: function (frm) {
		if (frm.doc.cycle_start_day) {
			let next_day = frm.doc.cycle_start_day - 1;
			if (next_day === 0) next_day = 28;
			frm.set_df_property(
				"cycle_start_day",
				"description",
				__("Current billing runs from day {0} to day {1} of the following month.", [
					frm.doc.cycle_start_day,
					next_day,
				]),
			);
		}
	},
});

function render_cycle_preview(container, preview) {
	const box = document.createElement("div");
	box.className = "p-2 border rounded";

	const rows = [
		[__("Previous Cycle Start Day"), String(preview.previous_cycle_start_day)],
		[__("New Cycle Start Day"), String(preview.new_cycle_start_day)],
		[__("Last Established Cycle End"), preview.last_cycle_end_date || "—"],
		[__("Effective Date"), preview.effective_date],
		[
			__("Transition Period"),
			preview.transition_needed
				? `${preview.transition_start} → ${preview.transition_end} (${preview.transition_days} ${__("days")})`
				: __("No transition required"),
		],
		[
			__("First Ordinary Period"),
			`${preview.first_ordinary_start} → ${preview.first_ordinary_end}`,
		],
	];

	rows.forEach(([label, val]) => {
		const row = document.createElement("div");
		row.className = "mb-1";
		const b = document.createElement("strong");
		b.textContent = `${label}: `;
		const span = document.createElement("span");
		span.textContent = val;
		row.appendChild(b);
		row.appendChild(span);
		box.appendChild(row);
	});

	container.replaceChildren(box);
}

function open_cycle_change_dialog(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __("Change Cycle Start Day"),
		fields: [
			{
				fieldname: "new_cycle_start_day",
				fieldtype: "Int",
				label: __("New Cycle Start Day (1-28)"),
				reqd: 1,
			},
			{
				fieldname: "effective_date",
				fieldtype: "Date",
				label: __("Effective Date (Optional)"),
			},
			{
				fieldname: "reason",
				fieldtype: "Small Text",
				label: __("Reason"),
				reqd: 1,
			},
			{
				fieldname: "preview_html",
				fieldtype: "HTML",
			},
		],
		primary_action_label: __("Apply Change"),
		primary_action(values) {
			frappe.call({
				method: "qota.billing.doctype.billing_settings.billing_settings.change_cycle_start_day",
				args: {
					new_cycle_start_day: values.new_cycle_start_day,
					effective_date: values.effective_date || null,
					reason: values.reason,
				},
				freeze: true,
				freeze_message: __("Applying cycle change..."),
				callback: function (res) {
					if (res.message) {
						dialog.hide();
						frappe.show_alert({
							message: __("Cycle Start Day updated cleanly."),
							indicator: "green",
						});
						frm.reload_doc();
					}
				},
			});
		},
	});

	dialog.add_custom_action(__("Preview"), () => {
		const values = dialog.get_values(true);
		if (!values || !values.new_cycle_start_day) {
			frappe.msgprint(__("Enter New Cycle Start Day to preview."));
			return;
		}
		frappe.call({
			method: "qota.billing.doctype.billing_settings.billing_settings.preview_cycle_start_day_change",
			args: {
				new_cycle_start_day: values.new_cycle_start_day,
				effective_date: values.effective_date || null,
			},
			callback: function (res) {
				if (res.message) {
					const el = dialog.get_field("preview_html").$wrapper.get(0);
					render_cycle_preview(el, res.message);
				}
			},
		});
	});

	dialog.show();
}
