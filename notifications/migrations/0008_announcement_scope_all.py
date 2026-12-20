from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0007_staff_resolution_notification_codes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="staffannouncement",
            name="scope",
            field=models.CharField(
                choices=[
                    ("member", "member"),
                    ("active", "active"),
                    ("all", "all"),
                ],
                max_length=16,
            ),
        ),
    ]
