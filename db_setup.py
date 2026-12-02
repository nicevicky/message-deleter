"""Idempotent schema runner for the GroupPilot Supabase/PostgreSQL database.

Supabase's REST API cannot execute DDL, so creating tables has to happen over
a real PostgreSQL connection. This module:

* splits ``database/schema.sql`` into individual statements (dollar-quoted
  function bodies, strings and comments included),
* runs every statement with ``IF NOT EXISTS`` semantics, so existing tables are
  left untouched and only missing ones are created,
* applies ``database/migrations/*.sql`` exactly once each, tracked in
  ``public.schema_migrations``,
* asks PostgREST to reload its schema cache at the end, which removes the
  ``PGRST205 ... could not find the table in the schema cache`` error,
* can be used from the CLI, from the ``/run-migration`` endpoint, or
  automatically at application startup (``AUTO_MIGRATE``).

Connection string: set ``DATABASE_URL`` (Supabase dashboard → Project
Settings → Database → Connection string → URI) to the **direct** or **session
pooler** connection, and include the database password.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
SCHEMA_FILE = BASE_DIR / "database" / "schema.sql"
MIGRATIONS_DIR = BASE_DIR / "database" / "migrations"

_URL_VARS = (
    "DATABASE_URL",
    "POSTGRES_URL",
    "SUPABASE_DB_URL",
    "SUPABASE_DATABASE_URL",
)

# PostgREST's "table not in schema cache" and PostgreSQL's "undefined table".
MISSING_TABLE_MARKERS = (
    "PGRST205",
    "42P01",
    "Could not find the table",
    "could not find the table",
    "does not exist",
)

# Statement ran fine, nothing to do (object already present).
SKIP_CODES = {"42P07", "42710", "42P06", "42723"}

_BOOTSTRAP_SQL = """
create table if not exists public.schema_migrations (
    name       text primary key,
    applied_at timestamptz not null default now()
);
"""


class SchemaError(RuntimeError):
    """Raised when no database connection can be established or configured."""


def is_missing_table(exc: BaseException) -> bool:
    """True when ``exc`` means "that table is not there yet".

    Covers PostgREST's cached-schema error (PGRST205), PostgreSQL's undefined
    table (42P01) and the matching human-readable messages.
    """
    text = f"{type(exc).__name__}: {exc}"
    code = getattr(exc, "code", None) or getattr(exc, "pgcode", None)
    if isinstance(code, str) and code in ("PGRST205", "42P01"):
        return True
    return any(marker in text for marker in MISSING_TABLE_MARKERS)


_MISSING_TABLE_RE = re.compile(
    r"(?:table|relation)\s+['\"]?(?:public\.)?([a-z0-9_]+)", re.I)


def missing_table_name(exc: BaseException) -> Optional[str]:
    """Extract the table name from a missing-table error, if it names one."""
    if not is_missing_table(exc):
        return None
    match = _MISSING_TABLE_RE.search(str(exc))
    return match.group(1).lower() if match else None


def setup_instructions(table: Optional[str] = None) -> str:
    """Human-readable, actionable message for a missing table."""
    subject = (f"Table public.{table} is missing" if table
               else "The database schema is out of date")
    return (
        f"{subject}. Add DATABASE_URL (Supabase → Project Settings → Database → "
        "Connection string → URI) to the environment and restart the app, or call "
        "GET /run-migration with the X-Cron-Secret header to create every missing "
        "table. Existing tables and rows are never changed."
    )


# ---------------------------------------------------------------------------
# Connection URL handling
# ---------------------------------------------------------------------------
def database_url(explicit: Optional[str] = None) -> Optional[str]:
    """Return the configured PostgreSQL URL, normalised for the drivers."""
    raw = explicit
    if not raw:
        for name in _URL_VARS:
            value = os.getenv(name)
            if value and value.strip():
                raw = value.strip()
                break
    if not raw:
        return None
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    if not raw.startswith(("postgresql://", "postgres://")):
        raise SchemaError(
            "DATABASE_URL must be a postgresql:// connection string "
            "(Supabase → Project Settings → Database → Connection string)."
        )
    # psycopg2 does not understand Supabase's pooler hints.
    parts = urlsplit(raw)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k not in ("pgbouncer", "connection_limit", "pool_mode")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _connect(url: str):
    """Open a connection, preferring psycopg2 and falling back to pg8000."""
    try:
        import psycopg2  # type: ignore
    except ImportError:
        psycopg2 = None  # type: ignore

    if psycopg2 is not None:
        conn = psycopg2.connect(url, connect_timeout=15)
        conn.autocommit = True
        return conn, "psycopg2"

    try:
        import pg8000.dbapi as pg8000  # type: ignore
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise SchemaError(
            "No PostgreSQL driver is installed. Add `psycopg2-binary` to "
            "requirements.txt (or `pip install pg8000`) and retry."
        ) from exc

    parts = urlsplit(url)
    params: Dict[str, Any] = {
        "user": parts.username or os.getenv("USER", "postgres"),
        "password": parts.password or "",
        "host": parts.hostname or "localhost",
        "port": int(parts.port or 5432),
        "database": (parts.path or "/postgres").lstrip("/") or "postgres",
    }
    sslmode = dict(parse_qsl(parts.query)).get("sslmode", "")
    if sslmode in ("require", "verify-ca", "verify-full") or (
        params["host"].endswith("supabase.co")
    ):
        import ssl

        context = ssl.create_default_context()
        if sslmode in ("require", ""):
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        params["ssl_context"] = context
    conn = pg8000.connect(**params)
    try:
        conn.autocommit = True
    except Exception:  # pragma: no cover - driver differences
        pass
    return conn, "pg8000"


# ---------------------------------------------------------------------------
# SQL splitting
# ---------------------------------------------------------------------------
_DOLLAR_TAG = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$")


def split_sql(sql: str) -> List[str]:
    """Split a SQL script on top-level semicolons.

    Handles ``--`` and ``/* */`` comments, single/double quoted strings and
    dollar-quoted blocks such as ``$$ ... $$`` used by plpgsql functions.
    """
    statements: List[str] = []
    buffer: List[str] = []
    i, length = 0, len(sql)

    while i < length:
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            end = length if end == -1 else end
            buffer.append(sql[i:end])
            i = end
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            end = length if end == -1 else end + 2
            buffer.append(sql[i:end])
            i = end
            continue

        char = sql[i]
        if char == "'":
            end = i + 1
            while end < length:
                if sql[end] == "'":
                    if end + 1 < length and sql[end + 1] == "'":
                        end += 2
                        continue
                    end += 1
                    break
                end += 1
            buffer.append(sql[i:end])
            i = end
            continue
        if char == '"':
            end = sql.find('"', i + 1)
            end = length if end == -1 else end + 1
            buffer.append(sql[i:end])
            i = end
            continue
        if char == "$":
            match = _DOLLAR_TAG.match(sql, i)
            if match:
                tag = match.group(0)
                end = sql.find(tag, i + len(tag))
                end = length if end == -1 else end + len(tag)
                buffer.append(sql[i:end])
                i = end
                continue
        if char == ";":
            statement = "".join(buffer).strip()
            if _has_sql(statement):
                statements.append(statement)
            buffer = []
            i += 1
            continue

        buffer.append(char)
        i += 1

    tail = "".join(buffer).strip()
    if _has_sql(tail):
        statements.append(tail)
    return statements


def _has_sql(statement: str) -> bool:
    body = re.sub(r"/\*.*?\*/", " ", statement, flags=re.S)
    body = re.sub(r"--[^\n]*", " ", body)
    return bool(body.strip())


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
def _error_code(exc: BaseException) -> str:
    return str(getattr(exc, "pgcode", None) or getattr(exc, "code", "") or "")


def _run_script(conn, sql: str) -> Dict[str, Any]:
    applied = skipped = 0
    errors: List[Dict[str, str]] = []
    statements = split_sql(sql)

    for statement in statements:
        cursor = conn.cursor()
        try:
            cursor.execute(statement)
            applied += 1
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            if _error_code(exc) in SKIP_CODES:
                skipped += 1
            else:
                errors.append({
                    "statement": " ".join(statement.split())[:180],
                    "error": str(exc).strip()[:400],
                    "code": _error_code(exc),
                })
        finally:
            try:
                cursor.close()
            except Exception:  # pragma: no cover
                pass

    return {"statements": len(statements), "applied": applied,
            "skipped": skipped, "errors": errors}


def table_names(conn) -> List[str]:
    cursor = conn.cursor()
    try:
        cursor.execute(
            "select table_name from information_schema.tables "
            "where table_schema = 'public' order by table_name"
        )
        rows = cursor.fetchall()
        return [row[0] for row in rows]
    finally:
        try:
            cursor.close()
        except Exception:  # pragma: no cover
            pass


def expected_tables(sql: Optional[str] = None) -> List[str]:
    """Every ``create table ... public.<name>`` target in the schema file."""
    text = sql if sql is not None else SCHEMA_FILE.read_text(encoding="utf-8")
    return sorted(set(re.findall(
        r"create\s+table\s+(?:if\s+not\s+exists\s+)?public\.([a-z0-9_]+)",
        text, flags=re.I)))


def _migration_files() -> List[Path]:
    if not MIGRATIONS_DIR.is_dir():
        return []
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def _applied_migrations(conn) -> set:
    cursor = conn.cursor()
    try:
        cursor.execute("select name from public.schema_migrations")
        return {row[0] for row in cursor.fetchall()}
    except Exception:
        return set()
    finally:
        try:
            cursor.close()
        except Exception:  # pragma: no cover
            pass


def _record_migration(conn, name: str) -> None:
    cursor = conn.cursor()
    try:
        cursor.execute(
            "insert into public.schema_migrations (name) values (%s) "
            "on conflict (name) do nothing", (name,))
    finally:
        try:
            cursor.close()
        except Exception:  # pragma: no cover
            pass


def ensure_schema(url: Optional[str] = None, include_migrations: bool = True,
                  sql: Optional[str] = None) -> Dict[str, Any]:
    """Create every missing table/index/function, then apply new migrations.

    Safe to call repeatedly: existing tables and applied migrations are
    skipped. Never drops or re-seeds data.
    """
    target = database_url(url)
    if not target:
        raise SchemaError(
            "DATABASE_URL is not set. Add the Supabase PostgreSQL connection "
            "string (Project Settings → Database → Connection string → URI)."
        )

    report: Dict[str, Any] = {
        "ok": True, "applied": 0, "skipped": 0, "errors": [],
        "created_tables": [], "migrations": [], "tables": [],
    }

    conn, driver = _connect(target)
    report["driver"] = driver
    try:
        bootstrap = _run_script(conn, _BOOTSTRAP_SQL)
        report["errors"].extend(bootstrap["errors"])
        before = set(table_names(conn))

        schema_sql = sql if sql is not None else SCHEMA_FILE.read_text(encoding="utf-8")
        result = _run_script(conn, schema_sql)
        report["applied"] += result["applied"]
        report["skipped"] += result["skipped"]
        report["errors"].extend(result["errors"])

        if include_migrations and sql is None:
            applied_names = _applied_migrations(conn)
            for path in _migration_files():
                if path.name in applied_names:
                    report["migrations"].append({"name": path.name, "state": "already applied"})
                    continue
                run = _run_script(conn, path.read_text(encoding="utf-8"))
                report["applied"] += run["applied"]
                report["skipped"] += run["skipped"]
                report["errors"].extend(run["errors"])
                if run["errors"]:
                    report["migrations"].append({"name": path.name, "state": "failed",
                                                 "errors": run["errors"][:3]})
                else:
                    _record_migration(conn, path.name)
                    report["migrations"].append({"name": path.name, "state": "applied"})

        report["tables"] = table_names(conn)
        after = set(report["tables"])
        report["created_tables"] = sorted(after - before)
        report["missing_tables"] = sorted(set(expected_tables()) - after)

        # Make PostgREST drop the stale schema cache (PGRST205).
        cursor = conn.cursor()
        try:
            cursor.execute("notify pgrst, 'reload schema'")
            cursor.execute("select 1")
        finally:
            try:
                cursor.close()
            except Exception:  # pragma: no cover
                pass
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover
            pass

    report["ok"] = not report["errors"] and not report.get("missing_tables")
    return report


_auto_applied = False
_repair_lock = threading.Lock()
_last_repair = {"at": 0.0, "ok": False, "table": None}


def repair_once(table: Optional[str] = None, cooldown: float = 300.0) -> bool:
    """Create missing tables from inside a request, at most once per cooldown.

    Triggered lazily when a query reports a missing table (PGRST205/42P01), so
    a stale or incomplete database heals on the first page load instead of
    showing the same error on every page. Returns ``True`` when the schema run
    succeeded. No-op without ``DATABASE_URL``.
    """
    if not database_url():
        return False
    now = time.monotonic()
    with _repair_lock:
        if _last_repair["at"] and now - _last_repair["at"] < cooldown:
            return bool(_last_repair["ok"])
        try:
            report = ensure_schema()
        except Exception as exc:  # noqa: BLE001 - never break the request
            logger.warning("Schema repair failed: %s", exc)
            ok = False
        else:
            ok = bool(report.get("ok"))
            if report.get("created_tables"):
                logger.info("Schema repair created: %s",
                            ", ".join(report["created_tables"]))
            if report.get("missing_tables"):
                logger.warning("Schema repair still missing: %s",
                               ", ".join(report["missing_tables"]))
        _last_repair.update({"at": now, "ok": ok, "table": table})
        return ok


def ensure_schema_if_configured() -> Optional[Dict[str, Any]]:
    """Run :func:`ensure_schema` once per process when auto-migrate is on.

    Enabled when ``DATABASE_URL`` is set and ``AUTO_MIGRATE`` is not ``0``.
    Returns ``None`` when nothing was attempted.
    """
    global _auto_applied
    if _auto_applied:
        return None
    if os.getenv("AUTO_MIGRATE", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    if not database_url():
        return None
    _auto_applied = True
    try:
        return ensure_schema()
    except Exception as exc:  # noqa: BLE001 - startup must never crash on this
        logger.warning("Automatic schema check skipped: %s", exc)
        return None


def status(url: Optional[str] = None) -> Dict[str, Any]:
    """Report which expected tables exist, without changing anything."""
    target = database_url(url)
    if not target:
        raise SchemaError("DATABASE_URL is not set.")
    conn, driver = _connect(target)
    try:
        present = table_names(conn)
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover
            pass
    expected = expected_tables()
    return {
        "driver": driver,
        "present": present,
        "missing": sorted(set(expected) - set(present)),
        "ok": not (set(expected) - set(present)),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import json as _json

    parser = argparse.ArgumentParser(
        description="Create missing GroupPilot tables and apply migrations.")
    parser.add_argument("--status", action="store_true",
                        help="only report which tables exist")
    parser.add_argument("--file", help="apply one SQL file instead of the schema")
    parser.add_argument("--sql", help="apply a single SQL statement")
    parser.add_argument("--url", help="override DATABASE_URL")
    parser.add_argument("--no-migrations", action="store_true",
                        help="skip database/migrations/*.sql")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.status:
            report = status(args.url)
        elif args.file:
            report = ensure_schema(args.url, include_migrations=False,
                                   sql=Path(args.file).read_text(encoding="utf-8"))
        elif args.sql:
            report = ensure_schema(args.url, include_migrations=False, sql=args.sql)
        else:
            report = ensure_schema(args.url, include_migrations=not args.no_migrations)
    except SchemaError as exc:
        print(f"error: {exc}")
        return 2

    print(_json.dumps(report, indent=2, default=str))
    if args.status:
        return 0 if report["ok"] else 1
    return 0 if report.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
