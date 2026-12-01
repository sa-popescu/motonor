"""Tests for turso_http, the Turso client that does not hold the GIL.

A fake Hrana server, backed by SQLite, answers ``POST /v2/pipeline`` the way
Turso does: one SQLite connection per open stream (baton), autocommit unless
the client sends BEGIN. No network.

Run from backend/:
    python -m unittest test_turso_http -v
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import itertools
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import turso_http  # noqa: E402



def _aa() -> Any:
    """auth_alerts, imported late: test_auth_alerts configures it first when the
    suites run together."""
    os.environ.setdefault("TURSO_DATABASE_URL", "libsql://tests.invalid")
    os.environ.setdefault("TURSO_AUTH_TOKEN", "test-token")
    os.environ.setdefault("APP_ENV", "test")
    import auth_alerts

    return auth_alerts


def _connect(url: str, token: str) -> turso_http.Connection:
    # Not turso_http.connect: test_auth_alerts swaps that for a SQLite stub.
    return turso_http.Connection(url, token)


def _value(v: Any) -> dict[str, Any]:
    if v is None:
        return {"type": "null"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, str):
        return {"type": "text", "value": v}
    return {"type": "blob", "base64": base64.b64encode(v).decode()}


def _arg(a: dict[str, Any]) -> Any:
    t = a["type"]
    if t == "null":
        return None
    if t == "integer":
        return int(a["value"])
    if t == "float":
        return float(a["value"])
    if t == "text":
        return a["value"]
    data = a["base64"]
    return base64.b64decode(data + "=" * (-len(data) % 4))


class FakeHrana:
    """Just enough of Turso's Hrana-over-HTTP v2 for the client."""

    def __init__(self, path: str, delay_s: float = 0.0) -> None:
        self.path = path
        self.delay_s = delay_s
        self.streams: dict[str, sqlite3.Connection] = {}
        self.batons = (f"b{i}" for i in itertools.count())
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.urls: list[str] = []
        self.fail_with: tuple[int, str] | None = None
        self.lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=5)

    def _execute(self, conn: sqlite3.Connection, stmt: dict[str, Any]) -> dict[str, Any]:
        cur = conn.execute(stmt["sql"], [_arg(a) for a in stmt.get("args", [])])
        rows = cur.fetchall()
        return {
            "cols": [{"name": d[0], "decltype": None} for d in (cur.description or [])],
            "rows": [[_value(v) for v in row] for row in rows],
            "affected_row_count": max(cur.rowcount, 0),
            "last_insert_rowid": str(cur.lastrowid) if cur.lastrowid is not None else None,
        }

    @staticmethod
    def _error(exc: sqlite3.Error) -> dict[str, Any]:
        code = "SQLITE_CONSTRAINT" if isinstance(exc, sqlite3.IntegrityError) else "SQLITE_ERROR"
        return {"message": f"SQLite error: {exc}", "code": code}

    def handle(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any] | str]:
        if self.delay_s:
            time.sleep(self.delay_s)
        with self.lock:  # only the bookkeeping: SQLite does the real locking
            self.urls.append(url)
            self.headers.append(headers)
            self.requests.append(body)
            if self.fail_with:
                return self.fail_with
            baton = body.get("baton")
            conn = self.streams.pop(baton) if baton else None
        if conn is None:
            conn = self._connect()
        results: list[dict[str, Any]] = []
        closed = False
        for req in body["requests"]:
            if req["type"] == "close":
                conn.close()
                closed = True
                results.append({"type": "ok", "response": {"type": "close"}})
            elif req["type"] == "execute":
                try:
                    results.append({"type": "ok", "response": {"type": "execute", "result": self._execute(conn, req["stmt"])}})
                except sqlite3.Error as exc:
                    results.append({"type": "error", "error": self._error(exc)})
            elif req["type"] == "batch":
                step_results: list[Any] = []
                step_errors: list[Any] = []
                for step in req["batch"]["steps"]:
                    cond = step.get("condition")
                    if cond and (cond["type"] != "ok" or step_results[cond["step"]] is None):
                        step_results.append(None)
                        step_errors.append(None)
                        continue
                    try:
                        step_results.append(self._execute(conn, step["stmt"]))
                        step_errors.append(None)
                    except sqlite3.Error as exc:
                        step_results.append(None)
                        step_errors.append(self._error(exc))
                results.append({"type": "ok", "response": {"type": "batch", "result": {"step_results": step_results, "step_errors": step_errors}}})
        new_baton = None
        if not closed:
            with self.lock:
                new_baton = next(self.batons)
                self.streams[new_baton] = conn
        return 200, {"baton": new_baton, "base_url": None, "results": results}

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            status, payload = self.handle(str(request.url), dict(request.headers), json.loads(request.content))
            if isinstance(payload, str):
                return httpx.Response(status, text=payload)
            return httpx.Response(status, json=payload)

        return httpx.MockTransport(handler)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.server = FakeHrana(self.path)
        self._old_client = turso_http._client
        turso_http._client = httpx.Client(transport=self.server.transport())
        setup = sqlite3.connect(self.path)
        setup.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT UNIQUE, score REAL, data BLOB)")
        setup.commit()
        setup.close()

    def tearDown(self) -> None:
        turso_http._client.close()
        turso_http._client = self._old_client
        os.remove(self.path)

    def count(self) -> int:
        conn = sqlite3.connect(self.path)
        try:
            return conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        finally:
            conn.close()

    def connect(self) -> turso_http.Connection:
        return _connect("libsql://db-org.turso.io", "tok")


