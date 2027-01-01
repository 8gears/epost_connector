"""What a supplier bill must carry before it can be submitted.

Drafts are never checked: a letter whose number could not be read still becomes a
draft, and the reviewer fills the gap. Switched on by `ePost Settings.check_bills`.

ERPNext's own `Accounts Settings.check_supplier_invoice_uniqueness` is not used
instead: it runs on drafts and on every invoice, passes over a blank number, and so
refuses the invoices a migration copies with the numbers the old system holds.
"""

import unicodedata

import frappe
from erpnext.accounts.utils import get_fiscal_year
from frappe import _
from frappe.utils import cint, get_link_to_form, getdate

#: Custom field a migration from Bexio writes. A copied bill was accepted in the old
#: books already, and its file is attached only after the insert.
MIGRATED_FIELD = "bexio_id"


class DuplicateBillNoError(frappe.ValidationError):
	"""The supplier's invoice number is already on another of its Purchase Invoices."""


def validate(doc, method=None) -> None:
	# In validate, not before_submit: the controller's before_submit writes the number into the remarks.
	if doc.bill_no and _checked(doc):
		doc.bill_no = doc.bill_no.strip()


def before_submit(doc, method=None) -> None:
	if not _checked(doc) or _auto_repeat_copy(doc):
		return

	missing = [] if _made_by_erpnext(doc) else _missing(doc)
	if missing:
		frappe.throw(
			_("Before you submit this Purchase Invoice, add: {0}.").format(", ".join(missing)),
			frappe.MandatoryError,
			title=_("Supplier Invoice Incomplete"),
		)

	existing = find_same_number(
		doc.company,
		doc.supplier,
		doc.bill_no,
		posting_date=doc.posting_date,
		bill_date=doc.bill_date,
		is_return=cint(doc.is_return),
		return_against=doc.return_against,
		exclude=doc.name,
	)
	if existing:
		frappe.throw(
			_("Supplier Invoice No {0} is already on Purchase Invoice {1}.").format(
				frappe.bold(frappe.utils.escape_html(doc.bill_no)),
				get_link_to_form("Purchase Invoice", existing),
			),
			DuplicateBillNoError,
			title=_("Supplier Invoice Entered Twice"),
		)


def enabled() -> bool:
	# The cached doc, not get_single_value: that throws for a field migrate has not added yet.
	return bool(cint(frappe.get_cached_doc("ePost Settings").get("check_bills")))


def _checked(doc) -> bool:
	return enabled() and not _migrated_insert(doc)


def _migrated_insert(doc) -> bool:
	"""The Bexio loader inserting a copy. A copied draft a person submits later is checked."""
	return bool(doc.flags.in_insert and doc.meta.has_field(MIGRATED_FIELD) and doc.get(MIGRATED_FIELD))


def _auto_repeat_copy(doc) -> bool:
	"""A repetition Auto Repeat is submitting, which copies its template's Supplier Invoice No.

	Proven by the in-memory flag `AutoRepeat.make_new_document` sets, not by the `auto_repeat`
	link: the template carries that link too, and an API caller can set it.
	"""
	source = doc.flags.updater_reference or {}
	return (
		bool(doc.get("auto_repeat"))
		and source.get("doctype") == "Auto Repeat"
		and source.get("docname") == doc.auto_repeat
	)


def _made_by_erpnext(doc) -> bool:
	"""Created and submitted by a tool, with no person to fill in the number, the date or the file."""
	return bool(frappe.flags.in_import or doc.get("is_opening") == "Yes" or doc.get("subscription"))


def _missing(doc) -> list[str]:
	missing = []
	if not normalize(doc.bill_no):
		missing.append(_("Supplier Invoice No"))
	if not doc.bill_date:
		missing.append(_("Supplier Invoice Date"))
	# Inserted already submitted, the bill has no name a file could have been attached to.
	if not doc.flags.in_insert and not frappe.db.exists(
		"File", {"attached_to_doctype": doc.doctype, "attached_to_name": doc.name}
	):
		missing.append(_("the supplier's document as an attachment"))
	return missing


def normalize(bill_no: str | None) -> str:
	"""A supplier's number as compared: NFKC, no invisible format characters, trimmed, case folded."""
	# Format characters first: one between a letter and its combining mark would block NFKC composing them.
	visible = "".join(c for c in bill_no or "" if unicodedata.category(c) != "Cf")
	return unicodedata.normalize("NFKC", visible).strip().casefold()


def find_same_number(
	company: str | None,
	supplier: str | None,
	bill_no: str | None,
	posting_date=None,
	bill_date=None,
	is_return: int = 0,
	return_against: str | None = None,
	exclude: str | None = None,
	invoice_unknown: bool = False,
) -> str | None:
	"""Another invoice or credit note of the supplier with this number, in the fiscal year or of the same bill date.

	The bill date counts too, because a December bill entered again in January is
	posted in the next fiscal year. A credit note may repeat the number of the invoice
	it returns, and credit notes against one invoice may share it. With `invoice_unknown`
	(a credit note whose invoice is not chosen yet, as the inbox drafts it) any invoice
	may be the one it returns; another credit note with the number still counts.

	Without a posting date in a fiscal year and without a bill date there is no window,
	and every date counts: a number is then never passed for want of a date.

	The numbers are compared in Python after `normalize`, because the database cannot
	apply NFKC; the query narrows by supplier and dates only.
	"""
	number = normalize(bill_no)
	if not (number and supplier):
		return None

	dates = {}
	year = fiscal_year_dates(company, posting_date)
	if year:
		dates["posting_date"] = ("between", year)
	if bill_date:
		dates["bill_date"] = getdate(bill_date)

	filters = {"supplier": supplier, "docstatus": ("<", 2), "bill_no": ("is", "set")}
	if company:
		filters["company"] = company
	if exclude:
		filters["name"] = ("!=", exclude)
	others = frappe.get_all(
		"Purchase Invoice",
		filters=filters,
		or_filters=dates or None,
		fields=["name", "bill_no", "is_return", "return_against"],
		order_by="docstatus desc, creation asc",
	)
	return first_repeat(bill_no, others, is_return, return_against, exclude, invoice_unknown)


def fiscal_year_dates(company: str | None, date) -> list | None:
	"""First and last day of the fiscal year `date` is in, None without one."""
	year = date and get_fiscal_year(date, company=company, as_dict=True, raise_on_missing=False)
	return [year.year_start_date, year.year_end_date] if year else None


def first_repeat(
	bill_no: str | None,
	others: list,
	is_return: int = 0,
	return_against: str | None = None,
	exclude: str | None = None,
	invoice_unknown: bool = False,
) -> str | None:
	"""The first of `others` (name, bill_no, is_return, return_against) this number repeats.

	The caller has narrowed them to the same issuer and dates. Also used for the bills
	of closed letters (`inbox/documents.py`).
	"""
	number = normalize(bill_no)
	for other in others:
		if normalize(other.bill_no) != number:
			continue
		if invoice_unknown and cint(is_return) and not cint(other.is_return):
			continue
		if not _may_share(is_return, return_against, exclude, other):
			return other.name
	return None


def _may_share(is_return, return_against, name, other) -> bool:
	if cint(is_return) and return_against:
		if other.name == return_against or (cint(other.is_return) and other.return_against == return_against):
			return True
	return bool(name and cint(other.is_return) and other.return_against == name)
