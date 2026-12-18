from django.db import migrations, models
from django.db.models import F


def backfill_provider_sort_index(apps, schema_editor):
    Stream = apps.get_model("dispatcharr_channels", "Stream")
    Stream.objects.filter(provider_sort_index__isnull=True).update(
        provider_sort_index=F("id")
    )


class Migration(migrations.Migration):

    dependencies = [
        ("dispatcharr_channels", "0041_alter_stream_url_max_length"),
    ]

    operations = [
        migrations.AddField(
            model_name="stream",
            name="provider_sort_index",
            field=models.IntegerField(
                blank=True,
                db_index=True,
                help_text=(
                    "Position in the provider catalog within this stream's channel "
                    "group; updated on each M3U/XC refresh"
                ),
                null=True,
            ),
        ),
        migrations.RunPython(
            backfill_provider_sort_index,
            migrations.RunPython.noop,
        ),
    ]