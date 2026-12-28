"""Party ledger postings, using the same source records as outstanding payments."""
from collections import defaultdict
from decimal import Decimal

from .models import (
    DieselEntry, ExpenseEntry, IncomeEntry, InvoiceTrip, PartyOutstanding,
    PaymentEntry, TransportInvoice,
)

ZERO = Decimal("0.00")


def build_party_ledger(company_id, party, start=None, end=None):
    postings = []
    payments = list(PaymentEntry.objects.for_company(company_id).filter(party=party).select_related(
        "diesel", "expense", "invoice", "outstanding_entry"
    ))
    invoice_paid, income_paid, booking_paid = (defaultdict(lambda: ZERO) for _ in range(3))
    for payment in payments:
        if payment.invoice_id:
            invoice_paid[payment.invoice_id] += payment.amount
        if payment.income_id:
            income_paid[payment.income_id] += payment.amount
        elif payment.booking_id:
            booking_paid[payment.booking_id] += payment.amount

    def post(day, particulars, voucher_type, reference, debit=ZERO, credit=ZERO):
        if day and (not end or day <= end) and (debit or credit):
            postings.append({
                "date": day, "particulars": particulars, "type": voucher_type,
                "reference": reference or "-", "debit": debit, "credit": credit,
            })

    def account(mode):
        return {"cash": "Cash A/c", "bank": "Bank A/c", "upi": "UPI A/c",
                "cheque": "Cheque A/c"}.get(mode, "Payment A/c")

    def bill(day, title, ref, amount, mode, expense, cheque_settled=False):
        post(day, title, "Expenses" if expense else "Invoice", ref,
             debit=ZERO if expense else amount, credit=amount if expense else ZERO)
        if mode in ("cash", "bank", "upi") or (mode == "cheque" and cheque_settled):
            post(day, account(mode), "Payment" if expense else "Receipt", ref,
                 debit=amount if expense else ZERO, credit=ZERO if expense else amount)

    for entry in DieselEntry.objects.for_company(company_id).filter(pump_party=party):
        bill(entry.entry_date, "Diesel Oil Expenses", entry.bill_number,
             entry.total_amount, entry.payment_mode, True)
    for entry in ExpenseEntry.objects.for_company(company_id).filter(expense_party=party).select_related("category"):
        bill(entry.expense_date, entry.category.name, entry.bill_number,
             entry.amount, entry.payment_mode, True, cheque_settled=True)
    invoices = list(TransportInvoice.objects.for_company(company_id).filter(party=party).exclude(status="cancelled"))
    invoice_refs = {entry.invoice_no for entry in invoices}
    for entry in invoices:
        post(entry.invoice_date, "Transport Freight", "Invoice", entry.invoice_no, debit=entry.total_amount)
        if entry.advance:
            post(entry.invoice_date, "Advance", "Receipt", entry.invoice_no, credit=entry.advance)
        recorded = invoice_paid[entry.pk]
        if entry.received_amount > recorded:
            post(entry.invoice_date, "Previously received", "Receipt", entry.invoice_no,
                 credit=entry.received_amount - recorded)

    billed_trips = InvoiceTrip.objects.filter(
        invoice__company_id_id=company_id, invoice__is_deleted=False
    ).exclude(invoice__status="cancelled").values("trip_id")
    for entry in IncomeEntry.objects.for_company(company_id).filter(party=party).exclude(trip_id__in=billed_trips).select_related("trip"):
        # Invoice-backed income is represented by the invoice itself.
        if entry.invoice_ref and entry.invoice_ref in invoice_refs:
            continue
        post(entry.entry_date, entry.description or entry.get_category_display(), "Income",
             entry.invoice_ref or (entry.trip.trip_no if entry.trip_id else None), debit=entry.amount)
        recorded = income_paid[entry.pk] + (booking_paid[entry.booking_id] if entry.booking_id else ZERO)
        received = entry.amount if entry.payment_mode in ("cash", "bank", "upi") else entry.received_amount
        if received > recorded:
            post(entry.entry_date, account(entry.payment_mode) if entry.payment_mode != "credit" else "Advance",
                 "Receipt", entry.invoice_ref, credit=received - recorded)

    linked = {p.outstanding_entry_id for p in payments if p.outstanding_entry_id}
    for entry in PartyOutstanding.objects.for_company(company_id).filter(party=party):
        expense = entry.direction == "pay"
        post(entry.entry_date, entry.description, "Expenses" if expense else "Invoice",
             entry.reference_no, debit=ZERO if expense else entry.amount,
             credit=entry.amount if expense else ZERO)
        if entry.status == "paid" and entry.pk not in linked:
            post(entry.cleared_date or entry.entry_date, account(entry.payment_mode),
                 "Payment" if expense else "Receipt", entry.reference_no,
                 debit=entry.amount if expense else ZERO, credit=ZERO if expense else entry.amount)
    for payment in payments:
        if payment.outstanding_entry_id:
            expense = payment.outstanding_entry.direction == "pay"
        else:
            expense = bool(payment.diesel_id or payment.expense_id or
                           (not payment.invoice_id and not payment.income_id and
                            not payment.booking_id and party.party_type == "expense"))
        reference = payment.reference_no or (
            payment.diesel.bill_number if payment.diesel_id else
            payment.expense.bill_number if payment.expense_id else
            payment.invoice.invoice_no if payment.invoice_id else None
        )
        post(payment.payment_date, account(payment.payment_mode), "Payment" if expense else "Receipt",
             reference, debit=payment.amount if expense else ZERO, credit=ZERO if expense else payment.amount)

    # Preserve source order for entries on the same date, with bills before settlements.
    postings.sort(key=lambda row: (row["date"], row["type"] in ("Payment", "Receipt")))
    opening = sum((r["debit"] - r["credit"] for r in postings if start and r["date"] < start), ZERO)
    rows = [r for r in postings if not start or r["date"] >= start]
    debit = sum((r["debit"] for r in rows), ZERO)
    credit = sum((r["credit"] for r in rows), ZERO)
    return {"rows": rows, "opening": opening, "debit_total": debit, "credit_total": credit,
            "closing": opening + debit - credit}
