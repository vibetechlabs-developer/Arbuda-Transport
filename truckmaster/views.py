import json
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, F, OuterRef, Q, Subquery, Sum, When, DecimalField, Value
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from erp.utils.decorators import session_required
from transport.models import T_Contract
from truckmaster.models import (
    Booking,
    DieselEntry,
    Driver,
    DriverAdvance,
    DriverAttendance,
    DriverSalary,
    ExpenseCategory,
    ExpenseEntry,
    IncomeEntry,
    InvoiceTrip,
    LoadingEntry,
    LoanEmiPayment,
    MaintenanceEntry,
    Party,
    PaymentEntry,
    RoundTrip,
    TollEntry,
    TransportInvoice,
    Trip,
    TripLeg,
    Truck,
    TruckDocument,
    TruckLoan,
    Voucher,
)
from truckmaster.paper import (
    invoice_print_context,
    invoice_statement_context,
    month_bounds,
    pnl_paper_context,
    vakara_context,
    voucher_month_context,
)
from truckmaster.paper_pdf import invoice_statement_pdf, pnl_pdf, vakara_pdf, voucher_month_pdf
from truckmaster.reports import company_header, company_profile_meta, export_rows, voucher_pdf
from truckmaster.services import (
    actor,
    apply_payment_to_income,
    apply_payment_to_invoice,
    build_voucher_from_trip,
    calculate_freight,
    can_delete_driver,
    can_delete_truck,
    cid,
    create_trip_from_booking,
    d2,
    dashboard_data,
    date_range_filter,
    ensure_expense_categories,
    finalize_voucher_totals,
    find_overlap,
    import_fastag_csv,
    money_hash,
    month_start,
    next_number,
    parse_date,
    pnl_matrix,
    recompute_diesel,
    recompute_invoice_totals,
    recompute_maintenance,
    recompute_round_trip,
    recompute_salary,
    recompute_trip_km,
    trip_expense_breakdown,
    upsert_income_from_trip,
)

ZERO = Decimal("0.00")


def _company(request):
    return cid(request)


def _base_ctx(request, **extra):
    company_id = _company(request)
    name, gst, address = company_header(company_id)
    meta = company_profile_meta(company_id)
    ctx = {
        "tm_trucks": Truck.objects.for_company(company_id),
        "tm_drivers": Driver.objects.for_company(company_id),
        "tm_parties": Party.objects.for_company(company_id),
        "tm_path": request.path,
        "company_name": name,
        "company_gst": gst,
        "company_address": meta["full_address"] or address,
        "company_pan": meta["pan"],
    }
    ctx.update(extra)
    obj = extra.get("obj")
    if obj is not None and not obj.pk and request.method == "GET":
        # New forms need the choice lists without the model's initial values.
        ctx["obj"] = {
            key: value for key, value in vars(type(obj)).items() if key.isupper()
        }
    return ctx


def _paper_urls(request, back_url):
    params = request.GET.copy()
    params["download"] = "1"
    pdf_url = f"{request.path}?{params.urlencode()}"
    params["download"] = "print"
    return {"back_url": back_url, "pdf_url": pdf_url, "print_url": f"{request.path}?{params.urlencode()}"}


def _report_pdf(request, response):
    if request.GET.get("download") == "print":
        response["Content-Disposition"] = response["Content-Disposition"].replace("attachment", "inline", 1)
    return response


def _paginate(request, qs, per_page=20):
    paginator = Paginator(qs, per_page)
    return paginator.get_page(request.GET.get("page") or 1)


def _parse_dt(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        if timezone.is_naive(parsed):
            return timezone.make_aware(parsed)
        return parsed
    except (TypeError, ValueError):
        return None


def _dec(value, default="0"):
    try:
        if value in (None, ""):
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)


def _int(value, default=0):
    try:
        if value in (None, ""):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _filters(request, qs, search_fields, date_field=None):
    q = (request.GET.get("q") or "").strip()
    start = parse_date(request.GET.get("start_date"))
    end = parse_date(request.GET.get("end_date"))
    truck_id = request.GET.get("truck")
    driver_id = request.GET.get("driver")
    party_id = request.GET.get("party")
    status = request.GET.get("status")
    if q and search_fields:
        query = Q()
        for field in search_fields:
            query |= Q(**{f"{field}__icontains": q})
        qs = qs.filter(query)
    if date_field:
        qs = date_range_filter(qs, date_field, start, end)
    if truck_id and any(f.name == "truck" for f in qs.model._meta.fields):
        qs = qs.filter(truck_id=truck_id)
    if driver_id and any(f.name == "driver" for f in qs.model._meta.fields):
        qs = qs.filter(driver_id=driver_id)
    if party_id and any(f.name == "party" for f in qs.model._meta.fields):
        qs = qs.filter(party_id=party_id)
    if status and any(f.name == "status" for f in qs.model._meta.fields):
        qs = qs.filter(status=status)
    return qs, start, end


def _export_if_requested(request, qs, filename, columns):
    fmt = (request.GET.get("export") or "").lower()
    if fmt not in ("csv", "pdf", "xls", "xlsx", "excel"):
        return None
    rows = []
    for obj in qs[:5000]:
        row = []
        for col in columns:
            val = obj
            for part in col[0].split("."):
                val = getattr(val, part, "") if val is not None else ""
                if callable(val):
                    try:
                        val = val()
                    except TypeError:
                        pass
            if hasattr(val, "strftime"):
                val = val.strftime("%d-%m-%Y")
            row.append(val)
        rows.append(row)
    return export_rows(request, filename, [c[1] for c in columns], rows)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@session_required
def truck_dashboard(request):
    company_id = _company(request)
    ensure_expense_categories(company_id)
    start = parse_date(request.GET.get("start_date"))
    end = parse_date(request.GET.get("end_date"))
    data = dashboard_data(
        company_id,
        start=start,
        end=end,
        truck_id=request.GET.get("truck") or None,
        driver_id=request.GET.get("driver") or None,
        party_id=request.GET.get("party") or None,
    )
    today = timezone.localdate()
    labels = []
    for i in range(5, -1, -1):
        y, m = today.year, today.month - i
        while m <= 0:
            m += 12
            y -= 1
        labels.append(date(y, m, 1).strftime("%b %Y"))
    data["chart_labels"] = json.dumps(labels)
    data["chart_income"] = json.dumps(data["chart_income"])
    data["chart_expense"] = json.dumps(data["chart_expense"])
    status_labels = dict(Trip.STATUS_CHOICES)
    for row in data.get("status_overview") or []:
        row["label"] = status_labels.get(row.get("status"), row.get("status"))
    return render(request, "truckmaster/dashboard.html", _base_ctx(request, **data, start_date=start, end_date=end))


# ---------------------------------------------------------------------------
# Generic list/form helpers used by most masters
# ---------------------------------------------------------------------------

def _income_parties(company_id):
    return Party.objects.for_company(company_id).filter(party_type="income")


def _party_categories(company_id):
    ensure_expense_categories(company_id)
    return ExpenseCategory.objects.filter(company_id_id=company_id, is_active=True)


def _diesel_bills(company_id):
    # Cash, bank, cheque and UPI purchases were settled at the pump.
    return DieselEntry.objects.for_company(company_id).select_related("pump_party", "truck").annotate(
        paid_amount=Case(
            When(payment_mode="credit", then=Sum(
                "payments__amount", filter=Q(payments__is_deleted=False, payments__company_id_id=company_id),
                default=Decimal("0.00"),
            )),
            default=F("total_amount"),
        ),
    ).annotate(balance=F("total_amount") - F("paid_amount")).order_by("-entry_date", "-pk")


def _expense_bills(company_id):
    """Credit truck expenses with live paid and outstanding totals."""
    paid = PaymentEntry.objects.for_company(company_id).filter(
        expense_id=OuterRef("pk"), is_deleted=False,
    ).values("expense_id").annotate(total=Sum("amount")).values("total")[:1]
    return ExpenseEntry.objects.for_company(company_id).select_related(
        "expense_party", "category", "booking", "truck",
    ).annotate(
        credit_paid_amount=Coalesce(
            Subquery(paid, output_field=DecimalField(max_digits=14, decimal_places=2)),
            Value(Decimal("0.00"), output_field=DecimalField(max_digits=14, decimal_places=2)),
        ),
    ).annotate(
        paid_amount=Case(
            When(payment_mode="credit", then=F("credit_paid_amount")),
            default=F("amount"), output_field=DecimalField(max_digits=14, decimal_places=2),
        ),
    ).annotate(balance=F("amount") - F("paid_amount")).order_by("-expense_date", "-pk")


def _party_type_filter(request):
    value = request.GET.get("party_type", "")
    return value if value in dict(Party.PARTY_TYPES) else ""


def _payment_filters(request, company_id):
    categories = _party_categories(company_id)
    category = categories.filter(code=request.GET.get("expense_category", "")).first()
    party_type = "expense" if category else _party_type_filter(request)
    params = {}
    if party_type:
        params["party_type"] = party_type
    if category:
        params["expense_category"] = category.code
    return {
        "party_types": Party.PARTY_TYPES, "party_type": party_type,
        "expense_categories": categories, "expense_category": category,
        "payment_query": "?" + urlencode(params) if params else "",
    }


def _list_view(request, model, template, title, columns, search_fields, date_field, create_url, extra=None, entity=""):
    company_id = _company(request)
    qs = model.objects.for_company(company_id)
    if model == Party:
        party_type = _party_type_filter(request)
        qs = qs.select_related("expense_category")
        if party_type:
            qs = qs.filter(party_type=party_type)
        extra = {"party_types": Party.PARTY_TYPES, "party_type": party_type}
    elif model == ExpenseEntry:
        qs = _expense_bills(company_id)
    elif model == PaymentEntry:
        extra = _payment_filters(request, company_id)
        party_type, category = extra["party_type"], extra["expense_category"]
        create_url += extra["payment_query"]
        qs = qs.select_related("party__expense_category", "invoice", "diesel", "expense__booking")
        if party_type:
            qs = qs.filter(party__party_type=party_type)
        if category:
            qs = qs.filter(party__expense_category=category)
            if category.code == "diesel":
                qs = qs.filter(diesel__isnull=False)
        if party_type != "income":
            extra["show_expense_bills"] = not (category and category.code == "diesel")
            vendors = Party.objects.for_company(company_id).filter(party_type="expense")
            if category:
                vendors = vendors.filter(expense_category=category)
            expense_bills, _, _ = _filters(
                request,
                _expense_bills(company_id).filter(expense_party__in=vendors, balance__gt=0),
                ["expense_party__name", "category__name", "description", "bill_number", "booking__booking_no"],
                "expense_date",
            )
            extra["expense_page"] = Paginator(expense_bills, 20).get_page(request.GET.get("expense_page"))
        if party_type != "income" and (not category or category.code == "diesel"):
            bills, _, _ = _filters(request, _diesel_bills(company_id),
                                   ["pump_name", "pump_party__name", "bill_number", "truck__registration_no"], "entry_date")
            extra["diesel_page"] = Paginator(bills, 20).get_page(request.GET.get("bill_page"))
            if category and request.GET.get("export"):
                exported = _export_if_requested(request, bills, "diesel_bills", [
                    ("entry_date", "Date"), ("pump_name", "Pump"), ("truck.registration_no", "Truck"),
                    ("bill_number", "Bill No"), ("total_amount", "Total"), ("paid_amount", "Paid"),
                    ("balance", "Outstanding"),
                ])
                if exported:
                    return exported
    qs, start, end = _filters(request, qs, search_fields, date_field)
    exported = _export_if_requested(request, qs, title.lower().replace(" ", "_"), columns)
    if exported:
        return exported
    ctx = _base_ctx(
        request,
        title=title,
        page_obj=_paginate(request, qs),
        columns=columns,
        create_url=create_url,
        entity=entity,
        edit_name=f"tm-{entity}-edit" if entity and entity != "payment" else "",
        detail_name=f"tm-{entity}-detail" if entity else "",
        delete_name=f"tm-{entity}-delete" if entity else "",
        start_date=request.GET.get("start_date", ""),
        end_date=request.GET.get("end_date", ""),
        q=request.GET.get("q", ""),
        status=request.GET.get("status", ""),
        statuses=getattr(model, "STATUS_CHOICES", None),
        has_detail=entity in {"truck", "driver", "booking", "trip", "round", "invoice", "voucher"},
        has_delete=entity in {"truck", "driver", "party", "booking", "trip"},
    )
    if extra:
        ctx.update(extra)
    return render(request, template, ctx)


