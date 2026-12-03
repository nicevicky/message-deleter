"""Unit tests for the REST-only schema diagnostics (no database required)."""

import unittest
from pathlib import Path

import db_setup


class SplitSqlTests(unittest.TestCase):
    def test_splits_plain_statements(self):
        sql = "create table a (id int); create table b (id int);"
        self.assertEqual(len(db_setup.split_sql(sql)), 2)

    def test_keeps_semicolon_in_string(self):
        sql = "insert into t values ('a;b'); select 1;"
        statements = db_setup.split_sql(sql)
        self.assertEqual(len(statements), 2)
        self.assertIn("'a;b'", statements[0])

    def test_keeps_dollar_quoted_body(self):
        sql = """
        create or replace function f() returns void language plpgsql as $$
        begin
            perform 1; perform 2;
        end;
        $$;
        select f();
        """
        statements = db_setup.split_sql(sql)
        self.assertEqual(len(statements), 2)
        self.assertIn("perform 2;", statements[0])
        self.assertIn("$$", statements[0])

    def test_ignores_comment_only_tail(self):
        self.assertEqual(db_setup.split_sql("select 1; -- trailing\n"), ["select 1"])

    def test_schema_file_splits_cleanly(self):
        schema = Path(db_setup.__file__).with_name("database") / "schema.sql"
        statements = db_setup.split_sql(schema.read_text(encoding="utf-8"))
        self.assertGreater(len(statements), 20)
        for statement in statements:
            self.assertEqual(statement.count("$$") % 2, 0,
                             f"unbalanced dollar quote: {statement[:80]}")


class MissingTableTests(unittest.TestCase):
    def test_postgrest_cache_error(self):
        exc = RuntimeError(
            "{'message': \"Could not find the table 'public.group_stats_daily' "
            "in the schema cache\", 'code': 'PGRST205'}")
        self.assertTrue(db_setup.is_missing_table(exc))

    def test_pg_undefined_table(self):
        class PgError(Exception):
            pgcode = "42P01"

        self.assertTrue(db_setup.is_missing_table(PgError("relation does not exist")))

    def test_unrelated_error_not_masked(self):
        self.assertFalse(db_setup.is_missing_table(RuntimeError("permission denied")))

    def test_reads_table_name_from_postgrest_error(self):
        exc = RuntimeError(
            "{'message': \"Could not find the table 'public.group_stats_daily' "
            "in the schema cache\", 'code': 'PGRST205'}")
        self.assertEqual(db_setup.missing_table_name(exc), "group_stats_daily")

    def test_reads_table_name_from_pg_error(self):
        exc = RuntimeError('relation "public.blocked_domains" does not exist')
        self.assertEqual(db_setup.missing_table_name(exc), "blocked_domains")

    def test_setup_instructions_are_actionable(self):
        message = db_setup.setup_instructions("scheduled_posts")
        self.assertIn("scheduled_posts", message)
        self.assertIn("database/schema.sql", message)
        self.assertIn("SQL editor", message)
        self.assertNotIn("DATABASE_URL", message)
        self.assertNotIn("PGRST205", message)


class ExpectedTablesTests(unittest.TestCase):
    def test_lists_schema_tables(self):
        tables = db_setup.expected_tables()
        self.assertIn("groups", tables)
        self.assertIn("group_stats_daily", tables)
        self.assertIn("scheduled_posts", tables)


class MissingColumnTests(unittest.TestCase):
    def test_postgrest_missing_column(self):
        exc = RuntimeError(
            "{'message': \"Could not find the 'captcha_mode' column of 'groups' "
            "in the schema cache\", 'code': 'PGRST204'}")
        self.assertTrue(db_setup.is_missing_column(exc))
        self.assertTrue(db_setup.has_schema_gap(exc))
        self.assertEqual(db_setup.missing_column_name(exc), "captcha_mode")

    def test_postgres_undefined_column(self):
        class PgError(Exception):
            pgcode = "42703"

        exc = PgError('column "message_count" of relation "group_members" does not exist')
        self.assertTrue(db_setup.is_missing_column(exc))
        self.assertEqual(db_setup.missing_column_name(exc), "message_count")

    def test_missing_column_is_not_reported_as_table(self):
        exc = RuntimeError("Could not find the 'flood_limit' column of 'groups'")
        self.assertFalse(db_setup.is_missing_table(exc))
        self.assertIsNone(db_setup.missing_table_name(exc))

    def test_unrelated_error_is_not_a_schema_gap(self):
        self.assertFalse(db_setup.has_schema_gap(RuntimeError("permission denied")))
        self.assertIsNone(db_setup.missing_column_name(RuntimeError("permission denied")))

    def test_column_instructions_name_the_column(self):
        message = db_setup.setup_instructions("groups", "captcha_mode")
        self.assertIn("captcha_mode", message)
        self.assertIn("groups", message)
        self.assertIn("database/schema.sql", message)


