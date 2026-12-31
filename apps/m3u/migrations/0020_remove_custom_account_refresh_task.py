from django.db import migrations


def remove_custom_account_refresh_task(apps, schema_editor):
    """
    The locked custom account only holds manually added streams, so it has
    no source to refresh. Remove the schedule 0006 created for it.
    """
    M3UAccount = apps.get_model("m3u", "M3UAccount")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    for account in M3UAccount.objects.filter(name="custom", locked=True):
        PeriodicTask.objects.filter(name=f"m3u_account-refresh-{account.id}").delete()

        # Still 24 from the old column default, which would let a later
        # save() schedule an enabled task again.
        changes = {"refresh_interval": 0}
        if account.status in ("error", "fetching", "parsing"):
            # Left by a failed refresh, and no later refresh will clear it.
            changes.update(status="idle", last_message=None)
        M3UAccount.objects.filter(id=account.id).update(**changes)


class Migration(migrations.Migration):

    dependencies = [
        ("m3u", "0019_m3uaccountprofile_exp_date"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(
            remove_custom_account_refresh_task,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
