"""Creating a Purchase Invoice from a letter.

The invoice is a starting point for a human, never an auto-booking. Two things
matter more than everything else here and both are asserted directly: it is left
in **draft**, and it is never created without a Supplier somebody chose or the
matcher was sure about. A wrong draft is a correction; a wrong submitted invoice
is a ledger entry, and Bexio is still the book of record during the overlap.
"""

from __future__ import annotations

import datetime
import json
from unittest.mock import patch

import frappe

from epost_connector.booking.suggest import BEFORE_HISTORY
from epost_connector.epost.import_invoice import create_purchase_invoice
from epost_connector.epost.sync import sync_letters
from epost_connector.inbox import matching
from epost_connector.inbox.process import review_hints
from epost_connector.tests.booking_fixtures import ensure_input_template, ensure_tax_setup
from epost_connector.tests.site_base import (
	TEST_CURRENCY,
	cost_center,
	ensure_company,
	ensure_fiscal_years,
	ensure_service_item,
	ensure_supplier,
	ePostSiteTestCase,
	expense_account,
)

SUPPLIER = "Muster Elektro AG"

#: Fields `letter_with` sets on the letter rather than in its extraction log.
LETTER_FIELDS = ("sender_name", "supplier", "status", "purchase_invoice")

#: The year the dated fixtures below post in, alongside today's.
FIXTURE_YEAR = 2024


class ImportTestCase(ePostSiteTestCase):
	"""A synced letterbox, a company, and a supplier the letters can match."""

	def setUp(self) -> None:
		super().setUp()
		self.state.content_override.clear()

		self.company = ensure_company()
		ensure_fiscal_years(FIXTURE_YEAR, datetime.date.today().year)
		self.supplier = ensure_supplier(SUPPLIER)
		self.configure_settings(
			company=self.company,
			default_expense_account=expense_account(self.company),
			default_cost_center=cost_center(self.company),
		)
		sync_letters()

	def letter_with(self, **values):
		"""A synced letter whose extraction read `values`.

		Letter fields (sender, supplier, status, invoice link) go onto the letter;
		everything else is what an extractor read, and goes into a fresh
		Extraction Log linked to it, as the pipeline would write it.
		"""
		doc = self.letter_doc("inbox-1")
		letter_fields = {k: values.pop(k) for k in list(values) if k in LETTER_FIELDS}
		if "amount" in values:
			values["gross_amount"] = values.pop("amount")
		log = frappe.get_doc(
			{"doctype": "ePost Extraction Log", "letter": doc.name, "kind": "Extraction", **values}
		)
		log.flags.ignore_links = True
		log.insert(ignore_permissions=True)
		doc.update({"extraction_log": log.name, **letter_fields})
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return doc

	def matched(self, letter):
		"""What the pipeline's matcher finds for `letter`, without the model."""
		log = frappe.get_doc("ePost Extraction Log", letter.extraction_log)
		return matching.find(letter, log).supplier


