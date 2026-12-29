from calendar import monthrange
from collections import defaultdict
from copy import copy
from datetime import date, timedelta

from django.utils import timezone

from truckmaster.models import (
    DieselEntry,
    DriverAdvance,
    DriverAttendance,
    DriverSalary,
    ExpenseEntry,
    LoadingEntry,
    MaintenanceEntry,
    PaymentEntry,
    TransportInvoice,
    Trip,
    UnloadingEntry,
)
from truckmaster.services import d2, period_tolls, pnl_matrix, ZERO


def month_bounds(year, month):
    start = date(int(year), int(month), 1)
    end = date(int(year), int(month), monthrange(int(year), int(month))[1])
    return start, end


def truck_code(truck):
    digits = "".join(ch for ch in (truck.registration_no or "") if ch.isdigit())
    if len(digits) >= 4:
        return digits[-4:]
    return truck.registration_no or ""


def money_txt(v, blank_zero=True):
    v = d2(v)
    if blank_zero and v == 0:
        return ""
    if v == v.to_integral():
        return str(int(v))
    return f"{v:.2f}"


def weight_txt(value, keep_zero=False):
    if not value:
        return "0" if keep_zero else ""
    return f"{value:.3f}".rstrip("0").rstrip(".")


def trip_route(trip):
    start = (trip.start_location or "").upper()
    dest = (trip.destination or "").upper()
    if start and dest:
        return f"{start} TO {dest}"
    return start or dest


