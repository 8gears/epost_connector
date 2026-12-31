const STATUS_COLORS = {
	New: "orange",
	Downloaded: "blue",
	"Waiting for Supplier": "orange",
	"Needs Review": "orange",
	Drafted: "green",
	"Not Bookable": "gray",
	Duplicate: "gray",
	Ignored: "gray",
	Linked: "green",
	Done: "gray",
};

// The views a bookkeeper actually works from, offered under a Quick Filters
// button. "To Review" is the queue that needs a human here; the drafts
// themselves are reviewed in the Purchase Invoice list.
const QUICK_FILTERS = {
	"To Review": [["status", "in", ["Waiting for Supplier", "Needs Review"]]],
	"Not Processed": [["status", "in", ["New", "Downloaded"]]],
	Drafted: [["status", "=", "Drafted"]],
	"Not Bookable": [["status", "in", ["Not Bookable", "Duplicate"]]],
	"Linked or Done": [["status", "in", ["Linked", "Done"]]],
	"Sync Errors": [["sync_error", "is", "set"]],
};

frappe.listview_settings["ePost Letter"] = {
	add_fields: ["status", "file", "purchase_invoice", "sync_error"],

	// Ignored letters are a decision already taken; they are one click away
	// under Quick Filters rather than in everyone's default view.
	filters: [["status", "!=", "Ignored"]],

	get_indicator(doc) {
		if (doc.sync_error) {
			return [__("Sync Error"), "red", "sync_error,is,set"];
		}
		return [__(doc.status), STATUS_COLORS[doc.status] || "gray", `status,=,${doc.status}`];
	},

	formatters: {
		received_at(value) {
			return value ? frappe.datetime.comment_when(value) : "";
		},
	},

	// A bookkeeper scans the list and wants the scan itself, not the record.
	button: {
		show: (doc) => Boolean(doc.file),
		get_label: () => __("PDF"),
		get_description: (doc) => __("Open the PDF for {0}", [doc.title || doc.name]),
		action: (doc) => window.open(doc.file, "_blank", "noopener"),
	},

	onload(listview) {
		// Mirrors frappe.only_for() on run_sync_now, so an Accounts User is not
		// shown a button that can only answer with a permission error.
		if (can_sync()) {
			listview.page.add_inner_button(__("Sync Now"), () => sync_now(listview));
			listview.page.add_inner_button(__("Process All"), () => analyze_all(listview));
		}
		listview.page.add_inner_button(__("Sync Log"), () =>
			frappe.set_route("List", "ePost Sync Log")
		);

		Object.keys(QUICK_FILTERS).forEach((label) => {
			listview.page.add_inner_button(
				__(label),
				() => apply_quick_filter(listview, QUICK_FILTERS[label]),
				__("Quick Filters")
			);
		});
		listview.page.add_inner_button(
			__("Everything"),
			() => apply_quick_filter(listview, []),
			__("Quick Filters")
		);

		listview.page.add_action_item(__("Mark as Not Bookable"), () => bulk_not_bookable(listview));
		listview.page.add_action_item(__("Mark as Ignored"), () => bulk_ignore(listview));
		listview.page.add_action_item(__("Mark as Done"), () => bulk_done(listview));
	},
};

function can_sync() {
	return ["System Manager", "Accounts Manager"].some((role) => frappe.user_roles.includes(role));
}

function apply_quick_filter(listview, filters) {
	// clear() refreshes on its own, so "Everything" needs nothing after it.
	listview.filter_area
		.clear()
		.then(() => listview.filter_area.add(filters.map((f) => ["ePost Letter", ...f])));
}

function bulk_not_bookable(listview) {
	const names = listview.get_checked_items(true);
	if (!names.length) {
		return;
	}

	frappe.confirm(
		__("Confirm that {0} letters are not booked? Drafted and ignored letters are left as they are.", [
			names.length,
		]),
		() =>
			frappe
				.xcall("epost_connector.inbox.process.mark_not_bookable", { names })
				.then(() => listview.refresh())
	);
}

function bulk_ignore(listview) {
	const names = listview.get_checked_items(true);
	if (!names.length) {
		return;
	}

	frappe.confirm(
		__("Ignore {0} letters? They stay in ERPNext but drop out of the import queue.", [names.length]),
		() => {
			frappe
				.xcall("frappe.desk.doctype.bulk_update.bulk_update.submit_cancel_or_update_docs", {
					doctype: "ePost Letter",
					docnames: names,
					action: "update",
					data: { status: "Ignored" },
				})
				.then(() => listview.refresh());
		}
	);
}

function bulk_done(listview) {
	const names = listview.get_checked_items(true);
	if (!names.length) {
		return;
	}

	frappe.prompt(
		{
			fieldname: "note",
			fieldtype: "Data",
			label: __("Note"),
			description: __("Optional, written on each letter. Letters already finished are left as they are."),
		},
		({ note }) =>
			frappe.xcall("epost_connector.inbox.closing.mark_done", { names, note }).then((done) => {
				frappe.show_alert({ message: __("{0} letters marked as done.", [done]), indicator: "green" });
				listview.refresh();
			}),
		__("Mark {0} Letters as Done", [names.length]),
		__("Mark as Done")
	);
}

function analyze_all(listview) {
	frappe.confirm(
		__("Process every downloaded letter: read it with the configured model, match the supplier and create draft invoices. With a hosted model this costs one to three model calls per letter."),
		() =>
			frappe.call({
				method: "epost_connector.extraction.pipeline.analyze_all",
				callback: ({ message }) => {
					frappe.show_alert({
						message: message && message.already_running
							? __("A processing run is already queued.")
							: __("Processing queued. Letters move on as they are read."),
						indicator: "blue",
					});
					listview.refresh();
				},
			})
	);
}

function sync_now(listview) {
	frappe.call({
		method: "epost_connector.epost.sync.run_sync_now",
		freeze: true,
		freeze_message: __("Queueing the sync..."),
		callback: () => {
			// No anchor: there is no route helper for a list the way
			// get_form_link covers documents, and the Sync Log button is one
			// click away regardless.
			frappe.show_alert({
				message: __("Sync queued. Every run writes an ePost Sync Log."),
				indicator: "blue",
			});
			listview.refresh();
		},
	});
}