class DraftInvoiceTest(ImportTestCase):
	def test_the_invoice_is_created_as_a_draft_and_is_not_submitted(self):
		self.letter_with(vendor_name=SUPPLIER, amount=108.10)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.docstatus, 0, "a draft, never a posted invoice")
		self.assertEqual(invoice.supplier, self.supplier)
		self.assertEqual(invoice.company, self.company)

	def test_nothing_reaches_the_general_ledger(self):
		"""A draft posts no entries. This is the difference that matters."""
		self.letter_with(vendor_name=SUPPLIER, amount=108.10)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		entries = frappe.get_all(
			"GL Entry", filters={"voucher_type": "Purchase Invoice", "voucher_no": result["purchase_invoice"]}
		)
		self.assertEqual(entries, [])

	def test_the_letter_is_linked_back_and_marked_drafted(self):
		self.letter_with(vendor_name=SUPPLIER, amount=108.10)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		doc = self.letter_doc("inbox-1")
		self.assertEqual(doc.purchase_invoice, result["purchase_invoice"])
		self.assertEqual(doc.status, "Drafted")
		self.assertEqual(doc.supplier, self.supplier)

	def test_the_letter_pdf_is_attached_to_the_invoice(self):
		letter = self.letter_with(vendor_name=SUPPLIER, amount=108.10)

		result = create_purchase_invoice(letter.name)

		attached = frappe.get_all(
			"File",
			filters={
				"attached_to_doctype": "Purchase Invoice",
				"attached_to_name": result["purchase_invoice"],
			},
			fields=["file_url", "is_private"],
		)
		self.assertEqual(len(attached), 1)
		# The same stored file, not a second copy of the bytes.
		self.assertEqual(attached[0].file_url, letter.file)
		self.assertEqual(attached[0].is_private, 1)

	def test_the_invoice_carries_the_extracted_numbers_and_dates(self):
		self.letter_with(
			vendor_name=SUPPLIER,
			invoice_number="RE-2024-0042",
			invoice_date="2024-03-01",
			due_date="2024-03-31",
			amount=108.10,
		)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.bill_no, "RE-2024-0042")
		self.assertEqual(invoice.bill_date, datetime.date(2024, 3, 1))
		self.assertEqual(invoice.posting_date, datetime.date(2024, 3, 1))
		self.assertEqual(invoice.due_date, datetime.date(2024, 3, 31))
		self.assertEqual(len(invoice.items), 1)
		self.assertEqual(invoice.items[0].rate, 108.10)
		self.assertEqual(invoice.items[0].qty, 1)

	def test_the_invoice_names_the_letter_it_came_from(self):
		self.letter_with(vendor_name=SUPPLIER, amount=10.0)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		remarks = frappe.db.get_value("Purchase Invoice", result["purchase_invoice"], "remarks")
		self.assertIn("inbox-1", remarks)

	def test_a_due_date_before_the_posting_date_is_dropped(self):
		"""ERPNext refuses it, and a letter can carry one after a late scan."""
		self.letter_with(vendor_name=SUPPLIER, invoice_date="2024-03-31", due_date="2024-03-01", amount=10.0)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertGreaterEqual(invoice.due_date, invoice.posting_date)

	def test_a_letter_with_no_amount_still_produces_a_draft_to_complete(self):
		self.letter_with(vendor_name=SUPPLIER)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.docstatus, 0)
		self.assertEqual(invoice.items[0].rate, 0)


