"""A small Turso (libSQL) client over plain HTTP that does not freeze the server.

Why not the official driver: ``libsql_experimental`` (and its successor
``libsql``) keep Python's GIL for the whole time a query waits on the network.
``asyncio.to_thread`` does not help, because the event loop needs the same GIL,
so every request to the API stood still for as long as any database call took
(measured December 2026: a 1.2 s query let the event loop run once instead of
about 120 times). This client speaks Turso's Hrana-over-HTTP protocol
(``POST /v2/pipeline``) through httpx, which releases the GIL while it waits.

It mirrors the parts of the driver this backend uses, with the same behavior:
- ``execute`` / ``executemany`` / ``commit`` / ``rollback`` / ``close``, and a
  cursor with ``fetchone``, ``fetchall``, ``description``, ``lastrowid`` and
  ``rowcount``.
- Transactions work like sqlite3 and libsql: INSERT, UPDATE, DELETE and
  REPLACE open one implicitly, ``commit()`` ends it, and ``close()`` without a
  commit rolls it back. Literal BEGIN / COMMIT / ROLLBACK statements work too.
- Every error is a ``ValueError`` worded like the driver's
  (``Hrana: stream error: Error { message: "...", code: "SQLITE_..." }``), so
  ``auth_alerts.is_database_outage`` and the unique-violation check read it
  the same way.

Everything here is blocking: call it from a thread, never on the event loop.
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Iterator, Sequence

import httpx

# Connect fails fast; a query may take a while on a cold database.
TIMEOUT = httpx.Timeout(60.0, connect=10.0)

# executemany sends this many rows per request.
EXECUTEMANY_CHUNK = 200

# One pool for the process; httpx.Client is safe to share between threads.
_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            timeout=TIMEOUT,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=10, keepalive_expiry=30.0),
        )
    return _client


def _http_url(url: str) -> str:
    """libsql://host -> https://host (the driver accepts all of these schemes)."""
    for prefix, replacement in (("libsql://", "https://"), ("wss://", "https://"), ("ws://", "http://")):
        if url.startswith(prefix):
            return replacement + url[len(prefix):]
    return url


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------

def _encode(value: Any) -> dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, str):
        return {"type": "text", "value": value}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii").rstrip("=")}
    raise ValueError(f"Unsupported parameter type: {type(value).__name__}")


def _decode(value: dict[str, Any]) -> Any:
    kind = value.get("type")
    if kind == "null":
        return None
    if kind == "integer":
        return int(value["value"])
    if kind == "float":
        return float(value["value"])
    if kind == "text":
        return value["value"]
    if kind == "blob":
        data = value.get("base64") or ""
        return base64.b64decode(data + "=" * (-len(data) % 4))
    raise ValueError(f"Hrana: unknown value type {kind!r}")


def _stmt(sql: str, params: Sequence[Any] | None) -> dict[str, Any]:
    return {"sql": sql, "args": [_encode(p) for p in (params or ())]}


# ---------------------------------------------------------------------------
# Statement kinds
# ---------------------------------------------------------------------------

_LEADING = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.S)


def _keyword(sql: str) -> str:
    rest = sql[_LEADING.match(sql).end():]  # type: ignore[union-attr]
    word = re.match(r"[A-Za-z]+", rest)
    return word.group(0).upper() if word else ""


# The statements that make sqlite3 (legacy mode) and libsql open a transaction.
_DML = {"INSERT", "UPDATE", "DELETE", "REPLACE"}
_BEGIN = {"BEGIN"}
_END = {"COMMIT", "END", "ROLLBACK"}


def _error(err: dict[str, Any] | None) -> ValueError:
    err = err or {}
    message = json.dumps(str(err.get("message", "unknown error")), ensure_ascii=False)
    code = err.get("code")
    code_text = json.dumps(code) if code else "None"
    return ValueError(f"Hrana: stream error: Error {{ message: {message}, code: {code_text} }}")


# ---------------------------------------------------------------------------
# Cursor and connection
# ---------------------------------------------------------------------------

class Cursor:
    """The result of one statement, read like a DB-API cursor."""

    def __init__(self, result: dict[str, Any] | None = None) -> None:
        result = result or {}
        cols = result.get("cols") or []
        self.description: tuple[tuple[Any, ...], ...] = tuple(
            (c.get("name") or "", None, None, None, None, None, None) for c in cols
        )
        self._rows = [tuple(_decode(v) for v in row) for row in result.get("rows") or []]
        self._pos = 0
        rowid = result.get("last_insert_rowid")
        self.lastrowid: int | None = int(rowid) if rowid is not None else None
        self.rowcount: int = int(result.get("affected_row_count") or 0)

    def fetchone(self) -> tuple[Any, ...] | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list[tuple[Any, ...]]:
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rows

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        while (row := self.fetchone()) is not None:
            yield row

    def close(self) -> None:
        self._rows = []


