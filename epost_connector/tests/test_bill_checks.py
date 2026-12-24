"""The checks on submitting a supplier bill. Each refusal has the same bill passing as its control."""

from __future__ import annotations

import frappe

from epost_connector.epost.import_invoice import create_purchase_invoice
from epost_connector.tests.site_base import TEST_CURRENCY, ensure_fiscal_years, ensure_supplier
from epost_connector.tests.test_import_invoice import ImportTestCase

#: `purge` finds the invoices of a test by this text.
REMARK = "Imported from ePost letter (bill checks test)"


class TestBillChecks(ImportTestCase):
	def setUp(self) -> None:
		super().setUp()
		ensure_fiscal_years(2024, 2025)
		self.switch(1)
		self.addCleanup(self._remove_ledger)

	def _remove_ledger(self) -> None:
		"""Cancel what a test submitted, and take its ledger rows with it: other modules assert there are none."""
		bills = frappe.get_all(
			"Purchase Invoice", filters={"remarks": ("like", f"%{REMARK}%")}, fields=["name", "docstatus"]
		)
		# Credit notes first: an invoice with a live return cannot be cancelled.
		for bill in sorted(bills, key=lambda b: b.name, reverse=True):
			if bill.docstatus == 1:
				frappe.get_doc("Purchase Invoice", bill.name).cancel()
		for ledger in ("GL Entry", "Payment Ledger Entry"):
			frappe.db.delete(ledger, {"voucher_no": ("in", [b.name for b in bills] or [""])})
		frappe.db.commit()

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
		for blank in (None, "", "   "):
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

	def test_the_same_number_twice_in_a_year_is_refused_and_names_the_first(self):
		first = self.bill()
		first.submit()
		second = self.bill(bill_no=" R-1 ", posting_date="2024-11-30", bill_date="2024-11-30")
		with self.assertRaisesRegex(frappe.DuplicateEntryError, first.name):
			second.submit()

	def test_a_number_stored_with_spaces_is_still_found_and_a_longer_one_is_not(self):
		draft = self.bill(bill_no="R-1")
		frappe.db.set_value("Purchase Invoice", draft.name, "bill_no", " R-1")
		self.bill(bill_no="R-11").submit()
		with self.assertRaisesRegex(frappe.DuplicateEntryError, draft.name):
			self.bill(bill_no="r-1").submit()

	def test_the_same_number_passes_for_another_supplier_or_another_year(self):
		self.bill().submit()
		self.bill(supplier=ensure_supplier("Andere Elektro AG")).submit()
		self.bill(posting_date="2025-05-02", bill_date="2025-05-02").submit()

	def test_a_december_bill_entered_again_in_january_is_refused(self):
		first = self.bill(posting_date="2024-12-28", bill_date="2024-12-28")
		first.submit()
		with self.assertRaisesRegex(frappe.DuplicateEntryError, first.name):
			self.bill(posting_date="2025-01-05", bill_date="2024-12-28").submit()

	def test_a_cancelled_bill_does_not_hold_its_number(self):
		first = self.bill()
		first.submit()
		first.cancel()
		self.bill().submit()

	def test_a_credit_note_may_repeat_the_number_of_its_invoice(self):
		first = self.bill()
		first.submit()
		self.bill(is_return=1, return_against=first.name).submit()

	def test_the_same_credit_note_twice_is_refused(self):
		first = self.bill(is_return=1, bill_no="G-1")
		first.submit()
		with self.assertRaisesRegex(frappe.DuplicateEntryError, first.name):
			self.bill(is_return=1, bill_no="G-1").submit()

	def test_a_migrated_bill_is_submitted_on_insert_without_any_of_it(self):
		self.bill().submit()
		for number in ("R-1", None):
			copy = self.bill(attach=False, bill_no=number, bexio_id="kb_bill:1", docstatus=1)
			self.assertEqual(copy.docstatus, 1)

	def test_a_native_bill_is_refused_when_a_migrated_one_has_its_number(self):
		copy = self.bill(attach=False, bexio_id="kb_bill:1", docstatus=1)
		with self.assertRaisesRegex(frappe.DuplicateEntryError, copy.name):
			self.bill().submit()

	def test_nothing_is_checked_while_the_setting_is_off(self):
		self.switch(0)
		self.bill(attach=False, bill_no=None, bill_date=None).submit()

	def test_a_letter_without_a_number_still_becomes_a_draft(self):
		letter = self.letter_with(supplier=self.supplier, invoice_date="2024-05-02", amount=100)
		name = create_purchase_invoice(letter.name)["purchase_invoice"]
		self.assertFalse(frappe.db.get_value("Purchase Invoice", name, "bill_no"))
