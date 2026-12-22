# Generated manually for BridgeDeviceJob.KIND_DELETE_ALL_USERS

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("biometrics", "0007_list_users_job"),
    ]

    operations = [
        migrations.AlterField(
            model_name="bridgedevicejob",
            name="kind",
            field=models.CharField(
                choices=[
                    ("device_status", "device_status"),
                    ("ensure_user", "ensure_user"),
                    ("enroll", "enroll"),
                    ("enroll_session", "enroll_session"),
                    ("get_templates", "get_templates"),
                    ("push_user", "push_user"),
                    ("delete_fingerprint", "delete_fingerprint"),
                    ("revoke_access", "revoke_access"),
                    ("list_users", "list_users"),
                    ("delete_all_users", "delete_all_users"),
                ],
                db_index=True,
                max_length=40,
            ),
        ),
    ]
