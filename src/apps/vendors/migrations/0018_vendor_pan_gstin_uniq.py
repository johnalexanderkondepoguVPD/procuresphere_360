from django.db import migrations, models


def deduplicate_pan_and_gstin(apps, schema_editor):
    Vendor = apps.get_model("vendors", "Vendor")
    for field in ("pan_number", "gstin"):
        seen = set()
        qs = (
            Vendor.objects.exclude(**{field: ""})
            .exclude(**{f"{field}__isnull": True})
            .order_by("created_at", "id")
        )
        for vendor in qs:
            val = getattr(vendor, field)
            if val in seen:
                setattr(vendor, field, "")
                vendor.save(update_fields=[field])
            else:
                seen.add(val)


class Migration(migrations.Migration):

    dependencies = [
        ("vendors", "0017_vendor_vendor_non_rejected_email_ci_uniq"),
    ]

    operations = [
        migrations.RunPython(deduplicate_pan_and_gstin, reverse_code=migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="vendor",
            constraint=models.UniqueConstraint(
                fields=("pan_number",),
                condition=models.Q(("pan_number", ""), _negated=True),
                name="vendor_non_empty_pan_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="vendor",
            constraint=models.UniqueConstraint(
                fields=("gstin",),
                condition=models.Q(("gstin", ""), _negated=True),
                name="vendor_non_empty_gstin_uniq",
            ),
        ),
    ]
