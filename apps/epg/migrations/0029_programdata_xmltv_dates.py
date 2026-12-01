"""Convert dashed guide dates in ProgramData to XMLTV form.

Schedules Direct and some XMLTV original-air-date values were stored as
YYYY-MM-DD (or YYYY-MM-DD hh:mm:ss). The XMLTV DTD requires the compact
form, so new ingest writes YYYYMMDD / YYYYMMDDhhmmss. This migration
updates rows written before that change so the MD5 cache path can keep
copying stored properties without converting on every refresh.
"""

from django.db import migrations


def _to_xmltv_date(value):
    """Match apps.epg.utils.to_xmltv_date (kept inline for migration isolation)."""
    if not isinstance(value, str) or not value.isascii():
        return value
    size = len(value)
    if value[4:5] != "-" or value[7:8] != "-":
        return value
    if size == 10:
        digits = value[:4] + value[5:7] + value[8:]
    elif size == 19 or size == 16:
        if value[10] not in " T" or value[13] != ":":
            return value
        if size == 19 and value[16] != ":":
            return value
        digits = (
            value[:4] + value[5:7] + value[8:10]
            + value[11:13] + value[14:16] + value[17:]
        )
    else:
        return value
    return digits if digits.isdigit() else value


def _normalize_custom_properties(custom_props):
    """Return updated props when a dashed date changes, else None."""
    if not isinstance(custom_props, dict):
        return None

    changed = False
    updated = dict(custom_props)

    date_value = updated.get('date')
    converted_date = _to_xmltv_date(date_value)
    if converted_date != date_value:
        updated['date'] = converted_date
        changed = True

    details = updated.get('previously_shown_details')
    if isinstance(details, dict):
        start = details.get('start')
        converted_start = _to_xmltv_date(start)
        if converted_start != start:
            updated['previously_shown_details'] = {**details, 'start': converted_start}
            changed = True

    return updated if changed else None


def convert_programdata_dates_to_xmltv_form(apps, schema_editor):
    ProgramData = apps.get_model('epg', 'ProgramData')
    batch = []
    updated_count = 0
    scanned = 0

    qs = (
        ProgramData.objects.exclude(custom_properties=None)
        .only('id', 'custom_properties')
        .iterator(chunk_size=2000)
    )
    for program in qs:
        scanned += 1
        new_props = _normalize_custom_properties(program.custom_properties)
        if new_props is None:
            continue
        program.custom_properties = new_props
        batch.append(program)
        if len(batch) >= 500:
            ProgramData.objects.bulk_update(batch, ['custom_properties'])
            updated_count += len(batch)
            batch = []

    if batch:
        ProgramData.objects.bulk_update(batch, ['custom_properties'])
        updated_count += len(batch)

    print(
        f"Converted dashed guide dates on {updated_count} ProgramData row(s) "
        f"(scanned {scanned})."
    )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('epg', '0028_programdata_epg_end_index'),
    ]

    operations = [
        migrations.RunPython(convert_programdata_dates_to_xmltv_form, noop_reverse),
    ]
