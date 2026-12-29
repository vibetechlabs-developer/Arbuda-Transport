from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from company.models import Company_user
from .models import DieselEntry, Driver, DriverAdvance, ExpenseCategory, ExpenseEntry, LoanEmiPayment, Party, PaymentEntry, Truck, TruckLoan
from .party_ledger import build_party_ledger


class PartyLedgerTests(TestCase):
    def setUp(self):
        self.company = Company_user.objects.create(
            company_name="Ledger Test", gst_number="24TESTFLEET1Z5",
            email="ledger@example.com", mobile=9999999999, password="test",
            company_profile_status=True,
        )
        self.party = Party.objects.create(company_id=self.company, name="Pump", party_type="expense")
        self.truck = Truck.objects.create(company_id=self.company, registration_no="GJ01AA1234")
        self.bill = DieselEntry.objects.create(
            company_id=self.company, truck=self.truck, pump_party=self.party,
            entry_date=date(2026, 4, 1), total_amount=Decimal("1000"),
            payment_mode="credit", bill_number="D1",
        )
        self.payment = PaymentEntry.objects.create(
            company_id=self.company, party=self.party, diesel=self.bill,
            payment_date=date(2026, 4, 5), amount=Decimal("600"), payment_mode="bank",
        )
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()

    def test_ledger_separates_expense_payment_and_balance(self):
        ledger = build_party_ledger(self.company.pk, self.party)
        self.assertEqual([r["type"] for r in ledger["rows"]], ["Expenses", "Payment"])
        self.assertEqual(ledger["closing"], Decimal("-400"))
        period = build_party_ledger(self.company.pk, self.party, date(2026, 4, 3), date(2026, 4, 6))
        self.assertEqual(period["opening"], Decimal("-1000"))
        self.assertEqual(period["debit_total"], Decimal("600"))
        self.assertEqual(period["closing"], Decimal("-400"))

    def test_bank_mode_does_not_clear_diesel_or_truck_expense(self):
        from .views import _diesel_bills, _expense_bills

        self.payment.soft_delete()
        self.bill.payment_mode = "bank"
        self.bill.save()
        category = ExpenseCategory.objects.create(company_id=self.company, code="test-parking", name="Parking")
        expense = ExpenseEntry.objects.create(
            company_id=self.company, truck=self.truck, category=category, expense_party=self.party,
            expense_date=date(2026, 4, 2), amount=Decimal("200"), payment_mode="bank", bill_number="E1",
        )
        ledger = build_party_ledger(self.company.pk, self.party)
        self.assertEqual([r["type"] for r in ledger["rows"]], ["Expenses", "Expenses"])
        self.assertEqual(_diesel_bills(self.company.pk).get(pk=self.bill.pk).balance, Decimal("1000"))
        self.assertEqual(_expense_bills(self.company.pk).get(pk=expense.pk).balance, Decimal("200"))
        response = self.client.post(reverse("tm-outstanding-clear"), {
            "direction": "pay", "source_ids": [f"diesel:{self.bill.pk}", f"expense:{expense.pk}"],
            "cleared_date": "2026-04-06", "payment_mode": "bank",
        })
        self.assertEqual(response.status_code, 302)
        ledger = build_party_ledger(self.company.pk, self.party)
        self.assertEqual([r["type"] for r in ledger["rows"]], ["Expenses", "Expenses", "Payment", "Payment"])
        self.assertEqual(ledger["closing"], Decimal("0"))
        self.assertEqual(_diesel_bills(self.company.pk).get(pk=self.bill.pk).balance, 0)
        self.assertEqual(_expense_bills(self.company.pk).get(pk=expense.pk).balance, 0)

    def test_monthly_voucher_only_includes_cash_paid_in_period(self):
        from .paper import voucher_month_context

        category = ExpenseCategory.objects.create(company_id=self.company, code="voucher-parking", name="Parking")
        expense = ExpenseEntry.objects.create(
            company_id=self.company, truck=self.truck, category=category, expense_party=self.party,
            expense_date=date(2026, 3, 20), amount=Decimal("200"), payment_mode="bank",
        )
        for link, amount, mode, day in (
            ({"diesel": self.bill}, "100", "cash", date(2026, 4, 6)),
            ({"expense": expense}, "75", "cash", date(2026, 4, 7)),
            ({"expense": expense}, "50", "bank", date(2026, 4, 8)),
            ({"expense": expense}, "25", "cash", date(2026, 5, 1)),
        ):
            PaymentEntry.objects.create(company_id=self.company, party=self.party, amount=Decimal(amount),
                                        payment_mode=mode, payment_date=day, **link)
        ctx = voucher_month_context(self.company.pk, self.truck, date(2026, 4, 1), date(2026, 4, 30))
        self.assertEqual(ctx["diesel_total"], Decimal("100"))
        self.assertEqual(ctx["truck_exp_total"], Decimal("75"))
        self.assertEqual(ctx["net"], Decimal("175"))
        url = reverse("tm-paper-voucher")
        params = {"truck": self.truck.pk, "year": 2026, "month": 4}
        self.assertContains(self.client.get(url, params), "CASH VOUCHER REPORT")
        self.assertTrue(self.client.get(url, {**params, "download": 1}).content.startswith(b"%PDF"))

    def test_ledger_page_and_pdf(self):
        self.assertContains(self.client.get(reverse("tm-party-ledger", args=[self.party.pk])), "Closing balance")
        response = self.client.get(reverse("tm-party-ledger-pdf", args=[self.party.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_payment_correction_and_delete_restore_balance(self):
        response = self.client.post(reverse("tm-payment-edit", args=[self.payment.pk]), {
            "payment_date": "2026-04-05", "amount": "700", "payment_mode": "bank",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(build_party_ledger(self.company.pk, self.party)["closing"], Decimal("-300"))
        self.client.post(reverse("tm-payment-delete", args=[self.payment.pk]))
        self.assertEqual(build_party_ledger(self.company.pk, self.party)["closing"], Decimal("-1000"))

    def test_bill_with_payment_cannot_be_deleted(self):
        self.client.post(reverse("tm-diesel-delete", args=[self.bill.pk]))
        self.bill.refresh_from_db()
        self.assertFalse(self.bill.is_deleted)

    def test_trip_management_redirects_to_bookings(self):
        self.assertRedirects(self.client.get(reverse("tm-trip-list")), reverse("tm-booking-list"))
        self.assertRedirects(self.client.get(reverse("tm-trip-form")), reverse("tm-booking-list"))

    def test_master_lists_render_actions(self):
        self.assertContains(self.client.get(reverse("tm-party-list")), "Ledger")
        self.assertContains(self.client.get(reverse("tm-diesel-list")), reverse("tm-diesel-delete", args=[self.bill.pk]))
        self.assertContains(self.client.get(reverse("tm-payment-history")), reverse("tm-payment-edit", args=[self.payment.pk]))
        self.assertRedirects(self.client.get(reverse("tm-party-ledger-home"), {"party": self.party.pk}),
                             reverse("tm-party-ledger", args=[self.party.pk]))

    def test_advance_and_emi_actions(self):
        driver = Driver.objects.create(company_id=self.company, name="Driver", mobile="123", license_no="L1")
        advance = DriverAdvance.objects.create(company_id=self.company, driver=driver, entry_date=date(2026, 4, 1), amount=100)
        self.assertContains(self.client.get(reverse("tm-salary-list")), reverse("tm-advance-edit", args=[advance.pk]))
        self.assertEqual(self.client.get(reverse("tm-advance-edit", args=[advance.pk])).status_code, 200)
        loan = TruckLoan.objects.create(company_id=self.company, truck=self.truck, finance_company="Bank",
                                        start_date=date(2026, 4, 1), outstanding=900, paid_emi_count=1,
                                        tenure_months=3, pending_emi_count=2)
        emi = LoanEmiPayment.objects.create(company_id=self.company, loan=loan, truck=self.truck,
                                           due_date=date(2026, 4, 5), amount=100)
        self.assertContains(self.client.get(reverse("tm-loan-list")), reverse("tm-emi-edit", args=[emi.pk]))
        self.client.post(reverse("tm-emi-delete", args=[emi.pk]))
        loan.refresh_from_db()
        self.assertEqual(loan.outstanding, Decimal("1000"))
        self.assertEqual(loan.paid_emi_count, 0)