def vakara_context(company_id, truck, start, end):
    trips = list(
        Trip.objects.for_company(company_id)
        .filter(truck=truck, trip_date__gte=start, trip_date__lte=end)
        .exclude(status="cancelled")
        .select_related("booking", "booking__party", "driver")
        .order_by("trip_date", "id")
    )
    trips_by_day = defaultdict(list)
    for t in trips:
        trips_by_day[t.trip_date].append(t)

    diesel = list(
        DieselEntry.objects.for_company(company_id).filter(
            truck=truck, entry_date__gte=start, entry_date__lte=end
        )
    )
    diesel_by_day = defaultdict(list)
    for d in diesel:
        diesel_by_day[d.entry_date].append(d)

    advances = list(
        DriverAdvance.objects.for_company(company_id).filter(
            entry_date__gte=start, entry_date__lte=end, driver__assigned_truck=truck
        )
    )
    adv_by_day = defaultdict(list)
    for a in advances:
        adv_by_day[a.entry_date].append(a)

    repairs = list(
        MaintenanceEntry.objects.for_company(company_id).filter(
            truck=truck, entry_date__gte=start, entry_date__lte=end
        )
    )
    repair_by_day = defaultdict(list)
    for r in repairs:
        repair_by_day[r.entry_date].append(r)

    absent_days = set(
        DriverAttendance.objects.for_company(company_id)
        .filter(
            attendance_date__gte=start,
            attendance_date__lte=end,
            status__in=["absent", "leave"],
            driver__assigned_truck=truck,
        )
        .values_list("attendance_date", flat=True)
    )

    rows = []
    tot = {
        "weight": ZERO,
        "freight": ZERO,
        "diesel_ltr": ZERO,
        "advance": ZERO,
        "repair": ZERO,
    }
    day = start
    while day <= end:
        day_trips = trips_by_day.get(day, [])
        day_diesel = diesel_by_day.get(day, [])
        day_adv = adv_by_day.get(day, [])
        day_rep = repair_by_day.get(day, [])
        diesel_amt = d2(sum((x.total_amount or 0) for x in day_diesel))
        diesel_ltr = d2(sum((x.litres or 0) for x in day_diesel))
        pump = ", ".join(sorted({x.pump_name for x in day_diesel if x.pump_name}))
        adv_amt = d2(sum((x.amount or 0) for x in day_adv))
        rep_amt = d2(sum((x.total_amount or 0) for x in day_rep))
        tot["diesel_ltr"] += diesel_ltr
        tot["advance"] += adv_amt
        tot["repair"] += rep_amt

        if day_trips:
            for i, trip in enumerate(day_trips):
                party = ""
                pay_mode = ""
                bill = ""
                rate = ZERO
                if trip.booking_id:
                    if trip.booking.party_id:
                        party = trip.booking.party.name
                    pay_mode = (trip.booking.get_payment_mode_display() or "").upper()
                    bill = trip.booking.invoice_number or trip.booking.booking_no or ""
                    rate = trip.booking.freight_rate or ZERO
                weight = trip.loaded_weight or ZERO
                freight = trip.freight_amount or ZERO
                tot["weight"] += weight
                tot["freight"] += d2(freight)
                rows.append(
                    {
                        "date": day,
                        "trip": trip_route(trip),
                        "weight": weight,
                        "description": (trip.material_name or "").upper(),
                        "party": party,
                        "rate": rate,
                        "freight": freight,
                        "payment": pay_mode,
                        "bill_no": bill,
                        "diesel": diesel_ltr if i == 0 else ZERO,
                        "pump": pump if i == 0 else "",
                        "advance": adv_amt if i == 0 else ZERO,
                        "repair": rep_amt if i == 0 else ZERO,
                        "is_hold": False,
                    }
                )
        else:
            label = "ABSENT" if day in absent_days else "HOLD"
            rows.append(
                {
                    "date": day,
                    "trip": label,
                    "weight": ZERO,
                    "description": "",
                    "party": "",
                    "rate": ZERO,
                    "freight": ZERO,
                    "payment": "",
                    "bill_no": "",
                    "diesel": diesel_ltr,
                    "pump": pump,
                    "advance": adv_amt,
                    "repair": rep_amt,
                    "is_hold": True,
                }
            )
        day += timedelta(days=1)

    party_totals = defaultdict(lambda: ZERO)
    payments = defaultdict(lambda: ZERO)
    for trip in trips:
        freight = d2(trip.freight_amount)
        name = "Other Party Freight"
        mode = ""
        if trip.booking_id and trip.booking.party_id:
            name = trip.booking.party.name
            mode = trip.booking.get_payment_mode_display()
        party_totals[name] += freight
        payments[(mode or "Unspecified").upper()] += freight

    pnl = pnl_matrix(company_id, start, end, truck_ids=[truck.id])
    box = _truck_pnl_box(pnl, truck.id)
    return {
        "truck": truck,
        "truck_no": truck.registration_no,
        "start": start,
        "end": end,
        "rows": rows,
        "tot": tot,
        "party_totals": sorted(party_totals.items(), key=lambda x: x[0]),
        "payments": sorted(payments.items()),
        "freight_total": tot["freight"],
        "box": box,
        "date_range": f"{start.strftime('%d/%m/%Y')} TO {end.strftime('%d/%m/%Y')}",
    }


def _truck_pnl_box(pnl, truck_id):
    labels = [
        ("gross_income", "Gross Income"),
        ("diesel", "Diesel Exp"),
        ("repairing", "Repairing Exp"),
        ("voucher", "Voucher Exp"),
        ("loan_emi", "Loan EMI"),
        ("insurance", "INSURANCE"),
        ("tyre", "Tyre Exp"),
        ("fastag", "FASTAG STATEMENT"),
        ("rto", "R.T.O TAX"),
    ]
    rows = []
    if pnl["matrix"]["other"].get(truck_id):
        labels.append(("other", "Other Expenses"))
    for key, label in labels:
        rows.append({"label": label, "amount": pnl["matrix"][key].get(truck_id, ZERO)})
    rows.append({"label": "NET TOTAL [+ -]", "amount": pnl["net"].get(truck_id, ZERO)})
    return rows