class InvoiceLineTest(ImportTestCase):
	"""The line the importer builds, with and without a configured Item.

	The no-Item path was flagged as the least certain thing in the app: it
	appends a line carrying only `item_name` and an expense account, and whether
	ERPNext accepts that is a question about ERPNext, not about this code.
	"""

	def test_without_a_default_item_the_line_carries_the_letter_title(self):
		self.assertFalse(frappe.db.get_single_value("ePost Settings", "default_item_code"))
		self.letter_with(vendor_name=SUPPLIER, amount=42.0)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		line = frappe.get_doc("Purchase Invoice", result["purchase_invoice"]).items[0]
		self.assertFalse(line.item_code)
		self.assertEqual(line.item_name, self.letter_doc("inbox-1").title)
		self.assertTrue(line.expense_account)
		self.assertEqual(line.rate, 42.0)

	def test_with_a_default_item_the_line_uses_it(self):
		item = ensure_service_item()
		self.configure_settings(
			company=self.company,
			default_item_code=item,
			default_expense_account=expense_account(self.company),
			default_cost_center=cost_center(self.company),
		)
		self.letter_with(vendor_name=SUPPLIER, amount=42.0)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.docstatus, 0)
		self.assertEqual(invoice.items[0].item_code, item)
		self.assertEqual(invoice.items[0].rate, 42.0)

	def test_the_line_is_a_single_unit_at_the_full_amount(self):
		"""Quantity is not a thing a letter carries; the amount is the rate."""
		self.letter_with(vendor_name=SUPPLIER, amount=1234.56)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		line = frappe.get_doc("Purchase Invoice", result["purchase_invoice"]).items[0]
		self.assertEqual(line.qty, 1)
		self.assertEqual(line.rate, 1234.56)
		self.assertEqual(line.amount, 1234.56)

	def test_a_credit_note_is_drafted_as_a_debit_note_that_lowers_what_is_owed(self):
		"""However the letter prints the credit, the draft reduces the payable."""
		for printed in (50.0, -50.0):
			with self.subTest(printed=printed):
				self.letter_with(vendor_name=SUPPLIER, amount=printed, document_kind="Credit Note")

				result = create_purchase_invoice(self.letter_doc("inbox-1").name)

				invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
				self.assertEqual(invoice.is_return, 1)
				self.assertEqual(invoice.docstatus, 0)
				self.assertEqual(invoice.items[0].qty, -1)
				self.assertEqual(invoice.grand_total, -50.0)
				frappe.delete_doc("Purchase Invoice", invoice.name, force=True, ignore_permissions=True)
				self.letter_with(purchase_invoice=None, status="Downloaded")

	def test_a_line_without_a_vat_template_is_noted_instead_of_dropped_silently(self):
		"""A supplier with no history and no rules gets no VAT template; the draft says so."""
		self.letter_with(vendor_name=SUPPLIER, amount=100.0)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name, supplier=self.supplier)

		self.assertIn(
			"VAT not applied", frappe.get_doc("Purchase Invoice", result["purchase_invoice"]).review_notes
		)

	def test_the_draft_carries_the_letter_link_and_the_extraction_confidence(self):
		self.letter_with(vendor_name=SUPPLIER, amount=10.0, confidence=0.8)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.epost_letter, self.letter_doc("inbox-1").name)
		self.assertEqual(invoice.extraction_confidence, 80)
		self.assertEqual(invoice.items[0].booking_source, "None")

	def test_a_site_that_names_invoices_by_prompt_still_gets_a_draft(self):
		"""Migrated sites set autoname to prompt to keep their old invoice numbers."""
		from frappe.custom.doctype.property_setter.property_setter import make_property_setter

		make_property_setter("Purchase Invoice", None, "autoname", "prompt", "Data", for_doctype=True)
		self.addCleanup(_drop_autoname_setter)
		frappe.clear_cache(doctype="Purchase Invoice")
		self.letter_with(vendor_name=SUPPLIER, amount=10.0)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		self.assertTrue(result["purchase_invoice"].startswith("ACC-PINV-"))
		self.assertEqual(frappe.db.get_value("Purchase Invoice", result["purchase_invoice"], "docstatus"), 0)


