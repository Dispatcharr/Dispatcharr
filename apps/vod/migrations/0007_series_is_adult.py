# Generated migration to mirror Movie.is_adult for Series.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("vod", "0006_movie_series_language"),
    ]

    operations = [
        migrations.AddField(
            model_name="series",
            name="is_adult",
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text="Whether this series contains adult content",
            ),
        ),
    ]
