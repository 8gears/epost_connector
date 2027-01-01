app_name = "epost_connector"
app_title = "ePost Connector"
app_publisher = "8gears"
app_description = "Sync the Swiss Post ePost / KLARA digital letterbox into ERPNext"
app_email = "vadim@8gears.com"
app_license = "mit"

# Purchase Invoice creation and the Company/expense-account defaults come from ERPNext.
required_apps = ["erpnext"]

doctype_js = {"Purchase Invoice": "public/js/purchase_invoice.js"}

# The doctypes a letter can be linked to: LINKABLE in inbox/documents.py.
doc_events = {
	doctype: {
		"on_cancel": "epost_connector.inbox.closing.release_letters",
		"on_trash": "epost_connector.inbox.closing.release_letters",
	}
	for doctype in ("Purchase Invoice", "Journal Entry", "Payment Entry")
}
doc_events["Purchase Invoice"].update(
	{
		"validate": "epost_connector.bill_checks.validate",
		"before_submit": "epost_connector.bill_checks.before_submit",
	}
)

after_install = "epost_connector.inbox.custom_fields.install"
after_migrate = "epost_connector.inbox.custom_fields.install"

scheduler_events = {
	"hourly_long": [
		"epost_connector.epost.sync.scheduled_sync",
	],
}

# The letterbox is small and the run is I/O bound; "long" keeps a slow ePost
# response from blocking the shared default queue.
