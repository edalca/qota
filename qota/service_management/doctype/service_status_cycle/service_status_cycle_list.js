// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.listview_settings["Service Status Cycle"] = {
	onload(listview) {
		if (!frappe.model.can_create("Service Status Cycle")) {
			return;
		}
		listview.page.add_inner_button(__("Create by Contract"), () => {
			open_create_cycles_by_contract_dialog(listview);
		});
	},
};

function open_create_cycles_by_contract_dialog(listview) {
	let serviceRows = [];
	let request = 0;

	const dialog = new frappe.ui.Dialog({
		title: __("Create Service Status Cycles by Contract"),
		size: "large",
		fields: [
			{
				fieldname: "service_contract",
				fieldtype: "Link",
				label: __("Service Contract"),
				options: "Service Contract",
				reqd: 1,
				get_query: () => ({
					query: "qota.service_management.doctype.service_contract.service_contract.service_contract_query",
					filters: { status: "Active", docstatus: 1 },
				}),
				onchange: refresh_services_preview,
			},
			{
				fieldname: "suspension_reason",
				fieldtype: "Select",
				label: __("Suspension Class"),
				options: "Arrears\nAdministrative",
				default: "Arrears",
				reqd: 1,
				onchange: refresh_services_preview,
			},
			{
				fieldname: "administrative_reason",
				fieldtype: "Link",
				label: __("Administrative Reason"),
				options: "Suspension Reason",
				depends_on: "eval:doc.suspension_reason=='Administrative'",
				mandatory_depends_on: "eval:doc.suspension_reason=='Administrative'",
				get_query: () => ({
					query: "qota.service_management.doctype.service_status_cycle.service_status_cycle.administrative_reason_query",
					filters: { service_contract: dialog.get_value("service_contract"), order_date: dialog.get_value("suspension_order_date") },
				}),
				onchange: refresh_services_preview,
			},
			{
				fieldname: "suspension_order_date",
				fieldtype: "Date",
				label: __("Suspension Order Date"),
				default: frappe.datetime.nowdate(),
				reqd: 1,
				onchange: refresh_services_preview,
			},
			{
				fieldname: "scheduled_suspension_date",
				fieldtype: "Date",
				label: __("Scheduled Suspension Date"),
				default: frappe.datetime.nowdate(),
				reqd: 1,
				onchange: refresh_services_preview,
			},
			{
				fieldname: "suspension_notes",
				fieldtype: "Small Text",
				label: __("Suspension Notes"),
				mandatory_depends_on: "eval:doc.suspension_reason=='Administrative'",
			},
			{ fieldtype: "Section Break", label: __("Eligible Active Services") },
			{ fieldname: "services_html", fieldtype: "HTML" },
		],
		primary_action_label: __("Create Independent Cycles"),
		primary_action(values) {
			const wrapper = dialog.fields_dict.services_html.wrapper;
			const checked = Array.from(wrapper.querySelectorAll("input[data-cs]:checked"));
			const selectedServices = checked.map((el) => el.getAttribute("data-cs"));
			if (!selectedServices.length) {
				frappe.msgprint(__("Select at least one eligible Contract Service."));
				return;
			}
			const fineMap = {};
			serviceRows.forEach((row) => {
				if (row.source_service_charge) {
					fineMap[row.contract_service] = row.source_service_charge;
				}
			});
			frappe.call({
				method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.create_cycles_by_contract",
				args: {
					service_contract: values.service_contract,
					contract_services: selectedServices,
					suspension_reason: values.suspension_reason,
					administrative_reason: values.suspension_reason === "Administrative" ? values.administrative_reason : "",
					suspension_order_date: values.suspension_order_date,
					scheduled_suspension_date: values.scheduled_suspension_date,
					source_service_charges: fineMap,
					suspension_notes: values.suspension_notes || "",
					submit: 1,
				},
				freeze: true,
				callback(r) {
					if (!r.exc) {
						dialog.hide();
						frappe.show_alert({
							message: __("Created {0} independent Service Status Cycle record(s).", [
								(r.message || []).length,
							]),
							indicator: "green",
						});
						listview.refresh();
					}
				},
			});
		},
	});

	function refresh_services_preview() {
		const current = ++request;
		const wrapper = dialog.fields_dict.services_html.wrapper;
		const contract = dialog.get_value("service_contract");
		const reason = dialog.get_value("suspension_reason");
		const orderDate = dialog.get_value("suspension_order_date");
		const schedDate = dialog.get_value("scheduled_suspension_date");
		wrapper.replaceChildren();
		if (!contract || !reason || (reason === "Administrative" && !dialog.get_value("administrative_reason"))) {
			const p = document.createElement("p");
			p.className = "text-muted";
			p.textContent = __("Select a Service Contract and Suspension Reason to list eligible services.");
			wrapper.appendChild(p);
			return;
		}
		frappe.call({
			method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.get_eligible_services_for_contract",
			args: {
				service_contract: contract,
				suspension_reason: reason,
				administrative_reason: reason === "Administrative" ? dialog.get_value("administrative_reason") : "",
				suspension_order_date: orderDate,
				scheduled_suspension_date: schedDate,
			},
			callback(r) {
				if (current !== request) return;
				serviceRows = r.message || [];
				wrapper.replaceChildren();
				if (!serviceRows.length) {
					const empty = document.createElement("p");
					empty.className = "text-muted";
					empty.textContent = __("No Active services found on this contract.");
					wrapper.appendChild(empty);
					return;
				}
				const table = document.createElement("table");
				table.className = "table table-bordered table-condensed";
				const thead = document.createElement("thead");
				const hrow = document.createElement("tr");
				[__("Select"), __("Service"), __("Type"), __("Obligations"), __("Status / Notes")].forEach(
					(lbl) => {
						const th = document.createElement("th");
						th.textContent = lbl;
						hrow.appendChild(th);
					},
				);
				thead.appendChild(hrow);
				table.appendChild(thead);

				const tbody = document.createElement("tbody");
				serviceRows.forEach((row) => {
					const tr = document.createElement("tr");

					const tdCheck = document.createElement("td");
					const cb = document.createElement("input");
					cb.type = "checkbox";
					cb.setAttribute("data-cs", row.contract_service);
					cb.disabled = !row.eligible;
					cb.checked = Boolean(row.eligible);
					tdCheck.appendChild(cb);
					tr.appendChild(tdCheck);

					[
						row.contract_service,
						`${row.service_type || ""} (${row.service_category || ""})`,
						row.eligible ? `${row.obligations_count} (${format_currency(row.obligations_total)})` : "—",
						row.eligible ? __("Eligible") : row.reason || __("Not Eligible"),
					].forEach((val) => {
						const td = document.createElement("td");
						td.textContent = val;
						tr.appendChild(td);
					});
					tbody.appendChild(tr);
				});
				table.appendChild(tbody);
				wrapper.appendChild(table);
			},
		});
	}

	dialog.show();
}
