// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

qota.home.billing = function (root) {
	const { element, group, button, section, metric, grid, number, money, percentage, get, route, runSection } = qota.home;
	const api = "qota.billing.home.";
	const shell = group("qota-home-sections");
	root.replaceChildren(shell);
	const header = qota.home.mount(root, "Billing", refresh);

	function renderPeriod(data, billing, distribution, indicators) {
		const { period, metrics: values } = data;
		if (period) {
			const dates = [period.start, period.end].map((date) => frappe.datetime.str_to_user(date));
			header.context(__("Period {0}", [dates.join(" – ")]));
		} else {
			header.context(null);
			qota.home.status(billing, __("No billing cycle available."));
		}
		const bills = data.bill_filters && route("List", "Monthly Bill", data.bill_filters);
		const n = (key, label, glyph, action, tone) => metric(label, number(values[key]), { glyph, action, tone });
		billing.append(grid(4,
			metric(__("Total Billed"), money(data, values.billed),
				{ glyph: "banknote", tone: "good", action: bills, featured: true }),
			n("bills", __("Bills Issued"), "files", bills, "info"),
			n("pending", __("Pending Issuance"), "clock", null, "warning"),
			n("regularizations", __("Regularizations"), "file-check", null, "info"),
		));

		if (data.distribution) {
			const table = element("table", "qota-home-table");
			const head = table.createTHead().insertRow();
			for (const [title, css] of [[__("Service Type"), ""], [__("Amount"), "qota-home-amount"]]) {
				const column = element("th", css, title);
				column.scope = "col";
				head.append(column);
			}
			const body = table.createTBody();
			const rows = [...data.distribution.services];
			if (Number(data.distribution.other) !== 0) rows.push([__("General or Unallocated Components"), data.distribution.other]);
			for (const [name, amount] of rows) appendAmount(body.insertRow(), name, amount);
			appendAmount(table.createTFoot().insertRow(), __("Total"), values.billed);
			distribution.append(scrollRegion(__("Billing by Service Type"), table));

			function appendAmount(row, name, amount) {
				const value = row.insertCell();
				value.textContent = name;
				row.insertCell().className = "qota-home-amount";
				row.lastElementChild.textContent = money(data, amount);
			}
		} else {
			qota.home.status(distribution, __("Unavailable"));
		}
		indicators.append(scrollRegion(__("Period Indicators"), group("qota-home-rows",
			metric(__("Change vs. Previous Period"), percentage(values.variation), { glyph: "chart-column" }),
			metric(__("Issuance Progress"), percentage(values.progress), { glyph: "clipboard-list" }),
			n("rate_adjustments", __("Contracts with Rate Adjustments"), "badge-dollar-sign"),
		)));
	}

	function scrollRegion(label, content) {
		const region = group("qota-home-card-scroll", content);
		region.tabIndex = 0;
		region.setAttribute("role", "region");
		region.setAttribute("aria-label", label);
		return region;
	}

	function renderContinuity(panel, summary) {
		if (!summary.available) {
			qota.home.status(panel, __("Continuity is unavailable for this scope."));
			return;
		}
		const review = summary.pending > 0 || summary.issues > 0;
		panel.append(grid(3,
			metric(__("Pending Periods"), number(summary.pending), { glyph: "calendar-days", tone: "info" }),
			metric(__("Affected Contracts"), number(summary.contracts), { glyph: "users", tone: "info" }),
			metric(__("Consistency Status"), review ? __("Requires Review") : __("All billed to date."),
				{ glyph: review ? "layers" : "check", tone: review ? "warning" : "good" }),
		));
		const details = button(__("Continuity and Pending Period Details"), openDetails, "btn btn-default qota-home-detail-action");
		details.append(qota.home.icon("chevron-right"));
		panel.append(details);
	}

	function openDetails() {
		const dialog = new frappe.ui.Dialog({
			title: __("Continuity and Pending Period Details"),
			size: "extra-large",
			fields: [
				{ fieldtype: "Link", fieldname: "contract", label: __("Contract"), options: "Service Contract" },
				{ fieldtype: "Column Break" },
				{ fieldtype: "Date", fieldname: "from_date", label: __("From Date") },
				{ fieldtype: "Column Break" },
				{ fieldtype: "Date", fieldname: "to_date", label: __("To Date") },
				{ fieldtype: "Section Break" },
				{ fieldtype: "HTML", fieldname: "details" },
			],
		});
		const container = dialog.fields_dict.details.$wrapper[0];
		const results = group("");
		const apply = button(__("Apply Filters"), () => loadPage(0, filters()));
		container.append(apply, results);
		dialog.show();
		loadPage(0, {});

		function filters() {
			const values = {};
			for (const key of ["contract", "from_date", "to_date"]) {
				const value = dialog.get_value(key);
				if (value) values[key] = value;
			}
			return values;
		}

		async function loadPage(offset, scope) {
			if (scope.from_date && scope.to_date && scope.from_date > scope.to_date) {
				frappe.msgprint(__("From date must be before To date."));
				return;
			}
			apply.disabled = true;
			results.replaceChildren();
			dialog.get_primary_btn().addClass("hide");
			await runSection(results, __("Billing continuity could not be loaded."),
				() => get(api + "get_continuity", { ...scope, offset }), (data) => {
					if (!data.available || !data.pending) {
						qota.home.status(results, data.available ? __("No pending periods.") : __("Continuity is unavailable for this scope."));
						return;
					}
					const table = element("table", "table table-sm table-bordered");
					const head = table.createTHead().insertRow();
					for (const label of [__("Contract"), __("Subscriber"), __("Period"), __("Billing Cycle"), __("Reason")]) {
						const cell = element("th", "", label);
						cell.scope = "col";
						head.append(cell);
					}
					const body = table.createTBody();
					for (const row of data.rows) {
						const line = body.insertRow();
						const contract = element("a", "", row.contract);
						contract.href = frappe.utils.get_form_link("Service Contract", row.contract);
						contract.onclick = () => dialog.hide();
						line.insertCell().append(contract);
						line.insertCell().textContent = row.full_name || "—";
						line.insertCell().textContent = `${__(row.month)} ${row.year}`;
						const cycle = element("a", "", row.billing_cycle);
						cycle.href = frappe.utils.get_form_link("Billing Cycle", row.billing_cycle);
						cycle.onclick = () => dialog.hide();
						line.insertCell().append(cycle);
						line.insertCell().textContent = row.issue || __("Pending Issuance");
					}
					const scroll = group("table-responsive mt-3", table);
					scroll.tabIndex = 0;
					const previous = button(__("Previous"), () => loadPage(offset - data.page_size, scope));
					const next = button(__("Next"), () => loadPage(offset + data.page_size, scope));
					previous.disabled = offset === 0;
					next.disabled = offset + data.page_size >= data.pending;
					results.append(scroll, group("d-flex align-items-center justify-content-between",
						previous, element("span", "text-muted", __("{0}–{1} of {2}", [
							number(offset + 1), number(Math.min(offset + data.page_size, data.pending)), number(data.pending),
						])), next));
					if (data.can_generate) {
						dialog.set_primary_action(__("Generate All"), () => frappe.confirm(
							__("Generate {0} missing bills for the selected filters?", [number(data.pending)]),
							async () => {
								dialog.hide();
								frappe.dom.freeze(__("Generating {0} Bills...", [number(data.pending)]));
								try {
									const message = await frappe.xcall(api + "generate_missing_bills", scope);
									frappe.show_alert({ message, indicator: "green" });
									refresh();
								} finally {
									frappe.dom.unfreeze();
								}
							},
						));
					}
				});
			apply.disabled = false;
		}
	}

	function refresh() {
		header.busy(true);
		const billing = section(__("Billing for the Period"));
		const continuity = section(__("Billing Continuity"));
		const distribution = section(__("Billing by Service Type"));
		const indicators = section(__("Period Indicators"));
		shell.replaceChildren(billing, continuity, group("qota-home-split", distribution, indicators), qota.home.notes());
		const period = runSection(billing, __("Billing data could not be loaded."), () => get(api + "get_home"),
			(data) => renderPeriod(data, billing, distribution, indicators));
		const consistency = runSection(continuity, __("Billing continuity could not be loaded."), () => get(api + "get_continuity"),
			(data) => renderContinuity(continuity, data));
		Promise.all([period, consistency]).finally(() => header.busy(false));
	}
	refresh();
};
