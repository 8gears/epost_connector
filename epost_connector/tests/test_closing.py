"""Letters a person closes outside the pipeline: linked to a document, or done."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import frappe

from epost_connector.epost.import_invoice import create_purchase_invoice
from epost_connector.epost.sync import sync_letters
from epost_connector.inbox import matching
from epost_connector.inbox.closing import (
	link_document,
	mark_done,
	release_letters,
	suggest_documents,
	undo_close,
)
from epost_connector.inbox.documents import same_bill_closed
from epost_connector.inbox.process import (
	mark_not_bookable,
	process,
	process_letter,
	retry_waiting,
	review,
)
from epost_connector.tests.booking_fixtures import book_invoice, expense_accounts
from epost_connector.tests.site_base import cost_center
from epost_connector.tests.test_process import KNOWN, ProcessTestCase, _invoice, _returning

UNKNOWN = "Closing Unknown Vendor GmbH"
TRIAGE_USER = "epost-triage@example.com"
TRIAGE_ROLE = "ePost Triage Test"


class ClosingTestCase(ProcessTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.booked: list[tuple[str, str]] = []
		# Runs before the base class removes the Suppliers these documents name.
		self.addCleanup(self.remove_booked)

	def remove_booked(self) -> None:
		frappe.set_user("Administrator")
		# Payments before the bills they pay.
		for doctype, name in reversed(self.booked):
			if frappe.db.exists(doctype, name):
				doc = frappe.get_doc(doctype, name)
				if doc.docstatus == 1:
					doc.cancel()
				self.remove_ledger_rows(name)
				frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
		frappe.db.commit()

	@staticmethod
	def remove_ledger_rows(name: str) -> None:
		"""Frappe gives a deleted invoice's number to the next one, which would inherit the rows."""
		for ledger in ("GL Entry", "Payment Ledger Entry"):
			frappe.db.delete(ledger, {"voucher_no": name})

	def waiting(self, **values):
		"""Every letter of the mock letterbox, stopped at `Waiting for Supplier`."""
		with _returning(_invoice(vendor_name=UNKNOWN, **values)):
			sync_letters()
		letter = self.letter_doc("inbox-1")
		self.assertEqual(letter.status, "Waiting for Supplier")
		return letter

	def bill(self, amount: float = 108.1, number: str | None = None, date: str = "2024-05-02") -> str:
		account = expense_accounts(self.company, 1)[0]
		name = book_invoice(self.company, KNOWN, [(account, None, amount)], posting_date=date)
		if number:
			frappe.db.set_value("Purchase Invoice", name, "bill_no", number)
		self.booked.append(("Purchase Invoice", name))
		return name

	def journal_entry(self, amount: float = 108.1) -> str:
		debit, credit = expense_accounts(self.company, 2)
		entry = frappe.new_doc("Journal Entry")
		entry.update({"company": self.company, "posting_date": "2024-05-02"})
		center = cost_center(self.company)
		entry.append(
			"accounts", {"account": debit, "debit_in_account_currency": amount, "cost_center": center}
		)
		entry.append(
			"accounts", {"account": credit, "credit_in_account_currency": amount, "cost_center": center}
		)
		entry.insert(ignore_permissions=True)
		entry.submit()
		self.booked.append(("Journal Entry", entry.name))
		return entry.name

	def payment(self, bill: str) -> str:
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		cash = frappe.db.get_value(
			"Account", {"company": self.company, "account_type": "Cash", "is_group": 0}, "name"
		)
		entry = get_payment_entry("Purchase Invoice", bill, bank_account=cash)
		entry.update({"posting_date": "2024-05-03", "reference_no": "P-1", "reference_date": "2024-05-03"})
		entry.insert(ignore_permissions=True)
		entry.submit()
		self.booked.append(("Payment Entry", entry.name))
		return entry.name

	def linked(self, **values):
		letter = self.waiting(**values)
		bill = self.bill()
		link_document(letter.name, "Purchase Invoice", bill)
		return self.letter_doc("inbox-1"), bill

	@contextmanager
	def another_user(self):
		"""A second database connection whose work is committed, unseen by this one's snapshot."""
		frappe.db.commit()
		frappe.db.count("ePost Letter")
		mine = frappe.local.db
		frappe.connect(site=frappe.local.site, set_admin_as_user=False)
		try:
			yield
			frappe.db.commit()
		finally:
			frappe.db.close()
			frappe.local.db = mine

	@contextmanager
	def another_user_without_commit(self):
		mine = frappe.local.db
		frappe.connect(site=frappe.local.site, set_admin_as_user=False)
		try:
			yield
		finally:
			frappe.db.rollback()
			frappe.db.close()
			frappe.local.db = mine

	def drafts(self) -> int:
		return frappe.db.count("Purchase Invoice", {"docstatus": 0})

	def triage_user(self) -> None:
		"""May write letters, may read no accounting document."""
		if not frappe.db.exists("Role", TRIAGE_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": TRIAGE_ROLE}).insert()
		permission = frappe.get_doc(
			{
				"doctype": "Custom DocPerm",
				"parent": "ePost Letter",
				"role": TRIAGE_ROLE,
				"read": 1,
				"write": 1,
			}
		).insert()
		self.addCleanup(frappe.db.delete, "Custom DocPerm", {"name": permission.name})
		if not frappe.db.exists("User", TRIAGE_USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": TRIAGE_USER,
					"first_name": "Triage",
					"send_welcome_email": 0,
					"roles": [{"role": TRIAGE_ROLE}],
				}
			).insert()
		frappe.clear_cache(doctype="ePost Letter")
		self.addCleanup(frappe.clear_cache, doctype="ePost Letter")