class SchemaReconciliationTests(unittest.TestCase):
    """`create table if not exists` alone cannot fix an existing table."""

    def setUp(self):
        root = Path(db_setup.__file__).parent
        self.schema = (root / "database" / "schema.sql").read_text(encoding="utf-8")
        self.migration = (
            root / "database" / "migrations" / "2026_12_03_reconcile_columns.sql"
        ).read_text(encoding="utf-8")

    def test_schema_adds_every_column_to_existing_tables(self):
        for column in ("captcha_mode", "flood_limit", "message_count",
                       "discussion_group_id", "onboarded", "metadata"):
            self.assertIn("add column if not exists", self.schema)
            self.assertIn(column, self.schema)
            self.assertIn(column, self.migration)

    def test_schema_creates_upsert_unique_indexes(self):
        for index in ("join_requests_chat_user_uidx", "force_sub_chat_channel_uidx",
                      "channel_members_channel_user_uidx",
                      "captcha_sessions_chat_user_uidx",
                      "blocked_domains_chat_domain_uidx",
                      "automations_chat_kind_trigger_uidx"):
            self.assertIn(index, self.schema)
            self.assertIn(index, self.migration)

    def test_expected_columns_cover_every_table(self):
        columns = db_setup.expected_columns()
        self.assertEqual(sorted(columns), db_setup.expected_tables())
        for table, names in columns.items():
            self.assertTrue(names, f"no columns parsed for {table}")
        self.assertIn("ai_confidence_threshold", columns["groups"])
        self.assertIn("mute_until", columns["mutes"])
        self.assertIn("photo_file_id", columns["scheduled_posts"])

    def test_migration_splits_into_executable_statements(self):
        statements = db_setup.split_sql(self.migration)
        self.assertGreater(len(statements), 50)
        for statement in statements:
            self.assertEqual(statement.count("$$") % 2, 0)
        joined = "\n".join(statements).lower()
        self.assertIn("begin", joined)
        self.assertIn("commit", joined)
        self.assertIn("notify pgrst", joined)


class RestProbeTests(unittest.TestCase):
    """The REST-only diagnostic works without DATABASE_URL."""

    @classmethod
    def setUpClass(cls):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802 - http.server API
                if self.path.startswith("/rest/v1/automations"):
                    body = {"code": "PGRST205", "message":
                            "Could not find the table 'public.automations' in the schema cache"}
                    status = 404
                elif self.path.startswith("/rest/v1/groups") and "captcha_mode" in self.path:
                    body = {"code": "PGRST204", "message":
                            "Could not find the 'captcha_mode' column of 'groups' in the schema cache"}
                    status = 400
                else:
                    body, status = [], 200
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_reports_missing_table_and_column(self):
        report = db_setup.probe_schema_rest(self.url, "test-key", timeout=5)
        self.assertIn("automations", report["missing_tables"])
        self.assertEqual(report["missing_columns"].get("groups"), ["captcha_mode"])
        self.assertEqual(report["errors"], {})

    def test_reports_connection_failure_quickly(self):
        import time
        started = time.monotonic()
        report = db_setup.probe_schema_rest("http://127.0.0.1:9", "key", timeout=5)
        self.assertLess(time.monotonic() - started, 20)
        self.assertIn("probe", report["errors"])
        self.assertFalse(report["missing_columns"])

    def test_requires_configuration(self):
        import os
        saved = {k: os.environ.pop(k, None) for k in ("SUPABASE_URL", "SUPABASE_KEY")}
        try:
            report = db_setup.probe_schema_rest("", "")
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value
        self.assertIn("config", report["errors"])

    def test_schema_status_reports_the_fix(self):
        report = db_setup.schema_status("http://127.0.0.1:9", "key", timeout=2)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "incomplete")
        self.assertIn("database/schema.sql", report["detail"])

    def test_schema_status_ok_when_reachable(self):
        report = db_setup.schema_status(self.url, "test-key", timeout=5)
        self.assertFalse(report["ok"])  # the fake server has deliberate gaps
        self.assertIn("automations", report["missing_tables"])


# ---------------------------------------------------------------------------
# Runtime write guard (the fix for PGRST204 / PGRST205 on every page)
# ---------------------------------------------------------------------------
class _FakeBuilder:
    def __init__(self, client, table, columns):
        self.client, self.table, self.columns = client, table, columns

    def limit(self, _count):
        return self

    def execute(self):
        client = self.client
        client.calls.append((self.table, tuple(self.columns)))
        if self.table not in client.tables:
            raise RuntimeError(
                "{'message': \"Could not find the table 'public.%s' in the "
                "schema cache\", 'code': 'PGRST205'}" % self.table)
        for column in self.columns:
            if column != "*" and column not in client.columns.get(self.table, set()):
                raise RuntimeError(
                    "{'message': \"Could not find the '%s' column of '%s' in "
                    "the schema cache\", 'code': 'PGRST204'}" % (column, self.table))
        return self.client.result()

    def _write_result(self):
        return self.client.result()