class ProtocolTests(_Base):
    def test_url_and_token(self) -> None:
        self.connect().execute("SELECT 1")
        self.assertEqual(self.server.urls[0], "https://db-org.turso.io/v2/pipeline")
        self.assertEqual(self.server.headers[0]["authorization"], "Bearer tok")

    def test_values_round_trip(self) -> None:
        conn = self.connect()
        cur = conn.execute("SELECT ? AS i, ? AS f, ? AS s, ? AS b, ? AS n, ? AS yes", (42, 1.5, "ăîș", b"\x00\xff", None, True))
        self.assertEqual([d[0] for d in cur.description], ["i", "f", "s", "b", "n", "yes"])
        self.assertEqual(cur.fetchone(), (42, 1.5, "ăîș", b"\x00\xff", None, 1))
        self.assertIsNone(cur.fetchone())

    def test_dict_rows_through_the_wrapper(self) -> None:
        conn = _aa()._TursoConn(self.connect())
        conn.execute("INSERT INTO t (name, score) VALUES (?, ?)", ("a", 2.0))
        conn.commit()
        self.assertEqual(conn.execute("SELECT name, score FROM t").fetchall(), [{"name": "a", "score": 2.0}])
        self.assertIsNone(conn.execute("SELECT name FROM t WHERE name = 'x'").fetchone())

    def test_lastrowid_and_returning(self) -> None:
        conn = self.connect()
        cur = conn.execute("INSERT INTO t (name) VALUES ('a')")
        self.assertEqual(cur.lastrowid, 1)
        self.assertEqual(conn.execute("UPDATE t SET score = 1 WHERE name = 'a' RETURNING id").fetchall(), [(1,)])
        conn.commit()

    def test_statement_outside_a_transaction_closes_its_stream(self) -> None:
        self.connect().execute("SELECT 1")
        self.assertEqual(self.server.requests[0]["requests"][-1], {"type": "close"})
        self.assertEqual(self.server.streams, {})


class TransactionTests(_Base):
    def test_write_is_invisible_until_commit(self) -> None:
        conn = self.connect()
        conn.execute("INSERT INTO t (name) VALUES ('a')")
        self.assertTrue(conn.in_transaction)
        self.assertEqual(self.count(), 0)
        conn.commit()
        self.assertFalse(conn.in_transaction)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.server.streams, {})

    def test_close_without_commit_rolls_back(self) -> None:
        conn = self.connect()
        conn.execute("INSERT INTO t (name) VALUES ('a')")
        conn.close()
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.server.streams, {})

    def test_reads_in_a_transaction_see_its_writes(self) -> None:
        conn = self.connect()
        conn.execute("INSERT INTO t (name) VALUES ('a')")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone(), (1,))
        conn.rollback()
        self.assertEqual(self.count(), 0)

    def test_execute_atomically_commits_all(self) -> None:
        conn = _aa()._TursoConn(self.connect())
        conn.execute("SELECT 1")
        _aa()._execute_atomically(conn, [("INSERT INTO t (name) VALUES (?)", ("a",)), ("INSERT INTO t (name) VALUES (?)", ("b",))])
        self.assertEqual(self.count(), 2)

    def test_execute_atomically_rolls_back_all(self) -> None:
        conn = _aa()._TursoConn(self.connect())
        with self.assertRaises(ValueError):
            _aa()._execute_atomically(conn, [("INSERT INTO t (name) VALUES (?)", ("a",)), ("INSERT INTO t (name) VALUES (?)", ("a",))])
        self.assertEqual(self.count(), 0)
        conn.execute("INSERT INTO t (name) VALUES ('b')")  # the connection still works
        conn.commit()
        self.assertEqual(self.count(), 1)

    def test_ddl_is_not_held_in_a_transaction(self) -> None:
        conn = self.connect()
        conn.execute("ALTER TABLE t ADD COLUMN extra TEXT")
        self.assertFalse(conn.in_transaction)
        check = sqlite3.connect(self.path)
        self.assertIn("extra", [r[1] for r in check.execute("PRAGMA table_info(t)")])
        check.close()


