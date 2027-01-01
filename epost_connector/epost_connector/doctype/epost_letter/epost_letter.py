# Frappe resolves a controller class by `doctype.replace(" ", "")`, so this
# class must stay `ePostLetter` and cannot be renamed to PascalCase.

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

from epost_connector.epost.exceptions import ePostError
from epost_connector.epost.sync import CLOSED_BY_PERSON, STATUS_RANK

#: Written only by `inbox/closing.py`, which checks the linked document.
CLOSING_FIELDS = ("linked_doctype", "linked_document", "status_before", "note_before")


class ePostLetter(Document):
	def validate(self) -> None:
		self._guard_closing()
		self._block_status_regression()

	def refuse_if_closed(self) -> None:
		"""For every path that could take the letter further or draft from it."""
		if self.status in CLOSED_BY_PERSON:
			frappe.throw(
				_("This letter is {0}. Undo that first.").format(_(self.status)),
				title=_("Letter Already Closed"),
			)

	def on_update(self) -> None:
		self._continue_when_supplier_is_chosen()

	def _guard_closing(self) -> None:
		"""A plain save, from the form or the API, neither closes nor reopens a letter.

		It would skip the check of the linked document and lose the state an undo
		goes back to.
		"""
		if self.flags.closing:
			return
		previous = self.get_doc_before_save() or frappe._dict(status="New")
		status_moved = previous.status != self.status and {previous.status, self.status} & CLOSED_BY_PERSON
		if status_moved or any((previous.get(f) or None) != (self.get(f) or None) for f in CLOSING_FIELDS):
			frappe.throw(
				_("Use Link to Existing Document, Mark as Done or Undo on the letter."),
				title=_("Not Changed by Hand"),
			)

	def _block_status_regression(self) -> None:
		"""The pipeline runs one way, with deliberate escape hatches.

		"Ignored" is a decision a user may take at any point; a letter whose
		Purchase Invoice was deleted must be able to come back into the queue;
		and an explicit re-run (`flags.reprocess`) starts a letter over.
		"""
		previous = self.get_doc_before_save()
		if not previous or previous.status == self.status:
			return

		if STATUS_RANK.get(self.status, 0) >= STATUS_RANK.get(previous.status, 0):
			return

		if self.status == "Ignored" or self.flags.reprocess or self.flags.closing:
			return

		if previous.status == "Drafted" and not (
			self.purchase_invoice and frappe.db.exists("Purchase Invoice", self.purchase_invoice)
		):
			return

		frappe.throw(
			_("Status cannot move back from {0} to {1}").format(previous.status, self.status),
			title=_("Pipeline runs forward"),
		)

	def _continue_when_supplier_is_chosen(self) -> None:
		"""A supplier set on a waiting letter is the reviewer's answer; carry on."""
		if self.status != "Waiting for Supplier" or not self.supplier or self.flags.in_processing:
			return
		# An undo brings back a letter whose job found it closed and did nothing.
		if not (self.has_value_changed("supplier") or self.flags.closing):
			return
		frappe.enqueue(
			"epost_connector.inbox.process.process_letter_by_name",
			queue="long",
			enqueue_after_commit=True,
			letter_name=self.name,
			confirmed=True,
		)


@frappe.whitelist()
def download_pdf(letter_name: str) -> dict:
	"""Desk button: fetch this letter's PDF from ePost if it is missing."""
	from epost_connector.epost.sync import LetterSync

	letter = frappe.get_doc("ePost Letter", letter_name)
	letter.check_permission("write")

	try:
		LetterSync().download(letter)
	except ePostError as exc:
		frappe.throw(str(exc), title=_("Download failed"))

	return {"file": letter.file, "status": letter.status}
