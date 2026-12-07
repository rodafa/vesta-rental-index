from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("comms", "0016_add_structured_note_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="portfoliomaintenancenote",
            name="validation_flags",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Machine-checked validation results, e.g. AI rejection reason.",
            ),
        ),
    ]
