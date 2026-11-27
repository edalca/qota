frappe.listview_settings["Service Contract"] = {
	onload: function (listview) {
		listview.premises_data = {};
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
