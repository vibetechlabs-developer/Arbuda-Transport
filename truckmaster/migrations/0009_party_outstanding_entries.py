import django.db.models.deletion
from django.db import migrations, models
from decimal import Decimal


class Migration(migrations.Migration):

    dependencies = [
        ("truckmaster", "0008_expense_linked_payments"),
    ]

    operations = [
        migrations.CreateModel(
            name="PartyOutstanding",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("is_deleted", models.BooleanField(default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("created_by", models.CharField(blank=True, max_length=100, null=True)),
                ("direction", models.CharField(choices=[("receive", "Money to Receive"), ("pay", "Money to Pay")], max_length=10)),
                ("entry_date", models.DateField()),
                ("description", models.CharField(max_length=255)),
                ("reference_no", models.CharField(blank=True, max_length=80, null=True)),
                ("amount", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=14)),
                ("status", models.CharField(choices=[("open", "Outstanding"), ("paid", "Paid")], default="open", max_length=10)),
                ("cleared_date", models.DateField(blank=True, null=True)),
                ("payment_mode", models.CharField(blank=True, choices=[("cash", "Cash"), ("bank", "Bank"), ("upi", "UPI"), ("cheque", "Cheque"), ("credit", "Credit")], max_length=20, null=True)),
                ("remarks", models.TextField(blank=True, null=True)),
                ("company_id", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="company.company_user")),
                ("party", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="outstanding_entries", to="truckmaster.party")),
            ],
            options={"ordering": ["-entry_date", "-id"]},
        ),
        migrations.AddField(
            model_name="paymententry",
            name="outstanding_entry",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="payments", to="truckmaster.partyoutstanding"),
        ),
    ]