def _notify_same_day_trips(request, company_id, trip):
    if not trip or not trip.truck_id or not trip.trip_date:
        return
    count = (
        Trip.objects.for_company(company_id)
        .filter(truck_id=trip.truck_id, trip_date=trip.trip_date)
        .exclude(status="cancelled")
        .count()
    )
    if count > 1:
        messages.info(
            request,
            f"Note: {trip.truck.registration_no} now has {count} trips on {trip.trip_date.strftime('%d-%m-%Y')}.",
        )


def _assign_common(obj, request, company_id):
    obj.company_id_id = company_id
    obj.created_by = actor(request)
    if "is_deleted" in [f.name for f in obj._meta.fields]:
        obj.is_deleted = False


# ---------------------------------------------------------------------------
# Truck
# ---------------------------------------------------------------------------

@session_required
def truck_list(request):
    columns = [
        ("registration_no", "Reg. No"),
        ("name_model", "Model"),
        ("vehicle_type", "Type"),
        ("capacity_ton", "Capacity"),
        ("ownership_type", "Ownership"),
        ("status", "Status"),
        ("assigned_driver.name", "Driver"),
        ("odometer", "Odometer"),
        ("insurance_expiry", "Insurance Exp."),
    ]
    return _list_view(
        request,
        Truck,
        "truckmaster/crud_list.html",
        "Truck Master",
        columns,
        ["registration_no", "name_model", "vehicle_type", "chassis_no"],
        None,
        reverse("tm-truck-form"),
        entity="truck",
    )


@session_required
def truck_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(Truck.objects.for_company(company_id), pk=pk) if pk else Truck(company_id_id=company_id)
    if request.method == "POST":
        obj.registration_no = (request.POST.get("registration_no") or "").strip().upper()
        obj.name_model = request.POST.get("name_model")
        obj.vehicle_type = request.POST.get("vehicle_type")
        obj.category = request.POST.get("category")
        obj.capacity_ton = _dec(request.POST.get("capacity_ton"))
        obj.axles = _int(request.POST.get("axles"))
        obj.chassis_no = request.POST.get("chassis_no")
        obj.engine_no = request.POST.get("engine_no")
        obj.fuel_type = request.POST.get("fuel_type") or "diesel"
        obj.purchase_date = parse_date(request.POST.get("purchase_date"))
        obj.purchase_price = _dec(request.POST.get("purchase_price"))
        obj.ownership_type = request.POST.get("ownership_type") or "owned"
        obj.insurance_provider = request.POST.get("insurance_provider")
        obj.insurance_policy_no = request.POST.get("insurance_policy_no")
        obj.insurance_expiry = parse_date(request.POST.get("insurance_expiry"))
        obj.fitness_expiry = parse_date(request.POST.get("fitness_expiry"))
        obj.puc_expiry = parse_date(request.POST.get("puc_expiry"))
        obj.permit_expiry = parse_date(request.POST.get("permit_expiry"))
        obj.rc_number = request.POST.get("rc_number")
        obj.odometer = _int(request.POST.get("odometer"))
        driver_id = request.POST.get("assigned_driver")
        obj.assigned_driver_id = driver_id or None
        obj.status = request.POST.get("status") or "available"
        obj.notes = request.POST.get("notes")
        if request.FILES.get("rc_attachment"):
            obj.rc_attachment = request.FILES["rc_attachment"]
        _assign_common(obj, request, company_id)
        try:
            obj.save()
            messages.success(request, "Truck saved.")
            return redirect("tm-truck-list")
        except IntegrityError:
            messages.error(request, "A truck with this registration number already exists.")
    return render(
        request,
        "truckmaster/truck_form.html",
        _base_ctx(request, obj=obj, drivers=Driver.objects.for_company(company_id)),
    )


@session_required
def truck_detail(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Truck.objects.for_company(company_id), pk=pk)
    trips = Trip.objects.for_company(company_id).filter(truck=obj)
    income = IncomeEntry.objects.for_company(company_id).filter(truck=obj)
    expenses = ExpenseEntry.objects.for_company(company_id).filter(truck=obj)
    diesel = DieselEntry.objects.for_company(company_id).filter(truck=obj)
    maint = MaintenanceEntry.objects.for_company(company_id).filter(truck=obj)
    docs = TruckDocument.objects.for_company(company_id).filter(truck=obj)
    return render(
        request,
        "truckmaster/truck_detail.html",
        _base_ctx(
            request,
            obj=obj,
            trips=trips[:50],
            income=income[:50],
            expenses=expenses[:50],
            diesel=diesel[:50],
            maint=maint[:50],
            docs=docs,
            income_total=d2(income.aggregate(t=Sum("amount"))["t"]),
            expense_total=d2(expenses.aggregate(t=Sum("amount"))["t"]) + d2(diesel.aggregate(t=Sum("total_amount"))["t"]),
        ),
    )


@session_required
@require_POST
def truck_delete(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Truck.objects.for_company(company_id), pk=pk)
    ok, reason = can_delete_truck(obj)
    if not ok:
        messages.error(request, reason)
        return redirect("tm-truck-list")
    obj.soft_delete()
    messages.success(request, "Truck deleted.")
    return redirect("tm-truck-list")


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

@session_required
def driver_list(request):
    columns = [
        ("name", "Name"),
        ("mobile", "Mobile"),
        ("license_no", "License No"),
        ("license_expiry", "License Expiry"),
        ("salary_type", "Salary Type"),
        ("assigned_truck.registration_no", "Truck"),
        ("status", "Status"),
    ]
    return _list_view(
        request,
        Driver,
        "truckmaster/crud_list.html",
        "Driver Master",
        columns,
        ["name", "mobile", "license_no"],
        None,
        reverse("tm-driver-form"),
        entity="driver",
    )


@session_required
def driver_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(Driver.objects.for_company(company_id), pk=pk) if pk else Driver(company_id_id=company_id)
    if request.method == "POST":
        obj.name = (request.POST.get("name") or "").strip()
        obj.mobile = request.POST.get("mobile")
        obj.alternate_mobile = request.POST.get("alternate_mobile")
        obj.address = request.POST.get("address")
        obj.date_of_birth = parse_date(request.POST.get("date_of_birth"))
        obj.joining_date = parse_date(request.POST.get("joining_date"))
        obj.license_no = (request.POST.get("license_no") or "").strip()
        obj.license_type = request.POST.get("license_type")
        obj.license_expiry = parse_date(request.POST.get("license_expiry"))
        obj.aadhaar_no = request.POST.get("aadhaar_no")
        obj.pan_no = request.POST.get("pan_no")
        obj.salary_type = request.POST.get("salary_type") or "monthly"
        obj.basic_salary = _dec(request.POST.get("basic_salary"))
        obj.allowances = _dec(request.POST.get("allowances"))
        obj.assigned_truck_id = request.POST.get("assigned_truck") or None
        obj.emergency_contact = request.POST.get("emergency_contact")
        obj.status = request.POST.get("status") or "active"
        if request.FILES.get("document"):
            obj.document = request.FILES["document"]
        _assign_common(obj, request, company_id)
        try:
            obj.save()
            messages.success(request, "Driver saved.")
            return redirect("tm-driver-list")
        except IntegrityError:
            messages.error(request, "A driver with this license number already exists.")
    return render(
        request,
        "truckmaster/driver_form.html",
        _base_ctx(request, obj=obj, trucks=Truck.objects.for_company(company_id)),
    )


@session_required
def driver_detail(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Driver.objects.for_company(company_id), pk=pk)
    if request.method == "POST" and request.POST.get("attendance_date"):
        try:
            DriverAttendance.objects.create(
                company_id_id=company_id,
                driver=obj,
                attendance_date=parse_date(request.POST.get("attendance_date"), timezone.localdate()),
                status=request.POST.get("attendance_status") or "present",
                remarks=request.POST.get("attendance_remarks"),
                created_by=actor(request),
            )
            messages.success(request, "Attendance saved.")
        except IntegrityError:
            messages.error(request, "Attendance already exists for that date.")
        return redirect("tm-driver-detail", pk=obj.id)
    return render(
        request,
        "truckmaster/driver_detail.html",
        _base_ctx(
            request,
            obj=obj,
            trips=Trip.objects.for_company(company_id).filter(driver=obj)[:50],
            salaries=DriverSalary.objects.for_company(company_id).filter(driver=obj)[:24],
            advances=DriverAdvance.objects.for_company(company_id).filter(driver=obj)[:50],
            attendance=DriverAttendance.objects.for_company(company_id).filter(driver=obj)[:40],
            pending_salary=d2(
                DriverSalary.objects.for_company(company_id).filter(driver=obj).aggregate(t=Sum("pending_salary"))["t"]
            ),
        ),
    )


@session_required
@require_POST
def driver_delete(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Driver.objects.for_company(company_id), pk=pk)
    ok, reason = can_delete_driver(obj)
    if not ok:
        messages.error(request, reason)
        return redirect("tm-driver-list")
    obj.soft_delete()
    messages.success(request, "Driver deleted.")
    return redirect("tm-driver-list")


# ---------------------------------------------------------------------------
# Party
# ---------------------------------------------------------------------------

@session_required
def party_list(request):
    if request.GET.get("import_contracts") == "1":
        company_id = _company(request)
        created = 0
        for contract in T_Contract.objects.filter(company_id_id=company_id):
            _, was = Party.objects.get_or_create(
                company_id_id=company_id,
                name=contract.company_name,
                defaults={
                    "gstin": contract.gst_number,
                    "contact_number": contract.c_number,
                    "address": contract.billing_address,
                    "city": contract.billing_city,
                    "state": contract.billing_state,
                    "contract": contract,
                    "party_type": "income",
                    "is_deleted": False,
                },
            )
            created += 1 if was else 0
        messages.success(request, f"Imported {created} parties from existing contracts.")
        return redirect("tm-party-list")
    columns = [
        ("name", "Party Name"),
        ("get_party_type_display", "Party Type"),
        ("expense_category.name", "Expense Category"),
        ("contact_number", "Contact"),
        ("gstin", "GSTIN"),
        ("city", "City"),
    ]
    return _list_view(
        request,
        Party,
        "truckmaster/party_list.html",
        "Party / Customer Management",
        columns,
        ["name", "gstin", "contact_number"],
        None,
        reverse("tm-party-form"),
        entity="party",
    )