class LinkTest(ClosingTestCase):
	def test_linking_closes_the_letter_and_undo_restores_status_and_note(self):
		before = self.waiting()
		bill = self.bill()

		link_document(before.name, "Purchase Invoice", bill)

		letter = self.letter_doc("inbox-1")
		self.assertEqual(
			(letter.status, letter.linked_doctype, letter.linked_document),
			("Linked", "Purchase Invoice", bill),
		)
		self.assertIn(frappe.session.user, letter.processing_note)
		self.assertFalse(letter.purchase_invoice)

		undo_close(letter.name)

		letter = self.letter_doc("inbox-1")
		self.assertEqual((letter.status, letter.processing_note), (before.status, before.processing_note))
		self.assertFalse(letter.linked_document or letter.linked_doctype or letter.status_before)

	def test_a_journal_entry_can_answer_a_letter(self):
		letter = self.waiting()

		link_document(letter.name, "Journal Entry", self.journal_entry())

		self.assertEqual(self.letter_doc("inbox-1").status, "Linked")

	def test_a_payment_can_answer_a_letter_and_its_cancel_reopens_it(self):
		letter = self.waiting()
		payment = self.payment(self.bill())
		found = [row["name"] for row in suggest_documents(letter.name)]
		self.assertIn(payment, found)

		link_document(letter.name, "Payment Entry", payment)

		self.assertEqual(self.letter_doc("inbox-1").status, "Linked")
		frappe.get_doc("Payment Entry", payment).cancel()
		self.assertEqual(self.letter_doc("inbox-1").status, "Needs Review")

	def test_the_draft_of_an_ignored_letter_is_not_left_behind(self):
		with _returning(_invoice()):
			sync_letters()
		letter = self.letter_doc("inbox-1")
		letter.status = "Ignored"
		letter.processing_note = "Kept for the archive."
		letter.save()
		draft, bill = letter.purchase_invoice, self.bill()

		with self.assertRaisesRegex(frappe.ValidationError, draft):
			link_document(letter.name, "Purchase Invoice", bill)
		link_document(letter.name, "Purchase Invoice", bill, replace_draft=1)

		self.assertFalse(frappe.db.exists("Purchase Invoice", draft))
		undo_close(letter.name)
		letter = self.letter_doc("inbox-1")
		self.assertEqual(letter.status, "Ignored")
		self.assertTrue(letter.processing_note.startswith("Kept for the archive."))
		self.assertIn(draft, letter.processing_note)

	def test_the_document_itself_is_not_changed(self):
		letter = self.waiting()
		bill = self.bill()
		before = frappe.db.get_value("Purchase Invoice", bill, "modified")

		link_document(letter.name, "Purchase Invoice", bill)

		self.assertEqual(frappe.db.get_value("Purchase Invoice", bill, "modified"), before)
		self.assertFalse(frappe.db.exists("File", {"attached_to_name": bill}))

	def test_a_draft_a_cancelled_and_a_foreign_doctype_are_refused(self):
		letter = self.waiting()
		bill = self.bill()
		for docstatus in (0, 2):
			frappe.db.set_value("Purchase Invoice", bill, "docstatus", docstatus)
			with self.assertRaisesRegex(frappe.ValidationError, "not submitted"):
				link_document(letter.name, "Purchase Invoice", bill)
		frappe.db.set_value("Purchase Invoice", bill, "docstatus", 1)
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be linked"):
			link_document(letter.name, "Supplier", self.supplier)

		self.assertEqual(self.letter_doc("inbox-1").status, "Waiting for Supplier")

	def test_one_document_answers_several_letters(self):
		self.waiting()
		bill = self.bill()
		names = frappe.get_all("ePost Letter", filters={"status": "Waiting for Supplier"}, pluck="name")[:2]

		for name in names:
			link_document(name, "Purchase Invoice", bill)

		self.assertEqual(frappe.db.count("ePost Letter", {"linked_document": bill}), 2)

	def test_the_pipelines_own_draft_is_deleted_only_on_request(self):
		with _returning(_invoice()):
			sync_letters()
		letter = self.letter_doc("inbox-1")
		draft, bill = letter.purchase_invoice, self.bill()
		self.assertEqual(letter.status, "Drafted")

		with self.assertRaisesRegex(frappe.ValidationError, draft):
			link_document(letter.name, "Purchase Invoice", bill)
		self.assertTrue(frappe.db.exists("Purchase Invoice", draft))

		link_document(letter.name, "Purchase Invoice", bill, replace_draft=1)

		self.assertFalse(frappe.db.exists("Purchase Invoice", draft))
		self.assertFalse(self.letter_doc("inbox-1").purchase_invoice)
		undo_close(letter.name)
		letter = self.letter_doc("inbox-1")
		self.assertEqual(letter.status, "Needs Review")
		self.assertIn(draft, letter.processing_note)

	def test_a_draft_submitted_meanwhile_is_not_deleted(self):
		with _returning(_invoice()):
			sync_letters()
		letter, bill = self.letter_doc("inbox-1"), self.bill()
		draft = letter.purchase_invoice
		self.booked.append(("Purchase Invoice", draft))
		with self.another_user():
			frappe.get_doc("Purchase Invoice", draft).submit()

		with self.assertRaisesRegex(frappe.ValidationError, "submitted"):
			link_document(letter.name, "Purchase Invoice", bill, replace_draft=1)
		frappe.db.rollback()

		self.assertEqual(frappe.db.get_value("Purchase Invoice", draft, "docstatus"), 1)
		self.assertTrue(frappe.db.exists("GL Entry", {"voucher_no": draft}))

	def test_undo_does_not_bring_back_a_duplicate_of_the_deleted_draft(self):
		with _returning(_invoice()):
			sync_letters()
		letter, bill = self.letter_doc("inbox-1"), self.bill()
		draft = letter.purchase_invoice
		letter.db_set(
			{"status": "Duplicate", "processing_note": f"Already recorded as Purchase Invoice {draft}."}
		)

		link_document(letter.name, "Purchase Invoice", bill, replace_draft=1)
		undo_close(letter.name)

		self.assertEqual(self.letter_doc("inbox-1").status, "Needs Review")

	def test_undo_continues_a_letter_whose_supplier_was_chosen_just_before(self):
		letter = self.waiting()
		with patch("frappe.enqueue"):
			letter.supplier = self.supplier
			letter.save()
			mark_done([letter.name])

		with patch("frappe.enqueue") as enqueue:
			undo_close(letter.name)

		self.assertEqual(enqueue.call_args.kwargs["letter_name"], letter.name)
		self.assertTrue(enqueue.call_args.kwargs["confirmed"])


