from django.db import migrations, models


def _create_pg_audit_trigger(schema_editor, include_actor_role=True):
    if schema_editor.connection.vendor != "postgresql":
        return
    actor_role_clause = (
        "\n                   AND NEW.actor_role IS NOT DISTINCT FROM OLD.actor_role"
        if include_actor_role
        else ""
    )
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            f"""
            CREATE OR REPLACE FUNCTION audit_auditlog_immutable_fn()
            RETURNS TRIGGER AS $$
            BEGIN
                -- The only permitted UPDATE is the referential SET_NULL action on
                -- actor (accounts.User deletion): actor goes non-null -> null and
                -- every other column is unchanged.
                IF TG_OP = 'UPDATE'
                   AND OLD.actor_id IS NOT NULL
                   AND NEW.actor_id IS NULL
                   AND NEW.id IS NOT DISTINCT FROM OLD.id
                   AND NEW.timestamp IS NOT DISTINCT FROM OLD.timestamp
                   AND NEW.action IS NOT DISTINCT FROM OLD.action
                   AND NEW.target_model IS NOT DISTINCT FROM OLD.target_model
                   AND NEW.target_object_id IS NOT DISTINCT FROM OLD.target_object_id
                   AND NEW.previous_state IS NOT DISTINCT FROM OLD.previous_state
                   AND NEW.new_state IS NOT DISTINCT FROM OLD.new_state
                   AND NEW.ip_address IS NOT DISTINCT FROM OLD.ip_address
                   AND NEW.request_id IS NOT DISTINCT FROM OLD.request_id
                   AND NEW.user_agent IS NOT DISTINCT FROM OLD.user_agent{actor_role_clause} THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'AuditLog records are append-only and immutable (% prohibited).', TG_OP;
            END;
            $$ LANGUAGE plpgsql;

            DROP TRIGGER IF EXISTS audit_auditlog_immutable_trg ON audit_auditlog;
            CREATE TRIGGER audit_auditlog_immutable_trg
            BEFORE UPDATE OR DELETE ON audit_auditlog
            FOR EACH ROW
            EXECUTE FUNCTION audit_auditlog_immutable_fn();
            """
        )


def _drop_pg_audit_trigger(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            """
            DROP TRIGGER IF EXISTS audit_auditlog_immutable_trg ON audit_auditlog;
            DROP FUNCTION IF EXISTS audit_auditlog_immutable_fn();
            """
        )


def _recreate_new_trigger(apps, schema_editor):
    _create_pg_audit_trigger(schema_editor, include_actor_role=True)


def _recreate_old_trigger(apps, schema_editor):
    _create_pg_audit_trigger(schema_editor, include_actor_role=False)


def _backfill_actor_role(apps, schema_editor):
    AuditLog = apps.get_model("audit", "AuditLog")
    AuditLog.objects.filter(actor__isnull=True).update(actor_role="SYSTEM")

    qs = (
        AuditLog.objects.filter(actor__isnull=False)
        .select_related("actor", "actor__role")
        .only("id", "actor_id", "actor__is_superuser", "actor__role__code")
    )
    batch = []
    for entry in qs.iterator(chunk_size=500):
        actor = entry.actor
        role_code = getattr(getattr(actor, "role", None), "code", None)
        if role_code:
            entry.actor_role = str(role_code)
        elif getattr(actor, "is_superuser", False):
            entry.actor_role = "SUPER_ADMIN"
        else:
            entry.actor_role = "USER"
        batch.append(entry)
        if len(batch) >= 500:
            AuditLog.objects.bulk_update(batch, ["actor_role"])
            batch.clear()
    if batch:
        AuditLog.objects.bulk_update(batch, ["actor_role"])


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("audit", "0005_auditlog_truncate_trigger"),
    ]

    operations = [
        migrations.RunPython(_drop_pg_audit_trigger, _recreate_old_trigger),
        migrations.AddField(
            model_name="auditlog",
            name="actor_role",
            field=models.CharField(blank=True, db_index=True, default="", max_length=50),
        ),
        migrations.RunPython(_backfill_actor_role, _noop),
        migrations.RunPython(_recreate_new_trigger, _drop_pg_audit_trigger),
    ]
