// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

qota.home.service_management = function (root) {
	const { element, group, section, route, metric, grid, number, percentage, get, runSection } = qota.home;
	const list = (doctype, filters) => route("List", doctype, filters);
	const api = "qota.service_management.home.";
	const current = { docstatus: ["!=", 2] };
	const services = (status) => list("Contract Service", { ...current, status });
	const shell = group("qota-home-sections");
	let donut;
	root.replaceChildren(shell);
	const header = qota.home.mount(root, "Service Management", refresh, destroyChart);

	function destroyChart() {
		donut?.destroy();
		donut = null;
	}

	function chart(parent, series, total) {
		if (!series?.length) {
			qota.home.status(parent, series ? __("No active services.") : __("Unavailable"));
			return;
		}
		const palette = ["--blue-500", "--green-500", "--purple-500", "--orange-500", "--cyan-500", "--gray-500"];
		const styles = getComputedStyle(root);
		const ordered = [...series].sort((left, right) => right[1] - left[1]);
		const colors = ordered.map((_, index) => styles.getPropertyValue(palette[index % palette.length]).trim());
		const plot = group("qota-home-donut");
		const graph = group("");
		const legend = element("ul", "qota-home-legend");
		legend.tabIndex = 0;
		for (const [index, [label, value]] of ordered.entries()) {
			const row = element("li");
			const swatch = element("span", "qota-home-swatch");
			swatch.style.background = colors[index];
			swatch.setAttribute("aria-hidden", "true");
			row.append(swatch, element("span", "", label),
				element("span", "", `${number(value)} · ${percentage(value / total)}`));
			legend.append(row);
		}
		graph.setAttribute("aria-hidden", "true");
		plot.append(graph, group("qota-home-donut-center", element("strong", "", number(total)),
			element("small", "", __("Active Services"))));
		parent.append(group("qota-home-donut-layout", plot, legend));
		if (!graph.getBoundingClientRect().width) return;
		donut = new frappe.Chart(graph, {
			type: "donut", height: 164, colors, showLegend: 0, disableEntryAnimation: true,
			data: {
				labels: ordered.map(([label]) => frappe.utils.escape_html(label)),
				datasets: [{ values: ordered.map(([, value]) => value) }],
			},
		});
	}

	function refresh() {
		destroyChart();
		header.busy(true);
		const summary = section(__("Institutional Summary"));
		const states = section(__("Service Status"));
		const operations = section(__("Pending Operations"));
		const readings = group("qota-home-rows");
		const distribution = section(__("Services by Type"));
		shell.replaceChildren(summary, states, group("qota-home-split", operations, distribution), qota.home.notes());

		const data = runSection(summary, __("Service Management data could not be loaded."),
			() => get(api + "get_home"), ({ metrics: values, distribution: rows }) => {
				const m = (key, label, glyph, action, tone, featured = false) =>
					metric(label, number(values[key]), { glyph, tone, action, featured });
				summary.append(grid(4,
					m("subscribers", __("Subscribers"), "users", list("Subscriber", current), "info"),
					m("premises", __("Current Premises"), "house", list("Premises", { ...current, status: "Active" }), "info"),
					m("contracts", __("Active Contracts"), "files", list("Service Contract",
						{ docstatus: 1, status: ["in", ["Active", "Suspended"]] }), "info"),
					m("active", __("Active Services"), "droplets", services("Active"), "good", true),
				));
				states.append(grid(3,
					m("active", __("Active Services"), "check", services("Active"), "good"),
					m("suspended", __("Suspended Services"), "pause", services("Suspended"), "warning"),
					m("activation", __("Pending Activation"), "clock", services("Pending Activation")),
				));
				operations.prepend(group("qota-home-rows",
					m("suspensions", __("Suspensions Pending Execution"), "file-clock", list("Service Status Cycle",
						{ docstatus: 1, status: "Suspension Scheduled" }), "warning"),
					m("reconnections", __("Pending Reconnections"), "refresh-cw", list("Service Status Cycle",
						{ docstatus: 1, status: ["in", ["Reconnection Requested", "Pending Reconnection Payment", "Reconnection Scheduled"]] }), "warning"),
					m("incidents", __("Open Service Incidents"), "triangle-alert",
						list("Service Incident Report", { ...current, status: "Pending" })),
				));
				// Keep the heading first and the reading row last as the requests finish independently.
				operations.prepend(operations.querySelector(".qota-home-heading"));
				chart(distribution, rows, values.active);
			});
		operations.append(readings);
		const readingData = runSection(readings, __("Pending readings could not be loaded."),
			() => get(api + "get_home_readings"), (reading) => {
				readings.append(metric(__("Pending Meter Readings"), number(reading?.count), {
					glyph: "gauge",
					detail: reading?.cycle || null,
					action: reading?.services.length ? list("Contract Service", { name: ["in", reading.services] }) : null,
				}));
			});
		Promise.all([data, readingData]).finally(() => header.busy(false));
	}
	refresh();
};