@session_required
def party_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(Party.objects.for_company(company_id), pk=pk) if pk else Party(company_id_id=company_id)
    categories = _party_categories(company_id)
    original_category = obj.expense_category_id
    if request.method == "POST":
        obj.name = (request.POST.get("name") or "").strip()
        obj.party_type = request.POST.get("party_type", "")
        obj.contact_number = request.POST.get("contact_number")
        obj.gstin = request.POST.get("gstin")
        obj.address = request.POST.get("address")
        obj.city = request.POST.get("city")
        obj.state = request.POST.get("state")
        obj.notes = request.POST.get("notes")
        obj.expense_category = None
        if obj.party_type == "expense":
            obj.expense_category = categories.filter(pk=_int(request.POST.get("expense_category"))).first()
        error = None
        if obj.party_type not in dict(Party.PARTY_TYPES):
            error = "Select Income or Expense for this party."
        elif obj.party_type == "expense" and not obj.expense_category_id:
            error = "Select an expense category."
        elif pk and original_category != obj.expense_category_id and obj.diesel_bills.filter(is_deleted=False).exists():
            error = "This party has diesel bills. Keep its Diesel category."
        if error:
            messages.error(request, error)
            return render(request, "truckmaster/party_form.html", _base_ctx(request, obj=obj, categories=categories))
        _assign_common(obj, request, company_id)
        try:
            obj.save()
            messages.success(request, "Party saved.")
            return redirect("tm-party-list")
        except IntegrityError:
            messages.error(request, "Party with this name already exists.")
    return render(
        request,
        "truckmaster/party_form.html",
        _base_ctx(request, obj=obj, categories=categories),
    )


@session_required
@require_POST
def party_delete(request, pk):
    obj = get_object_or_404(Party.objects.for_company(_company(request)), pk=pk)
    if Booking.objects.filter(party=obj, is_deleted=False).exists():
        messages.error(request, "Party has bookings and cannot be deleted.")
        return redirect("tm-party-list")
    if obj.diesel_bills.filter(is_deleted=False).exists():
        messages.error(request, "This party has diesel bills and cannot be deleted.")
        return redirect("tm-party-list")
    obj.soft_delete()
    messages.success(request, "Party deleted.")
    return redirect("tm-party-list")


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------

@session_required
def booking_list(request):
    columns = [
        ("booking_no", "Booking No"),
        ("invoice_number", "Invoice No"),
        ("booking_date", "Date"),
        ("party.name", "Party"),
        ("source_location", "From"),
        ("destination", "To"),
        ("truck.registration_no", "Truck"),
        ("total_freight", "Freight"),
        ("get_status_display", "Status"),
    ]
    return _list_view(
        request,
        Booking,
        "truckmaster/crud_list.html",
        "Truck Booking",
        columns,
        ["booking_no", "invoice_number", "source_location", "destination", "party__name"],
        "booking_date",
        reverse("tm-booking-form"),
        entity="booking",
    )


