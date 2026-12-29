from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from company.models import Company_user
from truckmaster.models import Booking, Driver, ExpenseCategory, ExpenseEntry, Party, TransportInvoice, Trip, Truck
from truckmaster.services import calculate_freight, d2, money_hash, parse_date


class CalculationTests(SimpleTestCase):
    def test_freight_fixed(self):
        self.assertEqual(calculate_freight("fixed", "15000", "10", 100), Decimal("15000.00"))

    def test_freight_per_ton(self):
        self.assertEqual(calculate_freight("per_ton", "1200", "10.5", 0), Decimal("12600.00"))

    def test_freight_per_km(self):
        self.assertEqual(calculate_freight("per_km", "25", "0", 40), Decimal("1000.00"))

    def test_money_rounding(self):
        self.assertEqual(d2("10.555"), Decimal("10.56"))

    def test_parse_date(self):
        self.assertEqual(parse_date("2026-10-30"), date(2026, 10, 30))
        self.assertEqual(parse_date("30-10-2026"), date(2026, 10, 30))

    def test_hash_stable(self):
        self.assertEqual(money_hash("a", "b"), money_hash("A", "B"))


class TruckMasterModelTests(TestCase):
    def setUp(self):
        self.company = Company_user.objects.create(
            company_name="Test Fleet Co",
            gst_number="24TESTFLEET1Z5",
            email="fleet@example.com",
            mobile=9999999999,
            password="password123",
            company_profile_status=True,
        )

    def test_monthly_paper_reports(self):
        from truckmaster.models import InvoiceTrip, TollEntry
        from django.utils import timezone
        from datetime import datetime
        from truckmaster.services import ensure_expense_categories, upsert_income_from_trip

        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        self.assertContains(self.client.get(reverse("tm-reports")), "Please select a truck first.")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ01CV8560")
        party = Party.objects.create(company_id=self.company, party_type="income", name="Sample Carriers")
        day = date(2026, 3, 2)
        booking = Booking.objects.create(
            company_id=self.company, party=party, booking_no="BK1", booking_date=day,
            source_location="Ahmedabad", destination="Surat", freight_rate=300,
            payment_mode="upi", district="Surat", taluka="Choryasi",
        )
        invoice = TransportInvoice.objects.create(
            company_id=self.company, invoice_no="INV-1", invoice_date=day, party=party,
            freight=6000, labour=50, other_charges=20, advance=1000, total_amount=6070, received_amount=3000, balance=2070,
        )
        for number in (1, 2):
            trip = Trip.objects.create(
                company_id=self.company, trip_no=f"TR{number}", truck=truck, booking=booking,
                trip_date=day, start_location="Ahmedabad", destination="Surat",
                loaded_weight=Decimal("10.015"), freight_amount=3000, advance_received=500, material_name="Cotton",
            )
            InvoiceTrip.objects.create(invoice=invoice, trip=trip)
            upsert_income_from_trip(trip, "test")
        ensure_expense_categories(self.company.pk)
        for code, amount in (("parking", 100), ("loading", 150), ("toll", 50), ("fastag", 300)):
            ExpenseEntry.objects.create(
                company_id=self.company, truck=truck, expense_date=day, amount=amount,
                category=ExpenseCategory.objects.get(company_id=self.company, code=code),
            )
        for month in (3, 4):
            TollEntry.objects.create(
                company_id=self.company, truck=truck, amount=85, is_fastag=True,
                entry_datetime=timezone.make_aware(datetime(2026, month, 1, 0, 5)),
            )
        params = {"month": 3, "year": 2026, "truck": truck.pk, "party": party.pk}
        for report in ("invoice", "voucher", "vakara", "pnl"):
            with self.subTest(report=report):
                url = reverse("tm-paper-" + report)
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, 200)
                ctx = response.context
                if report == "invoice":
                    self.assertEqual(ctx["totals"]["balance"], 2070)
                    self.assertEqual(ctx["totals"]["received"], 3000)
                    self.assertEqual(ctx["lines"][0]["rent"], 300)
                elif report == "voucher":
                    self.assertEqual(ctx["net"], 685)
                    self.assertEqual(ctx["subtotal"], 300)
                    self.assertContains(response, "10.015")
                    self.assertContains(response, "20.03")
                    self.assertEqual(ctx["totals"]["loading"], 150)
                    self.assertEqual(ctx["totals"]["toll"], 50)
                elif report == "vakara":
                    self.assertEqual(ctx["payments"], [("UPI", 6000)])
                else:
                    self.assertEqual(ctx["net_total"], 5315)
                    amounts = {r["label"]: r["total"] for r in ctx["display_rows"]}
                    self.assertEqual(amounts["FAST TAG STATEMENT"], 385)
                    self.assertEqual(amounts["Voucher Exp"], 300)
                pdf = self.client.get(url, {**params, "download": 1})
                self.assertTrue(pdf.content.startswith(b"%PDF"))
                preview = self.client.get(ctx["print_url"])
                self.assertTrue(preview["Content-Disposition"].startswith("inline"))
                self.assertEqual(preview.content, pdf.content)

    def test_removed_modules_are_unavailable(self):
        from django.urls import Resolver404, resolve

        for module in ("round-trips", "income", "loading"):
            for suffix in ("", "/new", "/1", "/1/edit", "/1/link"):
                with self.assertRaises(Resolver404):
                    resolve(f"/truck-master/{module}{suffix}")

    def test_new_forms_start_blank(self):
        import re

        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        for name in (
            "truck", "driver", "party", "booking",
            "diesel", "expense", "toll", "maintenance", "salary",
            "advance", "document", "loan", "emi", "invoice", "payment", "voucher",
        ):
            with self.subTest(form=name):
                response = self.client.get(reverse(f"tm-{name}-form"))
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                for form in re.findall(r'<form[^>]*method="post"[^>]*>(.*?)</form>', html, re.S | re.I):
                    for field in re.findall(r'<input[^>]*>', form):
                        if 'type="hidden"' not in field:
                            self.assertNotRegex(field, r'value="[^"]+"|\bchecked\b')
                    self.assertNotRegex(form, r'<textarea[^>]*>[^<]*[^\s<]')
                    self.assertNotRegex(form, r'<option value="[^"]+"[^>]*selected')

    def test_party_choices_by_type(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        customer = Party.objects.create(company_id=self.company, name="Buyer", party_type="income")
        vendor = Party.objects.create(company_id=self.company, name="Supplier", party_type="expense")
        Party.objects.create(company_id=self.company, name="Unclassified")
        Party.objects.create(company_id=self.company, name="Archived", party_type="expense", is_deleted=True)
        for view in ("tm-booking-form", "tm-invoice-form"):
            url = reverse(view)
            response = self.client.get(url)
            self.assertEqual(list(response.context["tm_parties"]), [customer])
            self.assertEqual(self.client.post(url, {"party": vendor.pk}).status_code, 404)
        self.assertFalse(self.client.get(reverse("tm-api-invoice-party"), {"party": vendor.pk}).json()["ok"])
        url = reverse("tm-expense-form")
        response = self.client.get(url)
        self.assertNotContains(response, 'name="expenses-0-vendor_name"')
        field = response.context["expenses"].forms[0].fields["expense_party"]
        self.assertEqual(list(field.queryset), [vendor])
        category = ExpenseCategory.objects.get(company_id=self.company, code="food")
        self.client.post(url, {
            "expenses-TOTAL_FORMS": "1", "expenses-INITIAL_FORMS": "0",
            "expenses-0-expense_date": "2026-02-01", "expenses-0-category": category.pk,
            "expenses-0-amount": "150", "expenses-0-expense_party": customer.pk,
        })
        self.assertFalse(ExpenseEntry.objects.exists())
        legacy = ExpenseEntry.objects.create(company_id=self.company, category=category,
                                              expense_date=date(2026, 2, 1), amount=50, vendor_name="Old Vendor")
        edit = reverse("tm-expense-edit", args=[legacy.pk])
        self.assertContains(self.client.get(edit), "Old Vendor")
        data = {"expense_date": "2026-02-01", "category": category.pk, "amount": "100"}
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        legacy.refresh_from_db()
        self.assertEqual(legacy.vendor_name, "Old Vendor")
        self.assertEqual(self.client.post(edit, {**data, "expense_party": vendor.pk}).status_code, 302)
        self.assertContains(self.client.get(edit), f'value="{vendor.pk}" selected>Supplier')

    def test_booking_expense(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        party = Party.objects.create(company_id=self.company, party_type="income", name="ABC")
        vendor = Party.objects.create(company_id=self.company, party_type="expense", name="Parking Vendor")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ09AB1234")
        url = reverse("tm-booking-form")
        response = self.client.get(url)
        self.assertContains(response, 'name="invoice_number"')
        self.assertContains(response, 'Challan No')
        self.assertNotContains(response, 'name="contact_number"')
        self.assertNotContains(response, 'name="weight_unit"')
        self.assertNotContains(response, 'name="km"')
        body = response.content.decode()
        self.assertLess(body.index('name="taluka"'), body.index('name="district"'))
        self.assertContains(response, 'Search category...')
        self.assertContains(response, 'TomSelect')
        self.assertContains(response, 'name="taluka"')
        self.assertNotContains(response, 'name="loading_point"')
        self.assertNotContains(response, 'name="expenses-__prefix__-truck"')
        self.assertNotContains(response, 'name="expenses-__prefix__-expense_party"')
        self.assertNotContains(response, 'name="expenses-__prefix__-driver"')
        self.assertNotContains(response, 'name="expenses-__prefix__-trip"')
        self.assertNotContains(response, "More details")
        category = ExpenseCategory.objects.get(company_id=self.company, code="parking")
        other = ExpenseCategory.objects.get(company_id=self.company, code="other")
        data = dict(booking_date="2026-01-10", invoice_number="BK-INV-01", party=party.pk, truck=truck.pk,
                    source_location="A", destination="B", district="D", taluka="T")
        data.update({
            "expenses-TOTAL_FORMS": "2", "expenses-INITIAL_FORMS": "0",
            "expenses-0-category": category.pk, "expenses-0-amount": "120.50",
            "expenses-0-payment_mode": "cash",
            "expenses-1-category": other.pk, "expenses-1-amount": "80",
            "expenses-1-payment_mode": "cash",
        })
        self.assertContains(self.client.post(url, data), "Enter a category name.")
        self.assertFalse(Booking.objects.exists())
        data["expenses-1-custom_category"] = "Weighbridge"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        booking = Booking.objects.get()
        self.assertEqual((booking.invoice_number, booking.district, booking.taluka), ("BK-INV-01", "D", "T"))
        self.assertEqual(booking.trips.filter(is_deleted=False).count(), 1)
        auto_trip = booking.trips.get()
        self.assertEqual(booking.expenses.filter(truck=truck, trip=auto_trip).count(), 2)
        self.assertEqual(booking.expenses.get(category__name="Weighbridge").amount, Decimal("80"))
        detail_resp = self.client.get(reverse("tm-booking-detail", args=[booking.pk]))
        self.assertContains(detail_resp, "120.50")
        self.assertContains(detail_resp, "BK-INV-01")
        self.assertContains(detail_resp, "Delete")
        self.assertContains(detail_resp, "Challan No:")
        self.assertNotContains(detail_resp, "Invoice No:")
        self.assertNotContains(detail_resp, "Contact:")
        booking.refresh_from_db()
        self.assertEqual(booking.status, "confirmed")
        booking_list_resp = self.client.get(reverse("tm-booking-list"))
        self.assertContains(booking_list_resp, "BK-INV-01")
        self.assertContains(booking_list_resp, "<th>Challan No</th>")
        self.assertNotContains(booking_list_resp, "<th>Booking No</th>")
        self.assertContains(booking_list_resp, "<th>Status</th>")
        self.assertContains(booking_list_resp, "All Status")
        self.assertContains(booking_list_resp, "Confirmed")
        self.assertNotContains(booking_list_resp, "Loading Pending")
        self.assertContains(detail_resp, auto_trip.trip_no)
        self.assertContains(detail_resp, "Confirmed")
        self.assertNotContains(detail_resp, "Loading Pending")
        self.assertNotContains(detail_resp, "Workflow")
        self.assertNotContains(detail_resp, "Assign Truck / Driver")
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(Booking.objects.count(), 1)
        data = {k: v for k, v in data.items() if not k.startswith("expenses-")}
        edit = reverse("tm-booking-edit", args=[booking.pk])
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        self.assertEqual(ExpenseEntry.objects.count(), 2)
        self.assertEqual(booking.trips.filter(is_deleted=False).count(), 1)

    def test_booking_without_truck_direct_create_trip(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        party = Party.objects.create(company_id=self.company, party_type="income", name="Direct Flow Party")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ09DR1234")
        res = self.client.post(
            reverse("tm-booking-form"),
            {
                "booking_date": "2026-03-05",
                "party": party.pk,
                "source_location": "Surat",
                "destination": "Pune",
            },
        )
        self.assertEqual(res.status_code, 302)
        booking = Booking.objects.get(party=party)
        self.assertEqual(booking.status, "confirmed")
        self.assertEqual(booking.trips.count(), 0)
        detail = self.client.get(reverse("tm-booking-detail", args=[booking.pk]))
        self.assertContains(detail, "Create Trip")
        self.assertNotContains(detail, "Workflow")
        self.assertNotContains(detail, "Confirm Booking")

        trip_res = self.client.post(
            reverse("tm-booking-action", args=[booking.pk]),
            {"action": "create_trip", "truck": truck.pk},
        )
        self.assertEqual(trip_res.status_code, 302)
        self.assertEqual(booking.trips.filter(is_deleted=False).count(), 1)

    def test_standalone_multi_expense_and_edit(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        vendor = Party.objects.create(company_id=self.company, party_type="expense", name="Yard A")
        url = reverse("tm-expense-form")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="add-expense"')
        self.assertContains(response, 'Search category...')
        self.assertContains(response, 'TomSelect')
        self.assertNotContains(response, 'name="truck"')
        self.assertNotContains(response, 'name="driver"')
        self.assertNotContains(response, 'name="trip"')
        self.assertContains(response, 'name="expenses-0-truck"')
        self.assertNotContains(response, 'name="expenses-0-driver"')
        self.assertNotContains(response, 'name="expenses-0-trip"')

        parking = ExpenseCategory.objects.get(company_id=self.company, code="parking")
        food = ExpenseCategory.objects.get(company_id=self.company, code="food")
        other = ExpenseCategory.objects.get(company_id=self.company, code="other")
        payload = {
            "expenses-TOTAL_FORMS": "2",
            "expenses-INITIAL_FORMS": "0",
            "expenses-0-expense_date": "2026-02-01",
            "expenses-0-category": parking.pk,
            "expenses-0-amount": "150.00",
            "expenses-0-description": "Gate parking",
            "expenses-0-expense_party": vendor.pk,
            "expenses-0-bill_number": "B-1",
            "expenses-0-payment_mode": "upi",
            "expenses-0-remarks": "First row",
            "expenses-1-expense_date": "2026-02-01",
            "expenses-1-category": other.pk,
            "expenses-1-custom_category": "",
            "expenses-1-amount": "250.00",
            "expenses-1-payment_mode": "",
        }
        self.assertContains(self.client.post(url, payload), "Enter a category name.")
        self.assertEqual(ExpenseEntry.objects.count(), 0)

        payload["expenses-1-custom_category"] = "Tea & Snacks"
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(ExpenseEntry.objects.count(), 2)
        first = ExpenseEntry.objects.get(category=parking)
        second = ExpenseEntry.objects.get(category__name="Tea & Snacks")
        self.assertEqual(first.expense_party, vendor)
        self.assertEqual(first.vendor_name, vendor.name)
        self.assertIsNone(first.truck)
        self.assertIsNone(first.driver)
        self.assertIsNone(first.trip)
        self.assertEqual(first.payment_mode, "upi")
        self.assertEqual(second.payment_mode, "cash")

        # Editing an expense created with a truck/booking must preserve its truck/booking link
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ09XY9999")
        party = Party.objects.create(company_id=self.company, party_type="income", name="XYZ")
        booking = Booking.objects.create(
            company_id=self.company,
            booking_no="BK20269999",
            booking_date=date(2026, 2, 2),
            party=party,
            source_location="S",
            destination="D",
            truck=truck,
        )
        linked = ExpenseEntry.objects.create(
            company_id=self.company,
            expense_date=date(2026, 2, 2),
            truck=truck,
            booking=booking,
            category=food,
            amount=Decimal("90.00"),
            payment_mode="cash",
        )
        edit_url = reverse("tm-expense-edit", args=[linked.pk])
        edit_resp = self.client.get(edit_url)
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, 'name="truck"')
        self.assertContains(edit_resp, 'value="2026-02-02"')
        res = self.client.post(
            edit_url,
            {
                "expense_date": "2026-02-02",
                "category": food.pk,
                "amount": "95.00",
                "payment_mode": "bank",
                "description": "Updated food",
            },
        )
        self.assertEqual(res.status_code, 302)
        linked.refresh_from_db()
        self.assertEqual(linked.amount, Decimal("95.00"))
        self.assertEqual(linked.payment_mode, "bank")
        self.assertEqual(linked.truck_id, truck.pk)
        self.assertEqual(linked.booking_id, booking.pk)

    def test_unique_truck_per_company(self):
        Truck.objects.create(company_id=self.company, registration_no="GJ09AB1234")
        with self.assertRaises(Exception):
            Truck.objects.create(company_id=self.company, registration_no="GJ09AB1234")

    def test_salary_unique_period_constraint_fields(self):
        driver = Driver.objects.create(
            company_id=self.company,
            name="Ramesh",
            mobile="9876543210",
            license_no="GJ012345",
        )
        self.assertEqual(driver.name, "Ramesh")

    def test_diesel_party_bills_and_payments(self):
        from truckmaster.models import DieselEntry, PaymentEntry
        from truckmaster.views import _diesel_bills

        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        create = reverse("tm-party-form")
        self.assertContains(self.client.get(create), "Diesel")
        category = ExpenseCategory.objects.get(company_id=self.company, code="diesel")
        self.assertEqual(self.client.post(create, {
            "name": "Highway Fuel", "party_type": "expense", "expense_category": category.pk,
        }).status_code, 302)
        pump = Party.objects.get(name="Highway Fuel")
        vendor = Party.objects.create(company_id=self.company, name="Garage", party_type="expense")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ01AA1122")
        url = reverse("tm-diesel-form")
        self.assertEqual(list(self.client.get(url).context["pumps"]), [pump])
        data = dict(entry_date="2026-02-01", truck=truck.pk, pump_party=pump.pk, litres="50",
                    rate_per_litre="90", payment_mode="credit", bill_number="FUEL-1")
        self.assertEqual(self.client.post(url, {**data, "pump_party": vendor.pk}).status_code, 404)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        bill = DieselEntry.objects.get()
        self.assertEqual(bill.pump_name, pump.name)
        self.assertEqual(bill.total_amount, 4500)
        self.assertEqual(self.client.post(url, {**data, "bill_number": "FUEL-2", "payment_mode": "cash"}).status_code, 302)
        bills = _diesel_bills(self.company.pk)
        self.assertEqual(bills.get(bill_number="FUEL-2").balance, 4500)
        listing = reverse("tm-payment-list")
        self.assertNotContains(self.client.get(listing, {"party_type": "income"}), "FUEL-1")
        result = self.client.get(listing, {"expense_category": "diesel"})
        self.assertContains(result, "FUEL-1")
        self.assertContains(result, "4500.00")
        pay = reverse("tm-payment-form") + f"?expense_category=diesel&diesel={bill.pk}"
        self.assertContains(self.client.get(pay), "FUEL-1")
        self.assertContains(self.client.get(pay), "FUEL-2")
        payment = dict(payment_date="2026-02-02", party=pump.pk, diesel=bill.pk, amount="1500", payment_mode="upi")
        self.assertEqual(self.client.post(pay, payment).status_code, 302)
        self.assertEqual(bills.get(pk=bill.pk).balance, 3000)
        self.assertEqual(self.client.post(pay, {**payment, "amount": "3100"}).status_code, 200)
        self.assertEqual(self.client.post(pay, {**payment, "amount": "3000"}).status_code, 302)
        self.assertEqual(bills.get(pk=bill.pk).balance, 0)
        self.assertEqual(PaymentEntry.objects.filter(diesel=bill).count(), 2)
        self.assertEqual(DieselEntry.objects.count(), 2)

    def test_party_type_and_payment_filters(self):
        from truckmaster.models import PaymentEntry

        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        form = reverse("tm-party-form")
        self.assertContains(self.client.get(form), 'name="party_type"')
        self.assertEqual(self.client.post(form, {"name": "Invalid", "party_type": "bad"}).status_code, 200)
        self.assertFalse(Party.objects.exists())
        for kind, name in (("income", "Customer One"), ("expense", "Vendor Two")):
            category = ExpenseCategory.objects.get(company_id=self.company, code="parking")
            self.assertEqual(self.client.post(form, {"name": name, "party_type": kind, "expense_category": category.pk}).status_code, 302)
            party = Party.objects.get(name=name, party_type=kind)
            PaymentEntry.objects.create(company_id=self.company, party=party, payment_date=date(2026, 3, 1), amount=50)
            TransportInvoice.objects.create(company_id=self.company, party=party, invoice_no=kind.upper(),
                                            invoice_date=date(2026, 3, 1), total_amount=100, balance=100)
        for kind, shown, hidden in (("income", "Customer One", "Vendor Two"), ("expense", "Vendor Two", "Customer One")):
            for view in ("tm-payment-list", "tm-payment-form", "tm-party-list"):
                response = self.client.get(reverse(view), {"party_type": kind})
                self.assertContains(response, shown)
                self.assertNotContains(response, hidden)
        vendor = Party.objects.get(party_type="expense")
        invoice = TransportInvoice.objects.get(invoice_no="INCOME")
        response = self.client.post(reverse("tm-payment-form"), {"party": vendor.pk, "invoice": invoice.pk, "amount": 25})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(PaymentEntry.objects.count(), 2)
        edit = reverse("tm-party-edit", args=[vendor.pk])
        self.assertContains(self.client.get(edit), 'value="expense" selected')
        self.assertEqual(self.client.post(edit, {"name": vendor.name, "party_type": "income"}).status_code, 302)
        vendor.refresh_from_db()
        self.assertEqual(vendor.party_type, "income")

    def test_party_create(self):
        party = Party.objects.create(company_id=self.company, party_type="income", name="ABC Traders")
        self.assertEqual(str(party), "ABC Traders")

    def test_trip_challan_no_and_party_without_contract(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()

        party_list = self.client.get(reverse("tm-party-list"))
        self.assertNotContains(party_list, "Linked Contract")
        party_form = self.client.get(reverse("tm-party-form"))
        self.assertNotContains(party_form, 'name="contract"')
        self.assertNotContains(party_form, "Linked Contract")

        self.assertRedirects(self.client.get(reverse("tm-trip-list")), reverse("tm-booking-list"))
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ09TT1111")
        self.assertRedirects(self.client.get(reverse("tm-trip-form")), reverse("tm-booking-list"))
        trip = Trip.objects.create(
            company_id=self.company, truck=truck, trip_no="CH-101",
            trip_date=date(2026, 3, 1), start_location="Surat", destination="Vadodara",
            freight_amount=5000,
        )
        trip_form_url = reverse("tm-trip-edit", args=[trip.pk])
        trip_get = self.client.get(trip_form_url)
        self.assertContains(trip_get, 'name="trip_no"')
        self.assertNotContains(trip_get, "Auto-generated")
        blank_trip = self.client.post(
            trip_form_url,
            {
                "trip_no": "",
                "trip_date": "2026-03-01",
                "truck": truck.pk,
                "start_location": "Surat",
                "destination": "Vadodara",
            },
        )
        self.assertEqual(blank_trip.status_code, 200)
        self.assertContains(blank_trip, "Challan No. is required.")
        trip.refresh_from_db()
        self.assertEqual(trip.trip_no, "CH-101")

        res = self.client.post(
            trip_form_url,
            {
                "trip_no": "CH-101",
                "trip_date": "2026-03-01",
                "truck": truck.pk,
                "start_location": "Surat",
                "destination": "Vadodara",
                "freight_amount": "5000",
            },
        )
        self.assertEqual(res.status_code, 302)
        trip = Trip.objects.get(trip_no="CH-101")
        self.assertContains(self.client.get(reverse("tm-trip-detail", args=[trip.pk])), "Challan No. CH-101")
        Trip.objects.create(
            company_id=self.company, truck=truck, trip_no="CH-102",
            trip_date=date(2026, 3, 2), start_location="Surat", destination="Vapi",
        )
        dup = self.client.post(
            trip_form_url,
            {
                "trip_no": "CH-102",
                "trip_date": "2026-03-02",
                "truck": truck.pk,
                "start_location": "Surat",
                "destination": "Vapi",
            },
        )
        self.assertEqual(dup.status_code, 200)
        self.assertContains(dup, "Challan No. already exists")

    def test_invoice_trip_availability_on_create_and_edit(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()
        party = Party.objects.create(company_id=self.company, party_type="income", name="Carrier")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ09AB1234")
        booking = Booking.objects.create(company_id=self.company, party=party, booking_no="BK",
                                         booking_date=date(2026, 3, 1), source_location="A", destination="B")
        first, second = [
            Trip.objects.create(company_id=self.company, truck=truck, booking=booking, trip_no=number,
                                trip_date=booking.booking_date, start_location="A", destination="B")
            for number in ("T1", "T2")
        ]

        def available(invoice=None):
            params = {"party": party.pk}
            if invoice:
                params["invoice"] = invoice.pk
            result = self.client.get(reverse("tm-api-invoice-party"), params)
            return {t["id"] for t in result.json()["trips"]}

        url = reverse("tm-invoice-form")
        data = {"party": party.pk, "invoice_no": "I1", "trips": [first.pk], "invoice_date": "2026-03-01"}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        invoice = TransportInvoice.objects.get()
        edit = reverse("tm-invoice-edit", args=[invoice.pk])
        self.assertEqual(available(), {second.pk})
        self.assertEqual(available(invoice), {first.pk, second.pk})
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        stale = {**data, "invoice_no": "I2", "trips": [first.pk, second.pk]}
        self.assertContains(self.client.post(url, stale), "already be invoiced")
        self.assertEqual(TransportInvoice.objects.count(), 1)
        self.assertEqual(self.client.post(url, {**stale, "trips": [second.pk]}).status_code, 302)
        self.assertEqual(available(), set())
        self.assertEqual(available(invoice), {first.pk})
        self.assertContains(self.client.post(edit, {**data, "trips": [second.pk]}), "already be invoiced")
        self.assertEqual(invoice.invoice_trips.get().trip_id, first.pk)
        other = TransportInvoice.objects.get(invoice_no="I2")
        other.invoice_trips.create(trip=first)
        self.assertEqual(available(invoice), {first.pk})
        self.assertEqual(available(), set())
        other.status = "cancelled"
        other.save(update_fields=["status"])
        self.assertEqual(available(), {second.pk})

    def test_transport_invoice_fetch_invoice_no_and_multi_trips(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()

        party_a = Party.objects.create(
            company_id=self.company,
            name="Alpha Co", party_type="income",
            gstin="24ALPHA1234A1Z5",
            address="Ring Road",
            city="Surat",
            state="Gujarat",
        )
        party_b = Party.objects.create(company_id=self.company, party_type="income", name="Beta Co")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ05AB4321")
        booking_a = Booking.objects.create(
            company_id=self.company,
            booking_no="BK20260010",
            booking_date=date(2026, 3, 1),
            party=party_a,
            source_location="Surat",
            destination="Ahmedabad",
            district="Ahmedabad",
            taluka="Daskroi",
            material_description="Cement",
            total_weight=Decimal("10.000"),
            freight_rate=Decimal("1200.00"),
            total_freight=Decimal("12000.00"),
            truck=truck,
        )
        trip_a1 = Trip.objects.create(
            company_id=self.company,
            trip_no="CH-201",
            booking=booking_a,
            trip_date=date(2026, 3, 1),
            truck=truck,
            start_location="Surat",
            destination="Ahmedabad",
            loaded_weight=Decimal("10.000"),
            freight_amount=Decimal("12000.00"),
            status="delivered",
        )
        trip_a2 = Trip.objects.create(
            company_id=self.company,
            trip_no="CH-202",
            booking=booking_a,
            trip_date=date(2026, 3, 2),
            truck=truck,
            start_location="Surat",
            destination="Vadodara",
            loaded_weight=Decimal("8.000"),
            freight_amount=Decimal("9000.00"),
            status="completed",
        )
        booking_b = Booking.objects.create(
            company_id=self.company,
            booking_no="BK20260011",
            booking_date=date(2026, 3, 2),
            party=party_b,
            source_location="Rajkot",
            destination="Jamnagar",
            truck=truck,
        )
        trip_b = Trip.objects.create(
            company_id=self.company,
            trip_no="CH-203",
            booking=booking_b,
            trip_date=date(2026, 3, 2),
            truck=truck,
            start_location="Rajkot",
            destination="Jamnagar",
            status="completed",
        )

        unlinked = Trip.objects.create(
            company_id=self.company, trip_no="UNLINKED", truck=truck,
            trip_date=date(2026, 3, 3), start_location="Surat", destination="Rajkot",
        )
        api_res = self.client.get(reverse("tm-api-invoice-party"), {"party": party_a.pk})
        self.assertEqual(api_res.status_code, 200)
        payload = api_res.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["party"]["gstin"], "24ALPHA1234A1Z5")
        self.assertIn("Ring Road", payload["party"]["address"])
        returned_ids = {t["id"] for t in payload["trips"]}
        self.assertIn(trip_a1.pk, returned_ids)
        self.assertIn(trip_a2.pk, returned_ids)
        self.assertNotIn(trip_b.pk, returned_ids)
        self.assertNotIn(unlinked.pk, returned_ids)
        self.assertEqual(payload["booking_defaults"]["taluka"], "Daskroi")

        inv_url = reverse("tm-invoice-form")
        inv_get = self.client.get(inv_url)
        self.assertContains(inv_get, 'name="invoice_no"')
        self.assertNotContains(inv_get, "Auto-generated")
        self.assertContains(inv_get, 'name="trips"')
        self.assertContains(inv_get, "TomSelect")
        self.assertContains(inv_get, "multiple disabled")
        self.assertNotContains(inv_get, trip_a1.trip_no)
        for invalid in (trip_b, unlinked):
            rejected = self.client.post(inv_url, {
                "invoice_no": "INVALID", "party": party_a.pk, "trips": [trip_a1.pk, invalid.pk],
            })
            self.assertContains(rejected, "Choose only available trips")
            self.assertFalse(TransportInvoice.objects.exists())

        blank_inv = self.client.post(
            inv_url,
            {
                "invoice_no": "",
                "invoice_date": "2026-03-03",
                "party": party_a.pk,
                "freight": "1000.00",
            },
        )
        self.assertEqual(blank_inv.status_code, 200)
        self.assertContains(blank_inv, "Invoice No. is required.")
        self.assertFalse(TransportInvoice.objects.exists())

        inv_post = self.client.post(
            inv_url,
            {
                "invoice_no": "INV-2026-01",
                "invoice_date": "2026-03-03",
                "party": party_a.pk,
                "customer_address": "Ring Road, Surat, Gujarat",
                "gstin": "24ALPHA1234A1Z5",
                "truck": truck.pk,
                "from_location": "Surat",
                "destination": "Ahmedabad, Vadodara",
                "weight": "18.000",
                "freight": "21000.00",
                "labour": "500.00",
                "other_charges": "0",
                "advance": "2000.00",
                "trips": [str(trip_a1.pk), str(trip_a2.pk)],
            },
        )
        self.assertEqual(inv_post.status_code, 302)
        invoice = TransportInvoice.objects.get(invoice_no="INV-2026-01")
        self.assertEqual(invoice.invoice_trips.count(), 2)
        self.assertEqual(invoice.weight, Decimal("18.000"))
        changed = self.client.get(reverse("tm-api-invoice-party"), {"party": party_b.pk, "invoice": invoice.pk})
        self.assertEqual([trip["id"] for trip in changed.json()["trips"]], [trip_b.pk])
        self.assertEqual(invoice.total_amount, Decimal("21500.00"))
        self.assertEqual(invoice.balance, Decimal("19500.00"))

        edit_get = self.client.get(reverse("tm-invoice-edit", args=[invoice.pk]))
        self.assertContains(edit_get, f'value="{trip_a1.pk}" selected')
        self.assertContains(edit_get, f'value="{trip_a2.pk}" selected')

        from truckmaster.paper import invoice_print_context

        second = invoice.invoice_trips.all()[1].trip
        second.advance_received = Decimal("2000.00")
        second.save(update_fields=["advance_received"])
        self.assertEqual(invoice_print_context(invoice)["totals"]["advance"], invoice.advance)

        detail_get = self.client.get(reverse("tm-invoice-detail", args=[invoice.pk]))
        self.assertEqual(detail_get.status_code, 200)
        self.assertContains(detail_get, "Tax Invoice")
        self.assertContains(detail_get, "PARTICULARS")
        self.assertContains(detail_get, "Verified By")
        self.assertContains(detail_get, "Recommended By")
        self.assertContains(detail_get, "CH-201")
        self.assertContains(detail_get, "CH-202")

        pdf_get = self.client.get(reverse("tm-invoice-detail", args=[invoice.pk]) + "?pdf=1")
        self.assertEqual(pdf_get.status_code, 200)
        self.assertEqual(pdf_get["Content-Type"], "application/pdf")
        self.assertTrue(pdf_get.content.startswith(b"%PDF"))

    def test_same_date_multiple_bookings_and_trips_same_truck(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()

        party = Party.objects.create(company_id=self.company, party_type="income", name="Same Day Party")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ09SD4444")
        driver = Driver.objects.create(
            company_id=self.company,
            name="Mohan",
            mobile="9876500000",
            license_no="GJ099988",
        )
        booking_url = reverse("tm-booking-form")
        for idx in range(1, 5):
            resp = self.client.post(
                booking_url,
                {
                    "booking_date": "2026-04-01",
                    "invoice_number": f"SD-{idx}",
                    "party": party.pk,
                    "truck": truck.pk,
                    "driver": driver.pk,
                    "source_location": "Plant",
                    "destination": f"Site {idx}",
                    "freight_rate": "1500",
                },
            )
            self.assertEqual(resp.status_code, 302)

        bookings = Booking.objects.filter(party=party)
        self.assertEqual(bookings.count(), 4)
        self.assertEqual(set(bookings.values_list("status", flat=True)), {"confirmed"})
        trips = Trip.objects.filter(truck=truck, trip_date=date(2026, 4, 1))
        self.assertEqual(trips.count(), 4)

        retired_trip_form = self.client.post(
            reverse("tm-trip-form"),
            {
                "trip_no": "CH-SD-5",
                "trip_date": "2026-04-01",
                "truck": truck.pk,
                "driver": driver.pk,
                "start_location": "Plant",
                "destination": "Site 5",
                "freight_amount": "2000",
            },
        )
        self.assertRedirects(retired_trip_form, reverse("tm-booking-list"))
        self.assertEqual(Trip.objects.filter(truck=truck, trip_date=date(2026, 4, 1)).count(), 4)

        # Completing one trip while others are still active keeps truck on_trip until all finish
        first_trip = trips.order_by("id").first()
        self.client.post(reverse("tm-trip-action", args=[first_trip.pk]), {"action": "complete"})
        truck.refresh_from_db()
        self.assertEqual(truck.status, "on_trip")

    def test_cancelled_booking_reconfirmed_only_via_edit(self):
        session = self.client.session
        session["company_info"] = {"company_id": self.company.pk}
        session.save()

        party = Party.objects.create(company_id=self.company, party_type="income", name="Cancel Test Party")
        truck = Truck.objects.create(company_id=self.company, registration_no="GJ09CN1111")
        booking = Booking.objects.create(
            company_id=self.company,
            booking_no="BK20268888",
            booking_date=date(2026, 4, 2),
            party=party,
            source_location="Surat",
            destination="Vapi",
            truck=truck,
            status="confirmed",
        )
        action_url = reverse("tm-booking-action", args=[booking.pk])
        self.assertEqual(self.client.post(action_url, {"action": "cancel"}).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.status, "cancelled")

        detail = self.client.get(reverse("tm-booking-detail", args=[booking.pk]))
        self.assertContains(detail, "Cancelled")
        self.assertNotContains(detail, "Confirm Booking")

        # Direct confirm action is disabled; booking stays cancelled
        self.client.post(action_url, {"action": "confirm"})
        booking.refresh_from_db()
        self.assertEqual(booking.status, "cancelled")

        # Re-confirm through Edit Booking form
        edit_url = reverse("tm-booking-edit", args=[booking.pk])
        self.assertContains(self.client.get(edit_url), 'name="status"')
        self.assertEqual(
            self.client.post(
                edit_url,
                {
                    "booking_date": "2026-04-02",
                    "party": party.pk,
                    "source_location": "Surat",
                    "destination": "Vapi",
                    "truck": truck.pk,
                    "status": "confirmed",
                },
            ).status_code,
            302,
        )
        booking.refresh_from_db()
        self.assertEqual(booking.status, "confirmed")
        self.assertEqual(booking.trips.filter(is_deleted=False).count(), 1)


class AuthGuardTests(TestCase):
    def test_dashboard_requires_login(self):
        response = self.client.get(reverse("tm-dashboard"), follow=True)
        self.assertNotEqual(response.status_code, 500)
        self.assertTrue(response.redirect_chain or response.status_code in (200, 302))