class LostDocumentTest(ClosingTestCase):
	def test_before_migrate_a_cancel_and_the_pipeline_work_without_the_new_columns(self):
		with patch.object(frappe.local.db, "has_column", return_value=False), patch("frappe.get_all") as read:
			release_letters(frappe._dict(doctype="Journal Entry", name="X"), "on_cancel")
			log = frappe._dict(invoice_number="R-1", gross_amount=10)
			self.assertIsNone(same_bill_closed(frappe._dict(name="X"), log, self.company))
		read.assert_not_called()

	def assert_released(self, word: str, bill: str) -> None:
		letter = self.letter_doc("inbox-1")
		self.assertEqual(letter.status, "Needs Review")
		self.assertIn(bill, letter.processing_note)
		self.assertIn(word, letter.processing_note)
		self.assertFalse(letter.linked_document)

	def test_cancelling_the_document_reopens_the_letter(self):
		_letter, bill = self.linked()

		frappe.get_doc("Purchase Invoice", bill).cancel()

		self.assert_released("cancelled", bill)

	def test_deleting_the_document_reopens_the_letter_and_is_not_blocked_by_it(self):
		_letter, bill = self.linked()
		# As a cancel that never ran the hooks leaves it; `delete_doc` refuses a submitted one.
		frappe.db.set_value("Purchase Invoice", bill, "docstatus", 2)
		self.remove_ledger_rows(bill)

		frappe.delete_doc("Purchase Invoice", bill)

		self.assertFalse(frappe.db.exists("Purchase Invoice", bill))
		self.assert_released("deleted", bill)

	def test_cancelling_an_unrelated_document_leaves_the_letter(self):
		letter, bill = self.linked()

		frappe.get_doc("Purchase Invoice", self.bill()).cancel()

		letter = self.letter_doc("inbox-1")
		self.assertEqual((letter.status, letter.linked_document), ("Linked", bill))

	def test_a_letter_linked_after_the_cancel_began_is_released_too(self):
		"""With a second connection: the cancel's own snapshot does not show the link."""
		letter = self.waiting()
		with self.another_user():
			frappe.db.set_value(
				"ePost Letter",
				letter.name,
				{"status": "Linked", "linked_doctype": "Purchase Invoice", "linked_document": "LATE-1"},
			)

		release_letters(frappe._dict(doctype="Purchase Invoice", name="LATE-1"), "on_cancel")

		self.assertEqual(
			frappe.db.get_value("ePost Letter", letter.name, ["status", "linked_document"], for_update=True),
			("Needs Review", None),
		)


