from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("attendance", "0007_staff_fingerprint_device_admin"),
    ]

    operations = [
        migrations.AddField(
            model_name="checkinpunch",
            name="bridge_device_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="staffcheckinpunch",
            name="bridge_device_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
