from importlib import import_module
from io import StringIO
from unittest.mock import MagicMock

import pytest
from django.core.management import call_command


def _mock_schema_editor(vendor):
    cursor = MagicMock()
    cursor.__enter__ = MagicMock(return_value=cursor)
    cursor.__exit__ = MagicMock(return_value=False)
    schema_editor = MagicMock()
    schema_editor.connection.vendor = vendor
    schema_editor.connection.cursor.return_value = cursor
    return schema_editor, cursor


def test_approvals_0008_sets_and_drops_pg_defaults():
    mod = import_module("apps.approvals.migrations.0008_approvalpolicy_all_cost_centers_db_default")
    assert all(op.reversible for op in mod.Migration.operations)

    sqlite_editor, sqlite_cursor = _mock_schema_editor("sqlite")
    mod.set_pg_defaults(None, sqlite_editor)
    mod.drop_pg_defaults(None, sqlite_editor)
    sqlite_cursor.execute.assert_not_called()

    pg_editor, pg_cursor = _mock_schema_editor("postgresql")
    mod.set_pg_defaults(None, pg_editor)
    assert pg_cursor.execute.call_count == 1
    set_sql = pg_cursor.execute.call_args[0][0]
    assert "ALTER TABLE approvals_approvalpolicy" in set_sql
    assert "ALTER COLUMN all_cost_centers SET DEFAULT FALSE" in set_sql
    assert "ALTER COLUMN all_departments SET DEFAULT FALSE" in set_sql

    pg_cursor.execute.reset_mock()
    mod.drop_pg_defaults(None, pg_editor)
    assert pg_cursor.execute.call_count == 1
    drop_sql = pg_cursor.execute.call_args[0][0]
    assert "ALTER TABLE approvals_approvalpolicy" in drop_sql
    assert "ALTER COLUMN all_cost_centers DROP DEFAULT" in drop_sql
    assert "ALTER COLUMN all_departments DROP DEFAULT" in drop_sql


def test_invoices_0009_revokes_anon_privileges_on_postgresql():
    mod = import_module("apps.invoices.migrations.0009_revoke_anon_table_privileges")
    assert all(op.reversible for op in mod.Migration.operations)

    sqlite_editor, sqlite_cursor = _mock_schema_editor("sqlite")
    mod.revoke_anon_privileges_postgres(None, sqlite_editor)
    sqlite_cursor.execute.assert_not_called()

    pg_editor, pg_cursor = _mock_schema_editor("postgresql")
    mod.revoke_anon_privileges_postgres(None, pg_editor)
    assert pg_cursor.execute.call_count == 1
    sql = pg_cursor.execute.call_args[0][0]
    assert "rolname = 'anon'" in sql
    assert "REVOKE ALL PRIVILEGES ON TABLE public.%I FROM anon" in sql
    assert "'invoices_supplierinvoice'" in sql
    assert "'approvals_approvalpolicy'" in sql


@pytest.mark.django_db
def test_no_model_migration_drift():
    out = StringIO()
    call_command("makemigrations", "--check", "--dry-run", stdout=out)
    assert "No changes detected" in out.getvalue()
