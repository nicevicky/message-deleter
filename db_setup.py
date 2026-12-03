"""Schema diagnostics for the GroupPilot Supabase database.

The application talks to exactly one database endpoint: ``SUPABASE_URL``
(with ``SUPABASE_KEY``). There is no second PostgreSQL connection string.

Supabase's REST API (PostgREST) can read and write rows but cannot execute
DDL, so this module does two things:

* splits ``database/schema.sql`` (and the migration files) into statements so
  their syntax can be checked,
* probes every expected table/column through PostgREST and reports exactly
  what is missing.

The fix for a missing object is always the same: open ``database/schema.sql``
in the Supabase dashboard's SQL editor and run it, or run the matching file in
``database/migrations/``. Every statement is idempotent, so applying the bundle
to an existing project only adds what is missing.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
SCHEMA_FILE = BASE_DIR / "database" / "schema.sql"
MIGRATIONS_DIR = BASE_DIR / "database" / "migrations"

# PostgREST's "table not in schema cache" and PostgreSQL's "undefined table".
MISSING_TABLE_MARKERS = (
    "PGRST205",
    "42P01",
    "Could not find the table",
    "could not find the table",
    "does not exist",
)

# PostgREST's "column not in schema cache" and PostgreSQL's "undefined column".
MISSING_COLUMN_MARKERS = (
    "PGRST204",
    "42703",
    "Could not find the column",
    "Could not find the '",
    "column of '",
    "column does not exist",
)


def is_missing_table(exc: BaseException) -> bool:
    """True when ``exc`` means "that table is not there yet".

    Covers PostgREST's cached-schema error (PGRST205), PostgreSQL's undefined
    table (42P01) and the matching human-readable messages.
    """
    if isinstance(exc, MissingSchemaError):
        return True
    text = f"{type(exc).__name__}: {exc}"
    code = getattr(exc, "code", None) or getattr(exc, "pgcode", None)
    if isinstance(code, str) and code in ("PGRST205", "42P01"):
        return True
    return any(marker in text for marker in MISSING_TABLE_MARKERS)


_MISSING_TABLE_RE = re.compile(
    r"(?:table|relation)\s+['\"]?(?:public\.)?([a-z0-9_]+)", re.I)


def missing_table_name(exc: BaseException) -> Optional[str]:
    """Extract the table name from a missing-table error, if it names one."""
    if isinstance(exc, MissingSchemaError) and exc.table:
        return exc.table
    if not is_missing_table(exc):
        return None
    match = _MISSING_TABLE_RE.search(str(exc))
    return match.group(1).lower() if match else None


def is_missing_column(exc: BaseException) -> bool:
    """True when ``exc`` means "that column is not there yet".

    Covers PostgREST's stale schema cache (PGRST204) and PostgreSQL's undefined
    column (42703). This is what an existing table hits after an upgrade adds a
    column: the table is present, its shape is older than ``schema.sql``.
    """
    text = f"{type(exc).__name__}: {exc}"
    code = getattr(exc, "code", None) or getattr(exc, "pgcode", None)
    if isinstance(code, str) and code in ("PGRST204", "42703"):
        return True
    if any(marker in text for marker in ("PGRST204", "42703")):
        return True
    return any(marker in text for marker in MISSING_COLUMN_MARKERS)


_MISSING_COLUMN_RES = (
    # PostgREST: Could not find the 'captcha_mode' column of 'groups' in the schema cache
    re.compile(r"Could not find the '([a-z0-9_]+)' column", re.I),
    # PostgreSQL: column "captcha_mode" of relation "groups" does not exist
    re.compile(r'column \"([a-z0-9_]+)\"', re.I),
    # PostgreSQL: column groups.captcha_mode does not exist
    re.compile(r"column [a-z0-9_]*\.([a-z0-9_]+) does not exist", re.I),
)


def missing_column_name(exc: BaseException) -> Optional[str]:
    """Extract the column name from a missing-column error, if it names one."""
    if not is_missing_column(exc):
        return None
    for pattern in _MISSING_COLUMN_RES:
        match = pattern.search(str(exc))
        if match:
            return match.group(1).lower()
    return None


def has_schema_gap(exc: BaseException) -> bool:
    """True for any error caused by a missing table or column."""
    return is_missing_table(exc) or is_missing_column(exc)


def setup_instructions(table: Optional[str] = None,
                       column: Optional[str] = None) -> str:
    """Human-readable, actionable message for a missing schema object."""
    if column and table:
        subject = f"Column {column} is missing from public.{table}"
    elif table:
        subject = f"Table public.{table} is missing"
    else:
        subject = "The database schema is out of date"
    return (
        f"{subject}. Open database/schema.sql in the Supabase dashboard's SQL "
        "editor and run it (it only adds missing tables, columns and indexes). "
        "Existing tables and rows are never changed. If you have already run "
        "it, PostgREST may still be using a cached schema: run "
        "NOTIFY pgrst, 'reload schema'; or wait a minute and reload."
    )


# ---------------------------------------------------------------------------
# SQL splitting (used to validate the schema bundle and migrations)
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


def expected_tables(sql: Optional[str] = None) -> List[str]:
    """Every ``create table ... public.<name>`` target in the schema file."""
    text = sql if sql is not None else SCHEMA_FILE.read_text(encoding="utf-8")
    return sorted(set(re.findall(
        r"create\s+table\s+(?:if\s+not\s+exists\s+)?public\.([a-z0-9_]+)",
        text, flags=re.I)))


def expected_columns(sql: Optional[str] = None) -> Dict[str, set]:
    """Table → column set declared by the schema (creates + reconciliations)."""
    text = sql if sql is not None else SCHEMA_FILE.read_text(encoding="utf-8")
    columns: Dict[str, set] = {}

    for match in re.finditer(
        r"create\s+table\s+(?:if\s+not\s+exists\s+)?public\.([a-z0-9_]+)\s*\((.*?)\n\);",
        text, flags=re.I | re.S,
    ):
        table, body = match.group(1).lower(), match.group(2)
        bucket = columns.setdefault(table, set())
        for line in body.splitlines():
            line = line.split("--")[0].strip().rstrip(",")
            if not line:
                continue
            if line.lower().startswith(
                    ("unique", "primary key", "constraint", "foreign", "check")):
                continue
            name = re.match(r"([a-z_][a-z0-9_]*)\s", line, flags=re.I)
            if name:
                bucket.add(name.group(1).lower())

    for match in re.finditer(
        r"alter\s+table\s+public\.([a-z0-9_]+)\s+add\s+column\s+if\s+not\s+exists\s+([a-z0-9_]+)",
        text, flags=re.I,
    ):
        columns.setdefault(match.group(1).lower(), set()).add(match.group(2).lower())

    return columns


# ---------------------------------------------------------------------------
# REST schema probe
# ---------------------------------------------------------------------------
def _supabase_config(supabase_url: Optional[str] = None,
                     supabase_key: Optional[str] = None):
    url = (supabase_url or os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = supabase_key or os.getenv("SUPABASE_KEY") or ""
    return url, key


def _postgrest_error(response) -> RuntimeError:
    """Turn a PostgREST error response into an exception the helpers recognise."""
    try:
        body = response.json()
    except Exception:  # pragma: no cover - non-JSON error body
        body = {"message": response.text[:300]}
    if not isinstance(body, dict):
        body = {"message": str(body)[:300]}
    message = body.get("message") or response.text[:300]
    code = body.get("code") or f"HTTP{response.status_code}"
    return RuntimeError(f"{{'message': {message!r}, 'code': {code!r}}}")


def probe_schema_rest(supabase_url: Optional[str] = None,
                      supabase_key: Optional[str] = None,
                      timeout: float = 5.0) -> Dict[str, Any]:
    """Report missing tables/columns using only the PostgREST REST API.

    PostgREST validates every requested column against its schema cache, so
    asking for the full expected column list makes it name the first column
    that does not exist (PGRST204). That column is dropped and the request
    retried, so one or two calls per table report the complete gap. A circuit
    breaker stops after a few connection failures so an unreachable project
    answers in a couple of seconds instead of minutes.
    """
    import httpx

    url, key = _supabase_config(supabase_url, supabase_key)
    report: Dict[str, Any] = {
        "missing_tables": [], "missing_columns": {}, "errors": {},
    }
    if not url or not key:
        report["errors"]["config"] = "SUPABASE_URL / SUPABASE_KEY are not set"
        return report

    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    connection_failures = 0
    with httpx.Client(timeout=timeout, headers=headers) as client:
        for table, columns in sorted(expected_columns().items()):
            wanted = sorted(columns)
            missing: List[str] = []
            for _ in range(len(wanted) + 1):
                if not wanted:
                    break
                try:
                    response = client.get(
                        f"{url}/rest/v1/{table}",
                        params={"select": ",".join(wanted), "limit": "1"},
                    )
                except Exception as exc:  # connection refused, DNS, timeout
                    report["errors"][table] = str(exc)[:200]
                    connection_failures += 1
                    break
                if response.status_code < 400:
                    break
                exc = _postgrest_error(response)
                column = missing_column_name(exc)
                if column and column in wanted:
                    missing.append(column)
                    wanted.remove(column)
                    continue
                if is_missing_table(exc):
                    report["missing_tables"].append(table)
                else:
                    report["errors"][table] = str(exc)[:300]
                break
            if missing:
                report["missing_columns"][table] = sorted(missing)
            if connection_failures >= 3 and not report["missing_columns"]:
                report["errors"]["probe"] = (
                    "stopped early: the Supabase REST endpoint is unreachable "
                    f"({connection_failures} connection failures)")
                break
    return report


def schema_status(supabase_url: Optional[str] = None,
                  supabase_key: Optional[str] = None,
                  timeout: float = 5.0) -> Dict[str, Any]:
    """Read-only schema report: what the database is missing, and how to fix it."""
    probe = probe_schema_rest(supabase_url, supabase_key, timeout)
    probe["ok"] = not (
        probe["missing_tables"] or probe["missing_columns"] or probe["errors"]
    )
    probe["status"] = "ok" if probe["ok"] else "incomplete"
    if not probe["ok"]:
        probe["detail"] = setup_instructions()
        probe["fix"] = (
            "Run database/schema.sql (or the files in database/migrations/) in "
            "the Supabase dashboard's SQL editor."
        )
    return probe


# ---------------------------------------------------------------------------
# Runtime write guard
# ---------------------------------------------------------------------------
class SchemaGuard:
    """Remember which tables/columns the live database really has.

    PostgREST validates every column named in an insert/update against its
    schema cache and refuses the whole statement when one is unknown:

        PGRST204: Could not find the 'ai_moderation_enabled' column of 'groups'
        PGRST205: Could not find the table 'public.moderation_logs'

    So a single out-of-date column used to break a whole page, even though the
    other columns were fine. This guard probes each table once, caches what
    exists for a few minutes, and lets callers drop the unknown fields instead
    of failing. A missing object is reported once, by name, with the file to
    run, so the log stays readable.
    """

    def __init__(self, ttl: float = 300.0):
        self.ttl = ttl
        self._lock = threading.RLock()
        self._tables: Dict[str, tuple] = {}
        self._columns: Dict[str, tuple] = {}
        self._reported: set = set()

    def reset(self) -> None:
        """Forget everything; the next write re-probes the schema."""
        with self._lock:
            self._tables.clear()
            self._columns.clear()
            self._reported.clear()

    def _report(self, key, message: str) -> None:
        with self._lock:
            if key in self._reported:
                return
            self._reported.add(key)
        logger.warning(message)

    def table_exists(self, client, table: str) -> bool:
        """True when ``public.<table>`` is readable through PostgREST."""
        table = table.lower()
        now = time.monotonic()
        with self._lock:
            cached = self._tables.get(table)
        if cached and now - cached[0] < self.ttl:
            return cached[1]
        exists = True
        try:
            client.table(table).select("*").limit(1).execute()
        except Exception as exc:
            if is_missing_table(exc):
                exists = False
                self._report(
                    ("table", table),
                    f"Schema gap: table public.{table} is missing; its data is "
                    f"skipped until database/schema.sql is applied. "
                    f"{setup_instructions(table)}",
                )
        with self._lock:
            self._tables[table] = (now, exists)
        return exists

    def available_columns(self, client, table: str, wanted) -> set:
        """Subset of ``wanted`` that ``public.<table>`` actually has.

        What has been verified is cached per table (present and missing
        columns separately), so a later call that asks about a column nobody
        has looked at yet probes only that column instead of inheriting the
        previous answer.
        """
        table = table.lower()
        requested = {str(column).lower() for column in wanted if column}
        if not requested:
            return set()
        now = time.monotonic()
        with self._lock:
            cached = self._columns.get(table)
        fresh = bool(cached and now - cached[0] < self.ttl)
        missing, present = (cached[1], cached[2]) if fresh else (set(), set())
        if not self.table_exists(client, table):
            return set()

        unknown = requested - missing - present
        if unknown:
            # Ask about every column not yet ruled out; PostgREST names the
            # first one it cannot find, so drop it and retry.
            probing = sorted(requested - missing)
            removed = set()
            for _ in range(len(probing) + 1):
                if not probing:
                    break
                try:
                    client.table(table).select(",".join(probing)).limit(1).execute()
                    present |= set(probing)
                    break
                except Exception as exc:
                    if not has_schema_gap(exc):
                        # Not a schema problem (network, permissions): assume
                        # the columns exist and let the real write report it.
                        present |= set(probing)
                        break
                    column = missing_column_name(exc)
                    if column and column in probing:
                        probing.remove(column)
                        removed.add(column)
                        continue
                    if is_missing_table(exc):
                        with self._lock:
                            self._tables[table] = (now, False)
                        return set()
                    present |= set(probing)
                    break
            missing |= removed
            if removed:
                names = ", ".join(sorted(removed))
                self._report(
                    ("columns", table, tuple(sorted(removed))),
                    f"Schema gap: public.{table} has no column(s) {names}; "
                    f"those fields are skipped until database/schema.sql is "
                    f"applied.",
                )
            with self._lock:
                self._columns[table] = (now, set(missing), set(present))

        return requested - (requested & missing)

    def unsupported_fields(self, client, table: str, payload: Dict[str, Any]) -> List[str]:
        """Payload keys the live table cannot store, sorted by name."""
        if not payload:
            return []
        available = self.available_columns(client, table, payload.keys())
        return sorted(key for key in payload if str(key).lower() not in available)

    def filter_payload(self, client, table: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Drop payload keys the live table does not have."""
        if not payload:
            return {}
        available = self.available_columns(client, table, payload.keys())
        return {
            key: value for key, value in payload.items()
            if str(key).lower() in available
        }


