frappe.listview_settings["Service Incident Report"] = {
    filters: [["status", "=", "Pending"]],
    get_indicator(doc) {
        return doc.status === "Seen" ? [__("Seen"), "green", "status,=,Seen"] : [__("Pending"), "orange", "status,=,Pending"];
    },
};