class DoneTest(ClosingTestCase):
	def test_done_keeps_the_note_and_undo_restores_the_letter(self):
		before = self.waiting()

		self.assertEqual(mark_done([before.name], note="Paid in cash"), 1)

		letter = self.letter_doc("inbox-1")
		self.assertEqual(letter.status, "Done")
		self.assertIn("Paid in cash", letter.processing_note)
		self.assertIn(frappe.session.user, letter.processing_note)

		undo_close(letter.name)

		letter = self.letter_doc("inbox-1")
		self.assertEqual((letter.status, letter.processing_note), (before.status, before.processing_note))

	def test_the_note_is_optional(self):
		letter = self.waiting()

		mark_done(letter.name)

		self.assertTrue(self.letter_doc("inbox-1").processing_note.endswith("."))

	def test_a_finished_letter_is_left_as_it_is(self):
		with _returning(_invoice()):
			sync_letters()

		self.assertEqual(mark_done([self.letter_doc("inbox-1").name]), 0)
		self.assertEqual(self.letter_doc("inbox-1").status, "Drafted")

	def test_undo_refuses_a_letter_nobody_closed(self):
		letter = self.waiting()

		with self.assertRaises(frappe.ValidationError):
			undo_close(letter.name)


class ClosedLetterIsLeftAloneTest(ClosingTestCase):
	"""Each path that could take a closed letter further, on both statuses."""

	def each_closed(self):
		self.waiting()
		names = frappe.get_all("ePost Letter", filters={"status": "Waiting for Supplier"}, pluck="name")
		link_document(names[0], "Purchase Invoice", self.bill())
		mark_done([names[1]])
		return names[:2]

	def assert_untouched(self, names: list[str]) -> None:
		statuses = [frappe.db.get_value("ePost Letter", name, "status") for name in names]
		self.assertEqual(statuses, ["Linked", "Done"])
		self.assertEqual(frappe.db.count("Purchase Invoice", {"epost_letter": ("in", names)}), 0)

	def test_the_sync_and_the_supplier_retry(self):
		names = self.each_closed()
		frappe.get_doc(
			{"doctype": "Supplier Alias", "alias_name": UNKNOWN, "supplier": self.supplier}
		).insert(ignore_permissions=True)

		with _returning(_invoice(vendor_name=UNKNOWN)):
			retry_waiting()
			sync_letters()

		# The retry did run: the letters nobody closed are drafted.
		self.assertGreater(self.drafts(), 0)
		self.assert_untouched(names)

	def test_a_letter_closed_while_the_supplier_retry_runs_does_not_stop_it(self):
		self.waiting()
		frappe.get_doc(
			{"doctype": "Supplier Alias", "alias_name": UNKNOWN, "supplier": self.supplier}
		).insert(ignore_permissions=True)
		names = frappe.get_all("ePost Letter", filters={"status": "Waiting for Supplier"}, pluck="name")
		self.assertGreater(len(names), 2)
		find, closed = matching.find, []

		def find_and_close_another(letter, *args, **kwargs):
			if not closed:
				closed.append(next(n for n in reversed(names) if n != letter.name))
				mark_done(closed)
			return find(letter, *args, **kwargs)

		with patch("epost_connector.inbox.matching.find", find_and_close_another):
			retry_waiting()

		self.assertEqual(frappe.db.get_value("ePost Letter", closed[0], "status"), "Done")
		self.assertEqual(frappe.db.count("ePost Letter", {"status": "Waiting for Supplier"}), 0)

	def test_the_retry_leaves_a_letter_whose_supplier_a_reviewer_chose_meanwhile(self):
		letter = self.waiting()
		frappe.get_doc(
			{"doctype": "Supplier Alias", "alias_name": UNKNOWN, "supplier": self.supplier}
		).insert(ignore_permissions=True)
		find = matching.find

		def find_and_choose(found, *args, **kwargs):
			if found.name == letter.name:
				frappe.db.set_value("ePost Letter", letter.name, "supplier", self.supplier)
			return find(found, *args, **kwargs)

		with patch("epost_connector.inbox.matching.find", find_and_choose):
			retry_waiting()

		# Left to the reviewer's own job, which learns from the choice.
		self.assertEqual(self.letter_doc("inbox-1").status, "Waiting for Supplier")

	def test_the_retry_holds_no_lock_on_a_letter_it_skips(self):
		self.waiting()
		frappe.get_doc(
			{"doctype": "Supplier Alias", "alias_name": UNKNOWN, "supplier": self.supplier}
		).insert(ignore_permissions=True)
		find, seen = matching.find, []

		def find_and_close(found, *args, **kwargs):
			seen.append(found.name)
			if len(seen) == 1:
				mark_done([found.name])
			elif len(seen) == 2:
				with self.another_user_without_commit():
					frappe.db.get_value("ePost Letter", seen[0], "name", for_update=True, wait=False)
			return find(found, *args, **kwargs)

		with patch("epost_connector.inbox.matching.find", find_and_close):
			retry_waiting()

		self.assertGreater(len(seen), 1)

	def test_bulk_actions_lock_letters_in_one_order(self):
		"""Two runs over the same letters in different orders would deadlock."""
		self.waiting()
		names = sorted(
			frappe.get_all("ePost Letter", filters={"status": "Waiting for Supplier"}, pluck="name")
		)
		get_doc = frappe.get_doc
		for action in (mark_done, mark_not_bookable):
			locked = []

			def spy(*args, locked=locked, **kwargs):
				if args[0] == "ePost Letter" and kwargs.get("for_update"):
					locked.append(args[1])
				return get_doc(*args, **kwargs)

			with self.subTest(action=action.__name__), patch("frappe.get_doc", spy):
				action(names[::-1])
				# Each save locks its letter once more.
				self.assertEqual(list(dict.fromkeys(locked)), names)

	def test_not_bookable_skips_a_letter_another_user_closed_meanwhile(self):
		letter = self.waiting()
		with self.another_user():
			mark_done([letter.name])

		self.assertEqual(mark_not_bookable([letter.name]), 0)

		self.assertEqual(frappe.db.get_value("ePost Letter", letter.name, "status", for_update=True), "Done")

	def test_process_again_review_and_the_draft_button(self):
		names = self.each_closed()
		logs = frappe.db.count("ePost Extraction Log")
		with _returning(_invoice()), patch("frappe.enqueue"):
			for name in names:
				for attempt in (
					lambda name=name: process(name, force=1),
					lambda name=name: process_letter(frappe.get_doc("ePost Letter", name), force=True),
					lambda name=name: review(name, document_kind="Invoice", supplier=self.supplier),
					lambda name=name: create_purchase_invoice(name, supplier=self.supplier),
				):
					with self.assertRaisesRegex(frappe.ValidationError, "Undo that first"):
						attempt()

		self.assertEqual(frappe.db.count("ePost Extraction Log"), logs, "refused before the model reads")
		self.assert_untouched(names)

	def test_mark_as_done_does_not_replace_a_link(self):
		names = self.each_closed()

		self.assertEqual(mark_done(names), 0)
		self.assertFalse(process_letter(frappe.get_doc("ePost Letter", names[0])))

		self.assert_untouched(names)

	def test_mark_as_not_bookable_and_a_plain_save(self):
		names = self.each_closed()

		self.assertEqual(mark_not_bookable(names), 0)
		for name in names:
			for status in ("Ignored", "Needs Review"):
				letter = frappe.get_doc("ePost Letter", name)
				letter.status = status
				with self.assertRaisesRegex(frappe.ValidationError, "Undo"):
					letter.save()

		self.assert_untouched(names)

	def test_a_plain_save_cannot_close_a_letter_past_the_checks(self):
		letter = self.waiting()
		bill = self.bill()
		for values in (
			{"status": "Done"},
			{"status": "Linked", "linked_doctype": "Purchase Invoice", "linked_document": bill},
			{"status_before": "Drafted"},
		):
			letter = self.letter_doc("inbox-1")
			letter.update(values)
			with self.assertRaisesRegex(frappe.ValidationError, "Undo"):
				letter.save()

	def test_a_run_that_read_the_letter_before_it_was_closed_cannot_overwrite_it(self):
		self.waiting()
		stale = self.letter_doc("inbox-1")
		stale.supplier = self.supplier
		mark_done([stale.name])

		with _returning(_invoice()), self.assertRaises(frappe.TimestampMismatchError):
			process_letter(stale)

		self.assertEqual(self.letter_doc("inbox-1").status, "Done")
		self.assertEqual(frappe.db.count("Purchase Invoice", {"epost_letter": stale.name}), 0)


