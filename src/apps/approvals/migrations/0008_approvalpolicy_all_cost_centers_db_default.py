from django.db import migrations


def set_pg_defaults(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            ALTER TABLE approvals_approvalpolicy
                ALTER COLUMN all_cost_centers SET DEFAULT FALSE,
                ALTER COLUMN all_departments SET DEFAULT FALSE;
            """
        )


def drop_pg_defaults(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            ALTER TABLE approvals_approvalpolicy
                ALTER COLUMN all_cost_centers DROP DEFAULT,
                ALTER COLUMN all_departments DROP DEFAULT;
            """
        )


class Migration(migrations.Migration):

    dependencies = [
        ("approvals", "0007_update_pr_step2_to_proc_mgr"),
    ]

    operations = [
        migrations.RunPython(set_pg_defaults, reverse_code=drop_pg_defaults),
    ]
