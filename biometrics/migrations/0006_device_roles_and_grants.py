import uuid

import django.db.models.deletion
from django.db import migrations, models


def seed_roles_and_grants(apps, schema_editor):
    FingerprintDevice = apps.get_model("biometrics", "FingerprintDevice")
    StaffProfile = apps.get_model("accounts", "StaffProfile")
    StaffDeviceGrant = apps.get_model("biometrics", "StaffDeviceGrant")

    for device in FingerprintDevice.objects.all():
        if device.lan_ip == "192.168.0.201" or device.name == "F19":
            device.attendance_role = "check_in"
            device.save(update_fields=["attendance_role"])
        elif device.lan_ip == "192.168.0.202" or device.name == "SenseFace 2A":
            device.attendance_role = "check_out"
            device.save(update_fields=["attendance_role"])

    devices = list(FingerprintDevice.objects.filter(is_active=True))
    for staff in StaffProfile.objects.filter(device_admin=True):
        for device in devices:
            StaffDeviceGrant.objects.get_or_create(
                staff=staff,
                device=device,
                defaults={"is_controller": True},
            )


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0008_user_preferred_language"),
        ("biometrics", "0005_alter_bridgedevicejob_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="fingerprintdevice",
            name="attendance_role",
            field=models.CharField(
                choices=[
                    ("check_in", "check_in"),
                    ("check_out", "check_out"),
                    ("both", "both"),
                ],
                default="both",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="fingerprintdevice",
            name="sync_templates",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="fingerprintdevice",
            name="fp_version",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="fingerprintdevice",
            name="pin_width",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="memberbiometrictemplate",
            name="fp_version",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="memberbiometrictemplate",
            name="source_bridge_device_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="staffbiometrictemplate",
            name="fp_version",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="staffbiometrictemplate",
            name="source_bridge_device_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="fingerprintdevicesyncstate",
            name="sync_status",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="fingerprintdevicestaffsyncstate",
            name="sync_status",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.CreateModel(
            name="StaffDeviceGrant",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("is_controller", models.BooleanField(default=False)),
                (
                    "device",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="staff_grants",
                        to="biometrics.fingerprintdevice",
                    ),
                ),
                (
                    "staff",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="device_grants",
                        to="accounts.staffprofile",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at", "-id"],
            },
        ),
        migrations.AddConstraint(
            model_name="staffdevicegrant",
            constraint=models.UniqueConstraint(
                fields=("staff", "device"), name="staff_device_grant_unique"
            ),
        ),
        migrations.RunPython(seed_roles_and_grants, migrations.RunPython.noop),
    ]