class PrintedVatTest(ImportTestCase):
	"""The draft owes what the bill says, not what the template recomputes.

	Figures from KLARA Business AG bill 179874 (erp-8gears#582): net 5.60, VAT at
	7.7 % printed as 0.45 because Swiss suppliers round VAT to 0.05; the template
	alone gives 0.43 and a total of 6.03.
	"""

	def setUp(self) -> None:
		super().setUp()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.delete, "ePost Rule", {"company": self.company})

	def draft(self, template_rate: float, **values):
		# The rate printed beside the VAT, as the extractor reads it off the bill.
		# The rule only offers a template whose rate fits it.
		breakdown = [{"rate": template_rate, "net": values["net_amount"], "vat": values["vat_amount"]}]
		return self.draft_from([ensure_input_template(self.company, template_rate)], breakdown, **values)

	def draft_from(self, templates: list[str], breakdown: list[dict], **values):
		for template in templates:
			frappe.get_doc(
				{
					"doctype": "ePost Rule",
					"title": f"printed vat {template}",
					"company": self.company,
					"apply_when": BEFORE_HISTORY,
					"supplier": self.supplier,
					"expense_account": expense_account(self.company),
					"item_tax_template": template,
				}
			).insert(ignore_permissions=True)
		self.letter_with(
			**{
				"vendor_name": SUPPLIER,
				"currency": TEST_CURRENCY,
				"answer": json.dumps({"vat_breakdown": breakdown}),
				**values,
			}
		)
		result = create_purchase_invoice(self.letter_doc("inbox-1").name, supplier=self.supplier)
		return frappe.get_doc("Purchase Invoice", result["purchase_invoice"])

	def test_the_vat_printed_on_the_bill_is_booked_when_it_is_a_rounding_away(self):
		invoice = self.draft(7.7, net_amount=5.60, vat_amount=0.45, gross_amount=6.05)

		self.assertEqual(len(invoice.taxes), 1, invoice.review_notes)
		self.assertEqual(invoice.taxes[0].tax_amount, 0.45)
		self.assertEqual(invoice.total_taxes_and_charges, 0.45)
		self.assertEqual(invoice.grand_total, 6.05)
		self.assertIn("taken from the bill", invoice.review_notes)
		self.assertNotIn("the bill says", invoice.review_notes)

	def test_vat_printed_below_the_template_is_booked_too(self):
		"""ePost Service AG bill 770510: 5.70 at 8.1 % is 0.46, the bill says 0.45."""
		invoice = self.draft(8.1, net_amount=5.70, vat_amount=0.45, gross_amount=6.15)

		self.assertEqual(invoice.total_taxes_and_charges, 0.45)
		self.assertEqual(invoice.grand_total, 6.15)

	def test_lines_of_one_rate_share_the_printed_vat(self):
		breakdown = [{"rate": 8.1, "net": 3.00, "vat": 0.24}, {"rate": 8.1, "net": 2.70, "vat": 0.21}]
		invoice = self.draft_from(
			[ensure_input_template(self.company, 8.1)],
			breakdown,
			net_amount=5.70,
			vat_amount=0.45,
			gross_amount=6.15,
		)

		self.assertEqual(len(invoice.items), 2)
		self.assertEqual(invoice.grand_total, 6.15)

	def test_a_bill_with_two_rates_keeps_the_computed_vat_and_notes_the_total(self):
		"""One printed VAT amount cannot be split across rates; the gap is said instead."""
		mixed = ensure_input_template(self.company, 8.1)
		self.configure_settings(
			company=self.company,
			default_expense_account=expense_account(self.company),
			default_cost_center=cost_center(self.company),
			mixed_taxes_template=mixed,
		)
		breakdown = [{"rate": 8.1, "net": 5.70, "vat": 0.45}, {"rate": 2.6, "net": 10.00, "vat": 0.25}]
		invoice = self.draft_from(
			[mixed, ensure_input_template(self.company, 2.6)],
			breakdown,
			net_amount=15.70,
			vat_amount=0.70,
			gross_amount=16.40,
		)

		self.assertEqual(invoice.taxes[0].charge_type, "On Net Total")
		self.assertEqual(invoice.grand_total, 16.42)
		self.assertIn("The draft totals 16.42; the bill says 16.40.", invoice.review_notes)

	def test_a_reverse_charge_draft_is_left_alone(self):
		"""Its Add and Deduct rows cancel out; the bill shows no VAT and none is owed."""
		invoice = self.draft_from(
			[ensure_tax_setup(self.company)["reverse"]],
			[{"rate": 0, "net": 100.0, "vat": 0}],
			net_amount=100.0,
			vat_amount=0,
			gross_amount=100.0,
		)

		self.assertEqual([tax.charge_type for tax in invoice.taxes], ["On Net Total", "On Net Total"])
		self.assertEqual(invoice.grand_total, 100.0)
		self.assertNotIn("the bill", invoice.review_notes or "")

	def test_a_foreign_bill_books_the_printed_vat_in_its_own_currency(self):
		setting = ("Accounts Settings", "allow_multi_currency_invoices_against_single_party_account")
		self.addCleanup(frappe.db.set_single_value, *setting, frappe.db.get_single_value(*setting))
		frappe.db.set_single_value(*setting, 1)
		with patch("epost_connector.epost.import_invoice._exchange_rate", return_value=0.95):
			invoice = self.draft(8.1, currency="EUR", net_amount=5.70, vat_amount=0.45, gross_amount=6.15)

		self.assertEqual(invoice.currency, "EUR")
		self.assertEqual(invoice.grand_total, 6.15)
		self.assertEqual(invoice.taxes[0].base_tax_amount, 0.43)

	def test_a_foreign_bill_drafted_in_the_company_currency_compares_nothing(self):
		"""0.45 EUR and 0.46 CHF are no rounding apart; the currency note asks for the check."""
		with patch("epost_connector.epost.import_invoice._supplier_accepts_currency", return_value=False):
			invoice = self.draft(8.1, currency="EUR", net_amount=5.70, vat_amount=0.45, gross_amount=6.15)

		self.assertEqual(invoice.currency, TEST_CURRENCY)
		self.assertEqual(invoice.taxes[0].charge_type, "On Net Total")
		self.assertIn("The letter is in EUR", invoice.review_notes)
		self.assertNotIn("the bill", invoice.review_notes)

	def test_a_later_change_of_the_net_keeps_the_printed_vat_until_the_template_is_reapplied(self):
		"""What the review note warns about: a fixed VAT does not follow the lines."""
		invoice = self.draft(8.1, net_amount=5.70, vat_amount=0.45, gross_amount=6.15)
		self.assertIn("no longer follows", invoice.review_notes)

		invoice.items[0].rate = 100.0
		invoice.save()
		self.assertEqual(invoice.total_taxes_and_charges, 0.45)

		invoice.set("taxes", [])
		invoice.append_taxes_from_master()
		invoice.save()
		self.assertEqual(invoice.total_taxes_and_charges, 8.10)

	def test_a_credit_note_carries_the_printed_vat_with_its_sign(self):
		invoice = self.draft(
			7.7, net_amount=5.60, vat_amount=0.45, gross_amount=6.05, document_kind="Credit Note"
		)

		self.assertEqual(invoice.is_return, 1)
		self.assertEqual(invoice.total_taxes_and_charges, -0.45)
		self.assertEqual(invoice.grand_total, -6.05)

	def test_vat_far_from_the_template_keeps_the_computed_amount_and_says_so(self):
		"""7.70 read off a bill next to 8.1 % is not a rounding of 8.10; someone must look."""
		invoice = self.draft(8.1, net_amount=100.0, vat_amount=7.70, gross_amount=107.70)

		self.assertEqual(invoice.taxes[0].charge_type, "On Net Total")
		self.assertEqual(invoice.total_taxes_and_charges, 8.10)
		self.assertIn("Check the VAT template", invoice.review_notes)

	def test_vat_that_matches_the_template_leaves_the_row_alone(self):
		invoice = self.draft(8.1, net_amount=100.0, vat_amount=8.10, gross_amount=108.10)

		self.assertEqual(invoice.taxes[0].charge_type, "On Net Total")
		self.assertEqual(invoice.grand_total, 108.10)
		self.assertNotIn("from the bill", invoice.review_notes or "")
		self.assertNotIn("Check the VAT template", invoice.review_notes or "")