class ExecutemanyTests(_Base):
    def test_rows_in_chunks_and_one_transaction(self) -> None:
        conn = self.connect()
        rows = [(f"n{i}",) for i in range(turso_http.EXECUTEMANY_CHUNK * 2 + 5)]
        conn.executemany("INSERT INTO t (name) VALUES (?)", rows)
        self.assertEqual(len(self.server.requests), 3)
        self.assertEqual(self.count(), 0)
        conn.commit()
        self.assertEqual(self.count(), len(rows))

    def test_stops_at_the_first_failing_row(self) -> None:
        conn = self.connect()
        with self.assertRaises(ValueError) as caught:
            conn.executemany("INSERT INTO t (name) VALUES (?)", [("a",), ("a",), ("b",)])
        self.assertTrue(_aa()._is_unique_violation(caught.exception))
        self.assertEqual(conn.execute("SELECT name FROM t").fetchall(), [("a",)])
        conn.close()
        self.assertEqual(self.count(), 0)

    def test_empty(self) -> None:
        self.connect().executemany("INSERT INTO t (name) VALUES (?)", [])
        self.assertEqual(self.server.requests, [])


class ErrorTests(_Base):
    def test_statement_error_is_not_an_outage(self) -> None:
        with self.assertRaises(ValueError) as caught:
            self.connect().execute("SELECT * FROM missing")
        self.assertIn('code: "SQLITE_ERROR"', str(caught.exception))
        self.assertFalse(_aa().is_database_outage(caught.exception))

    def test_unique_violation_is_recognized(self) -> None:
        conn = self.connect()
        conn.execute("INSERT INTO t (name) VALUES ('a')")
        conn.commit()
        with self.assertRaises(ValueError) as caught:
            conn.execute("INSERT INTO t (name) VALUES ('a')")
        self.assertTrue(_aa()._is_unique_violation(caught.exception))

    def test_blocked_database_is_an_outage(self) -> None:
        self.server.fail_with = (400, '{"error":"Operation was blocked: SQL read operations are forbidden"}')
        with self.assertRaises(ValueError) as caught:
            self.connect().execute("SELECT 1")
        self.assertTrue(_aa().is_database_outage(caught.exception))

    def test_unreachable_database_is_an_outage(self) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        turso_http._client = httpx.Client(transport=httpx.MockTransport(down))
        with self.assertRaises(ValueError) as caught:
            self.connect().execute("SELECT 1")
        self.assertTrue(_aa().is_database_outage(caught.exception))

    def test_failed_request_drops_the_transaction(self) -> None:
        conn = self.connect()
        conn.execute("INSERT INTO t (name) VALUES ('a')")
        self.server.fail_with = (500, "boom")
        with self.assertRaises(ValueError):
            conn.execute("INSERT INTO t (name) VALUES ('b')")
        self.assertFalse(conn.in_transaction)


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "fake-hrana"
    fake: FakeHrana

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status, payload = self.fake.handle(self.path, dict(self.headers), body)
        data = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        pass


class EventLoopTests(_Base):
    """The reason this client exists: a slow database must not stop the loop."""

    def test_event_loop_runs_while_a_query_waits(self) -> None:
        slow = FakeHrana(self.path, delay_s=0.5)
        handler = type("H", (_Handler,), {"fake": slow})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        turso_http._client = httpx.Client(trust_env=False)
        url = f"http://127.0.0.1:{server.server_address[1]}"

        async def scenario() -> tuple[int, float]:
            ticks = 0
            done = False

            async def ticker() -> None:
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.01)

            task = asyncio.create_task(ticker())
            started = time.monotonic()
            row = await asyncio.to_thread(lambda: _connect(url, "tok").execute("SELECT 7").fetchone())
            elapsed = time.monotonic() - started
            done = True
            await task
            self.assertEqual(row, (7,))
            return ticks, elapsed

        try:
            ticks, elapsed = asyncio.run(scenario())
        finally:
            server.shutdown()
            server.server_close()
        self.assertGreaterEqual(elapsed, 0.5)
        # A loop frozen by the GIL ticks once or twice; a free one ~50 times.
        self.assertGreater(ticks, 20)


if __name__ == "__main__":
    unittest.main()
