from django.db import migrations
from django.db import models
from django.db.models.functions import Lower


def lowercase_emails(apps, schema_editor):
    """La connexion cherche l'email en minuscules : aligne les comptes existants."""
    User = apps.get_model("users", "User")
    accounts = (
        User.objects.filter(email__isnull=False)
        .annotate(lowered=Lower("email"))
        .exclude(email=models.F("lowered"))
        .order_by("date_joined")
    )
    for user in accounts:
        if User.objects.filter(email=user.lowered).exists():
            # Même boîte sur deux comptes : au support de choisir, rien n'est perdu ici.
            print(f"\n  Email en double (casse), à corriger dans l'admin : {user.pk}")
            continue
        User.objects.filter(pk=user.pk).update(email=user.lowered)


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0008_payoutaccount"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="user",
            options={
                "ordering": ["-date_joined"],
                "permissions": [
                    (
                        "change_identity",
                        "Peut corriger l'email ou le téléphone d'un membre",
                    )
                ],
                "verbose_name": "Utilisateur",
            },
        ),
        migrations.AddField(
            model_name="user",
            name="registration_pending",
            field=models.BooleanField(
                default=False,
                editable=False,
                verbose_name="inscription à vérifier",
            ),
        ),
        migrations.RunPython(lowercase_emails, migrations.RunPython.noop),
    ]
