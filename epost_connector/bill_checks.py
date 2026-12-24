"""What a supplier bill must carry before it can be submitted.

Drafts are never checked: a letter whose number could not be read still becomes a
draft, and the reviewer fills the gap. Switched on by `ePost Settings.check_bills`.

ERPNext's own `Accounts Settings.check_supplier_invoice_uniqueness` is not used
instead: it runs on drafts and on every invoice, passes over a blank number, and so
refuses the invoices a migration copies with the numbers the old system holds.
"""

import frappe
from erpnext.accounts.utils import get_fiscal_year
from frappe import _
from frappe.utils import cint, get_link_to_form, getdate

#: Custom field a migration from Bexio writes. A copied bill was accepted in the old
#: books already, and its file is attached only after the insert.
MIGRATED_FIELD = "bexio_id"


def before_submit(doc, method=None) -> None:
	if doc.get(MIGRATED_FIELD) or not cint(frappe.db.get_single_value("ePost Settings", "check_bills")):
		return

	doc.bill_no = (doc.bill_no or "").strip()
	missing = _missing(doc)
	if missing:
		frappe.throw(
			_("Before you submit this Purchase Invoice, add: {0}.").format(", ".join(missing)),
			frappe.MandatoryError,
			title=_("Supplier Invoice Incomplete"),
		)

	existing = find_same_number(doc)
	if existing:
		frappe.throw(
			_("Supplier Invoice No {0} is already on Purchase Invoice {1}.").format(
				frappe.bold(frappe.utils.escape_html(doc.bill_no)),
				get_link_to_form("Purchase Invoice", existing),
			),
			frappe.DuplicateEntryError,
			title=_("Supplier Invoice Entered Twice"),
		)


def _missing(doc) -> list[str]:
	missing = []
	if not doc.bill_no:
		missing.append(_("Supplier Invoice No"))
	if not doc.bill_date:
		missing.append(_("Supplier Invoice Date"))
	if not frappe.db.exists("File", {"attached_to_doctype": doc.doctype, "attached_to_name": doc.name}):
		missing.append(_("the supplier's document as an attachment"))
	return missing


def find_same_number(doc) -> str | None:
	"""Another invoice with this supplier's number, in the fiscal year or of the same bill date.

	The bill date counts too, because a December bill entered again in January is
	posted in the next fiscal year. A credit note may repeat the number of its invoice.
	"""
	year = get_fiscal_year(doc.posting_date, company=doc.company, as_dict=True)
	others = frappe.get_all(
		"Purchase Invoice",
		filters={
			"company": doc.company,
			"supplier": doc.supplier,
			# `like`, so that a number stored with spaces around it is found; compared below.
			"bill_no": ("like", f"%{doc.bill_no}%"),
			"is_return": cint(doc.is_return),
			"name": ("!=", doc.name),
			"docstatus": ("<", 2),
		},
		fields=["name", "bill_no", "posting_date", "bill_date"],
		order_by="docstatus desc, creation asc",
	)
	for other in others:
		if other.bill_no.strip().casefold() != doc.bill_no.casefold():
			continue
		same_year = year.year_start_date <= getdate(other.posting_date) <= year.year_end_date
		if same_year or other.bill_date == getdate(doc.bill_date):
			return other.name
	return None