def voucher_month_context(company_id, truck, start, end):
    trips = list(
        Trip.objects.for_company(company_id)
        .filter(truck=truck, trip_date__gte=start, trip_date__lte=end)
        .exclude(status="cancelled")
        .select_related("booking")
        .order_by("trip_date", "id")
    )
    trips_by_day = defaultdict(list)
    for t in trips:
        trips_by_day[t.trip_date].append(t)

    # Loading and unloading records have no payment information. Cash expenses
    # for these categories are included through their cleared expense bills.
    expenses = []
    diesel = []
    payments = PaymentEntry.objects.for_company(company_id).filter(
        payment_mode="cash", payment_date__gte=start, payment_date__lte=end,
    ).select_related("expense__category", "diesel").order_by("payment_date", "pk")
    for payment in payments:
        if payment.expense_id and payment.expense.truck_id == truck.pk:
            entry = copy(payment.expense)
            entry.expense_date = payment.payment_date
            entry.amount = payment.amount
            expenses.append(entry)
        elif payment.diesel_id and payment.diesel.truck_id == truck.pk:
            entry = copy(payment.diesel)
            entry.entry_date = payment.payment_date
            entry.total_amount = payment.amount
            diesel.append(entry)
    tolls = list(period_tolls(company_id, start, end).filter(truck=truck, payment_mode="cash", is_fastag=False))
    maint = list(MaintenanceEntry.objects.for_company(company_id).filter(
        truck=truck, payment_mode="cash", entry_date__gte=start, entry_date__lte=end,
    ).order_by("entry_date"))

    load_by_day = defaultdict(lambda: ZERO)
    unload_by_day = defaultdict(lambda: ZERO)
    labour_by_day = defaultdict(lambda: ZERO)

    comm_by_day = defaultdict(lambda: ZERO)
    toll_by_day = defaultdict(lambda: ZERO)
    other_by_day = defaultdict(lambda: ZERO)
    day_exp = ZERO
    night_exp = ZERO
    night_days = set()
    day_days = set()
    truck_exp_groups = defaultdict(lambda: ZERO)
    for e in expenses:
        code = e.category.code if e.category_id else "other"
        name = (e.category.name if e.category_id else "OTHER").upper()
        if code == "loading":
            load_by_day[e.expense_date] += d2(e.amount)
        elif code == "unloading":
            unload_by_day[e.expense_date] += d2(e.amount)
        elif code == "labour":
            labour_by_day[e.expense_date] += d2(e.amount)
        elif code == "commission":
            comm_by_day[e.expense_date] += d2(e.amount)
        elif code == "toll":
            toll_by_day[e.expense_date] += d2(e.amount)
        elif code == "night":
            night_exp += d2(e.amount)
            night_days.add(e.expense_date)
        elif code in ("food", "driver_allowance"):
            day_exp += d2(e.amount)
            day_days.add(e.expense_date)
        elif code in ("other", "challan", "rto") or (e.trip_id and code != "fastag"):
            other_by_day[e.expense_date] += d2(e.amount)
        else:
            truck_exp_groups[name] += d2(e.amount)

    for t in tolls:
        if not t.is_fastag:
            toll_by_day[timezone.localdate(t.entry_datetime)] += d2(t.amount)

    absent_days = set(
        DriverAttendance.objects.for_company(company_id)
        .filter(
            attendance_date__gte=start,
            attendance_date__lte=end,
            status__in=["absent", "leave"],
            driver__assigned_truck=truck,
        )
        .values_list("attendance_date", flat=True)
    )

    rows = []
    totals = {
        "weight": ZERO,
        "loading": ZERO,
        "unloading": ZERO,
        "labour": ZERO,
        "commission": ZERO,
        "toll": ZERO,
        "other": ZERO,
        "total": ZERO,
    }
    day = start
    while day <= end:
        day_trips = trips_by_day.get(day, [])
        loading = load_by_day[day]
        unloading = unload_by_day[day]
        labour = labour_by_day[day]
        comm = comm_by_day[day]
        toll = toll_by_day[day]
        other = other_by_day[day]
        line_total = loading + unloading + labour + comm + toll + other
        if day_trips:
            for i, trip in enumerate(day_trips):
                use_l, use_u, use_lb, use_c, use_t, use_o = (loading, unloading, labour, comm, toll, other) if i == 0 else (ZERO, ZERO, ZERO, ZERO, ZERO, ZERO)
                use_total = use_l + use_u + use_lb + use_c + use_t + use_o
                totals["weight"] += trip.loaded_weight
                if i == 0:
                    totals["loading"] += loading
                    totals["unloading"] += unloading
                    totals["labour"] += labour
                    totals["commission"] += comm
                    totals["toll"] += toll
                    totals["other"] += other
                    totals["total"] += line_total
                rows.append(
                    {
                        "date": day,
                        "trip": trip_route(trip),
                        "weight": trip.loaded_weight,
                        "loading": use_l,
                        "unloading": use_u,
                        "labour": use_lb,
                        "commission": use_c,
                        "toll": use_t,
                        "other": use_o,
                        "total": use_total,
                        "remark": (trip.notes or "").upper(),
                        "is_hold": False,
                    }
                )
        else:
            label = "ABSENT" if day in absent_days else "HOLD"
            if line_total:
                totals["loading"] += loading
                totals["unloading"] += unloading
                totals["labour"] += labour
                totals["commission"] += comm
                totals["toll"] += toll
                totals["other"] += other
                totals["total"] += line_total
            rows.append(
                {
                    "date": day,
                    "trip": label,
                    "weight": ZERO,
                    "loading": loading,
                    "unloading": unloading,
                    "labour": labour,
                    "commission": comm,
                    "toll": toll,
                    "other": other,
                    "total": line_total,
                    "remark": "",
                    "is_hold": True,
                }
            )
        day += timedelta(days=1)

    diesel_total = d2(sum((x.total_amount or 0) for x in diesel))
    diesel_formula = "+".join(money_txt(x.total_amount, blank_zero=False) for x in diesel if d2(x.total_amount))
    labour_repairs = [m for m in maint if d2(m.labour_charges)]
    parts_repairs = [m for m in maint if d2(m.spare_parts_cost)]
    labour_repair_total = d2(sum((x.labour_charges or 0) for x in maint))
    parts_total = d2(sum((x.spare_parts_cost or 0) for x in maint))
    salaries = DriverSalary.objects.for_company(company_id).filter(
        payment_mode="cash", payment_date__gte=start, payment_date__lte=end, paid_amount__gt=0,
    ).select_related("driver")
    for salary in salaries:
        truck_id = salary.driver.assigned_truck_id
        if not truck_id:
            trip = Trip.objects.for_company(company_id).filter(
                driver_id=salary.driver_id, trip_date__gte=start, trip_date__lte=end,
            ).first()
            truck_id = trip.truck_id if trip else None
        if truck_id == truck.pk:
            truck_exp_groups["DRIVER SALARY"] += salary.paid_amount
    extra_repairs = sum((m.other_charges for m in maint), ZERO)
    if extra_repairs:
        truck_exp_groups["OTHER MAINTENANCE"] += extra_repairs
    truck_exp_rows = [{"name": k, "amount": v} for k, v in sorted(truck_exp_groups.items())]
    truck_exp_total = d2(sum(v for v in truck_exp_groups.values()))
    fastag_total = ZERO
    net = (
        totals["total"]
        + day_exp
        + night_exp
        + diesel_total
        + labour_repair_total
        + parts_total
        + truck_exp_total
        + fastag_total
    )
    return {
        "truck": truck,
        "truck_no": truck.registration_no,
        "start": start,
        "end": end,
        "date_range": f"{start.strftime('%d/%m/%Y')} TO {end.strftime('%d/%m/%Y')}",
        "rows": rows,
        "totals": totals,
        "day_exp": day_exp,
        "day_count": len(day_days),
        "night_exp": night_exp,
        "night_count": len(night_days),
        "diesel_bills": diesel,
        "diesel_total": diesel_total,
        "diesel_formula": diesel_formula,
        "repairs": labour_repairs,
        "parts_repairs": parts_repairs,
        "repair_labour_total": labour_repair_total,
        "parts_total": parts_total,
        "truck_exp_rows": truck_exp_rows,
        "truck_exp_total": truck_exp_total,
        "fastag_total": fastag_total,
        "voucher_summary": [
            ("T005", "Trip and truck expenses", totals["total"] + truck_exp_total),
            ("T006", "Day and night expenses", day_exp + night_exp),
            ("D004", "Diesel", diesel_total),
            ("T002(L)", "Repair labour", labour_repair_total),
            ("T002(M)", "Spare parts", parts_total),
        ],
        "subtotal": net - fastag_total,
        "net": net,
    }


