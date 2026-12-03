from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("comms", "0015_add_approval_audit_to_maintenance_note"),
    ]

    operations = [
        migrations.AddField(
            model_name="portfoliomonthlynote",
            name="structured_note",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text=(
                    "AI-generated structured note (resolved dates, no ordinals). "
                    "Shape: {intro, timeline: [{date, line}], still_open: [{line, since}]}."
                ),
            ),
        ),
        migrations.AddField(
            model_name="portfoliomonthlynote",
            name="approved_structured_note",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text=(
                    "Human-edited structured note. Blank/empty = use structured_note. "
                    "Same shape as structured_note."
                ),
            ),
        ),
    ]
