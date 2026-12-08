# Payment.received_by for admin-wise cash collection reports

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def backfill_received_by(apps, schema_editor):
    CashPaymentRequest = apps.get_model("payments", "CashPaymentRequest")
    Payment = apps.get_model("payments", "Payment")
    for req in CashPaymentRequest.objects.filter(
        status="accepted",
        payment_id__isnull=False,
        resolved_by_id__isnull=False,
    ).only("payment_id", "resolved_by_id"):
        Payment.objects.filter(pk=req.payment_id, received_by_id__isnull=True).update(
            received_by_id=req.resolved_by_id
        )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("payments", "0006_payment_discount_breakdown"),
    ]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="received_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="received_payments",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(backfill_received_by, noop_reverse),
    ]
