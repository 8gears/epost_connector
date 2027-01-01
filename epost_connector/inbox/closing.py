"""Close a letter that was dealt with outside the pipeline, and undo that.

`Linked`: an existing submitted document books it. `Done`: handled, and there is
no document to point at. Both are a person's statement, so only a person takes
them back, with one exception: when the linked document is cancelled or deleted
nothing books the letter any more, and it returns to `Needs Review`.

The link has fields of its own instead of using `purchase_invoice`, because a
review deletes the unsubmitted invoice that `purchase_invoice` names.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from epost_connector.epost.sync import CLOSED_BY_PERSON, TERMINAL_STATUSES
from epost_connector.inbox import documents
from epost_connector.inbox.process import delete_draft, linked_invoice

DOCTYPE = "ePost Letter"


@frappe.whitelist()
def suggest_documents(letter_name: str) -> list[dict]:
	"""Link dialog: submitted documents that may book this letter, best evidence first."""
	letter = frappe.get_doc(DOCTYPE, letter_name)
	letter.check_permission("read")
	return documents.suggest(letter)


@frappe.whitelist()
def link_document(letter_name: str, document_type: str, document_name: str, replace_draft: int = 0) -> dict:
	"""Close the letter as booked by an existing document.

	Several letters may name the same document: an invoice and its reminder are
	settled by one booking.
	"""
	letter = _writable(letter_name)
	letter.refuse_if_closed()
	_check_target(document_type, document_name)
	_give_up_draft(letter, cint(replace_draft))

	_close(
		letter,
		"Linked",
		_("Linked to {0} {1} by {2}.").format(_(document_type), document_name, frappe.session.user),
		linked_doctype=document_type,
		linked_document=document_name,
	)
	return {"status": letter.status}


@frappe.whitelist()
def mark_done(names: str | list, note: str | None = None) -> int:
	"""Close letters that need no document. Letters already finished are left as they are."""
	if isinstance(names, str):
		names = json.loads(names) if names.startswith("[") else [names]
	text = f"{_('Marked as done by {0}.').format(frappe.session.user)} {(note or '').strip()}".strip()
	done = 0
	# Sorted, here and wherever letters are locked in a row: two runs over the same
	# letters in different orders would deadlock.
	for name in sorted(names):
		letter = _writable(name)
		if letter.status in TERMINAL_STATUSES:
			continue
		_close(letter, "Done", text)
		done += 1
	return done


@frappe.whitelist()
def undo_close(letter_name: str) -> dict:
	"""Put a `Linked` or `Done` letter back to the status and note it had before."""
	letter = _writable(letter_name)
	if letter.status not in CLOSED_BY_PERSON:
		frappe.throw(_("This letter is neither linked nor marked as done."))
	_reopen(letter, letter.status_before or "Needs Review", letter.note_before)
	return {"status": letter.status}


def release_letters(doc: Any, method: str | None = None) -> None:
	"""`on_cancel` and `on_trash` of a linkable document: it books its letters no longer.

	On delete this runs before Frappe looks for links to the document, so a letter
	never stands in the way of the delete.
	"""
	if not documents.closing_installed():
		return
	# A locking read: a plain one sees the state from when the cancel began, and would
	# miss a letter linked since then.
	names = frappe.db.get_values(
		DOCTYPE,
		{"status": "Linked", "linked_doctype": doc.doctype, "linked_document": doc.name},
		"name",
		order_by="name",
		for_update=True,
		pluck=True,
	)
	reason = (
		_("{0} {1}, which this letter was linked to, was deleted.")
		if method == "on_trash"
		else _("{0} {1}, which this letter was linked to, was cancelled.")
	).format(_(doc.doctype), doc.name)
	for name in names:
		letter = frappe.get_doc(DOCTYPE, name, for_update=True)
		_reopen(letter, "Needs Review", " ".join(filter(None, (reason, letter.note_before))))


def _writable(name: str):
	# Locked, so that a pipeline run reading the letter at the same time fails on
	# its own save instead of overwriting the decision.
	letter = frappe.get_doc(DOCTYPE, name, for_update=True)
	letter.check_permission("write")
	return letter


def _check_target(document_type: str, document_name: str) -> None:
	if document_type not in documents.LINKABLE:
		frappe.throw(_("A letter cannot be linked to a {0}.").format(_(document_type)))
	# Locked until the letter is saved: a cancel in between would not see the link.
	target = frappe.get_doc(document_type, document_name, for_update=True)
	target.check_permission("read")
	if target.docstatus != 1:
		frappe.throw(
			_("{0} {1} is not submitted, so it books nothing. Submit it first, then link the letter.").format(
				_(document_type), document_name
			)
		)


def _give_up_draft(letter: Any, confirmed: int) -> None:
	"""The pipeline's own draft would book the bill a second time, so it goes first.

	Whatever the letter's status: ignoring a drafted letter leaves its draft.
	"""
	invoice = linked_invoice(letter)
	if not invoice or invoice.docstatus == 2:
		return
	if invoice.docstatus == 1:
		frappe.throw(_("This letter is already booked as Purchase Invoice {0}.").format(invoice.name))
	if not confirmed:
		frappe.throw(_("This letter has the draft {0}, which must be deleted first.").format(invoice.name))
	delete_draft(letter, invoice)
	if letter.status == "Drafted" or (
		letter.status == "Duplicate" and invoice.name in (letter.processing_note or "")
	):
		# The draft cannot be brought back, so an undo leads to a review.
		letter.status = "Needs Review"
	deleted = _("Draft {0} was deleted when the letter was linked.").format(invoice.name)
	letter.processing_note = " ".join(filter(None, (letter.processing_note, deleted)))


def _close(letter: Any, status: str, note: str, **link) -> None:
	letter.update({"status_before": letter.status, "note_before": letter.processing_note, **link})
	letter.status = status
	letter.processing_note = note
	letter.flags.closing = True
	letter.save()


def _reopen(letter: Any, status: str, note: str | None) -> None:
	letter.update(
		{
			"status": status,
			"processing_note": note,
			"linked_doctype": None,
			"linked_document": None,
			"status_before": None,
			"note_before": None,
		}
	)
	letter.flags.closing = True
	# Permission was checked on the letter, or on the document being cancelled or
	# deleted. A stale link elsewhere on the letter must not stop that cancel.
	letter.flags.ignore_links = True
	letter.save(ignore_permissions=True)
