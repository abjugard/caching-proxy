import io
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Barrier, Thread
from unittest.mock import patch

from app import create_app
from app.upstream import UpstreamError


class Upstream(BaseHTTPRequestHandler):
  def log_message(self, format, *args):
    pass

  def respond(self):
    body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
    self.server.calls.append((self.command, self.path, self.headers.get("Content-Type"), body))
    if self.path == "/redirect":
      self.send_response(302)
      self.send_header("Location", "/file")
      self.end_headers()
      return
    if self.server.status != 200:
      self.send_response(self.server.status)
      self.end_headers()
      return
    payload = b"\x00\xff" + str(len(self.server.calls)).encode()
    self.send_response(200)
    self.send_header("Content-Type", "application/octet-stream")
    self.send_header("Content-Length", str(len(payload)))
    self.end_headers()
    self.wfile.write(payload)

  do_GET = do_POST = do_PUT = respond


class CachingProxyTest(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.server = HTTPServer(("127.0.0.1", 0), Upstream)
    cls.addClassCleanup(cls.server.server_close)
    thread = Thread(target=cls.server.serve_forever)
    thread.start()
    cls.addClassCleanup(thread.join)
    cls.addClassCleanup(cls.server.shutdown)
    cls.url = f"http://127.0.0.1:{cls.server.server_port}"

  def setUp(self):
    self.server.calls = []
    self.server.status = 200
    self.config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
    self.cache_dir = self.config.parent / ".cache"

  def app_for(self, **settings):
    self.config.write_text(json.dumps({"endpoints": {"/local": settings}}), encoding="utf-8")
    return create_app(self.config)

  def request(self, app, method="GET", path="/local"):
    result = []
    errors = io.StringIO()
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "wsgi.errors": errors}
    body = b"".join(app(environ, lambda status, headers: result.extend((status, dict(headers)))))
    return *result, body, errors.getvalue()

  def mock_clock(self):
    clock = self.enterContext(patch("app.cache.datetime"))
    self.enterContext(patch("app.upstream.datetime", new=clock))
    return clock

  def cache_connection(self):
    path = next(self.cache_dir.glob("*.sqlite3"))
    return closing(sqlite3.connect(path))

  def hit_count(self):
    with self.cache_connection() as cache:
      return cache.execute("SELECT hit_count FROM response").fetchone()[0]

  def test_max_age_caches_binary_response_and_head(self):
    wall_clock = self.mock_clock()
    app = self.app_for(url=self.url + "/file", cache_max_age=30)
    wall_clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
    status, headers, body, _ = self.request(app)
    self.assertEqual((status, headers["Content-Type"], body),
                     ("200 OK", "application/octet-stream", b"\x00\xff1"))
    self.assertEqual(headers["X-Cache-Fetched-At"], "2026-01-01T00:00:00Z")
    self.assertEqual(self.hit_count(), 0)
    wall_clock.now.return_value = datetime(2026, 1, 1, 0, 0, 29, tzinfo=timezone.utc)
    self.assertEqual(self.request(app)[:3], (status, headers, body))
    self.assertEqual(self.request(app, "HEAD")[:3], (status, headers, b""))
    self.assertEqual(self.hit_count(), 2)
    wall_clock.now.return_value = datetime(2026, 1, 1, 0, 0, 30, tzinfo=timezone.utc)
    with patch("app.upstream.Upstream.fetch", side_effect=UpstreamError("URLError")):
      self.assertEqual(self.request(app)[0], "502 Bad Gateway")
    self.assertEqual(self.hit_count(), 2)
    _, refreshed_headers, refreshed_body, _ = self.request(app)
    self.assertEqual(refreshed_body, b"\x00\xff2")
    self.assertEqual(refreshed_headers["X-Cache-Fetched-At"], "2026-01-01T00:00:30Z")
    self.assertEqual(self.hit_count(), 0)
    self.assertEqual([call[0] for call in self.server.calls], ["GET", "GET"])

  def test_non_success_serves_stale_and_retries_until_refreshed(self):
    clock = self.mock_clock()
    app = self.app_for(url=self.url + "/file", cache_max_age=30)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
    original = self.request(app)[:3]
    clock.now.return_value = datetime(2026, 1, 1, 0, 0, 30, tzinfo=timezone.utc)

    for status in (503, 404):
      self.server.status = status
      with self.assertLogs("app.cache", level="WARNING"):
        self.assertEqual(self.request(app)[:3], original)

    self.assertEqual(len(self.server.calls), 3)
    self.assertEqual(self.hit_count(), 2)
    self.server.status = 200
    status, headers, body, _ = self.request(app)
    self.assertEqual((status, headers["X-Cache-Fetched-At"], body),
                     ("200 OK", "2026-01-01T00:00:30Z", b"\x00\xff4"))
    self.assertEqual(self.hit_count(), 0)
    self.assertEqual(self.request(app)[:3], (status, headers, body))
    self.assertEqual(len(self.server.calls), 4)

  def test_app_instances_share_disk_cache_and_cold_refresh(self):
    first = self.app_for(url=self.url + "/file", cache_max_age=60)
    second = create_app(self.config)
    ready = Barrier(2)

    def request(app):
      ready.wait(timeout=5)
      return self.request(app)

    with ThreadPoolExecutor(max_workers=2) as workers:
      left = workers.submit(request, first)
      right = workers.submit(request, second)
      self.assertEqual(left.result(), right.result())

    reopened = create_app(self.config)
    self.assertEqual(self.request(reopened), left.result())
    self.assertEqual(len(self.server.calls), 1)
    self.assertEqual(self.hit_count(), 2)

  def test_recreates_incompatible_cache_file_and_refetches_on_request(self):
    app = self.app_for(url=self.url + "/file", cache_max_age=60)
    self.assertEqual(self.request(app)[2], b"\x00\xff1")
    with self.cache_connection() as cache:
      cache.executescript("""
        ALTER TABLE response RENAME TO response_with_count;
        CREATE TABLE response (
          id INTEGER PRIMARY KEY, config_key TEXT NOT NULL,
          fetched_at REAL NOT NULL, cutoff REAL,
          status TEXT NOT NULL, headers TEXT NOT NULL, body BLOB NOT NULL
        );
        INSERT INTO response
          SELECT id, config_key, fetched_at, cutoff, status, headers, body FROM response_with_count;
        DROP TABLE response_with_count;
        CREATE TABLE legacy_marker (id INTEGER);
      """)

    ready = Barrier(2)

    def reopen(_):
      ready.wait(timeout=5)
      return create_app(self.config)

    with ThreadPoolExecutor(max_workers=2) as workers:
      first, second = workers.map(reopen, range(2))
    self.assertEqual(len(self.server.calls), 1)
    with self.cache_connection() as cache:
      self.assertEqual(cache.execute("SELECT COUNT(*) FROM response").fetchone(), (0,))
      self.assertIsNone(cache.execute("SELECT name FROM sqlite_master WHERE name = 'legacy_marker'").fetchone())
    refreshed = self.request(first)
    self.assertEqual(refreshed[2], b"\x00\xff2")
    self.assertEqual(self.hit_count(), 0)
    self.assertEqual(self.request(second), refreshed)
    self.assertEqual(len(self.server.calls), 2)

  def test_cache_schema_is_initialized_before_first_request(self):
    self.config.write_text(json.dumps({"endpoints": {
      "/cached": {"url": self.url + "/file", "cache_max_age": 60},
      "/uncached": {"url": self.url + "/file", "cache_max_age": 0},
    }}), encoding="utf-8")
    create_app(self.config)

    files = list(self.cache_dir.glob("*.sqlite3"))
    self.assertEqual(len(files), 1)
    with closing(sqlite3.connect(files[0])) as cache:
      self.assertEqual(cache.execute("SELECT COUNT(*) FROM response").fetchone(), (0,))
    self.assertEqual(self.server.calls, [])

  def test_cache_filenames_are_readable_and_distinct(self):
    self.config.write_text(json.dumps({"endpoints": {
      "/reports/daily.xml": {"url": self.url + "/file", "cache_max_age": 60},
      "/reports-daily.xml": {"url": self.url + "/file", "cache_max_age": 60},
    }}), encoding="utf-8")
    app = create_app(self.config)

    files = list(self.cache_dir.glob("reports-daily.xml--*.sqlite3"))
    self.assertEqual(len(files), 2)
    self.assertEqual(self.request(app, path="/reports/daily.xml")[2], b"\x00\xff1")
    self.assertEqual(self.request(app, path="/reports-daily.xml")[2], b"\x00\xff2")

  def test_daily_expiry_overrides_max_age_and_rolls_forward(self):
    clock = self.mock_clock()
    app = self.app_for(url=self.url + "/file", cache_max_age=0, cache_expiry_time="04:00")
    for day, hour, minute, expected_count in [(1, 3, 59, 1), (1, 4, 0, 2), (1, 5, 0, 2), (2, 4, 0, 3)]:
      clock.now.return_value = datetime(2026, 1, day, hour, minute, tzinfo=timezone.utc)
      self.assertEqual(self.request(app)[2], b"\x00\xff" + str(expected_count).encode())

  def test_zoned_expiry_tracks_dst_changes(self):
    clock = self.mock_clock()
    app = self.app_for(url=self.url + "/file", cache_expiry_time="18:00 CET")
    for month, day, hour, minute, count in [
      (3, 28, 16, 59, 1),
      (3, 28, 17, 0, 2),
      (3, 29, 15, 59, 2),
      (3, 29, 16, 0, 3),
      (10, 24, 16, 0, 4),
      (10, 25, 16, 59, 4),
      (10, 25, 17, 0, 5),
    ]:
      clock.now.return_value = datetime(2026, month, day, hour, minute, tzinfo=timezone.utc)
      self.assertEqual(self.request(app)[2], b"\x00\xff" + str(count).encode())

  def test_unknown_expiry_timezone_is_rejected(self):
    with self.assertRaisesRegex(ValueError, "Unknown cache_expiry_time timezone 'Europe/Unknown'"):
      self.app_for(url=self.url + "/file", cache_expiry_time="18:00 Europe/Unknown")

  def test_json_body_defaults_to_post_but_respects_overrides(self):
    default = self.app_for(url=self.url + "/file", cache_max_age=60, json_body=None)
    explicit = self.app_for(url=self.url + "/file", cache_max_age=60, method="PUT",
                            headers={"content-type": "application/custom+json"}, json_body={"a": 1})
    self.request(default)
    self.request(explicit)
    self.assertEqual(self.server.calls[0], ("POST", "/file", "application/json", b"null"))
    method, path, content_type, body = self.server.calls[1]
    self.assertEqual((method, path, content_type, json.loads(body)),
                     ("PUT", "/file", "application/custom+json", {"a": 1}))

  def test_invalid_client_requests_and_upstream_failure(self):
    app = self.app_for(url=self.url + "/redirect", cache_max_age=60)
    self.assertEqual(self.request(app, path="/missing")[0], "404 Not Found")
    self.assertEqual(self.request(app, "POST")[:2],
                     ("405 Method Not Allowed", {
                       "Content-Type": "text/plain; charset=utf-8",
                       "Content-Length": "16",
                       "Cache-Control": "no-store",
                       "Allow": "GET, HEAD",
                     }))
    self.assertEqual(self.server.calls, [])
    for _ in range(2):
      status, _, body, error = self.request(app)
      self.assertEqual((status, body), ("502 Bad Gateway", b"Upstream fetch failed\n"))
      self.assertIn("HTTP 302", error)
    self.assertEqual([call[1] for call in self.server.calls], ["/redirect", "/redirect"])