def pnl_paper_context(company_id, year, month):
    start, end = month_bounds(year, month)
    prev_start, prev_end = month_bounds(int(year) - 1, month)
    data = pnl_matrix(company_id, start, end)
    prev = pnl_matrix(company_id, prev_start, prev_end)
    display_rows = []
    paper_labels = [
        ("gross_income", "Gross Income"),
        ("diesel", "Diesel Exp"),
        ("repairing", "Repairing Exp"),
        ("voucher", "Voucher Exp"),
        ("insurance", "Insurance"),
        ("loan_emi", "Loan EMI"),
        ("tyre", "Tyre Expense"),
        ("rto", "RTO Tax"),
        ("fastag", "FAST TAG STATEMENT"),
    ]
    if any(data["matrix"]["other"].values()):
        paper_labels.append(("other", "Other Expenses"))
    for key, label in paper_labels:
        display_rows.append(
            {
                "label": label,
                "values": [data["matrix"][key][t.id] for t in data["trucks"]],
                "total": data["totals"][key],
            }
        )
    display_rows.append(
        {
            "label": "NET TOTAL [+ -]",
            "values": [data["net"][t.id] for t in data["trucks"]],
            "total": data["net_total"],
            "is_net": True,
        }
    )
    prev_nets = [prev["net"].get(t.id, ZERO) for t in data["trucks"]]
    return {
        "start": start,
        "end": end,
        "month_label": start.strftime("%b-%y"),
        "prev_label": prev_start.strftime("%b-%y"),
        "trucks": data["trucks"],
        "truck_codes": [truck_code(t) for t in data["trucks"]],
        "display_rows": display_rows,
        "prev_nets": prev_nets,
        "prev_total": sum(prev_nets, ZERO),
        "net_total": data["net_total"],
        "income_total": data["income_total"],
        "expense_total": data["expense_total"],
        "date_range": f"{start.strftime('%d/%m/%Y')} TO {end.strftime('%d/%m/%Y')}",
    }