class CurrencyTest(ImportTestCase):
	def test_the_company_currency_is_taken_as_it_stands(self):
		self.letter_with(vendor_name=SUPPLIER, currency=TEST_CURRENCY, amount=108.10)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.currency, TEST_CURRENCY)
		self.assertEqual(invoice.conversion_rate, 1)

	def test_a_foreign_currency_is_recorded_rather_than_guessed_at(self):
		"""A rate nobody confirmed would be a made-up number in the books."""
		self.letter_with(vendor_name=SUPPLIER, currency="EUR", amount=108.10)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.currency, TEST_CURRENCY)
		self.assertEqual(invoice.conversion_rate, 1)
		self.assertIn("EUR", invoice.review_notes)

	def test_the_site_default_currency_never_reaches_the_invoice(self):
		"""`new_doc` fills `currency` from the site defaults, not the company's.

		Left in place it denominates the draft in a currency nobody chose, and
		ERPNext refuses it outright against a company-currency payable account —
		so on a site whose default differs from the company, no letter could be
		imported at all.
		"""
		site_default = frappe.defaults.get_defaults().get("currency")
		company_currency = frappe.get_cached_value("Company", self.company, "default_currency")
		if site_default == company_currency:
			self.skipTest(f"the site default is already {company_currency}; this proves nothing")

		self.letter_with(vendor_name=SUPPLIER, amount=10.0)
		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(invoice.currency, company_currency)
		self.assertNotIn(site_default, invoice.remarks)


