from django.db import migrations


def add_fks_postgres(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint c
                    JOIN pg_class t ON c.conrelid = t.oid
                    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(c.conkey)
                    WHERE t.relname = 'invoices_supplierinvoice'
                      AND c.contype = 'f'
                      AND a.attname = 'approved_by_id'
                ) THEN
                    ALTER TABLE invoices_supplierinvoice
                        ADD CONSTRAINT invoices_supplierinvoice_approved_by_id_fk
                        FOREIGN KEY (approved_by_id)
                        REFERENCES accounts_user(id)
                        ON DELETE SET NULL
                        DEFERRABLE INITIALLY DEFERRED;
                END IF;

                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint c
                    JOIN pg_class t ON c.conrelid = t.oid
                    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(c.conkey)
                    WHERE t.relname = 'invoices_supplierinvoice'
                      AND c.contype = 'f'
                      AND a.attname = 'rejected_by_id'
                ) THEN
                    ALTER TABLE invoices_supplierinvoice
                        ADD CONSTRAINT invoices_supplierinvoice_rejected_by_id_fk
                        FOREIGN KEY (rejected_by_id)
                        REFERENCES accounts_user(id)
                        ON DELETE SET NULL
                        DEFERRABLE INITIALLY DEFERRED;
                END IF;
            END $$;
            """
        )


def drop_fks_postgres(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            ALTER TABLE invoices_supplierinvoice
                DROP CONSTRAINT IF EXISTS invoices_supplierinvoice_approved_by_id_fk;
            ALTER TABLE invoices_supplierinvoice
                DROP CONSTRAINT IF EXISTS invoices_supplierinvoice_rejected_by_id_fk;
            """
        )


class Migration(migrations.Migration):

    dependencies = [
        ("invoices", "0007_enforce_supplierinvoice_not_null"),
        ("accounts", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(add_fks_postgres, reverse_code=drop_fks_postgres),
    ]
