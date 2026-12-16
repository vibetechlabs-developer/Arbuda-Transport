from django.db import migrations, models


def classify_existing_customers(apps, schema_editor):
    Party = apps.get_model("truckmaster", "Party")
    db = schema_editor.connection.alias
    for name in ("TransportInvoice", "IncomeEntry"):
        records = apps.get_model("truckmaster", name).objects.using(db).filter(is_deleted=False)
        if name == "TransportInvoice":
            records = records.exclude(status="cancelled")
        Party.objects.using(db).filter(
            is_deleted=False, party_type="", pk__in=records.values("party_id")
        ).update(party_type="income")


class Migration(migrations.Migration):
    dependencies = [("truckmaster", "0004_booking_confirmed_status")]

    operations = [
        migrations.AddField(
            model_name="party",
            name="party_type",
            field=models.CharField(choices=[("income", "Income"), ("expense", "Expense")], default="", max_length=7),
        ),
        migrations.RunPython(classify_existing_customers, migrations.RunPython.noop),
    ]