def invoice_statement_context(company_id, start, end, party=None):
    qs = (
        TransportInvoice.objects.for_company(company_id)
        .filter(invoice_date__gte=start, invoice_date__lte=end)
        .exclude(status="cancelled")
        .select_related("party", "truck")
        .prefetch_related("invoice_trips__trip__booking", "invoice_trips__trip__truck")
        .order_by("invoice_date", "id")
    )
    if party:
        qs = qs.filter(party=party)
    lines = []
    totals = dict.fromkeys(("weight", "rent", "labour", "total", "advance", "received", "balance"), ZERO)
    for inv in qs:
        linked = sorted(inv.invoice_trips.all(), key=lambda item: item.trip_id)
        remaining_receipt = inv.received_amount
        first_line = len(lines)
        # Allocate invoice-level adjustments once, retaining the actual trip amounts.
        freight_delta = inv.freight - sum((item.trip.freight_amount for item in linked), ZERO)
        advance_delta = inv.advance - sum((item.trip.advance_received for item in linked), ZERO)
        for index, link in enumerate(linked or [None]):
            trip = link.trip if link else None
            booking = trip.booking if trip else None
            freight = (trip.freight_amount if trip else ZERO) + (freight_delta if not index else ZERO)
            advance = (trip.advance_received if trip else ZERO) + (advance_delta if not index else ZERO)
            labour = inv.labour if not index else ZERO
            total = freight + labour + (inv.other_charges if not index else ZERO)
            weight = trip.loaded_weight if trip else inv.weight
            if not weight and booking:
                weight = booking.total_weight
            line = {
                "no": len(lines) + 1,
                "date": trip.trip_date if trip else inv.invoice_date,
                "invoice_no": inv.invoice_no,
                "lorry": trip.truck.registration_no if trip else (inv.truck.registration_no if inv.truck_id else ""),
                "from_location": trip.start_location if trip else inv.from_location,
                "destination": trip.destination if trip else inv.destination,
                "taluka": (booking and booking.taluka) or inv.taluka or "",
                "district": (booking and booking.district) or inv.district or "",
                "weight": weight, "rent": booking.freight_rate if booking else inv.rate,
                "labour": labour, "total": total, "advance": advance, "balance": total - advance,
                "received": ZERO,
            }
            lines.append(line)
        # A receipt belongs to the invoice. Apply it once across its outstanding lines.
        for line in lines[first_line:]:
            line["received"] = min(remaining_receipt, max(line["balance"], ZERO))
            remaining_receipt -= line["received"]
            line["balance"] -= line["received"]
            for key in totals:
                totals[key] += line[key] or ZERO
    return {
        "party": party,
        "start": start,
        "end": end,
        "date_range": f"{start.strftime('%d/%m/%Y')} TO {end.strftime('%d/%m/%Y')}",
        "lines": lines,
        "totals": totals,
        "bill_no": lines[0]["invoice_no"] if lines and len({r["invoice_no"] for r in lines}) == 1 else "",
    }