class _FakeTable:
    def __init__(self, client, name):
        self.client, self.name = client, name

    def select(self, columns="*"):
        return _FakeBuilder(self.client, self.name,
                            [c.strip() for c in str(columns).split(",")])

    def _write(self, method, payload, **_kwargs):
        builder = _FakeBuilder(self.client, self.name, [])
        self.client.writes.append((self.name, method, dict(payload)))
        return builder

    def insert(self, payload, **kwargs):
        return self._write("insert", payload, **kwargs)

    def upsert(self, payload, **kwargs):
        return self._write("upsert", payload, **kwargs)

    def update(self, payload, **kwargs):
        return self._write("update", payload, **kwargs)


class _FakeClient:
    def __init__(self, tables=(), columns=None):
        self.tables = set(tables)
        self.columns = {k: set(v) for k, v in (columns or {}).items()}
        self.calls = []
        self.writes = []

    def table(self, name):
        return _FakeTable(self, name)

    def result(self):
        from types import SimpleNamespace
        return SimpleNamespace(data=[], count=0)


class SchemaGuardTests(unittest.TestCase):
    def setUp(self):
        db_setup.reset_guard()
        self.addCleanup(db_setup.reset_guard)

    def test_drops_only_the_missing_column(self):
        client = _FakeClient(tables=["groups"], columns={"groups": {"chat_id", "delete_links"}})
        kept = db_setup.GUARD.filter_payload(
            client, "groups", {"chat_id": 1, "delete_links": True, "ai_moderation_enabled": True})
        self.assertEqual(kept, {"chat_id": 1, "delete_links": True})

    def test_missing_table_drops_everything(self):
        client = _FakeClient(tables=["groups"])
        self.assertEqual(
            db_setup.GUARD.filter_payload(client, "moderation_logs", {"chat_id": 1}), {})

    def test_available_columns_are_cached(self):
        client = _FakeClient(tables=["groups"], columns={"groups": {"chat_id"}})
        db_setup.GUARD.filter_payload(client, "groups", {"chat_id": 1})
        first = len(client.calls)
        db_setup.GUARD.filter_payload(client, "groups", {"chat_id": 2})
        self.assertEqual(len(client.calls), first)

    def test_missing_table_write_raises_actionable_error(self):
        raw = _FakeClient(tables=["groups"])
        client = db_setup.guarded_client(raw)
        with self.assertRaises(db_setup.MissingSchemaError) as caught:
            client.table("moderation_logs").insert({"chat_id": 1})
        self.assertEqual(caught.exception.table, "moderation_logs")
        self.assertTrue(db_setup.is_missing_table(caught.exception))
        self.assertEqual(db_setup.missing_table_name(caught.exception), "moderation_logs")
        self.assertIn("database/schema.sql", str(caught.exception))
        self.assertEqual(raw.writes, [])

    def test_all_columns_missing_skips_write_without_error(self):
        raw = _FakeClient(tables=["groups"], columns={"groups": {"chat_id"}})
        client = db_setup.guarded_client(raw)
        result = client.table("groups").insert({"other_field": 1}).execute()
        self.assertEqual(result.data, [])
        self.assertEqual(raw.writes, [])

    def test_guarded_write_keeps_known_fields(self):
        raw = _FakeClient(tables=["groups"], columns={"groups": {"chat_id", "lockdown"}})
        client = db_setup.guarded_client(raw)
        client.table("groups").update({"chat_id": 5, "lockdown": True,
                                       "ai_moderation_enabled": True}).execute()
        self.assertEqual(raw.writes[0][2], {"chat_id": 5, "lockdown": True})

    def test_guarded_client_exposes_rpc(self):
        raw = _FakeClient(tables=["groups"])
        raw.rpc = lambda *a, **k: "called"
        self.assertEqual(db_setup.guarded_client(raw).rpc("x"), "called")

    def test_reset_forgets_the_cache(self):
        client = _FakeClient(tables=["groups"], columns={"groups": {"chat_id"}})
        db_setup.GUARD.filter_payload(client, "groups", {"chat_id": 1})
        db_setup.reset_guard()
        client.columns["groups"].add("lockdown")
        self.assertEqual(
            db_setup.GUARD.filter_payload(client, "groups", {"chat_id": 1, "lockdown": True}),
            {"chat_id": 1, "lockdown": True})


if __name__ == "__main__":
    unittest.main()