class SameBillTwiceTest(ClosingTestCase):
	"""The bill arrives again after a person closed the first letter."""

	def close_first_and_process_second(self, close, number=None, supplier=True, **second) -> str:
		self.waiting()
		first, other = frappe.get_all(
			"ePost Letter", filters={"status": "Waiting for Supplier"}, pluck="name", limit=2
		)
		close(first)
		if number:
			log = frappe.db.get_value("ePost Letter", first, "extraction_log")
			frappe.db.set_value("ePost Extraction Log", log, "invoice_number", number[0])
			second["invoice_number"] = number[1]
		else:
			second["invoice_number"] = frappe.db.get_value(
				"ePost Extraction Log", {"letter": first}, "invoice_number"
			)
		letter = frappe.get_doc("ePost Letter", other)
		reviewed_kind = second.pop("document_kind", None)
		frappe.db.set_value("ePost Extraction Log", letter.extraction_log, second)
		if supplier:
			letter.db_set("supplier", self.supplier)
		if reviewed_kind:
			letter.db_set({"document_kind": reviewed_kind, "reviewed": 1})
		process_letter(letter)
		return letter.status

	def test_the_second_letter_is_a_duplicate_when_the_first_is_linked_to_a_journal_entry(self):
		entry = self.journal_entry()

		status = self.close_first_and_process_second(lambda name: link_document(name, "Journal Entry", entry))

		self.assertEqual((status, self.drafts()), ("Duplicate", 0))

	def test_the_second_letter_is_a_duplicate_when_the_first_is_done(self):
		status = self.close_first_and_process_second(lambda name: mark_done([name]))

		self.assertEqual((status, self.drafts()), ("Duplicate", 0))

	def test_another_instalment_under_the_same_number_is_not_a_duplicate(self):
		status = self.close_first_and_process_second(lambda name: mark_done([name]), gross_amount=216.2)

		self.assertEqual(status, "Drafted")

	def test_the_number_is_compared_as_the_submit_check_compares_it(self):
		status = self.close_first_and_process_second(
			lambda name: mark_done([name]), number=("RE-2024/7", " re-2024/\uff17\u200b")
		)
		self.assertEqual(status, "Duplicate")

	def test_the_same_number_in_another_fiscal_year_is_another_bill(self):
		def close(name):
			log = frappe.db.get_value("ePost Letter", name, "extraction_log")
			frappe.db.set_value("ePost Extraction Log", log, "invoice_date", "2023-05-02")
			mark_done([name])

		self.assertEqual(self.close_first_and_process_second(close), "Drafted")

	def test_without_a_date_the_same_number_is_a_duplicate(self):
		status = self.close_first_and_process_second(lambda name: mark_done([name]), invoice_date=None)

		self.assertEqual(status, "Duplicate")

	def test_a_longer_number_is_another_bill(self):
		status = self.close_first_and_process_second(
			lambda name: mark_done([name]), number=("12 754 1789", "12-754.178")
		)
		self.assertEqual(status, "Drafted")

	def test_an_issuer_without_a_supplier_does_not_wait_for_one(self):
		status = self.close_first_and_process_second(lambda name: mark_done([name]), supplier=False)

		self.assertEqual(status, "Duplicate")

	def test_the_credit_note_of_a_closed_invoice_is_not_a_duplicate(self):
		status = self.close_first_and_process_second(
			lambda name: mark_done([name]), document_kind="Credit Note"
		)
		self.assertEqual(status, "Drafted")

	def test_a_credit_note_is_the_same_whichever_sign_its_total_is_printed_with(self):
		def close(name):
			frappe.db.set_value("ePost Letter", name, "document_kind", "Credit Note")
			mark_done([name])

		status = self.close_first_and_process_second(close, document_kind="Credit Note", gross_amount=-108.1)

		self.assertEqual(status, "Duplicate")

	def test_another_currency_is_not_a_duplicate(self):
		status = self.close_first_and_process_second(lambda name: mark_done([name]), currency="EUR")

		self.assertEqual(status, "Drafted")

	def test_two_letters_without_a_total_are_not_taken_for_one_bill(self):
		def close(name):
			log = frappe.db.get_value("ePost Letter", name, "extraction_log")
			frappe.db.set_value("ePost Extraction Log", log, "gross_amount", 0)
			mark_done([name])

		status = self.close_first_and_process_second(close, gross_amount=0, net_amount=200)

		self.assertEqual(status, "Drafted")


