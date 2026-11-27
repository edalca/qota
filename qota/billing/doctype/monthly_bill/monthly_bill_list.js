frappe.listview_settings["Monthly Bill"] = {
	onload: function (listview) {
		listview.premises_data = {};

		listview.page.add_inner_button(__("Add Missing Bills"), function () {
			show_missing_bills_dialog();
		});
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
			const safeVal = frappe.utils.escape_html(val || "");
			const listview = cur_list;
			const data = listview.premises_data ? listview.premises_data[val] : null;
			if (!data) {
				return `<span class="text-muted">${safeVal}...</span>`;
			}
			const safeBlock = frappe.utils.escape_html(data.block || "");
			const safeHouse = frappe.utils.escape_html(data.house_number || "");
			return `
				<div>
					<span><b>${safeVal}</b></span>
					<small>${__("Block")}: ${safeBlock} ${__("House")}: ${safeHouse}</small>
				</div>
			`;
		},
	},
};

function render_missing_periods_table(container, periods, checkboxRegistry) {
	checkboxRegistry.length = 0;
	if (!periods.length) {
		const emptyP = document.createElement("p");
		emptyP.className = "text-muted";
		emptyP.textContent = __("No missing periods found for this range.");
		container.replaceChildren(emptyP);
		return;
	}

	const controls = document.createElement("div");
	controls.style.marginBottom = "8px";

	const selectAllLink = document.createElement("a");
	selectAllLink.href = "#";
	selectAllLink.textContent = __("Select All");
	selectAllLink.addEventListener("click", (e) => {
		e.preventDefault();
		checkboxRegistry.forEach(({ input }) => {
			input.checked = true;
		});
	});

	const deselectAllLink = document.createElement("a");
	deselectAllLink.href = "#";
	deselectAllLink.textContent = __("Deselect All");
	deselectAllLink.addEventListener("click", (e) => {
		e.preventDefault();
		checkboxRegistry.forEach(({ input }) => {
			input.checked = false;
		});
	});

	controls.appendChild(selectAllLink);
	controls.appendChild(document.createTextNode(" | "));
	controls.appendChild(deselectAllLink);

	const table = document.createElement("table");
	table.className = "table table-bordered table-sm";
	table.style.fontSize = "13px";

	const thead = document.createElement("thead");
	const headRow = document.createElement("tr");
	["", __("Period"), __("Start"), __("End")].forEach((lbl, idx) => {
		const th = document.createElement("th");
		if (idx === 0) th.style.width = "40px";
		th.textContent = lbl;
		headRow.appendChild(th);
	});
	thead.appendChild(headRow);
	table.appendChild(thead);

	const tbody = document.createElement("tbody");
	periods.forEach((p) => {
		const tr = document.createElement("tr");

		const tdChk = document.createElement("td");
		const chk = document.createElement("input");
		chk.type = "checkbox";
		chk.checked = true;
		tdChk.appendChild(chk);
		checkboxRegistry.push({ input: chk, period: p });

		const tdPeriod = document.createElement("td");
		const strong = document.createElement("strong");
		strong.textContent = p.period || "";
		tdPeriod.appendChild(strong);

		const tdStart = document.createElement("td");
		tdStart.textContent = p.start_date || "";

		const tdEnd = document.createElement("td");
		tdEnd.textContent = p.end_date || "";

		tr.appendChild(tdChk);
		tr.appendChild(tdPeriod);
		tr.appendChild(tdStart);
		tr.appendChild(tdEnd);
		tbody.appendChild(tr);
	});
	table.appendChild(tbody);

	container.replaceChildren(controls, table);
}

function show_missing_bills_dialog() {
	const checkboxRegistry = [];
	const dialog = new frappe.ui.Dialog({
		title: __("Add Missing Bills"),
		fields: [
			{
				fieldname: "billing_year",
				fieldtype: "Link",
				label: __("Billing Year"),
				options: "Billing Year",
				reqd: 1,
			},
			{
				fieldname: "contract",
				fieldtype: "Link",
				label: __("Service Contract"),
				options: "Service Contract",
				reqd: 1,
				get_query: () => ({ filters: { docstatus: 1 } }),
				onchange() {
					const contract = dialog.get_value("contract");
					if (!contract) {
						dialog.set_value("full_name", "");
						dialog.set_value("premises", "");
						dialog.set_df_property("premises", "description", "");
						return;
					}
					frappe.db.get_value("Service Contract", contract, ["full_name", "premises"], (r) => {
						dialog.set_value("full_name", r.full_name || "");
						dialog.set_value("premises", r.premises || "");
						if (r.premises) {
							frappe.db.get_value("Premises", r.premises, ["block", "house_number"], (p) => {
								const block = frappe.utils.escape_html(p.block || "—");
								const house = frappe.utils.escape_html(p.house_number || "—");
								dialog.set_df_property(
									"premises",
									"description",
									`${__("Location")}: ${__("Block")} ${block}, ${__("House Number")} ${house}`,
								);
							});
						}
					});
				},
			},
			{ fieldname: "col1", fieldtype: "Column Break" },
			{
				fieldname: "full_name",
				fieldtype: "Data",
				label: __("Subscriber Name"),
				read_only: 1,
			},
			{
				fieldname: "premises",
				fieldtype: "Link",
				label: __("Premises"),
				options: "Premises",
				read_only: 1,
			},
			{ fieldname: "sec1", fieldtype: "Section Break", label: __("Missing Periods") },
			{
				fieldname: "periods_html",
				fieldtype: "HTML",
			},
		],
		primary_action_label: __("Generate Selected"),
		primary_action(values) {
			const checked = checkboxRegistry.filter((item) => item.input.checked).map((item) => item.period);
			if (!checked.length) {
				frappe.msgprint(__("Select at least one period to generate."));
				return;
			}

			frappe.call({
				method: "qota.billing.utils.generate_bills_for_periods",
				args: { contract: values.contract, periods: checked },
				freeze: true,
				freeze_message: __("Generating bills..."),
				callback(r) {
					frappe.msgprint(r.message);
					dialog.hide();
					cur_list.refresh();
				},
			});
		},
	});

	const initialContainer = dialog.get_field("periods_html").$wrapper.get(0);
	const hint = document.createElement("p");
	hint.className = "text-muted";
	hint.textContent = __("Select a contract and billing year, then click Search.");
	initialContainer.replaceChildren(hint);

	dialog.add_custom_action(__("Search"), function () {
		const values = dialog.get_values(true);
		if (!values.contract || !values.billing_year) {
			frappe.msgprint(__("Select a Contract and Billing Year before searching."));
			return;
		}
		frappe.db.get_value("Billing Year", values.billing_year, "year_name", (r) => {
			const yr = r.year_name;
			frappe.call({
				method: "qota.billing.utils.get_missing_periods_for_contract",
				args: {
					contract: values.contract,
					from_date: `${yr}-01-01`,
					to_date: `${yr}-12-31`,
				},
				callback(res) {
					render_missing_periods_table(
						dialog.get_field("periods_html").$wrapper.get(0),
						res.message || [],
						checkboxRegistry,
					);
				},
			});
		});
	});

	dialog.show();
}