class RefusalTest(ImportTestCase):
	def test_a_letter_with_no_matchable_supplier_is_refused(self):
		self.letter_with(vendor_name="Nobody Nowhere Unmatchable", sender_name=None)

		with self.assertRaises(frappe.exceptions.ValidationError) as caught:
			create_purchase_invoice(self.letter_doc("inbox-1").name)

		self.assertIn("Map or create", str(caught.exception))
		self.assertEqual(frappe.db.count("Purchase Invoice"), 0)
		self.assertNotEqual(self.letter_doc("inbox-1").status, "Drafted")

	def test_a_supplier_passed_in_by_hand_overrides_the_matcher(self):
		other = ensure_supplier("Some Other Supplier")
		self.letter_with(vendor_name="Nobody Nowhere Unmatchable")

		result = create_purchase_invoice(self.letter_doc("inbox-1").name, supplier=other)

		self.assertEqual(result["supplier"], other)

	def test_a_letter_already_linked_to_an_invoice_is_refused(self):
		self.letter_with(vendor_name=SUPPLIER, amount=10.0)
		create_purchase_invoice(self.letter_doc("inbox-1").name)

		doc = self.letter_doc("inbox-1")
		with self.assertRaises(frappe.exceptions.ValidationError) as caught:
			create_purchase_invoice(doc.name)

		self.assertIn("already linked", str(caught.exception))
		self.assertEqual(frappe.db.count("Purchase Invoice"), 1)

	def test_no_company_configured_and_none_by_default_is_refused(self):
		self.configure_settings(company=None)
		self.letter_with(vendor_name=SUPPLIER, amount=10.0)
		default = frappe.defaults.get_defaults().get("company")
		frappe.defaults.clear_default("company")
		self.addCleanup(lambda: default and frappe.defaults.set_default("company", default))

		with self.assertRaises(frappe.exceptions.ValidationError) as caught:
			create_purchase_invoice(self.letter_doc("inbox-1").name)

		self.assertIn("Company", str(caught.exception))


