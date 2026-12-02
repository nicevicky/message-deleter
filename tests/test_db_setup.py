"""Unit tests for the idempotent schema runner (no database required)."""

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
        self.assertIn("DATABASE_URL", message)
        self.assertIn("/run-migration", message)
        self.assertNotIn("PGRST205", message)

    def test_repair_is_a_noop_without_database_url(self):
        import os
        original = {name: os.environ.pop(name, None) for name in db_setup._URL_VARS}
        try:
            self.assertFalse(db_setup.repair_once("groups"))
        finally:
            for name, value in original.items():
                if value is not None:
                    os.environ[name] = value


class ExpectedTablesTests(unittest.TestCase):
    def test_lists_schema_tables(self):
        tables = db_setup.expected_tables()
        self.assertIn("groups", tables)
        self.assertIn("group_stats_daily", tables)
        self.assertIn("scheduled_posts", tables)


class DatabaseUrlTests(unittest.TestCase):
    def test_normalises_postgres_scheme(self):
        url = db_setup.database_url("postgres://u:p@host:5432/db")
        self.assertTrue(url.startswith("postgresql://"))

    def test_drops_pooler_hints(self):
        url = db_setup.database_url(
            "postgresql://u:p@host:6543/db?sslmode=require&pgbouncer=true")
        self.assertIn("sslmode=require", url)
        self.assertNotIn("pgbouncer", url)

    def test_bad_scheme_is_rejected(self):
        with self.assertRaises(db_setup.SchemaError):
            db_setup.database_url("mysql://user:pass@host/db")


if __name__ == "__main__":
    unittest.main()
