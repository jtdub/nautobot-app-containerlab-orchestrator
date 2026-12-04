"""Add the last check report to the lab.

The first step adds a null column, so the add does not rewrite the table. The second step fills the rows and sets
the default.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("containerlab_orchestrator", "0002_enable_jobs"),
    ]

    operations = [
        migrations.AddField(
            model_name="lab",
            name="last_check",
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name="lab",
            name="last_check",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