def invoice_print_context(invoice):
    linked = list(invoice.invoice_trips.select_related("trip", "trip__truck", "trip__booking").all())
    lines = []
    totals = {
        "weight": ZERO,
        "rent": ZERO,
        "labour": ZERO,
        "total": ZERO,
        "advance": ZERO,
        "balance": ZERO,
    }
    if linked:
        has_trip_advance = any(item.trip.advance_received for item in linked)
        for i, it in enumerate(linked, start=1):
            trip = it.trip
            rent = d2(trip.freight_amount if len(linked) > 1 else trip.freight_amount or invoice.freight)
            labour = d2(invoice.labour) if i == 1 else ZERO
            extra = d2(invoice.other_charges) if i == 1 else ZERO
            total = rent + labour + extra
            advance = d2(trip.advance_received or 0)
            if i == 1 and not has_trip_advance:
                advance = d2(invoice.advance)
            balance = total - advance
            booking = trip.booking if trip.booking_id else None
            fallback_weight = invoice.weight if len(linked) == 1 else (booking.total_weight if booking else ZERO)
            weight = trip.loaded_weight or fallback_weight
            totals["weight"] += weight
            totals["rent"] += rent
            totals["labour"] += labour
            totals["total"] += total
            totals["advance"] += advance
            totals["balance"] += balance
            lines.append(
                {
                    "no": i,
                    "date": trip.trip_date or invoice.invoice_date,
                    "invoice_no": invoice.invoice_no,
                    "challan_no": (booking.invoice_number if booking and booking.invoice_number else trip.trip_no),
                    "lorry": (trip.truck.registration_no if trip.truck_id else "") or (invoice.truck.registration_no if invoice.truck_id else ""),
                    "from_location": trip.start_location or invoice.from_location or "",
                    "destination": trip.destination or invoice.destination or "",
                    "taluka": (booking.taluka if booking else "") or invoice.taluka or "",
                    "district": (booking.district if booking else "") or invoice.district or "",
                    "weight": weight,
                    "rent": rent,
                    "labour": labour,
                    "total": total,
                    "advance": advance,
                    "balance": balance,
                }
            )
    else:
        totals = {
            "weight": invoice.weight,
            "rent": d2(invoice.freight),
            "labour": d2(invoice.labour),
            "total": d2(invoice.total_amount),
            "advance": d2(invoice.advance),
            "balance": d2(invoice.balance),
        }
        lines.append(
            {
                "no": 1,
                "date": invoice.invoice_date,
                "invoice_no": invoice.invoice_no,
                "challan_no": invoice.invoice_no,
                "lorry": invoice.truck.registration_no if invoice.truck_id else "",
                "from_location": invoice.from_location or "",
                "destination": invoice.destination or "",
                "taluka": invoice.taluka or "",
                "district": invoice.district or "",
                "weight": invoice.weight,
                "rent": invoice.freight,
                "labour": invoice.labour,
                "total": invoice.total_amount,
                "advance": invoice.advance,
                "balance": invoice.balance,
            }
        )
    return {"obj": invoice, "lines": lines, "totals": totals, "bill_no": invoice.invoice_no}
