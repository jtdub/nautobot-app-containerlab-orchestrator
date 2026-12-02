"""Add the last check report to the lab."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("containerlab_orchestrator", "0002_enable_jobs"),
    ]

    operations = [
        migrations.AddField(
            model_name="lab",
            name="last_check",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