class ExpenseEntryForm(forms.ModelForm):
    """Shared truck expense form used both inline in bookings and on the standalone expense page."""

    custom_category = forms.CharField(required=False, max_length=80, label="Expense name")
    amount = forms.DecimalField(min_value=Decimal("0.01"), max_digits=14, decimal_places=2)
    expense_date = forms.DateField(
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    class Meta:
        model = ExpenseEntry
        fields = (
            "expense_date", "category", "custom_category", "amount",
            "description", "expense_party", "bill_number",
            "payment_mode", "attachment", "remarks",
        )
        labels = {
            "expense_date": "Date",
            "expense_party": "Expense Party",
            "bill_number": "Bill No",
            "payment_mode": "Payment Mode",
        }
        widgets = {"remarks": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, company_id, for_booking=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.for_booking = for_booking
        if not self.instance.pk:
            self.initial.update(amount=None, payment_mode="")
        self.fields["expense_date"].required = not for_booking
        self.fields["payment_mode"].required = for_booking
        self.fields["payment_mode"].choices = [("", "Select"), *ExpenseEntry.PAYMENT_MODES]
        self.fields["category"].queryset = ExpenseCategory.objects.filter(company_id_id=company_id, is_active=True).exclude(code="diesel")
        self.fields["category"].empty_label = "Select"
        vendors = Party.objects.for_company(company_id).filter(party_type="expense").exclude(expense_category__code="diesel")
        self.fields["expense_party"].queryset = vendors
        self.fields["expense_party"].empty_label = "Select expense party"
        self.keep_vendor = bool(self.instance.vendor_name) and not vendors.filter(pk=self.instance.expense_party_id).exists()
        if self.keep_vendor:
            self.fields["expense_party"].empty_label = "Keep existing vendor"
            self.fields["expense_party"].help_text = f"Recorded vendor: {self.instance.vendor_name}"
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field.widget, forms.Select) else "form-control"

    def clean_payment_mode(self):
        return self.cleaned_data.get("payment_mode") or "cash"

    def clean(self):
        data = super().clean()
        category = data.get("category")
        if data.get("payment_mode") == "credit" and not data.get("expense_party"):
            self.add_error("expense_party", "Select the expense party for a credit expense.")
        if category and category.code == "other" and (data.get("custom_category") or "").casefold() == "diesel":
            self.add_error("custom_category", "Use Diesel Management to record a diesel bill.")
        if category and category.code == "other" and not (data.get("custom_category") or "").strip():
            self.add_error("custom_category", "Enter a category name.")
        return data

    def save_entry(self, request, company_id, booking=None):
        entry = self.save(commit=False)
        if entry.expense_party_id:
            entry.vendor_name = entry.expense_party.name
        elif "expense_party" in self.changed_data and not self.keep_vendor:
            entry.vendor_name = None
        if entry.category.code == "other":
            name = " ".join(self.cleaned_data["custom_category"].split())
            categories = ExpenseCategory.objects.filter(company_id_id=company_id, is_active=True).exclude(code="diesel")
            category = categories.filter(name__iexact=name).first()
            if category is None:
                category, _ = categories.get_or_create(
                    code="custom_" + money_hash(name.casefold())[:32],
                    defaults={"company_id_id": company_id, "name": name, "is_system": False},
                )
            entry.category = category
        if booking is not None:
            entry.booking = booking
            entry.truck_id = booking.truck_id
            entry.driver_id = booking.driver_id
            entry.expense_date = entry.expense_date or booking.booking_date
        entry.payment_mode = entry.payment_mode or "cash"
        entry.duplicate_hash = money_hash(
            company_id, entry.truck_id, entry.expense_date,
            entry.category_id, entry.amount, entry.bill_number,
        )
        _assign_common(entry, request, company_id)
        entry.save()
        return entry


BookingExpenses = forms.formset_factory(ExpenseEntryForm, extra=0)
StandaloneExpenses = forms.formset_factory(ExpenseEntryForm, extra=1)


@session_required
def booking_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(Booking.objects.for_company(company_id), pk=pk) if pk else Booking(company_id_id=company_id)
    ensure_expense_categories(company_id)
    submitted = request.method == "POST" and any(key.startswith("expenses-") for key in request.POST)
    expenses = BookingExpenses(
        request.POST if submitted else None, request.FILES if submitted else None,
        prefix="expenses", form_kwargs={"company_id": company_id, "for_booking": True},
    )
    categories = list(ExpenseCategory.objects.filter(company_id_id=company_id, is_active=True).exclude(code="diesel"))
    other_id = next((c.pk for c in categories if c.code == "other"), None)
    if request.method == "POST":
        obj.booking_date = parse_date(request.POST.get("booking_date"), timezone.localdate())
        obj.invoice_number = (request.POST.get("invoice_number") or "").strip()
        obj.party = get_object_or_404(_income_parties(company_id), pk=_int(request.POST.get("party")))
        obj.contact_number = request.POST.get("contact_number")
        obj.source_location = request.POST.get("source_location")
        obj.destination = request.POST.get("destination")
        obj.district = request.POST.get("district", "").strip()
        obj.taluka = request.POST.get("taluka", "").strip()
        obj.material_description = request.POST.get("material_description")
        obj.total_weight = _dec(request.POST.get("total_weight"))
        obj.weight_unit = request.POST.get("weight_unit") or "MT"
        obj.freight_rate = _dec(request.POST.get("freight_rate"))
        obj.rate_type = request.POST.get("rate_type") or "fixed"
        km = _int(request.POST.get("km"))
        obj.total_freight = calculate_freight(obj.rate_type, obj.freight_rate, obj.total_weight, km)
        obj.advance_amount = _dec(request.POST.get("advance_amount"))
        obj.balance_amount = d2(obj.total_freight - obj.advance_amount)
        obj.payment_mode = request.POST.get("payment_mode") or "cash"
        obj.truck_id = _int(request.POST.get("truck")) or None
        obj.driver_id = _int(request.POST.get("driver")) or None
        obj.remarks = request.POST.get("remarks")
        if request.FILES.get("attachment"):
            obj.attachment = request.FILES["attachment"]
        if not obj.booking_no:
            obj.booking_no = next_number(Booking, company_id, "booking_no", "BK")
        posted_status = request.POST.get("status")
        if pk and posted_status in ("confirmed", "cancelled"):
            obj.status = posted_status
        elif not obj.status or obj.status != "cancelled":
            obj.status = "confirmed"
        _assign_common(obj, request, company_id)
        valid = not submitted or expenses.is_valid()
        rows = [form for form in expenses if form.has_changed()]
        if rows:
            for field, model in (("truck", Truck), ("driver", Driver)):
                selected = getattr(obj, field + "_id")
                if selected and not model.objects.for_company(company_id).filter(pk=selected).exists():
                    messages.error(request, f"Select a valid booking {field}.")
                    valid = False
        if len(obj.invoice_number) > 60:
            messages.error(request, "Invoice number must be 60 characters or fewer.")
            valid = False
        if len(obj.district) > 100 or len(obj.taluka) > 100:
            messages.error(request, "District and taluka must each be 100 characters or fewer.")
            valid = False
        try:
            if valid:
                with transaction.atomic():
                    obj.save()
                    for row in rows:
                        row.save_entry(request, company_id, booking=obj)
                created_trip = None
                trip_warning = False
                if obj.truck_id and obj.status != "cancelled" and not obj.trips.filter(is_deleted=False).exists():
                    try:
                        created_trip = create_trip_from_booking(obj, actor(request))
                    except ValueError as exc:
                        trip_warning = True
                        messages.warning(request, f"Booking {obj.booking_no} saved, but trip was not created: {exc}")
                if created_trip:
                    messages.success(request, f"Booking {obj.booking_no} saved and Trip {created_trip.trip_no} created.")
                    _notify_same_day_trips(request, company_id, created_trip)
                elif not trip_warning:
                    messages.success(request, f"Booking {obj.booking_no} saved. Freight {obj.total_freight}.")
                return redirect("tm-booking-detail", pk=obj.id)
        except IntegrityError:
            obj.pk = pk
            messages.error(request, "Nothing was saved. Check for a duplicate booking or expense.")
    return render(request, "truckmaster/booking_form.html", _base_ctx(
        request, obj=obj, expenses=expenses, categories=categories, other_id=other_id,
        tm_parties=_income_parties(company_id),
        booking_expenses=_expense_bills(company_id).filter(booking=obj) if obj.pk else [],
    ))


@session_required
def booking_detail(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Booking.objects.for_company(company_id), pk=pk)
    return render(
        request,
        "truckmaster/booking_detail.html",
        _base_ctx(
            request, obj=obj, trips=obj.trips.filter(is_deleted=False),
            booking_expenses=_expense_bills(company_id).filter(booking=obj),
        ),
    )


@session_required
@require_POST
def booking_action(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Booking.objects.for_company(company_id), pk=pk)
    action = request.POST.get("action")
    try:
        if action == "create_trip":
            existing_trip = obj.trips.filter(is_deleted=False).first()
            if existing_trip:
                return redirect("tm-trip-detail", pk=existing_trip.id)
            truck_id = _int(request.POST.get("truck"))
            driver_id = _int(request.POST.get("driver"))
            if truck_id:
                obj.truck_id = truck_id
            if driver_id:
                obj.driver_id = driver_id
            if truck_id or driver_id:
                obj.save(update_fields=["truck", "driver", "updated_at"])
            trip = create_trip_from_booking(obj, actor(request))
            messages.success(request, f"Trip {trip.trip_no} created.")
            _notify_same_day_trips(request, company_id, trip)
            return redirect("tm-trip-detail", pk=trip.id)
        elif action == "cancel":
            obj.status = "cancelled"
            obj.save(update_fields=["status", "updated_at"])
            messages.success(request, "Booking cancelled.")
        else:
            messages.error(request, "Unknown action.")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("tm-booking-detail", pk=obj.id)


@session_required
@require_POST
def booking_delete(request, pk):
    obj = get_object_or_404(Booking.objects.for_company(_company(request)), pk=pk)
    if obj.trips.filter(is_deleted=False).exists():
        messages.error(request, "Booking has trips. Cancel instead of deleting.")
        return redirect("tm-booking-list")
    obj.soft_delete()
    messages.success(request, "Booking deleted.")
    return redirect("tm-booking-list")


# ---------------------------------------------------------------------------
# Trip
# ---------------------------------------------------------------------------

@session_required
def trip_list(request):
    columns = [
        ("trip_no", "Challan No."),
        ("trip_date", "Date"),
        ("truck.registration_no", "Truck"),
        ("driver.name", "Driver"),
        ("start_location", "From"),
        ("destination", "To"),
        ("freight_amount", "Freight"),
        ("status", "Status"),
    ]
    return _list_view(
        request,
        Trip,
        "truckmaster/crud_list.html",
        "Trip Management",
        columns,
        ["trip_no", "start_location", "destination", "truck__registration_no"],
        "trip_date",
        reverse("tm-trip-form"),
        entity="trip",
    )


@session_required
def trip_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(Trip.objects.for_company(company_id), pk=pk) if pk else Trip(company_id_id=company_id)
    if request.method == "POST":
        obj.trip_date = parse_date(request.POST.get("trip_date"), timezone.localdate())
        obj.booking_id = request.POST.get("booking") or None
        obj.direction = request.POST.get("direction") or "single"
        obj.sequence = _int(request.POST.get("sequence"), 1)
        obj.truck_id = request.POST.get("truck")
        obj.driver_id = request.POST.get("driver") or None
        obj.start_location = request.POST.get("start_location")
        obj.destination = request.POST.get("destination")
        obj.actual_start = _parse_dt(request.POST.get("actual_start"))
        obj.actual_delivery = _parse_dt(request.POST.get("actual_delivery"))
        obj.start_odometer = _int(request.POST.get("start_odometer"))
        obj.end_odometer = _int(request.POST.get("end_odometer"))
        obj.material_name = request.POST.get("material_name")
        obj.loaded_weight = _dec(request.POST.get("loaded_weight"))
        obj.unloaded_weight = _dec(request.POST.get("unloaded_weight"))
        obj.freight_amount = _dec(request.POST.get("freight_amount"))
        obj.advance_received = _dec(request.POST.get("advance_received"))
        obj.payment_received = _dec(request.POST.get("payment_received"))
        obj.is_empty_return = request.POST.get("is_empty_return") == "on"
        obj.notes = request.POST.get("notes")
        obj.status = request.POST.get("status") or obj.status or "created"
        challan_no = (request.POST.get("trip_no") or "").strip()
        obj.trip_no = challan_no
        if not challan_no:
            messages.error(request, "Challan No. is required.")
        else:
            _assign_common(obj, request, company_id)
            try:
                with transaction.atomic():
                    obj.save()
                recompute_trip_km(obj)
                upsert_income_from_trip(obj, actor(request))
                if obj.round_trip_id:
                    recompute_round_trip(obj.round_trip)
                messages.success(request, f"Trip {obj.trip_no} saved.")
                _notify_same_day_trips(request, company_id, obj)
                return redirect("tm-trip-detail", pk=obj.id)
            except IntegrityError:
                obj.pk = pk
                messages.error(request, "A trip with this Challan No. already exists.")
    return render(
        request,
        "truckmaster/trip_form.html",
        _base_ctx(
            request,
            obj=obj,
            bookings=Booking.objects.for_company(company_id).exclude(status="cancelled"),
        ),
    )


@session_required
def trip_detail(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Trip.objects.for_company(company_id), pk=pk)
    breakdown = trip_expense_breakdown(company_id, obj.id)
    return render(
        request,
        "truckmaster/trip_detail.html",
        _base_ctx(
            request,
            obj=obj,
            breakdown=breakdown,
            profit=d2(obj.freight_amount) - d2(breakdown["total"]),
            legs=obj.legs.filter(is_deleted=False),
            loadings=obj.loadings.filter(is_deleted=False),
            unloadings=obj.unloadings.filter(is_deleted=False),
            diesel=DieselEntry.objects.for_company(company_id).filter(trip=obj),
            expenses=ExpenseEntry.objects.for_company(company_id).filter(trip=obj),
            tolls=TollEntry.objects.for_company(company_id).filter(trip=obj),
        ),
    )


@session_required
@require_POST
def trip_action(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Trip.objects.for_company(company_id), pk=pk)
    action = request.POST.get("action")
    if action == "loading":
        obj.status = "loading"
    elif action == "transit":
        obj.status = "in_transit"
        obj.actual_start = timezone.now()
    elif action == "deliver":
        obj.status = "delivered"
        obj.actual_delivery = timezone.now()
    elif action == "complete":
        obj.status = "completed"
        recompute_trip_km(obj)
        upsert_income_from_trip(obj, actor(request))
        if obj.truck_id:
            has_other_active_truck_trip = (
                Trip.objects.for_company(company_id)
                .filter(truck_id=obj.truck_id)
                .exclude(id=obj.id)
                .exclude(status__in=["completed", "cancelled", "delivered"])
                .exists()
            )
            obj.truck.status = "on_trip" if has_other_active_truck_trip else "available"
            if obj.end_odometer:
                obj.truck.odometer = obj.end_odometer
            obj.truck.save()
        if obj.driver_id:
            has_other_active_driver_trip = (
                Trip.objects.for_company(company_id)
                .filter(driver_id=obj.driver_id)
                .exclude(id=obj.id)
                .exclude(status__in=["completed", "cancelled", "delivered"])
                .exists()
            )
            obj.driver.status = "on_trip" if has_other_active_driver_trip else "active"
            obj.driver.save(update_fields=["status"])
        if obj.round_trip_id:
            recompute_round_trip(obj.round_trip)
        messages.success(request, "Trip completed.")
    obj.save()
    return redirect("tm-trip-detail", pk=obj.id)


@session_required
@require_POST
def trip_leg_add(request, pk):
    company_id = _company(request)
    trip = get_object_or_404(Trip.objects.for_company(company_id), pk=pk)
    seq = trip.legs.filter(is_deleted=False).count() + 1
    TripLeg.objects.create(
        company_id_id=company_id,
        trip=trip,
        sequence=seq,
        from_location=request.POST.get("from_location"),
        to_location=request.POST.get("to_location"),
        loading_point=request.POST.get("loading_point"),
        unloading_point=request.POST.get("unloading_point"),
        distance_km=_int(request.POST.get("distance_km")),
        weight=_dec(request.POST.get("weight")),
        freight=_dec(request.POST.get("freight")),
        created_by=actor(request),
    )
    messages.success(request, "Trip leg added.")
    return redirect("tm-trip-detail", pk=pk)


@session_required
@require_POST
def trip_delete(request, pk):
    obj = get_object_or_404(Trip.objects.for_company(_company(request)), pk=pk)
    if obj.status == "completed":
        messages.error(request, "Completed trips cannot be deleted.")
        return redirect("tm-trip-list")
    obj.soft_delete()
    messages.success(request, "Trip deleted.")
    return redirect("tm-trip-list")


# ---------------------------------------------------------------------------
# Diesel / expenses / toll
# ---------------------------------------------------------------------------

@session_required
def diesel_list(request):
    columns = [
        ("entry_date", "Date"),
        ("truck.registration_no", "Truck"),
        ("driver.name", "Driver"),
        ("pump_name", "Pump"),
        ("litres", "Litres"),
        ("rate_per_litre", "Rate"),
        ("total_amount", "Amount"),
        ("odometer", "Odometer"),
    ]
    return _list_view(request, DieselEntry, "truckmaster/crud_list.html", "Diesel Management", columns, ["pump_name", "bill_number", "truck__registration_no"], "entry_date", reverse("tm-diesel-form"), entity="diesel")


@session_required
def diesel_form(request, pk=None):
    company_id = _company(request)
    pumps = Party.objects.for_company(company_id).filter(
        party_type="expense", expense_category__code="diesel",
        expense_category__company_id_id=company_id, expense_category__is_active=True,
    )
    obj = get_object_or_404(DieselEntry.objects.for_company(company_id), pk=pk) if pk else DieselEntry(company_id_id=company_id)
    if request.method == "POST":
        obj.entry_date = parse_date(request.POST.get("entry_date"), timezone.localdate())
        obj.truck = get_object_or_404(Truck.objects.for_company(company_id), pk=_int(request.POST.get("truck")))
        obj.driver_id = _int(request.POST.get("driver")) or None
        obj.trip_id = _int(request.POST.get("trip")) or None
        obj.pump_party = get_object_or_404(pumps, pk=_int(request.POST.get("pump_party")))
        obj.pump_name = obj.pump_party.name
        obj.location = request.POST.get("location")
        obj.fuel_type = request.POST.get("fuel_type") or "diesel"
        obj.litres = _dec(request.POST.get("litres"))
        obj.rate_per_litre = _dec(request.POST.get("rate_per_litre"))
        obj.odometer = _int(request.POST.get("odometer"))
        obj.payment_mode = request.POST.get("payment_mode", "")
        obj.bill_number = request.POST.get("bill_number")
        if request.FILES.get("bill_attachment"):
            obj.bill_attachment = request.FILES["bill_attachment"]
        obj.duplicate_hash = money_hash(company_id, obj.truck_id, obj.entry_date, obj.bill_number or obj.litres, obj.pump_name, obj.odometer)
        _assign_common(obj, request, company_id)
        try:
            with transaction.atomic():
                if obj.payment_mode not in dict(DieselEntry.PAYMENT_MODES):
                    raise ValueError("Choose a payment mode. Select Credit for an unpaid bill.")
                if not obj.litres.is_finite() or not obj.rate_per_litre.is_finite() or obj.litres <= 0 or obj.rate_per_litre <= 0:
                    raise ValueError("Litres and rate must be positive.")
                if pk:
                    locked = DieselEntry.objects.for_company(company_id).select_for_update().get(pk=pk)
                    paid = locked.payments.filter(is_deleted=False).aggregate(total=Sum("amount"))["total"]
                    if paid and (locked.pump_party_id != obj.pump_party_id or obj.payment_mode != "credit"
                                 or d2(obj.litres * obj.rate_per_litre) < paid):
                        raise ValueError("This bill has payments. Keep the pump and Credit mode, and check the total.")
                obj.save()
                recompute_diesel(obj)
            messages.success(request, f"Diesel entry saved. Total {obj.total_amount}.")
            return redirect("tm-diesel-list")
        except ValueError as exc:
            messages.error(request, str(exc))
        except IntegrityError:
            messages.error(request, "Duplicate diesel transaction detected.")
    return render(request, "truckmaster/diesel_form.html", _base_ctx(
        request, obj=obj, trips=Trip.objects.for_company(company_id).select_related("truck"), pumps=pumps,
    ))


@session_required
def expense_list(request):
    ensure_expense_categories(_company(request))
    columns = [
        ("expense_date", "Date"),
        ("truck.registration_no", "Truck"),
        ("category.name", "Category"),
        ("amount", "Amount"),
        ("payment_mode", "Payment Mode"),
        ("paid_amount", "Paid"),
        ("balance", "Outstanding"),
        ("trip.trip_no", "Trip"),
        ("vendor_name", "Expense Party"),
        ("bill_number", "Bill No"),
    ]
    return _list_view(request, ExpenseEntry, "truckmaster/crud_list.html", "Truck Expenses", columns, ["description", "vendor_name", "bill_number"], "expense_date", reverse("tm-expense-form"), entity="expense")


@session_required
def expense_form(request, pk=None):
    company_id = _company(request)
    ensure_expense_categories(company_id)
    is_edit = pk is not None
    obj = get_object_or_404(ExpenseEntry.objects.for_company(company_id), pk=pk) if is_edit else ExpenseEntry(company_id_id=company_id)
    categories = list(ExpenseCategory.objects.filter(company_id_id=company_id, is_active=True).exclude(code="diesel"))
    other_id = next((c.pk for c in categories if c.code == "other"), None)

    if is_edit:
        form = ExpenseEntryForm(
            request.POST or None, request.FILES or None,
            instance=obj, company_id=company_id, for_booking=False,
        )
        if request.method == "POST" and form.is_valid():
            try:
                form.save_entry(request, company_id)
                messages.success(request, "Expense saved.")
                return redirect("tm-expense-list")
            except IntegrityError:
                messages.error(request, "Duplicate expense entry detected.")
        return render(
            request,
            "truckmaster/expense_form.html",
            _base_ctx(
                request,
                obj=obj,
                is_edit=True,
                edit_form=form,
                categories=categories,
                other_id=other_id,
            ),
        )

    expenses = StandaloneExpenses(
        request.POST or None, request.FILES or None,
        prefix="expenses", form_kwargs={"company_id": company_id, "for_booking": False},
    )
    if request.method == "POST":
        valid = expenses.is_valid()
        rows = [row for row in expenses if row.has_changed()]
        if valid and not rows:
            messages.error(request, "Add at least one expense.")
            valid = False
        if valid:
            try:
                with transaction.atomic():
                    for row in rows:
                        row.save_entry(request, company_id)
                messages.success(request, f"{len(rows)} expenses saved." if len(rows) > 1 else "Expense saved.")
                return redirect("tm-expense-list")
            except IntegrityError:
                messages.error(request, "Duplicate expense entry detected.")
    return render(
        request,
        "truckmaster/expense_form.html",
        _base_ctx(
            request,
            obj=obj,
            is_edit=False,
            expenses=expenses,
            categories=categories,
            other_id=other_id,
        ),
    )


@session_required
def toll_list(request):
    if request.method == "POST" and request.FILES.get("statement"):
        created, skipped, errors = import_fastag_csv(
            _company(request), actor(request), request.FILES["statement"], request.POST.get("truck") or None
        )
        messages.success(request, f"Imported {created} FASTag rows. Skipped duplicates: {skipped}.")
        for err in errors[:5]:
            messages.error(request, err)
        return redirect("tm-toll-list")
    columns = [
        ("entry_datetime", "Date / Time"),
        ("truck.registration_no", "Truck"),
        ("plaza_name", "Plaza"),
        ("amount", "Amount"),
        ("fastag_txn_id", "Txn ID"),
        ("trip.trip_no", "Trip"),
    ]
    return _list_view(request, TollEntry, "truckmaster/toll_list.html", "Toll & FASTag", columns, ["plaza_name", "fastag_txn_id"], None, reverse("tm-toll-form"), entity="toll")


@session_required
def toll_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(TollEntry.objects.for_company(company_id), pk=pk) if pk else TollEntry(company_id_id=company_id)
    if request.method == "POST":
        obj.truck_id = request.POST.get("truck")
        obj.trip_id = request.POST.get("trip") or None
        obj.plaza_name = request.POST.get("plaza_name")
        dt = request.POST.get("entry_datetime")
        obj.entry_datetime = timezone.make_aware(datetime.fromisoformat(dt)) if dt else timezone.now()
        obj.location = request.POST.get("location")
        obj.amount = _dec(request.POST.get("amount"))
        obj.fastag_txn_id = request.POST.get("fastag_txn_id") or money_hash(company_id, obj.truck_id, obj.plaza_name, obj.amount, obj.entry_datetime)
        obj.payment_reference = request.POST.get("payment_reference")
        obj.is_fastag = request.POST.get("is_fastag") == "on"
        _assign_common(obj, request, company_id)
        try:
            obj.save()
            messages.success(request, "Toll entry saved.")
            return redirect("tm-toll-list")
        except IntegrityError:
            messages.error(request, "Duplicate FASTag transaction ID.")
    return render(request, "truckmaster/toll_form.html", _base_ctx(request, obj=obj, trips=Trip.objects.for_company(company_id)))


# ---------------------------------------------------------------------------
# Maintenance / salary / documents / loan
# ---------------------------------------------------------------------------

@session_required
def maintenance_list(request):
    columns = [
        ("maintenance_no", "ID"),
        ("entry_date", "Date"),
        ("truck.registration_no", "Truck"),
        ("maintenance_type", "Type"),
        ("garage", "Garage"),
        ("total_amount", "Total"),
        ("next_service_date", "Next Service"),
    ]
    return _list_view(request, MaintenanceEntry, "truckmaster/crud_list.html", "Maintenance & Repairing", columns, ["maintenance_no", "garage", "description"], "entry_date", reverse("tm-maintenance-form"), entity="maintenance")


@session_required
def maintenance_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(MaintenanceEntry.objects.for_company(company_id), pk=pk) if pk else MaintenanceEntry(company_id_id=company_id)
    if request.method == "POST":
        obj.truck_id = request.POST.get("truck")
        obj.entry_date = parse_date(request.POST.get("entry_date"), timezone.localdate())
        obj.odometer = _int(request.POST.get("odometer"))
        obj.maintenance_type = request.POST.get("maintenance_type") or "general"
        obj.description = request.POST.get("description")
        obj.garage = request.POST.get("garage")
        obj.labour_charges = _dec(request.POST.get("labour_charges"))
        obj.spare_parts_cost = _dec(request.POST.get("spare_parts_cost"))
        obj.other_charges = _dec(request.POST.get("other_charges"))
        obj.payment_mode = request.POST.get("payment_mode") or "cash"
        obj.next_service_date = parse_date(request.POST.get("next_service_date"))
        obj.next_service_km = _int(request.POST.get("next_service_km"))
        obj.remarks = request.POST.get("remarks")
        if request.FILES.get("bill_attachment"):
            obj.bill_attachment = request.FILES["bill_attachment"]
        if not obj.maintenance_no:
            obj.maintenance_no = next_number(MaintenanceEntry, company_id, "maintenance_no", "MN")
        _assign_common(obj, request, company_id)
        obj.save()
        recompute_maintenance(obj)
        messages.success(request, f"Maintenance saved. Total {obj.total_amount}.")
        return redirect("tm-maintenance-list")
    return render(request, "truckmaster/maintenance_form.html", _base_ctx(request, obj=obj))


@session_required
def salary_list(request):
    columns = [
        ("salary_month", "Month"),
        ("driver.name", "Driver"),
        ("basic_salary", "Basic"),
        ("net_salary", "Net"),
        ("paid_amount", "Paid"),
        ("pending_salary", "Pending"),
    ]
    return _list_view(request, DriverSalary, "truckmaster/salary_list.html", "Driver Salary & Advances", columns, ["driver__name"], "salary_month", reverse("tm-salary-form"), entity="salary")


@session_required
def salary_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(DriverSalary.objects.for_company(company_id), pk=pk) if pk else DriverSalary(company_id_id=company_id)
    if request.method == "POST":
        obj.driver_id = request.POST.get("driver")
        month = request.POST.get("salary_month")
        obj.salary_month = parse_date(f"{month}-01") if month and len(month) == 7 else parse_date(month, month_start(timezone.localdate()))
        obj.basic_salary = _dec(request.POST.get("basic_salary"))
        obj.trip_incentive = _dec(request.POST.get("trip_incentive"))
        obj.km_incentive = _dec(request.POST.get("km_incentive"))
        obj.allowances = _dec(request.POST.get("allowances"))
        obj.advance_paid = _dec(request.POST.get("advance_paid"))
        obj.deductions = _dec(request.POST.get("deductions"))
        obj.other_adjustments = _dec(request.POST.get("other_adjustments"))
        obj.paid_amount = _dec(request.POST.get("paid_amount"))
        obj.payment_date = parse_date(request.POST.get("payment_date"))
        obj.payment_mode = request.POST.get("payment_mode") or "bank"
        obj.remarks = request.POST.get("remarks")
        _assign_common(obj, request, company_id)
        try:
            obj.save()
            recompute_salary(obj)
            messages.success(request, f"Salary saved. Net {obj.net_salary}.")
            return redirect("tm-salary-list")
        except IntegrityError:
            messages.error(request, "Salary already generated for this driver and month.")
    return render(request, "truckmaster/salary_form.html", _base_ctx(request, obj=obj))


@session_required
def advance_form(request):
    company_id = _company(request)
    if request.method == "POST":
        DriverAdvance.objects.create(
            company_id_id=company_id,
            driver_id=request.POST.get("driver"),
            entry_date=parse_date(request.POST.get("entry_date"), timezone.localdate()),
            amount=_dec(request.POST.get("amount")),
            payment_mode=request.POST.get("payment_mode") or "cash",
            remarks=request.POST.get("remarks"),
            created_by=actor(request),
        )
        messages.success(request, "Advance recorded.")
        return redirect("tm-salary-list")
    return render(request, "truckmaster/advance_form.html", _base_ctx(request))


@session_required
def document_list(request):
    columns = [
        ("truck.registration_no", "Truck"),
        ("doc_type", "Document"),
        ("policy_no", "Policy / No"),
        ("premium_amount", "Premium"),
        ("start_date", "Start"),
        ("expiry_date", "Expiry"),
    ]
    return _list_view(request, TruckDocument, "truckmaster/crud_list.html", "Insurance & Documents", columns, ["policy_no", "provider"], None, reverse("tm-document-form"), entity="document")


@session_required
def document_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(TruckDocument.objects.for_company(company_id), pk=pk) if pk else TruckDocument(company_id_id=company_id)
    if request.method == "POST":
        obj.truck_id = request.POST.get("truck")
        obj.doc_type = request.POST.get("doc_type") or "insurance"
        obj.policy_no = request.POST.get("policy_no")
        obj.provider = request.POST.get("provider")
        obj.premium_amount = _dec(request.POST.get("premium_amount"))
        obj.start_date = parse_date(request.POST.get("start_date"))
        obj.expiry_date = parse_date(request.POST.get("expiry_date"))
        obj.remarks = request.POST.get("remarks")
        if request.FILES.get("attachment"):
            obj.attachment = request.FILES["attachment"]
        _assign_common(obj, request, company_id)
        obj.save()
        messages.success(request, "Document saved.")
        return redirect("tm-document-list")
    return render(request, "truckmaster/document_form.html", _base_ctx(request, obj=obj))


@session_required
def loan_list(request):
    columns = [
        ("truck.registration_no", "Truck"),
        ("finance_company", "Finance Company"),
        ("loan_amount", "Loan Amount"),
        ("emi_amount", "EMI"),
        ("paid_emi_count", "Paid EMI"),
        ("pending_emi_count", "Pending EMI"),
        ("outstanding", "Outstanding"),
    ]
    return _list_view(request, TruckLoan, "truckmaster/loan_list.html", "Loan & EMI", columns, ["finance_company", "truck__registration_no"], None, reverse("tm-loan-form"), entity="loan")


@session_required
def loan_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(TruckLoan.objects.for_company(company_id), pk=pk) if pk else TruckLoan(company_id_id=company_id)
    if request.method == "POST":
        obj.truck_id = request.POST.get("truck")
        obj.finance_company = request.POST.get("finance_company")
        obj.loan_amount = _dec(request.POST.get("loan_amount"))
        obj.start_date = parse_date(request.POST.get("start_date"), timezone.localdate())
        obj.emi_amount = _dec(request.POST.get("emi_amount"))
        obj.emi_due_day = _int(request.POST.get("emi_due_day"), 5)
        obj.tenure_months = _int(request.POST.get("tenure_months"))
        obj.paid_emi_count = _int(request.POST.get("paid_emi_count"))
        obj.pending_emi_count = max(obj.tenure_months - obj.paid_emi_count, 0)
        obj.outstanding = _dec(request.POST.get("outstanding"), str(d2(obj.emi_amount * obj.pending_emi_count)))
        obj.notes = request.POST.get("notes")
        _assign_common(obj, request, company_id)
        obj.save()
        messages.success(request, "Loan saved.")
        return redirect("tm-loan-list")
    return render(request, "truckmaster/loan_form.html", _base_ctx(request, obj=obj))


@session_required
def emi_form(request):
    company_id = _company(request)
    if request.method == "POST":
        loan = get_object_or_404(TruckLoan.objects.for_company(company_id), pk=request.POST.get("loan"))
        try:
            LoanEmiPayment.objects.create(
                company_id_id=company_id,
                loan=loan,
                truck=loan.truck,
                due_date=parse_date(request.POST.get("due_date"), timezone.localdate()),
                payment_date=parse_date(request.POST.get("payment_date"), timezone.localdate()),
                amount=_dec(request.POST.get("amount"), str(loan.emi_amount)),
                payment_mode=request.POST.get("payment_mode") or "bank",
                remarks=request.POST.get("remarks"),
                created_by=actor(request),
            )
            loan.paid_emi_count += 1
            loan.pending_emi_count = max(loan.tenure_months - loan.paid_emi_count, 0)
            loan.outstanding = max(d2(loan.outstanding) - d2(request.POST.get("amount") or loan.emi_amount), ZERO)
            loan.save()
            messages.success(request, "EMI payment recorded.")
            return redirect("tm-loan-list")
        except IntegrityError:
            messages.error(request, "EMI for this due date already exists.")
    return render(request, "truckmaster/emi_form.html", _base_ctx(request, loans=TruckLoan.objects.for_company(company_id)))


# ---------------------------------------------------------------------------
# Invoices / payments / vouchers
# ---------------------------------------------------------------------------

@session_required
def invoice_list(request):
    columns = [
        ("invoice_no", "Invoice No"),
        ("invoice_date", "Date"),
        ("party.name", "Customer"),
        ("truck.registration_no", "Vehicle"),
        ("total_amount", "Total"),
        ("advance", "Advance"),
        ("balance", "Balance"),
        ("status", "Status"),
    ]
    return _list_view(request, TransportInvoice, "truckmaster/crud_list.html", "Transport Invoices", columns, ["invoice_no", "party__name"], "invoice_date", reverse("tm-invoice-form"), entity="invoice")


def _invoice_trips(company_id, party_id, invoice_id=None):
    if not party_id:
        return Trip.objects.none()
    links = InvoiceTrip.objects.filter(invoice__company_id_id=company_id, invoice__is_deleted=False)
    billed = links.exclude(invoice__status="cancelled").values("trip_id")
    available = ~Q(pk__in=billed)
    if invoice_id:
        # Keep an existing link visible even if older invoices share this trip.
        own = links.filter(invoice_id=invoice_id, invoice__party_id=party_id).values("trip_id")
        available |= Q(pk__in=own)
    return (
        Trip.objects.for_company(company_id)
        .filter(available, booking__company_id_id=company_id, booking__party_id=party_id,
                booking__party__in=_income_parties(company_id), booking__is_deleted=False)
        .exclude(status="cancelled")
        .select_related("truck", "booking")
        .order_by("-trip_date", "-id")
    )


def _serialize_invoice_trip(trip):
    booking = trip.booking if trip.booking_id else None
    truck_reg = trip.truck.registration_no if trip.truck_id else ""
    weight = trip.loaded_weight or (booking.total_weight if booking else ZERO) or ZERO
    rate = (booking.freight_rate if booking else ZERO) or ZERO
    freight = trip.freight_amount or ZERO
    advance = trip.advance_received or ZERO
    return {
        "id": trip.id,
        "trip_no": trip.trip_no,
        "unit": booking.weight_unit if booking else "",
        "rate_type": booking.get_rate_type_display() if booking else "",
        "trip_date": trip.trip_date.strftime("%d-%m-%Y") if trip.trip_date else "",
        "truck_id": trip.truck_id or "",
        "truck_reg": truck_reg,
        "from_location": trip.start_location or "",
        "destination": trip.destination or "",
        "taluka": (booking.taluka if booking else "") or "",
        "district": (booking.district if booking else "") or "",
        "material": trip.material_name or (booking.material_description if booking else "") or "",
        "weight": str(weight),
        "rate": str(rate),
        "freight": str(freight),
        "advance": str(advance),
        "party_id": booking.party_id if booking else None,
        "label": f"{trip.trip_no} | {truck_reg or '-'} | {trip.start_location} -> {trip.destination}",
    }


@session_required
def invoice_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(TransportInvoice.objects.for_company(company_id), pk=pk) if pk else TransportInvoice(company_id_id=company_id)
    selected_trip_ids = set(obj.invoice_trips.values_list("trip_id", flat=True)) if obj.pk else set()

    if request.method == "POST":
        obj.invoice_date = parse_date(request.POST.get("invoice_date"), timezone.localdate())
        obj.party = get_object_or_404(_income_parties(company_id), pk=_int(request.POST.get("party")))
        obj.customer_address = request.POST.get("customer_address")
        obj.gstin = request.POST.get("gstin")
        obj.truck_id = request.POST.get("truck") or None
        obj.from_location = request.POST.get("from_location")
        obj.destination = request.POST.get("destination")
        obj.taluka = request.POST.get("taluka")
        obj.district = request.POST.get("district")
        obj.material = request.POST.get("material")
        obj.weight = _dec(request.POST.get("weight"))
        obj.rate = _dec(request.POST.get("rate"))
        obj.freight = _dec(request.POST.get("freight"))
        obj.labour = _dec(request.POST.get("labour"))
        obj.other_charges = _dec(request.POST.get("other_charges"))
        obj.advance = _dec(request.POST.get("advance"))
        obj.remarks = request.POST.get("remarks")
        invoice_no = (request.POST.get("invoice_no") or "").strip()
        obj.invoice_no = invoice_no
        _assign_common(obj, request, company_id)
        selected_trip_ids = {_int(tid) for tid in request.POST.getlist("trips") if tid}
        try:
            with transaction.atomic():
                # Lock in a consistent order before checking links. Another request
                # may have billed these trips since the dropdown was populated.
                if pk:
                    get_object_or_404(TransportInvoice.objects.for_company(company_id).select_for_update(), pk=pk)
                list(Trip.objects.for_company(company_id).filter(pk__in=selected_trip_ids)
                     .order_by("pk").select_for_update().values_list("pk", flat=True))
                selected = list(_invoice_trips(company_id, obj.party_id, pk).filter(pk__in=selected_trip_ids))
                if not invoice_no:
                    messages.error(request, "Invoice No. is required.")
                elif len(selected) != len(selected_trip_ids):
                    messages.error(request, "Choose only available trips for this customer. A trip may already be invoiced.")
                else:
                    if len(selected) > 1:
                        obj.freight = sum(t.freight_amount for t in selected)
                        obj.weight = sum(t.loaded_weight or t.booking.total_weight for t in selected)
                        obj.truck_id = selected[0].truck_id if len({t.truck_id for t in selected}) == 1 else None
                        rates = {(t.booking.rate_type, t.booking.freight_rate) for t in selected}
                        obj.rate = selected[0].booking.freight_rate if len(rates) == 1 else ZERO
                        trip_data = [_serialize_invoice_trip(t) for t in selected]
                        for field in ("from_location", "destination", "taluka", "district", "material"):
                            values = dict.fromkeys(t[field] for t in trip_data)
                            summary = ", ".join(filter(None, values))
                            limit = obj._meta.get_field(field).max_length
                            setattr(obj, field, summary if len(summary) <= limit else "Multiple")
                    obj.save()
                    recompute_invoice_totals(obj)
                    InvoiceTrip.objects.filter(invoice=obj).delete()
                    for trip in selected:
                        InvoiceTrip.objects.get_or_create(invoice=obj, trip=trip)
                        upsert_income_from_trip(trip, actor(request))
                        income = IncomeEntry.objects.for_company(company_id).filter(source_key=f"trip:{trip.id}:freight").first()
                        if income:
                            income.invoice_ref = obj.invoice_no
                            income.save(update_fields=["invoice_ref"])
                    messages.success(request, f"Invoice {obj.invoice_no} saved. Total {obj.total_amount}.")
                    return redirect("tm-invoice-detail", pk=obj.id)
        except IntegrityError:
            obj.pk = pk
            messages.error(request, "An invoice with this invoice number already exists.")
    trips_list = list(_invoice_trips(company_id, obj.party_id, pk))
    trips_json = {t.pk: _serialize_invoice_trip(t) for t in trips_list}
    return render(
        request,
        "truckmaster/invoice_form.html",
        _base_ctx(
            request,
            obj=obj,
            tm_parties=_income_parties(company_id),
            trips=trips_list,
            selected_trip_ids=selected_trip_ids,
            trips_json=trips_json,
        ),
    )


@session_required
def invoice_detail(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(TransportInvoice.objects.for_company(company_id), pk=pk)
    ctx = invoice_print_context(obj)
    shell = _base_ctx(request, **ctx, **_paper_urls(request, reverse("tm-invoice-list")))
    if request.GET.get("pdf") or request.GET.get("download"):
        return _report_pdf(request, invoice_statement_pdf(shell, f"invoice_{obj.invoice_no}.pdf"))
    return render(request, "truckmaster/paper_invoice.html", shell)


@session_required
def payment_list(request):
    columns = [
        ("payment_date", "Date"),
        ("party.name", "Party"),
        ("party.get_party_type_display", "Party Type"),
        ("party.expense_category.name", "Category"),
        ("diesel.bill_number", "Diesel Bill"),
        ("expense.bill_number", "Expense Bill"),
        ("expense.booking.booking_no", "Booking"),
        ("invoice.invoice_no", "Invoice"),
        ("amount", "Amount"),
        ("payment_mode", "Mode"),
        ("reference_no", "Reference"),
    ]
    return _list_view(request, PaymentEntry, "truckmaster/crud_list.html", "Payment & Outstanding", columns, ["reference_no", "party__name", "diesel__bill_number", "expense__bill_number", "expense__description"], "payment_date", reverse("tm-payment-form"), entity="payment")


@session_required
def payment_form(request, pk=None):
    company_id = _company(request)
    filters = _payment_filters(request, company_id)
    party_type, category = filters["party_type"], filters["expense_category"]
    parties = Party.objects.for_company(company_id)
    if party_type:
        parties = parties.filter(party_type=party_type)
    if category:
        parties = parties.filter(expense_category=category)
    outstanding = (TransportInvoice.objects.for_company(company_id)
                   .filter(party__in=parties).exclude(status__in=["paid", "cancelled"]).select_related("party"))
    bookings = Booking.objects.for_company(company_id).filter(party__in=parties)
    bills = _diesel_bills(company_id).filter(pump_party__in=parties, payment_mode="credit", balance__gt=0)
    expense_bills = _expense_bills(company_id).filter(expense_party__in=parties, balance__gt=0)
    chosen = bills.filter(pk=_int(request.GET.get("diesel"))).first() if request.GET.get("diesel") else None
    chosen_expense = expense_bills.filter(pk=_int(request.GET.get("expense"))).first() if request.GET.get("expense") else None
    obj = PaymentEntry(company_id_id=company_id)
    if request.method == "POST":
        obj.payment_date = parse_date(request.POST.get("payment_date"), timezone.localdate())
        obj.party = get_object_or_404(parties, pk=_int(request.POST.get("party")))
        if request.POST.get("invoice"):
            obj.invoice = get_object_or_404(outstanding, pk=_int(request.POST["invoice"]), party=obj.party)
        if request.POST.get("booking"):
            obj.booking = get_object_or_404(bookings, pk=_int(request.POST["booking"]), party=obj.party)
        obj.amount = _dec(request.POST.get("amount"))
        obj.payment_mode = request.POST.get("payment_mode") or "cash"
        obj.reference_no = request.POST.get("reference_no")
        obj.remarks = request.POST.get("remarks")
        _assign_common(obj, request, company_id)
        try:
            with transaction.atomic():
                is_pump = obj.party.party_type == "expense" and obj.party.expense_category_id and obj.party.expense_category.code == "diesel"
                if request.POST.get("expense"):
                    if is_pump or obj.invoice_id or obj.booking_id:
                        raise ValueError("Select a valid outstanding truck expense.")
                    expense = get_object_or_404(
                        ExpenseEntry.objects.for_company(company_id).select_for_update(),
                        pk=_int(request.POST["expense"]), expense_party=obj.party, payment_mode="credit",
                    )
                    balance_data = _expense_bills(company_id).get(pk=expense.pk)
                    if not obj.amount.is_finite() or obj.amount <= 0 or obj.amount > balance_data.balance or obj.amount != d2(obj.amount):
                        raise ValueError(f"Enter a positive payment up to the remaining balance of {balance_data.balance}.")
                    if request.POST.get("payment_mode") not in ("cash", "bank", "upi", "cheque"):
                        raise ValueError("Select a valid payment mode.")
                    obj.expense = expense
                elif is_pump or request.POST.get("diesel"):
                    if not is_pump or obj.invoice_id or obj.booking_id or not request.POST.get("diesel"):
                        raise ValueError("Select an outstanding diesel bill for this pump.")
                    bill = get_object_or_404(
                        DieselEntry.objects.for_company(company_id).select_for_update(),
                        pk=_int(request.POST["diesel"]), pump_party=obj.party, payment_mode="credit",
                    )
                    chosen = _diesel_bills(company_id).get(pk=bill.pk)
                    if not obj.amount.is_finite() or obj.amount <= 0 or obj.amount > chosen.balance or obj.amount != d2(obj.amount):
                        raise ValueError(f"Enter a positive payment up to the remaining balance of {chosen.balance}.")
                    if request.POST.get("payment_mode") not in ("cash", "bank", "upi", "cheque"):
                        raise ValueError("Select a valid payment mode.")
                    obj.diesel = bill
                obj.save()
                if obj.invoice_id:
                    apply_payment_to_invoice(obj.invoice, obj.amount)
                if obj.booking_id and obj.booking:
                    income = IncomeEntry.objects.for_company(company_id).filter(booking=obj.booking, is_deleted=False).first()
                    apply_payment_to_income(income, obj.amount)
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Payment recorded.")
            return redirect(reverse("tm-payment-list") + filters["payment_query"])
    return render(
        request,
        "truckmaster/payment_form.html",
        _base_ctx(request, obj=obj, invoices=outstanding, bookings=bookings, outstanding=outstanding,
                  tm_parties=parties.select_related("expense_category"), diesel_bills=bills,
                  expense_bills=expense_bills, chosen=chosen, chosen_expense=chosen_expense, **filters),
    )


@session_required
def voucher_list(request):
    columns = [
        ("voucher_no", "Voucher No"),
        ("voucher_date", "Date"),
        ("voucher_type", "Type"),
        ("truck.registration_no", "Truck"),
        ("trip.trip_no", "Trip"),
        ("total_amount", "Total"),
    ]
    return _list_view(request, Voucher, "truckmaster/crud_list.html", "Voucher Management", columns, ["voucher_no"], "voucher_date", reverse("tm-voucher-form"), entity="voucher")


@session_required
def voucher_form(request, pk=None):
    company_id = _company(request)
    obj = get_object_or_404(Voucher.objects.for_company(company_id), pk=pk) if pk else Voucher(company_id_id=company_id)
    if request.method == "POST":
        obj.voucher_date = parse_date(request.POST.get("voucher_date"), timezone.localdate())
        obj.voucher_type = request.POST.get("voucher_type") or "trip"
        obj.trip_id = request.POST.get("trip") or None
        obj.truck_id = request.POST.get("truck") or None
        obj.driver_id = request.POST.get("driver") or None
        obj.period_from = parse_date(request.POST.get("period_from"))
        obj.period_to = parse_date(request.POST.get("period_to"))
        obj.notes = request.POST.get("notes")
        if obj.trip_id:
            data = build_voucher_from_trip(company_id, obj.trip, obj.voucher_type)
            for k, v in data.items():
                if k in ("trip", "truck", "driver", "voucher_type"):
                    continue
                setattr(obj, k, v)
            obj.truck = obj.trip.truck
            obj.driver = obj.trip.driver
        obj.total_amount = finalize_voucher_totals(obj.__dict__)
        if not obj.voucher_no:
            obj.voucher_no = next_number(Voucher, company_id, "voucher_no", "VC")
        _assign_common(obj, request, company_id)
        obj.save()
        messages.success(request, f"Voucher {obj.voucher_no} generated. Total {obj.total_amount}.")
        return redirect("tm-voucher-detail", pk=obj.id)
    return render(request, "truckmaster/voucher_form.html", _base_ctx(request, obj=obj, trips=Trip.objects.for_company(company_id)))


@session_required
def voucher_detail(request, pk):
    company_id = _company(request)
    obj = get_object_or_404(Voucher.objects.for_company(company_id), pk=pk)
    if request.GET.get("pdf"):
        return voucher_pdf(obj, company_id)
    return render(request, "truckmaster/voucher_detail.html", _base_ctx(request, obj=obj))


# ---------------------------------------------------------------------------
# Reports / P&L
# ---------------------------------------------------------------------------

def _report_period(request):
    today = timezone.localdate()
    year = _int(request.GET.get("year"), today.year)
    month = _int(request.GET.get("month"), today.month)
    if month < 1 or month > 12:
        month = today.month
    start, end = month_bounds(year, month)
    return year, month, start, end


@session_required
def reports_home(request):
    today = timezone.localdate()
    year = _int(request.GET.get("year"), today.year)
    month = _int(request.GET.get("month"), today.month)
    month_names = [
        (1, "January"),
        (2, "February"),
        (3, "March"),
        (4, "April"),
        (5, "May"),
        (6, "June"),
        (7, "July"),
        (8, "August"),
        (9, "September"),
        (10, "October"),
        (11, "November"),
        (12, "December"),
    ]
    return render(
        request,
        "truckmaster/reports.html",
        _base_ctx(
            request,
            year=year,
            month=month,
            months=month_names,
            years=range(today.year, today.year - 6, -1),
        ),
    )


@session_required
def paper_pnl(request):
    company_id = _company(request)
    year, month, start, end = _report_period(request)
    ctx = pnl_paper_context(company_id, year, month)
    back = f"{reverse('tm-reports')}?year={year}&month={month}"
    shell = _base_ctx(request, **ctx, year=year, month=month, **_paper_urls(request, back))
    if request.GET.get("download"):
        return _report_pdf(request, pnl_pdf(shell, f"pnl_{ctx['month_label']}.pdf"))
    return render(request, "truckmaster/paper_pnl.html", shell)


@session_required
def paper_vakara(request):
    company_id = _company(request)
    year, month, start, end = _report_period(request)
    truck_id = request.GET.get("truck")
    if not truck_id:
        messages.error(request, "Please select a truck for the Vakara report.")
        return redirect(f"{reverse('tm-reports')}?year={year}&month={month}")
    truck = get_object_or_404(Truck.objects.for_company(company_id), pk=truck_id)
    ctx = vakara_context(company_id, truck, start, end)
    back = f"{reverse('tm-reports')}?year={year}&month={month}&truck={truck.id}"
    shell = _base_ctx(request, **ctx, year=year, month=month, **_paper_urls(request, back))
    if request.GET.get("download"):
        return _report_pdf(request, vakara_pdf(shell, f"vakara_{truck.registration_no}_{start}.pdf"))
    return render(request, "truckmaster/paper_vakara.html", shell)


@session_required
def paper_voucher(request):
    company_id = _company(request)
    year, month, start, end = _report_period(request)
    truck_id = request.GET.get("truck")
    if not truck_id:
        messages.error(request, "Please select a truck for the voucher report.")
        return redirect(f"{reverse('tm-reports')}?year={year}&month={month}")
    truck = get_object_or_404(Truck.objects.for_company(company_id), pk=truck_id)
    ctx = voucher_month_context(company_id, truck, start, end)
    back = f"{reverse('tm-reports')}?year={year}&month={month}&truck={truck.id}"
    shell = _base_ctx(request, **ctx, year=year, month=month, **_paper_urls(request, back))
    if request.GET.get("download"):
        return _report_pdf(request, voucher_month_pdf(shell, f"voucher_{truck.registration_no}_{start}.pdf"))
    return render(request, "truckmaster/paper_voucher.html", shell)


@session_required
def paper_invoice(request):
    company_id = _company(request)
    year, month, start, end = _report_period(request)
    party = None
    party_id = request.GET.get("party")
    if party_id:
        party = get_object_or_404(Party.objects.for_company(company_id), pk=party_id)
    ctx = invoice_statement_context(company_id, start, end, party)
    back = f"{reverse('tm-reports')}?year={year}&month={month}"
    if party_id:
        back += f"&party={party_id}"
    shell = _base_ctx(request, **ctx, year=year, month=month, **_paper_urls(request, back))
    if request.GET.get("download"):
        label = party.name.replace(" ", "_") if party else "all"
        return _report_pdf(request, invoice_statement_pdf(shell, f"invoice_{label}_{start}.pdf"))
    return render(request, "truckmaster/paper_invoice.html", shell)


@session_required
def report_run(request, report_key):
    company_id = _company(request)
    start = parse_date(request.GET.get("start_date"), date(timezone.localdate().year, timezone.localdate().month, 1))
    end = parse_date(request.GET.get("end_date"), timezone.localdate())
    truck_id = request.GET.get("truck")
    driver_id = request.GET.get("driver")
    party_id = request.GET.get("party")

    def qs_filter(qs, date_field):
        qs = date_range_filter(qs, date_field, start, end)
        if truck_id and any(f.name == "truck" for f in qs.model._meta.fields):
            qs = qs.filter(truck_id=truck_id)
        if driver_id and any(f.name == "driver" for f in qs.model._meta.fields):
            qs = qs.filter(driver_id=driver_id)
        if party_id and any(f.name == "party" for f in qs.model._meta.fields):
            qs = qs.filter(party_id=party_id)
        return qs

    catalog = {
        "daily_trip": (Trip, "trip_date", [("trip_no", "Trip"), ("trip_date", "Date"), ("truck.registration_no", "Truck"), ("start_location", "From"), ("destination", "To"), ("freight_amount", "Freight"), ("status", "Status")]),
        "monthly_trip": (Trip, "trip_date", [("trip_no", "Trip"), ("trip_date", "Date"), ("truck.registration_no", "Truck"), ("freight_amount", "Freight"), ("status", "Status")]),
        "truck_income": (IncomeEntry, "entry_date", [("entry_date", "Date"), ("truck.registration_no", "Truck"), ("category", "Category"), ("amount", "Amount")]),
        "truck_expense": (ExpenseEntry, "expense_date", [("expense_date", "Date"), ("truck.registration_no", "Truck"), ("category.name", "Category"), ("amount", "Amount")]),
        "driver": (Trip, "trip_date", [("trip_date", "Date"), ("driver.name", "Driver"), ("trip_no", "Trip"), ("total_km", "KM"), ("freight_amount", "Freight")]),
        "diesel": (DieselEntry, "entry_date", [("entry_date", "Date"), ("truck.registration_no", "Truck"), ("litres", "Litres"), ("total_amount", "Amount"), ("odometer", "Odo")]),
        "maintenance": (MaintenanceEntry, "entry_date", [("entry_date", "Date"), ("truck.registration_no", "Truck"), ("maintenance_type", "Type"), ("total_amount", "Amount")]),
        "salary": (DriverSalary, "salary_month", [("salary_month", "Month"), ("driver.name", "Driver"), ("net_salary", "Net"), ("pending_salary", "Pending")]),
        "loading": (LoadingEntry, "entry_date", [("entry_date", "Date"), ("trip.trip_no", "Trip"), ("location", "Location"), ("loaded_weight", "Weight"), ("loading_charges", "Charges")]),
        "fastag": (TollEntry, None, [("plaza_name", "Plaza"), ("amount", "Amount"), ("fastag_txn_id", "Txn"), ("truck.registration_no", "Truck")]),
        "toll": (TollEntry, None, [("plaza_name", "Plaza"), ("amount", "Amount"), ("truck.registration_no", "Truck")]),
        "booking": (Booking, "booking_date", [("booking_no", "Booking"), ("booking_date", "Date"), ("party.name", "Party"), ("total_freight", "Freight"), ("status", "Status")]),
        "freight": (IncomeEntry, "entry_date", [("entry_date", "Date"), ("category", "Category"), ("amount", "Amount"), ("pending_amount", "Pending")]),
        "collection": (PaymentEntry, "payment_date", [("payment_date", "Date"), ("party.name", "Party"), ("amount", "Amount"), ("payment_mode", "Mode")]),
        "outstanding": (TransportInvoice, "invoice_date", [("invoice_no", "Invoice"), ("party.name", "Party"), ("total_amount", "Total"), ("balance", "Balance")]),
        "round_trip": (RoundTrip, "start_date", [("round_trip_no", "ID"), ("truck.registration_no", "Truck"), ("total_income", "Income"), ("total_expenses", "Expense"), ("net_profit", "Net")]),
    }
    if report_key not in catalog:
        messages.error(request, "Unknown report.")
        return redirect("tm-reports")
    model, date_field, columns = catalog[report_key]
    qs = model.objects.for_company(company_id)
    if date_field:
        qs = qs_filter(qs, date_field)
    elif report_key in ("fastag", "toll"):
        qs = qs.filter(entry_datetime__date__gte=start, entry_datetime__date__lte=end)
        if truck_id:
            qs = qs.filter(truck_id=truck_id)
    if report_key == "outstanding":
        qs = qs.exclude(status="paid")
    exported = _export_if_requested(request, qs, report_key, columns)
    if exported:
        return exported
    return render(
        request,
        "truckmaster/report_result.html",
        _base_ctx(request, title=report_key.replace("_", " ").title(), page_obj=_paginate(request, qs), columns=columns, report_key=report_key, start_date=start, end_date=end),
    )


@session_required
def pnl_report(request):
    company_id = _company(request)
    today = timezone.localdate()
    year = _int(request.GET.get("year"), today.year)
    month = _int(request.GET.get("month"), today.month)
    yearly = request.GET.get("yearly") == "1"
    if yearly:
        start = date(year, 4, 1)
        end = date(year + 1, 3, 31)
        title = f"Yearly Profit & Loss {year}-{year+1}"
    else:
        start = date(year, month, 1)
        end = date(year, month, monthrange(year, month)[1])
        title = f"Monthly Profit & Loss {start.strftime('%B %Y')}"
    data = pnl_matrix(company_id, start, end)
    display_rows = []
    for key, label, _bucket in data["rows"]:
        display_rows.append({
            "label": label,
            "values": [data["matrix"][key][t.id] for t in data["trucks"]],
            "total": data["totals"][key],
        })
    display_rows.append({
        "label": "Net Total (+/-)",
        "values": [data["net"][t.id] for t in data["trucks"]],
        "total": data["net_total"],
    })
    if request.GET.get("export"):
        headers = ["Particular"] + [t.registration_no for t in data["trucks"]] + ["Profit & Loss A/C"]
        rows = []
        for key, label, _bucket in data["rows"]:
            row = [label] + [data["matrix"][key][t.id] for t in data["trucks"]] + [data["totals"][key]]
            rows.append(row)
        rows.append(["Net Total (+/-)"] + [data["net"][t.id] for t in data["trucks"]] + [data["net_total"]])
        return export_rows(request, "monthly_profit_loss", headers, rows)
    return render(
        request,
        "truckmaster/pnl.html",
        _base_ctx(request, title=title, data=data, display_rows=display_rows, year=year, month=month, yearly=yearly),
    )


# ---------------------------------------------------------------------------
# JSON APIs (session auth, same as existing erp.api)
# ---------------------------------------------------------------------------

@session_required
def api_lookups(request):
    company_id = _company(request)
    return JsonResponse(
        {
            "trucks": list(Truck.objects.for_company(company_id).values("id", "registration_no", "status")),
            "drivers": list(Driver.objects.for_company(company_id).values("id", "name", "status")),
            "parties": list(Party.objects.for_company(company_id).values("id", "name", "contact_number")),
        }
    )


@session_required
def api_overlap(request):
    conflicts = find_overlap(
        _company(request),
        request.GET.get("truck"),
        request.GET.get("driver"),
        parse_date(request.GET.get("start")),
        parse_date(request.GET.get("end")),
        exclude_trip_id=request.GET.get("exclude") or None,
    )
    return JsonResponse({"ok": not conflicts, "conflicts": conflicts})


@session_required
def api_dashboard(request):
    data = dashboard_data(
        _company(request),
        start=parse_date(request.GET.get("start_date")),
        end=parse_date(request.GET.get("end_date")),
        truck_id=request.GET.get("truck") or None,
        driver_id=request.GET.get("driver") or None,
        party_id=request.GET.get("party") or None,
    )
    data.pop("recent_bookings", None)
    data.pop("doc_alerts", None)
    data.pop("truck_alerts", None)
    data.pop("license_alerts", None)
    data.pop("utilization", None)
    for key, val in list(data.items()):
        if isinstance(val, Decimal):
            data[key] = str(val)
    return JsonResponse(data)


@session_required
def api_freight(request):
    amount = calculate_freight(
        request.GET.get("rate_type") or "fixed",
        request.GET.get("rate") or 0,
        request.GET.get("weight") or 0,
        request.GET.get("km") or 0,
    )
    return JsonResponse({"total_freight": str(amount)})


@session_required
def api_invoice_party(request):
    company_id = _company(request)
    party_id = _int(request.GET.get("party"))
    party = _income_parties(company_id).filter(pk=party_id).first() if party_id else None
    if not party:
        return JsonResponse({"ok": False, "party": None, "booking_defaults": None, "trips": []})

    addr_parts = [part.strip() for part in (party.address, party.city, party.state) if part and part.strip()]
    deduped = []
    for part in addr_parts:
        if not deduped or part.lower() not in deduped[0].lower():
            deduped.append(part)

    invoice_id = _int(request.GET.get("invoice"))
    trips = [_serialize_invoice_trip(t) for t in _invoice_trips(company_id, party.pk, invoice_id)]

    latest_booking = (
        Booking.objects.for_company(company_id)
        .filter(party_id=party.id)
        .exclude(status="cancelled")
        .order_by("-booking_date", "-id")
        .first()
    )
    booking_defaults = None
    if latest_booking:
        booking_defaults = {
            "truck_id": latest_booking.truck_id or "",
            "from_location": latest_booking.source_location or "",
            "destination": latest_booking.destination or "",
            "taluka": latest_booking.taluka or "",
            "district": latest_booking.district or "",
            "material": latest_booking.material_description or "",
            "weight": str(latest_booking.total_weight or ZERO),
            "rate": str(latest_booking.freight_rate or ZERO),
            "freight": str(latest_booking.total_freight or ZERO),
            "advance": str(latest_booking.advance_amount or ZERO),
        }

    return JsonResponse({
        "ok": True,
        "party": {
            "id": party.id,
            "name": party.name,
            "gstin": party.gstin or "",
            "address": ", ".join(deduped),
            "contact_number": party.contact_number or "",
        },
        "booking_defaults": booking_defaults,
        "trips": trips,
    })