class MissingSchemaError(RuntimeError):
    """A write that cannot be stored because its table does not exist.

    Unlike an unknown column (where the other fields are saved), a missing
    table means the whole feature would silently do nothing, so the caller is
    told exactly what to run instead.
    """

    def __init__(self, table: str, column: Optional[str] = None):
        self.table = (table or "").lower()
        self.column = column
        super().__init__(setup_instructions(table, column))


GUARD = SchemaGuard()


def reset_guard() -> None:
    """Force the next write to re-probe the schema (used by /db-status)."""
    GUARD.reset()


class _NoopResult:
    """What a filtered-to-nothing write returns, so callers keep working."""

    data: list = []
    count: int = 0

    def execute(self):
        return self

    def __getattr__(self, _item):
        return lambda *args, **kwargs: self


class _GuardedTable:
    """Table proxy that never sends a column the live table lacks."""

    def __init__(self, client, name: str):
        self._client = client
        self._name = name

    def _write(self, method: str, payload: Dict[str, Any], *args, **kwargs):
        row = GUARD.filter_payload(self._client, self._name, payload or {})
        if row:
            return getattr(self._client.table(self._name), method)(row, *args, **kwargs)
        if not GUARD.table_exists(self._client, self._name):
            # The table itself is missing: nothing could be stored, so say so
            # instead of pretending the write succeeded.
            raise MissingSchemaError(self._name)
        # The table exists but none of the supplied columns do: skip the call
        # so PostgREST never answers PGRST204, and keep callers working.
        return _NoopResult()

    def insert(self, payload, *args, **kwargs):
        return self._write("insert", payload, *args, **kwargs)

    def upsert(self, payload, *args, **kwargs):
        return self._write("upsert", payload, *args, **kwargs)

    def update(self, payload, *args, **kwargs):
        return self._write("update", payload, *args, **kwargs)

    def select(self, *args, **kwargs):
        return self._client.table(self._name).select(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return self._client.table(self._name).delete(*args, **kwargs)

    def __getattr__(self, item):
        return getattr(self._client.table(self._name), item)


class GuardedClient:
    """Drop-in Supabase client whose writes skip unknown tables/columns."""

    def __init__(self, client):
        self.raw = client

    def table(self, name: str) -> _GuardedTable:
        return _GuardedTable(self.raw, name)

    def rpc(self, *args, **kwargs):
        return self.raw.rpc(*args, **kwargs)

    def __getattr__(self, item):
        return getattr(self.raw, item)


def guarded_client(client):
    """Wrap a Supabase client so no page can fail on one missing column."""
    if client is None or isinstance(client, GuardedClient):
        return client
    return GuardedClient(client)