class PermissionTest(ClosingTestCase):
	def test_the_document_must_be_readable(self):
		letter = self.waiting()
		bill = self.bill()
		self.triage_user()

		with self.set_user(TRIAGE_USER):
			self.assertEqual(suggest_documents(letter.name), [])
			with self.assertRaises(frappe.PermissionError):
				link_document(letter.name, "Purchase Invoice", bill)
			# The same user may do what needs no document: the refusal is about the bill.
			self.assertEqual(mark_done([letter.name]), 1)

	def test_the_letter_must_be_writable(self):
		letter = self.waiting()
		bill = self.bill()
		mark_done([letter.name])

		with self.set_user("Guest"):
			for attempt in (
				lambda: link_document(letter.name, "Purchase Invoice", bill),
				lambda: mark_done([letter.name]),
				lambda: undo_close(letter.name),
				lambda: suggest_documents(letter.name),
			):
				with self.assertRaises(frappe.PermissionError):
					attempt()


class SuggestionTest(ClosingTestCase):
	def test_an_amount_in_another_currency_is_no_match(self):
		letter = self.waiting()
		bill = self.bill()
		found = suggest_documents(letter.name)
		own = frappe.get_cached_value("Company", self.company, "default_currency")
		self.assertEqual([(row["name"], row["currency"]) for row in found], [(bill, own)])

		other = "USD" if own != "USD" else "EUR"
		frappe.db.set_value("ePost Extraction Log", letter.extraction_log, "currency", other)

		self.assertEqual(suggest_documents(letter.name), [])

	def test_an_amount_five_cents_off_is_still_suggested(self):
		letter = self.waiting()
		for amount in (108.05, 108.15):
			with self.subTest(amount=amount):
				bill = self.bill(amount=amount, number=f"OTHER-{amount}")
				self.assertIn(bill, [row["name"] for row in suggest_documents(letter.name)])

	def test_stronger_evidence_comes_first(self):
		letter = self.waiting()
		by_amount = self.bill()
		by_number = self.bill(amount=50, number=letter.letter_id)
		by_file = self.bill(amount=60)
		frappe.get_doc(
			{
				"doctype": "File",
				"file_url": letter.file,
				"file_name": "bill.pdf",
				"attached_to_doctype": "Purchase Invoice",
				"attached_to_name": by_file,
				"is_private": 1,
			}
		).insert(ignore_permissions=True)
		self.bill(amount=999)

		found = suggest_documents(letter.name)

		self.assertEqual([row["name"] for row in found], [by_file, by_number, by_amount])
		self.assertIn("file", found[0]["evidence"])
		self.assertIn("number", found[1]["evidence"])
		self.assertEqual(found[2]["evidence"], ["amount", "date"])

	def test_an_amount_alone_counts_only_near_the_letters_date(self):
		letter = self.waiting()
		self.bill(date="2024-11-20")

		self.assertEqual(suggest_documents(letter.name), [])

	def test_a_number_is_found_however_it_is_written(self):
		letter = self.waiting()
		frappe.db.set_value("ePost Extraction Log", letter.extraction_log, "invoice_number", "12-754.178")
		bill = self.bill(amount=50, number="12 754 178")
		self.bill(amount=50, number="12 754 1789")

		self.assertEqual([row["name"] for row in suggest_documents(letter.name)], [bill])

	def test_a_journal_entry_is_found_and_says_how_many_letters_it_has(self):
		self.waiting()
		entry = self.journal_entry()
		first, other = frappe.get_all(
			"ePost Letter", filters={"status": "Waiting for Supplier"}, pluck="name", limit=2
		)
		link_document(first, "Journal Entry", entry)

		found = suggest_documents(other)

		self.assertEqual([(row["name"], row["letters"]) for row in found], [(entry, 1)])
