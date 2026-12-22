from django.db import migrations, models


def backfill_punch_roles(apps, schema_editor):
    CheckInPunch = apps.get_model("attendance", "CheckInPunch")
    FingerprintDevice = apps.get_model("biometrics", "FingerprintDevice")
    roles = {
        device_id: role
        for device_id, role in FingerprintDevice.objects.exclude(bridge_device_id="").values_list(
            "bridge_device_id", "attendance_role"
        )
        if device_id and role
    }
    for device_id, role in roles.items():
        CheckInPunch.objects.filter(bridge_device_id=device_id, attendance_role="").update(
            attendance_role=role
        )


class Migration(migrations.Migration):
    dependencies = [
        ("attendance", "0008_punch_bridge_device_id"),
        ("biometrics", "0008_delete_all_users_job"),
    ]

    operations = [
        migrations.AddField(
            model_name="checkinpunch",
            name="attendance_role",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", ""),
                    ("check_in", "check_in"),
                    ("check_out", "check_out"),
                    ("both", "both"),
                ],
                default="",
                max_length=16,
            ),
        ),
        migrations.RunPython(backfill_punch_roles, migrations.RunPython.noop),
    ]
