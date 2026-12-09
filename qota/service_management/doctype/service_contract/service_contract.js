// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

const qota_contract_method = "qota.service_management.doctype.service_contract.service_contract.";
const qota_category_services = "qota.service_management.doctype.service_category.service_category.get_category_services";

function can_assign_contract_service(frm) {
	return frm.doc.docstatus === 1 && frm.doc.status === "Active" && frm.perm[0]?.write
		&& frappe.model.can_write("Contract Service") && frappe.model.can_create("Contract Service");
}

frappe.ui.form.on("Service Contract", {
	setup(frm) {
		frm.can_make_methods = { ...frm.can_make_methods, "Contract Service": can_assign_contract_service };
		frm.make_methods = {
			...frm.make_methods,
			"Contract Service": (contract) => contract.events.open_service_assignment(contract),
		};
		frm.set_query("service_category", () => ({ filters: { is_active: 1 } }));
		frm.set_query("subscriber", () => ({
			filters: { status: "Active" },
		}));

		frm.set_query("premises", () => ({
			query: "qota.service_management.doctype.premises.premises.premises_search",
			filters: { status: "Active", docstatus: 0, available_for_contract: 1 },
		}));
	},

	service_category(frm) {
		frm.events.render_category_preview(frm);
	},

	refresh(frm) {
		frm.events.render_category_preview(frm);
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}

		if (frm.is_new()) {
			frm.add_custom_button(
				__("Quick Add Subscriber"),
				() => frappe.new_doc("Subscriber"),
				__("Actions"),
			);
			frm.add_custom_button(
				__("Quick Add Premises"),
				() => frappe.new_doc("Premises"),
				__("Actions"),
			);
			const wrapper = frm.fields_dict.contract_services_html?.wrapper;
			if (wrapper) wrapper.replaceChildren();
			return;
		}

		frm.events.render_contract_services(frm);

		if (frm.doc.docstatus === 1) {
			frm.add_custom_button(
				__("View History Log"),
				() => frm.events.show_history_log(frm),
				__("Actions"),
			);
		}

		const terminal_statuses = ["Closed", "Cancelled"];
		if (frm.doc.docstatus === 1 && !terminal_statuses.includes(frm.doc.status)) {
			if (frappe.model.can_create("Billing Regularization")) {
				if (
					frappe.user.has_role("System Manager") ||
					frappe.user.has_role("Billing Manager")
				) {
					frm.add_custom_button(
						__("Exclude Billing Periods"),
						() => frappe.new_doc("Billing Regularization", {
							mode: "Period Exclusion",
							service_contract: frm.doc.name,
						}),
						__("Actions"),
					);
				}
				if (
					frappe.user.has_role("System Manager") ||
					frappe.user.has_role("Collections Manager")
				) {
					frm.add_custom_button(
						__("Waive Debt"),
						() => frappe.new_doc("Billing Regularization", {
							mode: "Debt Waiver",
							service_contract: frm.doc.name,
						}),
						__("Actions"),
					);
				}
			}
			if (frm.doc.status === "Active" && frm.perm[0]?.write && frappe.model.can_write("Contract Service")) {
				frm.add_custom_button(
					__("Change Category"), () => frm.events.open_category_change(frm), __("Actions"),
				);
				if (can_assign_contract_service(frm)) {
					frm.add_custom_button(
						__("Add Service"), () => frm.events.open_service_assignment(frm), __("Actions"),
					);
				}
			}

			if (
				frappe.user.has_role("System Manager") ||
				frappe.user.has_role("Governance Manager")
			) {
				frm.add_custom_button(
					__("Close Contract"),
					() => frm.events.open_close_contract_dialog(frm),
					__("Actions"),
				);
			}
		}

		if (terminal_statuses.includes(frm.doc.status)) {
			frm.set_intro(
				__("This contract is {0}. No further actions can be performed.", [__(frm.doc.status)]),
				"red",
			);
		}
	},

	premises(frm) {
		if (frm.doc.premises) {
			frappe.call({
				method: "frappe.client.get_value",
				args: {
					doctype: "Service Contract",
					filters: {
						premises: frm.doc.premises,
						status: ["not in", ["Closed", "Cancelled"]],
						docstatus: 1,
						name: ["!=", frm.doc.name || ""],
					},
					fieldname: "name",
				},
				callback(r) {
					if (r.message && r.message.name) {
						frappe.msgprint({
							title: __("Duplicate Detected"),
							indicator: "red",
							message: __(
								"Premises {0} is already occupied by active contract {1}.",
								[frm.doc.premises, r.message.name],
							),
						});
						frm.set_value("premises", "");
					}
				},
			});
		}
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},

	async render_category_preview(frm) {
		const wrapper = frm.fields_dict.category_services_preview?.wrapper;
		if (!wrapper) return;
		wrapper.replaceChildren();
		const category = frm.doc.service_category;
		if (frm.doc.docstatus !== 0 || !category) return;
		const { message: members } = await frappe.call({
			method: qota_category_services, type: "GET", args: { service_category: category },
		});
		if (frm.doc.docstatus !== 0 || frm.doc.service_category !== category) return;
		const heading = document.createElement("strong");
		heading.textContent = __("Included Services");
		const list = document.createElement("ul");
		for (const member of members || []) {
			const row = document.createElement("li");
			row.textContent = `${member.service_type_name} · ${__(member.billing_basis)}`;
			list.appendChild(row);
		}
		wrapper.replaceChildren(heading, list);
	},

	open_service_assignment(frm) {
		const dialog = new frappe.ui.Dialog({
			title: __("Add Service"),
			fields: [
				{ fieldname: "service_type", label: __("Service Type"), fieldtype: "Link", options: "Service Type",
					reqd: 1, get_query: () => ({ filters: { is_active: 1 } }) },
				{ fieldname: "billing_basis", label: __("Billing Basis"), fieldtype: "Select",
					options: ["Flat Rate", "Metered"], default: "Flat Rate",
					description: __("Services included in the category use its configured billing basis.") },
				{ fieldname: "effective_date", label: __("Effective Date"), fieldtype: "Date",
					reqd: 1, default: frappe.datetime.nowdate() },
			],
			primary_action_label: __("Assign Service"),
			async primary_action(values) {
				await frappe.call({
					method: qota_contract_method + "add_contract_service",
					args: { service_contract: frm.doc.name, ...values }, freeze: true,
				});
				dialog.hide();
				await frm.reload_doc();
			},
		});
		dialog.show();
	},

	open_category_change(frm) {
		const dialog = new frappe.ui.Dialog({
			title: __("Change Category"),
			fields: [
				{ fieldname: "new_category", label: __("New Category"), fieldtype: "Link", options: "Service Category",
					reqd: 1, get_query: () => ({ filters: { is_active: 1, name: ["!=", frm.doc.service_category] } }) },
				{ fieldname: "effective_date", label: __("Effective Date"), fieldtype: "Date",
					reqd: 1, default: frappe.datetime.nowdate() },
				{ fieldname: "reason", label: __("Reason"), fieldtype: "Small Text", reqd: 1 },
			],
			primary_action_label: __("Review"),
			async primary_action(values) {
				const [{ message: members }, { message: services }] = await Promise.all([
					frappe.call({
						method: qota_category_services, type: "GET", args: { service_category: values.new_category },
					}),
					frappe.call({
						method: qota_contract_method + "get_contract_services_overview", type: "GET",
						args: { service_contract: frm.doc.name },
					}),
				]);
				const included = new Set(members.map((row) => row.service_type));
				const decisions = services.filter((service) =>
					service.status !== "Terminated" && !service.requires_individual_rate && !included.has(service.service_type)
				);
				const fields = [{ fieldname: "included", fieldtype: "HTML" }];
				decisions.forEach((service, index) => {
					fields.push({
						fieldname: `action_${index}`, fieldtype: "Select",
						label: __("{0} ({1})", [service.service_type_name, service.name]),
						options: ["", { value: "Keep", label: __("Keep Service") },
							{ value: "Terminate", label: __("Terminate") }], reqd: 1,
					});
					if (service.status === "Active" && service.billing_basis === "Metered") {
						fields.push({
							fieldname: `reading_${index}`, fieldtype: "Float", label: __("Closing Meter Reading"),
							depends_on: `eval:doc.action_${index} == 'Terminate'`,
							mandatory_depends_on: `eval:doc.action_${index} == 'Terminate'`,
						});
					}
				});
				const review = new frappe.ui.Dialog({
					title: __("Review Category Change"), fields,
					primary_action_label: __("Change Category"),
					async primary_action(selection) {
						const requested = Object.fromEntries(decisions.map((service, index) => [service.name, {
							action: selection[`action_${index}`], final_reading: selection[`reading_${index}`],
						}]));
						await frappe.call({
							method: qota_contract_method + "change_contract_category",
							args: { service_contract: frm.doc.name, ...values, decisions: requested }, freeze: true,
						});
						review.hide();
						await frm.reload_doc();
					},
				});
				const includedText = document.createElement("p");
				includedText.textContent = __("Included Services") + " · " + members.map((row) => row.service_type_name).join(", ");
				review.fields_dict.included.wrapper.appendChild(includedText);
				dialog.hide();
				review.show();
			},
		});
		dialog.show();
	},

	render_contract_services(frm) {
		const wrapper = frm.fields_dict.contract_services_html?.wrapper;
		if (!wrapper) return;

		frappe.call({
			type: "GET",
			method: "qota.service_management.doctype.service_contract.service_contract.get_contract_services_overview",
			args: { service_contract: frm.doc.name },
			callback(r) {
				const services = r.message || [];
				wrapper.replaceChildren();

				if (!services.length) {
					const note = document.createElement("p");
					note.className = "text-muted";
					note.textContent = __(
						"No Contract Service records linked yet.",
					);
					wrapper.appendChild(note);
					return;
				}

				const table = document.createElement("table");
				table.className = "table table-bordered table-condensed";
				const thead = document.createElement("thead");
				const hrow = document.createElement("tr");
				[
					__("Service ID"),
					__("Service Type"),
					__("Assignment"),
					__("Service Category"),
					__("Billing Basis"),
					__("Status"),
					__("Start Date"),
					__("Activation Date"),
					__("End Date"),
				].forEach((text) => {
					const th = document.createElement("th");
					th.textContent = text;
					hrow.appendChild(th);
				});
				thead.appendChild(hrow);
				table.appendChild(thead);

				const tbody = document.createElement("tbody");
				services.forEach((svc) => {
					const tr = document.createElement("tr");
					const cells = [
						svc.name,
						svc.service_type_name || svc.service_type || "—",
						__(svc.requires_individual_rate ? "Additional Service" : "Category Service"),
						svc.service_category || "—",
						__(svc.billing_basis || ""),
						__(svc.status || ""),
						svc.start_date ? frappe.datetime.str_to_user(svc.start_date) : "—",
						svc.activation_date ? frappe.datetime.str_to_user(svc.activation_date) : "—",
						svc.end_date ? frappe.datetime.str_to_user(svc.end_date) : "—",
					];
					cells.forEach((val, idx) => {
						const td = document.createElement("td");
						if (idx === 0) {
							const a = document.createElement("a");
							a.href = `/desk/contract-service/${encodeURIComponent(svc.name)}`;
							a.textContent = val;
							td.appendChild(a);
						} else {
							td.textContent = val;
						}
						tr.appendChild(td);
					});
					tbody.appendChild(tr);
				});
				table.appendChild(tbody);
				wrapper.appendChild(table);
			},
		});
	},

	open_close_contract_dialog(frm) {
		const d = new frappe.ui.Dialog({
			title: __("Close Contract"),
			fields: [
				{
					fieldname: "eligibility_preview",
					fieldtype: "HTML",
				},
				{
					fieldname: "reason",
					fieldtype: "Small Text",
					label: __("Reason for Closing"),
					reqd: 1,
				},
			],
			primary_action_label: __("Close Contract"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_contract.service_contract.close_contract",
					args: {
						service_contract: frm.doc.name,
						reason: values.reason,
					},
					freeze: true,
					callback(r) {
						if (!r.exc) {
							d.hide();
							frm.reload_doc();
							frappe.show_alert({
								message: __("Contract closed successfully."),
								indicator: "green",
							});
						}
					},
				});
			},
		});
		d.show();
		frm.events.refresh_closure_preview(frm, d);
	},

	refresh_closure_preview(frm, dialog) {
		const wrapper = dialog.fields_dict.eligibility_preview?.$wrapper?.get(0);
		if (!wrapper) return;

		frappe.call({
			method: "qota.service_management.doctype.service_contract.service_contract.check_contract_closure_eligibility",
			args: { service_contract: frm.doc.name },
			callback(r) {
				const data = r.message;
				if (!data || !data.conditions) return;

				wrapper.replaceChildren();
				const conditionLabels = {
					services: __("services"),
					obligations: __("obligations"),
					accrued_periods: __("accrued_periods"),
					refinancings: __("refinancings"),
					operational_orders: __("operational_orders"),
					advances: __("advances"),
				};
				const statusLabels = {
					passed: __("passed"),
					indeterminate: __("indeterminate"),
					impediment: __("impediment"),
				};
				const list = document.createElement("ul");
				list.className = "list-unstyled";
				Object.entries(data.conditions).forEach(([key, cond]) => {
					const li = document.createElement("li");
					li.style.marginBottom = "4px";
					const badge = document.createElement("span");
					badge.className =
						cond.status === "passed"
							? "indicator-pill green"
							: cond.status === "indeterminate"
								? "indicator-pill orange"
								: "indicator-pill red";
					badge.textContent = `${conditionLabels[key] || __(key)}: ${statusLabels[cond.status] || __(cond.status)}`;
					li.appendChild(badge);

					if (cond.reasons && cond.reasons.length) {
						const detail = document.createElement("div");
						detail.className = "text-muted small";
						detail.textContent = cond.reasons.join(" | ");
						li.appendChild(detail);
					}
					list.appendChild(li);
				});
				wrapper.appendChild(list);
			},
		});
	},

	show_history_log(frm) {
		frappe.db
			.get_list("Service Contract Log", {
				filters: { service_contract: frm.doc.name },
				fields: ["operation_date", "change_type", "field_changed", "description", "user", "owner", "previous_category", "new_category"],
				order_by: "operation_date desc, creation desc",
				limit: 50,
			})
			.then((logs) => {
				if (!logs || logs.length === 0) {
					frappe.msgprint({
						title: __("Contract History"),
						indicator: "blue",
						message: __("No audit records found for this contract."),
					});
					return;
				}

				const container = document.createElement("div");
				const table = document.createElement("table");
				table.className = "table table-bordered table-condensed";
				table.style.fontSize = "13px";

				const thead = document.createElement("thead");
				const hrow = document.createElement("tr");
				[__("Op. Date"), __("Change Type"), __("Field"), __("Description"), __("User")].forEach(
					(label) => {
						const th = document.createElement("th");
						th.textContent = label;
						hrow.appendChild(th);
					},
				);
				thead.appendChild(hrow);
				table.appendChild(thead);

				const tbody = document.createElement("tbody");
				logs.forEach((log) => {
					const tr = document.createElement("tr");
					const cells = [
						log.operation_date ? frappe.datetime.str_to_user(log.operation_date) : "—",
						__(log.change_type || ""),
						log.field_changed || "-",
						log.previous_category && log.new_category
							? `${log.previous_category} → ${log.new_category} · ${log.description || ""}`
							: log.description || "",
						log.user || log.owner || "",
					];
					cells.forEach((val) => {
						const td = document.createElement("td");
						td.textContent = val;
						tr.appendChild(td);
					});
					tbody.appendChild(tr);
				});
				table.appendChild(tbody);
				container.appendChild(table);

				const d = new frappe.ui.Dialog({
					title: __("Operation Log - {0}", [frm.doc.name]),
					size: "large",
					fields: [{ fieldname: "history_html", fieldtype: "HTML" }],
					primary_action_label: __("Close"),
					primary_action() {
						d.hide();
					},
				});
				d.show();
				const slot = d.fields_dict.history_html?.$wrapper?.get(0);
				if (slot) {
					slot.replaceChildren(container);
				}
			});
	},
});
