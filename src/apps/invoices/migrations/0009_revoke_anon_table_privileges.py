import re

from django.apps import apps as django_apps
from django.db import migrations


def revoke_anon_privileges_postgres(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    table_names = sorted(
        {
            model._meta.db_table
            for model in django_apps.get_models(include_auto_created=True)
            if model._meta.managed
            and model._meta.db_table
            and re.fullmatch(r"[A-Za-z0-9_]+", model._meta.db_table)
        }
    )
    if not table_names:
        return

    sql_list = ", ".join(f"'{name}'" for name in table_names)
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            f"""
            DO $$
            DECLARE
                tbl text;
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                    RETURN;
                END IF;

                FOR tbl IN
                    SELECT tablename
                    FROM pg_tables
                    WHERE schemaname = 'public'
                      AND tablename IN ({sql_list})
                LOOP
                    BEGIN
                        EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM anon', tbl);
                    EXCEPTION
                        WHEN insufficient_privilege THEN
                            NULL;
                    END;
                END LOOP;
            END $$;
            """
        )


class Migration(migrations.Migration):

    dependencies = [
        ("invoices", "0008_add_supplierinvoice_user_fks"),
    ]

    operations = [
        migrations.RunPython(
            revoke_anon_privileges_postgres,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
