import django.db.models.deletion
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    """Contraintes d'unicité, posées une fois l'historique mis en conformité par 0016."""

    dependencies = [("escrow", "0016_order_lifecycle_from_history")]

    operations = [
        migrations.AlterField(
            model_name="order",
            name="offer",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="order",
                to="marketplace.offer",
            ),
        ),
        migrations.AddConstraint(
            model_name="payout",
            constraint=models.UniqueConstraint(
                condition=models.Q(("settles_order", True)),
                fields=("order",),
                name="unique_settlement_per_order",
            ),
        ),
    ]
