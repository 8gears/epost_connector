"""The checks on submitting a supplier bill. Each refusal has the same bill passing as its control."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.model.meta import Meta

from epost_connector import bill_checks
from epost_connector.bill_checks import DuplicateBillNoError
from epost_connector.epost.import_invoice import create_purchase_invoice
from epost_connector.inbox.process import find_duplicate
from epost_connector.tests.site_base import TEST_CURRENCY, ensure_fiscal_years, ensure_supplier, purge
from epost_connector.tests.test_import_invoice import ImportTestCase

#: `purge` finds the invoices of a test by this text.
REMARK = "Imported from ePost letter (bill checks test)"

#: As the migration defines it on DEV and PROD (erp-8gears `erpconf/snapshots/dev/custom_field.json`).
BEXIO_FIELD = {
	"fieldname": "bexio_id",
	"label": "Bexio ID",
	"fieldtype": "Data",
	"unique": 1,
	"read_only": 1,
	"no_copy": 1,
	"insert_after": "supplier_name",
}


class TestBillChecks(ImportTestCase):
	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		if not frappe.get_meta("Purchase Invoice").has_field("bexio_id"):
			field = create_custom_field("Purchase Invoice", BEXIO_FIELD)
			frappe.db.commit()
			cls.addClassCleanup(cls._drop_field, field.name)

	@staticmethod
	def _drop_field(name: str) -> None:
		frappe.delete_doc("Custom Field", name, ignore_permissions=True)
		frappe.db.commit()

	def setUp(self) -> None:
		super().setUp()
		ensure_fiscal_years(2024, 2025)
		self.switch(1)

	def switch(self, value: int) -> None:
		frappe.db.set_single_value("ePost Settings", "check_bills", value)

	def bill(self, attach: bool = True, **values):
		settings = frappe.get_doc("ePost Settings")
		doc = frappe.new_doc("Purchase Invoice")
		doc.update(
			{
				"company": self.company,
				"supplier": self.supplier,
				"set_posting_time": 1,
				"posting_date": "2024-05-02",
				"bill_date": "2024-05-02",
				"bill_no": "R-1",
				"currency": TEST_CURRENCY,
				"conversion_rate": 1,
				"remarks": REMARK,
				**values,
			}
		)
		doc.append(
			"items",
			{
				"item_name": "Service",
				"description": "Service",
				"uom": "Nos",
				"conversion_factor": 1,
				"qty": -1 if doc.is_return else 1,
				"rate": 100,
				"expense_account": settings.default_expense_account,
				"cost_center": settings.default_cost_center,
			},
		)
		doc.insert(ignore_permissions=True)
		if attach:
			self.attach(doc)
		return doc

	def attach(self, doc) -> None:
		frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"{doc.name}.txt",
				"content": f"bill {doc.name}",
				"attached_to_doctype": doc.doctype,
				"attached_to_name": doc.name,
				"is_private": 1,
			}
		).insert(ignore_permissions=True)

	def test_a_complete_bill_is_submitted(self):
		doc = self.bill()
		doc.submit()
		self.assertEqual(doc.docstatus, 1)

	def test_a_blank_number_is_refused(self):
		for blank in (None, "", "   ", "\u200b"):
			doc = self.bill(bill_no=blank)
			with self.assertRaisesRegex(frappe.MandatoryError, "Supplier Invoice No"):
				doc.submit()

	def test_a_missing_bill_date_is_refused(self):
		with self.assertRaisesRegex(frappe.MandatoryError, "Supplier Invoice Date"):
			self.bill(bill_date=None).submit()

	def test_a_bill_without_a_file_is_refused_until_one_is_attached(self):
		doc = self.bill(attach=False)
		with self.assertRaisesRegex(frappe.MandatoryError, "attachment"):
			doc.submit()
		doc.reload()
		self.attach(doc)
		doc.submit()
		self.assertEqual(doc.docstatus, 1)

	def test_the_number_is_stored_trimmed_and_the_remarks_use_it(self):
		doc = self.bill(bill_no="  R-9 ", remarks=None)
		self.assertEqual(doc.bill_no, "R-9")
		doc.submit()
		remarks = doc.remarks
		frappe.db.set_value("Purchase Invoice", doc.name, "remarks", REMARK)
		self.assertTrue(remarks.startswith("Against Supplier Invoice R-9 dated"), remarks)

	def test_the_same_number_twice_in_a_year_is_refused_and_names_the_first(self):
		first = self.bill()
		first.submit()
		second = self.bill(bill_no=" R-1 ", posting_date="2024-11-30", bill_date="2024-11-30")
		with self.assertRaisesRegex(DuplicateBillNoError, first.name):
			second.submit()

	def test_the_refusal_is_a_validation_error_not_a_name_clash(self):
		self.assertTrue(issubclass(DuplicateBillNoError, frappe.ValidationError))
		self.assertFalse(issubclass(DuplicateBillNoError, frappe.NameError))

	def test_a_number_stored_with_spaces_is_still_found_and_a_longer_one_is_not(self):
		draft = self.bill(bill_no="R-1")
		frappe.db.set_value("Purchase Invoice", draft.name, "bill_no", " R-1")
		self.bill(bill_no="R-11").submit()
		with self.assertRaisesRegex(DuplicateBillNoError, draft.name):
			self.bill(bill_no="r-1").submit()

	def test_like_wildcards_and_escapes_in_a_number_are_plain_characters(self):
		backslash = self.bill(bill_no="2024\\17")
		backslash.submit()
		with self.assertRaisesRegex(DuplicateBillNoError, backslash.name):
			self.bill(bill_no="2024\\17").submit()
		self.bill(bill_no="R_7").submit()
		self.bill(bill_no="RX7").submit()
		self.bill(bill_no="R%8").submit()
		self.bill(bill_no="R-8").submit()

	def test_invisible_and_compatibility_characters_do_not_make_a_new_number(self):
		first = self.bill(bill_no="R-1")
		first.submit()
		for twin in ("R\u200b-1", "\ufeffR-1", "R\u00ad-1", "\uff32-\uff11", "R-1\u200b"):
			with self.assertRaisesRegex(DuplicateBillNoError, first.name, msg=repr(twin)):
				self.bill(bill_no=twin).submit()

	def test_a_format_character_inside_a_composed_letter_does_not_make_a_new_number(self):
		first = self.bill(bill_no="R-\u00c51")
		first.submit()
		with self.assertRaisesRegex(DuplicateBillNoError, first.name):
			self.bill(bill_no="R-A\u200b\u030a1").submit()

	def test_the_same_number_passes_for_another_supplier_or_another_year(self):
		self.bill().submit()
		self.bill(supplier=ensure_supplier("Andere Elektro AG")).submit()
		self.bill(posting_date="2025-05-02", bill_date="2025-05-02").submit()

	def test_a_december_bill_entered_again_in_january_is_refused(self):
		first = self.bill(posting_date="2024-12-28", bill_date="2024-12-28")
		first.submit()
		with self.assertRaisesRegex(DuplicateBillNoError, first.name):
			self.bill(posting_date="2025-01-05", bill_date="2024-12-28").submit()

	def test_a_cancelled_bill_does_not_hold_its_number(self):
		first = self.bill()
		first.submit()
		first.cancel()
		self.bill().submit()

	def test_credit_notes_against_an_invoice_may_repeat_its_number(self):
		first = self.bill()
		first.submit()
		self.bill(is_return=1, return_against=first.name).submit()
		self.bill(is_return=1, return_against=first.name).submit()

	def test_a_credit_note_may_not_take_the_number_of_another_invoice(self):
		first = self.bill()
		first.submit()
		other = self.bill(bill_no="R-2")
		other.submit()
		with self.assertRaisesRegex(DuplicateBillNoError, first.name):
			self.bill(is_return=1, return_against=other.name).submit()
		with self.assertRaisesRegex(DuplicateBillNoError, first.name):
			self.bill(is_return=1).submit()

	def test_an_invoice_may_not_take_the_number_of_a_credit_note(self):
		note = self.bill(is_return=1, bill_no="G-1")
		note.submit()
		with self.assertRaisesRegex(DuplicateBillNoError, note.name):
			self.bill(bill_no="G-1").submit()

	def test_the_same_credit_note_twice_is_refused(self):
		first = self.bill(is_return=1, bill_no="G-1")
		first.submit()
		with self.assertRaisesRegex(DuplicateBillNoError, first.name):
			self.bill(is_return=1, bill_no="G-1").submit()

	def test_a_migrated_bill_is_submitted_on_insert_without_any_of_it(self):
		self.bill().submit()
		for bexio_id, number in (("kb_bill:1", "R-1"), ("kb_bill:2", None)):
			copy = self.bill(attach=False, bill_no=number, bexio_id=bexio_id, docstatus=1)
			self.assertEqual(copy.docstatus, 1)

	def test_a_native_bill_is_refused_when_a_migrated_one_has_its_number(self):
		copy = self.bill(attach=False, bexio_id="kb_bill:3", docstatus=1)
		with self.assertRaisesRegex(DuplicateBillNoError, copy.name):
			self.bill().submit()

	def test_a_migrated_draft_a_person_submits_is_checked(self):
		first = self.bill()
		first.submit()
		draft = self.bill(bexio_id="kb_bill:4")
		with self.assertRaisesRegex(DuplicateBillNoError, first.name):
			draft.submit()

	def test_a_bexio_id_the_site_has_no_field_for_exempts_nothing(self):
		first = self.bill()
		first.submit()
		with patch.object(bill_checks, "MIGRATED_FIELD", "bexio_ghost"):
			with self.assertRaisesRegex(DuplicateBillNoError, first.name):
				self.bill(attach=False, bexio_ghost="kb_bill:5", docstatus=1)

	def test_a_bill_inserted_submitted_needs_no_file_but_a_unique_number(self):
		self.assertEqual(self.bill(attach=False, docstatus=1).docstatus, 1)
		with self.assertRaisesRegex(DuplicateBillNoError, "R-1"):
			self.bill(attach=False, docstatus=1)
		with self.assertRaisesRegex(frappe.MandatoryError, "Supplier Invoice No"):
			self.bill(attach=False, bill_no=None, docstatus=1)

	def test_bills_a_tool_creates_need_nothing_filled_in_but_a_unique_number(self):
		first = self.bill()
		first.submit()
		for marks in ({"is_opening": "Yes"}, {"subscription": "ACC-SUB-TEST"}, {"in_import": True}):
			blank = self.bill(attach=False, bill_no=None, bill_date=None)
			self.mark(blank, marks)
			bill_checks.before_submit(blank)
			repeat = self.bill(attach=False, bill_date=None)
			self.mark(repeat, marks)
			with self.assertRaisesRegex(DuplicateBillNoError, first.name, msg=str(marks)):
				bill_checks.before_submit(repeat)

	def mark(self, doc, marks: dict) -> None:
		for key, value in marks.items():
			if key == "in_import":
				frappe.flags.in_import = value
				self.addCleanup(setattr, frappe.flags, "in_import", False)
			else:
				doc.set(key, value)

	def test_an_auto_repeat_copy_keeps_the_number_of_its_template(self):
		first = self.bill()
		first.submit()
		copy = self.bill(attach=False, bill_date=None)
		copy.auto_repeat = "AUT-AR-TEST"
		# As `AutoRepeat.make_new_document` marks the copy it inserts and submits.
		copy.flags.updater_reference = {"doctype": "Auto Repeat", "docname": "AUT-AR-TEST"}
		bill_checks.before_submit(copy)

	def test_a_bill_that_only_links_an_auto_repeat_is_checked(self):
		doc = self.bill(attach=False)
		doc.auto_repeat = "AUT-AR-TEST"
		with self.assertRaisesRegex(frappe.MandatoryError, "attachment"):
			bill_checks.before_submit(doc)

	def test_the_template_of_an_auto_repeat_is_checked(self):
		first = self.bill()
		first.submit()
		template = self.bill(attach=False)
		# Written directly: Auto Repeat validates a submitted reference, and the template is a draft here.
		frappe.get_doc(
			{
				"doctype": "Auto Repeat",
				"name": "AUT-AR-TEST-TEMPLATE",
				"reference_doctype": "Purchase Invoice",
				"reference_document": template.name,
				"frequency": "Monthly",
				"start_date": "2024-05-02",
			}
		).db_insert()
		self.addCleanup(frappe.db.delete, "Auto Repeat", {"name": "AUT-AR-TEST-TEMPLATE"})
		template.auto_repeat = "AUT-AR-TEST-TEMPLATE"
		with self.assertRaisesRegex(frappe.MandatoryError, "attachment"):
			bill_checks.before_submit(template)

	def test_a_site_not_yet_migrated_reads_the_setting_as_off(self):
		frappe.db.delete("Singles", {"doctype": "ePost Settings", "field": "check_bills"})
		frappe.clear_document_cache("ePost Settings", "ePost Settings")
		get_field = Meta.get_field

		def without_the_field(meta, fieldname):
			if meta.name == "ePost Settings" and fieldname == "check_bills":
				return None
			return get_field(meta, fieldname)

		with patch.object(Meta, "get_field", without_the_field):
			with self.assertRaisesRegex(frappe.ValidationError, "check_bills"):
				frappe.db.get_single_value("ePost Settings", "check_bills", cache=False)
			self.assertFalse(bill_checks.enabled())

	def test_nothing_is_checked_while_the_setting_is_off(self):
		self.switch(0)
		self.bill(attach=False, bill_no=None, bill_date=None).submit()

	def test_purge_removes_a_submitted_bill_and_its_return(self):
		first = self.bill()
		first.submit()
		self.bill(is_return=1, return_against=first.name).submit()
		purge()
		self.assertFalse(frappe.get_all("Purchase Invoice", filters={"remarks": REMARK}))
		self.assertFalse(frappe.get_all("GL Entry", filters={"voucher_no": first.name}))

	def test_the_inbox_calls_a_letter_a_duplicate_by_the_same_rule(self):
		first = self.bill()
		first.submit()
		letter = frappe._dict(document_kind="Invoice")

		def log(number, date, kind="Invoice"):
			return frappe._dict(invoice_number=number, invoice_date=date, document_kind=kind)

		self.assertEqual(
			find_duplicate(letter, log(" r\u200b-1", "2024-09-01"), self.company, self.supplier), first.name
		)
		self.assertIsNone(find_duplicate(letter, log("R-1", "2025-09-01"), self.company, self.supplier))
		self.assertIsNone(find_duplicate(letter, log("R-1", "2024-09-01"), "Other Company", self.supplier))

	def test_a_credit_note_letter_with_its_invoices_number_is_drafted_and_a_second_one_is_not(self):
		invoice = self.bill()
		invoice.submit()
		note = frappe._dict(document_kind="Credit Note")
		log = frappe._dict(invoice_number="R-1", invoice_date="2024-09-01", document_kind="Credit Note")
		self.assertIsNone(find_duplicate(note, log, self.company, self.supplier))
		first_note = self.bill(is_return=1, return_against=invoice.name)
		first_note.submit()
		self.assertEqual(find_duplicate(note, log, self.company, self.supplier), first_note.name)

	def test_a_letter_without_a_date_is_compared_across_every_year(self):
		first = self.bill()
		first.submit()
		letter = frappe._dict(document_kind="Invoice")
		log = frappe._dict(invoice_number="R-1", invoice_date=None, document_kind="Invoice")
		self.assertEqual(find_duplicate(letter, log, self.company, self.supplier), first.name)

	def test_a_posting_date_in_no_fiscal_year_compares_across_every_year(self):
		first = self.bill()
		first.submit()
		found = bill_checks.find_same_number(self.company, self.supplier, "R-1", posting_date="2031-01-01")
		self.assertEqual(found, first.name)

	def test_a_letter_without_a_number_still_becomes_a_draft(self):
		letter = self.letter_with(supplier=self.supplier, invoice_date="2024-05-02", amount=100)
		name = create_purchase_invoice(letter.name)["purchase_invoice"]
		self.assertFalse(frappe.db.get_value("Purchase Invoice", name, "bill_no"))
