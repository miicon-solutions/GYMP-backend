from django.db import migrations, models


def forwards_incomplete(apps, schema_editor):
    MemberProfile = apps.get_model("members", "MemberProfile")
    MemberProfile.objects.filter(profile_complete=False, membership_status="none").update(
        membership_status="incomplete"
    )


def backwards_incomplete(apps, schema_editor):
    MemberProfile = apps.get_model("members", "MemberProfile")
    MemberProfile.objects.filter(membership_status="incomplete").update(
        membership_status="none"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("members", "0011_member_id_temporary_width"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="memberprofile",
            name="member_valid_status",
        ),
        migrations.AlterField(
            model_name="memberprofile",
            name="membership_status",
            field=models.CharField(
                choices=[
                    ("incomplete", "incomplete"),
                    ("none", "none"),
                    ("pending_payment", "pending_payment"),
                    ("active", "active"),
                    ("expired", "expired"),
                ],
                default="incomplete",
                max_length=20,
            ),
        ),
        migrations.RunPython(forwards_incomplete, backwards_incomplete),
        migrations.AddConstraint(
            model_name="memberprofile",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    membership_status__in=[
                        "incomplete",
                        "none",
                        "pending_payment",
                        "active",
                        "expired",
                    ]
                ),
                name="member_valid_status",
            ),
        ),
    ]
