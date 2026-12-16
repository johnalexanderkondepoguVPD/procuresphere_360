from django.db import migrations


def _create_pg_truncate_trigger(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            """
            CREATE OR REPLACE FUNCTION audit_auditlog_truncate_immutable_fn()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION 'AuditLog records are append-only and immutable (% prohibited).', TG_OP;
            END;
            $$ LANGUAGE plpgsql;

            DROP TRIGGER IF EXISTS audit_auditlog_no_truncate_trg ON audit_auditlog;
            CREATE TRIGGER audit_auditlog_no_truncate_trg
            BEFORE TRUNCATE ON audit_auditlog
            FOR EACH STATEMENT
            EXECUTE FUNCTION audit_auditlog_truncate_immutable_fn();

            DO $$
            BEGIN
                EXECUTE 'REVOKE TRUNCATE ON TABLE audit_auditlog FROM PUBLIC';
                IF current_user <> 'postgres' THEN
                    EXECUTE format('REVOKE TRUNCATE ON TABLE audit_auditlog FROM %I', current_user);
                END IF;
            EXCEPTION
                WHEN insufficient_privilege THEN
                    NULL;
            END;
            $$;
            """
        )


def _drop_pg_truncate_trigger(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            """
            DROP TRIGGER IF EXISTS audit_auditlog_no_truncate_trg ON audit_auditlog;
            DROP FUNCTION IF EXISTS audit_auditlog_truncate_immutable_fn();
            """
        )


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0004_auditlog_immutability_trigger"),
    ]

    operations = [
        migrations.RunPython(_create_pg_truncate_trigger, reverse_code=_drop_pg_truncate_trigger),
    ]
