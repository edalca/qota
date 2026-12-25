// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Debt Refinancing", {
	setup() {
		const field = frappe.meta.get_docfield("Refinancing Settled Debt", "entry_type");
		field.formatter = (value) => frappe.utils.escape_html(__(value || ""));
	},
	refresh(frm) {
		frm.set_query("previous_refinancing", () => ({
			filters: {
				service_contract: frm.doc.service_contract,
				docstatus: 1,
				status: "Active",
			},
		}));

		if (frm.doc.docstatus === 0 && frm.doc.service_contract) {
			frm.add_custom_button(__("Load Eligible Obligations"), () => {
				load_eligible_obligations_dialog(frm);
			});
		}

		if (frm.doc.docstatus === 1 && frm.doc.status === "Pending Down Payment") {
			frm.add_custom_button(__("Revalidate Proposal"), () => {
				frappe.call({
					method: "qota.collections.doctype.debt_refinancing.debt_refinancing.revalidate_proposal",
					args: { refinancing_name: frm.doc.name },
					freeze: true,
					callback() {
						frappe.show_alert({
							message: __("Refinancing proposal revalidated successfully."),
							indicator: "green",
						});
						frm.reload_doc();
					},
				});
			});
		}

		if (frm.doc.docstatus === 1 && frm.doc.status === "Active") {
			frm.add_custom_button(__("Generate Due Installments"), () => {
				frappe.call({
					method: "qota.collections.doctype.debt_refinancing.debt_refinancing.generate_due_installments",
					args: { refinancing_name: frm.doc.name },
					freeze: true,
					callback(r) {
						const count = (r.message && r.message.generated_count) || 0;
						frappe.show_alert({
							message: __("{0} installment(s) generated.", [count]),
							indicator: count > 0 ? "green" : "blue",
						});
						frm.reload_doc();
					},
				});
			});
		}
	},

	service_contract(frm) {
		if (!frm.doc.service_contract || frm.doc.docstatus !== 0) {
			return;
		}
		frappe.call({
			method: "qota.collections.doctype.debt_refinancing.debt_refinancing.get_eligible_obligations_for_refinancing",
			args: {
				service_contract: frm.doc.service_contract,
				include_late_surcharges: frm.doc.include_late_payment_surcharges ? 1 : 0,
				evaluation_date: frm.doc.posting_date,
			},
			callback(r) {
				if (!r.message) return;
				if (r.message.active_refinancing) {
					frm.set_value("is_restructuring", 1);
					frm.set_value("previous_refinancing", r.message.active_refinancing.name);
				} else {
					frm.set_value("is_restructuring", 0);
					frm.set_value("previous_refinancing", null);
				}
			},
		});
	},
});

function load_eligible_obligations_dialog(frm) {
	frappe.call({
		method: "qota.collections.doctype.debt_refinancing.debt_refinancing.get_eligible_obligations_for_refinancing",
		args: {
			service_contract: frm.doc.service_contract,
			include_late_surcharges: frm.doc.include_late_payment_surcharges ? 1 : 0,
			evaluation_date: frm.doc.posting_date,
		},
		freeze: true,
		callback(r) {
			const data = r.message || {};
			const obligations = data.obligations || [];
			if (!obligations.length && !data.active_refinancing) {
				frappe.msgprint(__("No eligible pending obligations were found for this contract."));
				return;
			}

			const dialog = new frappe.ui.Dialog({
				title: __("Select Obligations to Refinance"),
				size: "large",
				fields: [
					{
						fieldname: "selection_container",
						fieldtype: "HTML",
					},
				],
				primary_action_label: __("Apply Selection"),
				primary_action() {
					const container = dialog.fields_dict.selection_container.$wrapper[0];
					const checked = Array.from(container.querySelectorAll("input[type='checkbox']:checked")).map(
						(el) => el.value,
					);
					frm.clear_table("settled_debts");
					const byName = new Map(obligations.map((o) => [o.name, o]));
					checked.forEach((name) => {
						const ob = byName.get(name);
						if (!ob) return;
						const row = frm.add_child("settled_debts");
						row.debt_ledger_entry = ob.name;
						row.entry_type = ob.entry_type;
						row.billing_period = ob.billing_period;
						row.due_date = ob.due_date;
						row.original_amount = ob.amount;
						row.captured_outstanding_amount = ob.outstanding_amount;
						row.settled_amount = ob.outstanding_amount;
					});
					frm.refresh_field("settled_debts");
					dialog.hide();
				},
			});

			// Build safe DOM without raw HTML interpolation (XSS-safe)
			const wrapper = dialog.fields_dict.selection_container.$wrapper[0];
			wrapper.replaceChildren();
			const table = document.createElement("table");
			table.className = "table table-bordered table-sm";
			const thead = document.createElement("thead");
			const headRow = document.createElement("tr");
			["", __("Obligation"), __("Concept"), __("Period"), __("Due Date"), __("Outstanding")].forEach(
				(col) => {
					const th = document.createElement("th");
					th.textContent = col;
					headRow.appendChild(th);
				},
			);
			thead.appendChild(headRow);
			table.appendChild(thead);

			const tbody = document.createElement("tbody");
			const alreadySelected = new Set((frm.doc.settled_debts || []).map((row) => row.debt_ledger_entry));
			obligations.forEach((ob) => {
				const tr = document.createElement("tr");
				const tdCheck = document.createElement("td");
				const cb = document.createElement("input");
				cb.type = "checkbox";
				cb.value = ob.name;
				cb.checked = alreadySelected.size === 0 || alreadySelected.has(ob.name);
				tdCheck.appendChild(cb);
				tr.appendChild(tdCheck);

				[
					ob.name,
					__(ob.entry_type || ""),
					ob.billing_allocations?.map((part) => part.billing_period).join(", ") || ob.billing_period || "—",
					ob.billing_allocations?.map((part) => frappe.datetime.str_to_user(part.due_date)).join(", ")
						|| (ob.due_date ? frappe.datetime.str_to_user(ob.due_date) : "—"),
					format_currency(ob.outstanding_amount),
				].forEach((text) => {
					const td = document.createElement("td");
					td.textContent = text;
					tr.appendChild(td);
				});
				tbody.appendChild(tr);
			});
			table.appendChild(tbody);
			wrapper.appendChild(table);
			dialog.show();
		},
	});
}
