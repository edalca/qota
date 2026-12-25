frappe.listview_settings["Service Contract"] = {
	add_fields: ["service_category", "status"],
	onload: function (listview) {
		listview.premises_data = {};
		if (frappe.model.can_write("Service Contract") && frappe.model.can_write("Contract Service")) {
			listview.page.add_menu_item(__("Category Service Operations"), () => {
				const selected = listview.get_checked_items();
				open_category_service_operation(listview, selected);
			});
		}
	},

	refresh: function (listview) {
		const premises_ids = listview.data
			.map((d) => d.premises)
			.filter((id) => id && !listview.premises_data[id]);

		if (premises_ids.length > 0) {
			frappe.call({
				method: "frappe.client.get_list",
				args: {
					doctype: "Premises",
					filters: { name: ["in", premises_ids] },
					fields: ["name", "sector", "block", "house_number"],
				},
				callback: function (r) {
					if (r.message) {
						r.message.forEach((p) => {
							listview.premises_data[p.name] = p;
						});
						listview.render();
					}
				},
			});
		}
	},

	formatters: {
		premises(val) {
			const listview = cur_list;
			const data = listview && listview.premises_data ? listview.premises_data[val] : null;
			const safeVal = frappe.utils.escape_html(val || "");

			if (data) {
				const sector = frappe.utils.escape_html(data.sector || "");
				const block = frappe.utils.escape_html(data.block || "");
				const house = frappe.utils.escape_html(data.house_number || "");
				return `
					<div>
						<span><b>${safeVal}</b></span>
						<small>
						${__("Sector: {0} Block: {1} House: {2}", [sector, block, house])}
						</small>
					</div>
				`;
			}
			return `<span class="text-muted">${safeVal}...</span>`;
		},
	},
};

function open_category_service_operation(listview, selected) {
	const method = "qota.service_management.doctype.contract_service.contract_service.bulk_category_service";
	const dialog = new frappe.ui.Dialog({
		title: __("Category Service Operations"),
		fields: [
			{ fieldname: "service_category", label: __("Service Category"), fieldtype: "Link",
				options: "Service Category", reqd: 1, default: selected[0]?.service_category },
			{ fieldname: "operation", label: __("Operation"), fieldtype: "Select",
				options: ["Add", "Terminate"], default: "Add", reqd: 1 },
			{ fieldname: "service_type", label: __("Service Type"), fieldtype: "Link",
				options: "Service Type", reqd: 1, get_query: () => dialog.get_value("operation") === "Add" ? ({
					query: "qota.service_management.doctype.service_category.service_category.category_service_type_query",
					filters: { service_category: dialog.get_value("service_category") },
				}) : ({}) },
			{ fieldname: "effective_date", label: __("Effective Date"), fieldtype: "Date",
				reqd: 1, default: frappe.datetime.nowdate() },
			{ fieldname: "all_matching", label: __("All Eligible Contracts in Category"), fieldtype: "Check",
				default: selected.length ? 0 : 1 },
			{ fieldname: "reason", label: __("Reason"), fieldtype: "Small Text",
				depends_on: "eval:doc.operation=='Terminate'", mandatory_depends_on: "eval:doc.operation=='Terminate'" },
			{ fieldname: "readings", label: __("Closing Meter Readings"), fieldtype: "Table",
				depends_on: "eval:doc.operation=='Terminate'", fields: [
					{ fieldname: "service_contract", label: __("Service Contract"), fieldtype: "Link",
						options: "Service Contract", in_list_view: 1, reqd: 1 },
					{ fieldname: "reading", label: __("Closing Meter Reading"), fieldtype: "Float", in_list_view: 1, reqd: 1 },
				] },
		],
		primary_action_label: __("Preview"),
		async primary_action(values) {
			if (!values.all_matching && !selected.length) {
				frappe.msgprint(__("Select Service Contracts."));
				return;
			}
			const { readings, ...args } = values;
			args.service_contracts = selected.map((contract) => contract.name);
			args.final_readings = Object.fromEntries((readings || []).map((row) => [row.service_contract, row.reading]));
			const { message: results } = await frappe.call({
				method, args: { ...args, preview: 1 }, freeze: true,
			});
			const eligible = results.filter((row) => !row.error).map((row) => row.service_contract);
			const review = new frappe.ui.Dialog({
				title: __("Review Affected Contracts"),
				fields: [{ fieldname: "results", fieldtype: "HTML" }],
				primary_action_label: __("Apply"),
				async primary_action() {
					await frappe.call({
						method, args: { ...args, preview: 0, all_matching: 0, service_contracts: eligible }, freeze: true,
					});
					review.hide();
					dialog.hide();
					listview.refresh();
				},
			});
			const list = document.createElement("ul");
			for (const row of results) {
				const item = document.createElement("li");
				item.textContent = `${row.service_contract} · ${row.error || __(row.status)}`;
				list.appendChild(item);
			}
			if (!results.length) list.textContent = __("No eligible contracts found.");
			review.fields_dict.results.wrapper.appendChild(list);
			review.show();
			if (!eligible.length || (eligible.length !== results.length && !values.all_matching)) {
				review.get_primary_btn().prop("disabled", true);
			}
		},
	});
	dialog.show();
}