class Connection:
    """One Hrana stream at most, held only while a transaction is open.

    Outside a transaction every statement goes in its own request that also
    closes its stream, so nothing is left open on the server between calls.
    """

    def __init__(self, url: str, auth_token: str | None) -> None:
        self._base = _http_url(url).rstrip("/")
        self._headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
        self._baton: str | None = None
        self._stream_url: str | None = None  # Turso may point a stream at another host
        self.in_transaction = False
        self._closed = False

    # -- wire ---------------------------------------------------------------

    def _pipeline(self, requests: list[dict[str, Any]], *, keep_open: bool) -> list[dict[str, Any]]:
        if self._closed:
            raise ValueError("Hrana: connection is closed")
        if not keep_open:
            requests = [*requests, {"type": "close"}]
        body = {"baton": self._baton, "requests": requests}
        url = f"{self._stream_url or self._base}/v2/pipeline"
        try:
            response = _http().post(url, json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            self._drop_stream()
            raise ValueError(f"Hrana: http error: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            self._drop_stream()
            raise ValueError(f"Hrana: api error: status={response.status_code}, body={response.text[:500]}")
        try:
            data = response.json()
            results = data["results"]
        except (ValueError, KeyError, TypeError) as exc:
            self._drop_stream()
            raise ValueError(f"Hrana: bad response: {response.text[:200]}") from exc
        if keep_open:
            self._baton = data.get("baton")
            if data.get("base_url"):
                self._stream_url = _http_url(data["base_url"]).rstrip("/")
        else:
            self._baton = None
            self._stream_url = None
        return results

    def _drop_stream(self) -> None:
        """The server forgets a stream after a failed request; so do we."""
        self._baton = None
        self._stream_url = None
        self.in_transaction = False

    @staticmethod
    def _ok(result: dict[str, Any]) -> dict[str, Any]:
        if result.get("type") != "ok":
            raise _error(result.get("error"))
        return result["response"]

    # -- DB-API -------------------------------------------------------------

    def execute(self, sql: str, params: Sequence[Any] | None = ()) -> Cursor:
        keyword = _keyword(sql)
        implicit_begin = keyword in _DML and not self.in_transaction
        requests = [{"type": "execute", "stmt": _stmt(sql, params)}]
        if implicit_begin:
            requests.insert(0, {"type": "execute", "stmt": {"sql": "BEGIN", "args": []}})
        opens = implicit_begin or keyword in _BEGIN
        ends = keyword in _END
        keep_open = (self.in_transaction or opens) and not ends
        results = self._pipeline(requests, keep_open=keep_open)
        if implicit_begin:
            self._ok(results[0])
            self.in_transaction = True
            results = results[1:]
        try:
            response = self._ok(results[0])
        except ValueError:
            if not keep_open:
                self._drop_stream()
            raise
        if keyword in _BEGIN:
            self.in_transaction = True
        if ends:
            self.in_transaction = False
        return Cursor(response.get("result"))

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> Cursor:
        """Rows go in batches of EXECUTEMANY_CHUNK per request and stop at the
        first failing row, like sqlite3. Writes run inside the implicit
        transaction, so a failure part way leaves nothing behind once the
        caller closes without committing."""
        seq = list(seq_of_params)
        cursor = Cursor()
        for start in range(0, len(seq), EXECUTEMANY_CHUNK):
            cursor.rowcount += self._execute_batch(sql, seq[start:start + EXECUTEMANY_CHUNK])
        return cursor

    def _execute_batch(self, sql: str, chunk: list[Sequence[Any]]) -> int:
        implicit_begin = _keyword(sql) in _DML and not self.in_transaction
        steps: list[dict[str, Any]] = []
        for i, params in enumerate(chunk):
            step: dict[str, Any] = {"stmt": _stmt(sql, params)}
            if i:
                step["condition"] = {"type": "ok", "step": i - 1}
            steps.append(step)
        requests: list[dict[str, Any]] = [{"type": "batch", "batch": {"steps": steps}}]
        if implicit_begin:
            requests.insert(0, {"type": "execute", "stmt": {"sql": "BEGIN", "args": []}})
        keep_open = self.in_transaction or implicit_begin
        results = self._pipeline(requests, keep_open=keep_open)
        if implicit_begin:
            self._ok(results[0])
            self.in_transaction = True
            results = results[1:]
        batch = self._ok(results[0]).get("result") or {}
        rowcount = 0
        for step_result, step_error in zip(batch.get("step_results") or [], batch.get("step_errors") or []):
            if step_error:
                raise _error(step_error)
            if step_result:
                rowcount += int(step_result.get("affected_row_count") or 0)
        return rowcount

    def commit(self) -> None:
        if self.in_transaction:
            self.execute("COMMIT")

    def rollback(self) -> None:
        if self.in_transaction:
            self.execute("ROLLBACK")

    def close(self) -> None:
        """Closing with an open transaction rolls it back, as with the driver."""
        if self._closed:
            return
        if self._baton is not None:
            try:
                self._pipeline([], keep_open=False)
            except ValueError:
                pass  # the server drops an abandoned stream on its own
        self._drop_stream()
        self._closed = True


def connect(url: str, auth_token: str | None = None) -> Connection:
    return Connection(url, auth_token)
