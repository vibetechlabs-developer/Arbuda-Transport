from django.db import migrations, models


def normalize_booking_statuses(apps, schema_editor):
    Booking = apps.get_model("truckmaster", "Booking")
    Booking.objects.exclude(status="cancelled").update(status="confirmed")


class Migration(migrations.Migration):

    dependencies = [
        ("truckmaster", "0003_booking_invoice_number"),
    ]

    operations = [
        migrations.RunPython(normalize_booking_statuses, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="booking",
            name="status",
            field=models.CharField(
                choices=[("confirmed", "Confirmed"), ("cancelled", "Cancelled")],
                default="confirmed",
                max_length=30,
            ),
        ),
    ]