class SupplierMatchingTest(ImportTestCase):
	def test_an_exact_name_matches(self):
		letter = self.letter_with(vendor_name=SUPPLIER)
		self.assertEqual(self.matched(letter), self.supplier)

	def test_a_legal_form_suffix_does_not_prevent_a_match(self):
		letter = self.letter_with(vendor_name="Muster Elektro")
		self.assertEqual(self.matched(letter), self.supplier)

	def test_case_and_punctuation_do_not_prevent_a_match(self):
		letter = self.letter_with(vendor_name="muster-elektro, ag.")
		self.assertEqual(self.matched(letter), self.supplier)

	def test_the_sender_is_used_when_no_vendor_was_extracted(self):
		letter = self.letter_with(vendor_name=None, sender_name=SUPPLIER)
		self.assertEqual(self.matched(letter), self.supplier)

	def test_an_ambiguous_name_returns_nothing_rather_than_a_guess(self):
		"""Two plausible suppliers is a question for a human, not a coin toss.

		A name family of its own, so the exact and normalised passes both come up
		empty and the substring pass is the one that has to decide. "Nordwand
		Bau" is contained in both suppliers below and equal to neither.
		"""
		ensure_supplier("Nordwand Bau Ost AG")
		ensure_supplier("Nordwand Bau West AG")
		letter = self.letter_with(vendor_name="Nordwand Bau", sender_name=None)

		self.assertIsNone(self.matched(letter))

	def test_one_substring_match_is_still_taken(self):
		"""The guard is ambiguity, not the substring pass itself."""
		ensure_supplier("Sudwand Bau Ost AG")
		letter = self.letter_with(vendor_name="Sudwand Bau", sender_name=None)

		self.assertEqual(self.matched(letter), "Sudwand Bau Ost AG")

	def test_a_letter_with_nothing_to_match_on_returns_nothing(self):
		letter = self.letter_with(vendor_name=None, sender_name=None)
		self.assertIsNone(self.matched(letter))

	def test_a_very_short_name_is_not_substring_matched(self):
		"""`in` on a two-letter string would match half the supplier list."""
		ensure_supplier("Alpha Beta Gamma AG")
		letter = self.letter_with(vendor_name="ab", sender_name=None)

		self.assertIsNone(self.matched(letter))

	def test_the_review_dialog_offers_the_closest_suppliers(self):
		self.letter_with(vendor_name="Muster Elektro Gruppe")

		hints = review_hints(self.letter_doc("inbox-1").name)

		self.assertEqual(hints["vendor_name"], "Muster Elektro Gruppe")
		self.assertIn(self.supplier, [c["supplier"] for c in hints["candidates"]])

	def test_a_supplier_set_on_the_letter_wins_over_the_matcher(self):
		other = ensure_supplier("Chosen By Hand AG")
		self.letter_with(vendor_name=SUPPLIER, supplier=other, amount=10.0)

		result = create_purchase_invoice(self.letter_doc("inbox-1").name)

		self.assertEqual(result["supplier"], other)


class PermissionTest(ImportTestCase):
	"""The invoice is inserted with permissions ignored, so they are checked first."""

	ROLE = "ePost Test Letter Writer"

	def setUp(self) -> None:
		super().setUp()
		self.user = _user_with_letter_write_only(self.ROLE)
		self.addCleanup(frappe.set_user, "Administrator")

	def test_write_on_a_letter_is_not_by_itself_a_licence_to_book(self):
		self.letter_with(vendor_name=SUPPLIER, amount=10.0)
		name = self.letter_doc("inbox-1").name

		frappe.set_user(self.user)
		with self.assertRaises(frappe.exceptions.PermissionError):
			create_purchase_invoice(name)

		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.count("Purchase Invoice"), 0)

	def test_a_user_who_may_not_touch_the_letter_is_refused(self):
		self.letter_with(vendor_name=SUPPLIER, amount=10.0)
		name = self.letter_doc("inbox-1").name

		frappe.set_user("Guest")
		with self.assertRaises(frappe.exceptions.PermissionError):
			create_purchase_invoice(name)


def _user_with_letter_write_only(role: str) -> str:
	"""A user who may edit ePost Letters and nothing else."""
	from frappe.permissions import add_permission, update_permission_property

	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
			ignore_permissions=True
		)
		add_permission("ePost Letter", role, 0)
		update_permission_property("ePost Letter", role, 0, "write", 1)

	email = "epost-letter-writer@example.com"
	if not frappe.db.exists("User", email):
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "ePost",
				"last_name": "Writer",
				"send_welcome_email": 0,
			}
		)
		user.insert(ignore_permissions=True)
		user.add_roles(role)

	frappe.db.commit()
	return email


def _drop_autoname_setter() -> None:
	frappe.db.delete("Property Setter", {"doc_type": "Purchase Invoice", "property": "autoname"})
	frappe.db.commit()
	frappe.clear_cache(doctype="Purchase Invoice")
