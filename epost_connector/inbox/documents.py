"""Find the submitted document that may already book a letter.

Suggestions only: a person confirms. An amount alone is weak, since a monthly
bill repeats it, so it counts only near the letter's date.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import date_diff, flt, getdate

from epost_connector.inbox import matching

LETTER = "ePost Letter"
LOG = "ePost Extraction Log"

#: Per doctype: where a bill number, an amount, a date and the party are kept.
LINKABLE = {
	"Purchase Invoice": {
		"numbers": ("bill_no",),
		"amounts": ("grand_total", "base_grand_total"),
		"dates": ("bill_date", "posting_date"),
		"party": "supplier_name",
	},
	"Journal Entry": {
		"numbers": ("bill_no", "cheque_no"),
		"amounts": ("total_debit",),
		"dates": ("bill_date", "posting_date"),
		"party": "title",
	},
	"Payment Entry": {
		"numbers": ("reference_no",),
		"amounts": ("paid_amount", "received_amount"),
		"dates": ("posting_date",),
		"party": "party_name",
	},
}

#: Swiss bills round to 0.05; a booking may hold the unrounded total.
#: The extra tenth of a cent absorbs float noise at the edge.
AMOUNT_TOLERANCE = 0.051
CLOSE_DAYS = 10
FAR_DAYS = 90
MIN_NUMBER_LENGTH = 4
WEIGHTS = {"file": 8, "number": 4, "amount": 2, "date": 1, "supplier": 1}


def suggest(letter: Any, limit: int = 8) -> list[dict]:
	log = _log(letter)
	files = _same_files(letter)
	found = []
	for doctype in LINKABLE:
		if frappe.has_permission(doctype, "read"):
			found += _search(doctype, letter, log, files.get(doctype, set()))
	found.sort(key=lambda row: (-row["score"], row["days"]))
	found = found[:limit]
	for row in found:
		row["letters"] = frappe.db.count(
			LETTER,
			{"status": "Linked", "linked_doctype": row["doctype"], "linked_document": row["name"]},
		)
	return found


def same_bill_closed(letter: Any, log: Any) -> Any:
	"""A letter a person closed that carries the same bill as this one, or None.

	Its booking may be a Journal Entry or have no number, where the duplicate
	check on Purchase Invoices finds nothing. The amount has to agree because a
	tax office sends every instalment under one number. A credit note may repeat
	the number and amount of its invoice, so the two are told apart by type.
	"""
	number = matching.compact(log.invoice_number)
	if not number or not flt(log.gross_amount):
		return None
	closed = {
		row.extraction_log: row
		for row in frappe.get_all(
			LETTER,
			filters={
				"status": ("in", ("Linked", "Done")),
				"name": ("!=", letter.name),
				"extraction_log": ("is", "set"),
			},
			fields=["name", "status", "linked_document", "extraction_log", "document_kind"],
		)
	}
	if not closed:
		return None
	twins = frappe.get_all(
		LOG,
		filters={"name": ("in", list(closed)), "invoice_number": ("like", _number_pattern(number))},
		fields=["name", "invoice_number", "vendor_name", "vendor_tax_id", "gross_amount", "currency"],
	)
	is_credit = letter.document_kind == "Credit Note"
	for twin in twins:
		if matching.compact(twin.invoice_number) != number:
			continue
		if (closed[twin.name].document_kind == "Credit Note") != is_credit:
			continue
		amounts = flt(twin.gross_amount, 2), flt(log.gross_amount, 2)
		# A credit note's total may be printed with or without the minus sign.
		same_amount = amounts[0] == amounts[1] or (is_credit and amounts[0] == -amounts[1])
		same_currency = not (twin.currency and log.currency) or twin.currency == log.currency
		if same_amount and same_currency and _same_issuer(twin, log):
			return closed[twin.name]
	return None


def _search(doctype: str, letter: Any, log: Any, files: set[str]) -> list[dict]:
	spec = LINKABLE[doctype]
	conditions = _conditions(spec, log, files)
	if not conditions:
		return []
	filters = {"docstatus": 1}
	company = frappe.get_cached_doc("ePost Settings").company
	if company:
		filters["company"] = company
	# `get_list`, not `get_all`: the user sees only what they may read.
	rows = frappe.get_list(
		doctype,
		filters=filters,
		or_filters=conditions,
		fields=["name", *spec["numbers"], *spec["amounts"], *spec["dates"], spec["party"]],
		limit_page_length=0,
	)
	return [hit for row in rows if (hit := _judge(doctype, row, letter, log, files))]


def _conditions(spec: dict, log: Any, files: set[str]) -> list[list]:
	conditions: list[list] = []
	if files:
		conditions.append(["name", "in", sorted(files)])
	number = matching.compact(log.invoice_number)
	if len(number) >= MIN_NUMBER_LENGTH:
		pattern = _number_pattern(number)
		conditions += [[field, "like", pattern] for field in spec["numbers"]]
	amount = abs(flt(log.gross_amount))
	if amount:
		for field in spec["amounts"]:
			for value in (amount, -amount):
				conditions.append([field, "between", [value - AMOUNT_TOLERANCE, value + AMOUNT_TOLERANCE]])
	return conditions


def _number_pattern(number: str) -> str:
	"""Finds a compact number however it is spaced or dashed; the caller compares it exactly."""
	return f"%{'%'.join(number)}%"


def _judge(doctype: str, row: Any, letter: Any, log: Any, files: set[str]) -> dict | None:
	spec = LINKABLE[doctype]
	number = matching.compact(log.invoice_number)
	amount = abs(flt(log.gross_amount))
	days = _days_apart(row, spec["dates"], log.invoice_date or letter.received_at)
	matched = [flt(row[f]) for f in spec["amounts"] if _same_amount(row[f], amount)]
	evidence = []
	if row.name in files:
		evidence.append("file")
	if len(number) >= MIN_NUMBER_LENGTH and any(matching.compact(row[f]) == number for f in spec["numbers"]):
		evidence.append("number")
	if matched:
		evidence.append("amount")
	if not evidence or (evidence == ["amount"] and days > FAR_DAYS):
		return None
	if days <= CLOSE_DAYS:
		evidence.append("date")
	issuer = matching.tokens(log.vendor_name) | matching.tokens(letter.supplier)
	if issuer & matching.tokens(row[spec["party"]]):
		evidence.append("supplier")
	return {
		"doctype": doctype,
		"name": row.name,
		"party": row[spec["party"]],
		"number": next((row[f] for f in spec["numbers"] if row[f]), None),
		"date": next((row[f] for f in spec["dates"] if row[f]), None),
		"amount": matched[0] if matched else flt(row[spec["amounts"][0]]),
		"evidence": evidence,
		"score": sum(WEIGHTS[e] for e in evidence),
		"days": days,
	}


def _same_amount(value: Any, amount: float) -> bool:
	return bool(amount) and abs(abs(flt(value)) - amount) <= AMOUNT_TOLERANCE


def _days_apart(row: Any, fields: tuple[str, ...], on: Any) -> int:
	gaps = [abs(date_diff(row[f], getdate(on))) for f in fields if row[f]] if on else []
	return min(gaps, default=FAR_DAYS + 1)


def _same_files(letter: Any) -> dict[str, set[str]]:
	"""Doctype -> documents that carry the letter's PDF, compared by content."""
	content = letter.file and frappe.db.get_value("File", {"file_url": letter.file}, "content_hash")
	found: dict[str, set[str]] = {}
	if content:
		for row in frappe.get_all(
			"File",
			filters={"content_hash": content, "attached_to_doctype": ("in", list(LINKABLE))},
			fields=["attached_to_doctype", "attached_to_name"],
		):
			found.setdefault(row.attached_to_doctype, set()).add(row.attached_to_name)
	return found


def _same_issuer(one: Any, other: Any) -> bool:
	tax_ids = matching.tax_key(one.vendor_tax_id), matching.tax_key(other.vendor_tax_id)
	if all(tax_ids):
		return tax_ids[0] == tax_ids[1]
	name = matching.normalise(one.vendor_name)
	return bool(name) and name == matching.normalise(other.vendor_name)


def _log(letter: Any) -> Any:
	if letter.extraction_log and frappe.db.exists(LOG, letter.extraction_log):
		return frappe.get_doc(LOG, letter.extraction_log)
	return frappe._dict()
