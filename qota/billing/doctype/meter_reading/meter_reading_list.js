frappe.listview_settings["Meter Reading"] = {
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
			const safeVal = frappe.utils.escape_html(val || "");
			const listview = cur_list;
			const data = listview.premises_data ? listview.premises_data[val] : null;
			if (data) {
				const safeBlock = frappe.utils.escape_html(data.block || "");
				const safeHouse = frappe.utils.escape_html(data.house_number || "");
				return `
					<div style="line-height: 1.4;">
						<span>${safeVal}</span><br>
						<small>${__("Block")}: ${safeBlock}, ${__("House Number")}: ${safeHouse}</small>
					</div>
				`;
			}
			return `<span class="text-muted">${safeVal}...</span>`;
		},
	},
};
