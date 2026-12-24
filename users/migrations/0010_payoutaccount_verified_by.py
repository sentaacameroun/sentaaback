from django.db import migrations
from django.db import models


def mark_existing_accounts(apps, schema_editor):
    # Jusqu'ici, le code partait toujours sur le numéro déclaré.
    apps.get_model("users", "PayoutAccount").objects.filter(
        verified_at__isnull=False
    ).update(verified_by="sms")


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0009_registration_pending"),
    ]

    operations = [
        migrations.AddField(
            model_name="payoutaccount",
            name="verified_by",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sms", "SMS sur ce numéro"),
                    ("email", "Email du titulaire"),
                ],
                max_length=5,
                verbose_name="vérifié par",
            ),
        ),
        migrations.RunPython(mark_existing_accounts, migrations.RunPython.noop),
    ]
