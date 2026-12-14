import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from config import EndpointConfig
from upstream import Response


class CacheError(Exception):
  pass


class DiskCache:
  def __init__(self, directory: Path):
    self.directory = directory

  def get(self, path: str, endpoint: EndpointConfig, fetch: Callable[[], tuple[datetime, Response]]) -> Response:
    if not endpoint.cache_enabled:
      return fetch()[1]

    cache_path = self.directory / f"{sha256(path.encode()).hexdigest()}.sqlite3"
    try:
      with closing(sqlite3.connect(cache_path, timeout=60)) as cache, cache:
        cache.execute("BEGIN IMMEDIATE")
        cache.execute("""
          CREATE TABLE IF NOT EXISTS response (
            id INTEGER PRIMARY KEY, config_key TEXT NOT NULL,
            fetched_at REAL NOT NULL, cutoff REAL,
            status TEXT NOT NULL, headers TEXT NOT NULL, body BLOB NOT NULL
          )
        """)
        entry = cache.execute(
          "SELECT fetched_at, cutoff FROM response WHERE id = 1 AND config_key = ?",
          (endpoint.config_key,)
        ).fetchone()
        if entry is not None:
          fetched_at, cutoff = entry
          now = datetime.now(timezone.utc).timestamp()
          fresh = now < cutoff if cutoff is not None else now - fetched_at < endpoint.max_age
          if fetched_at <= now and fresh:
            status, headers, body = cache.execute(
              "SELECT status, headers, body FROM response WHERE id = 1"
            ).fetchone()
            return status, [tuple(header) for header in json.loads(headers)], body

        fetched_at, (status, headers, body) = fetch()
        cutoff = None
        if endpoint.expiry is not None:
          hour, minute, zone = endpoint.expiry
          local_cutoff = fetched_at.astimezone(zone).replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
          if local_cutoff.timestamp() <= fetched_at.timestamp():
            local_cutoff += timedelta(days=1)
          cutoff = local_cutoff.timestamp()
        cache.execute("INSERT OR REPLACE INTO response VALUES (1, ?, ?, ?, ?, ?, ?)",
                      (endpoint.config_key, fetched_at.timestamp(), cutoff, status, json.dumps(headers), body))
        return status, headers, body
    except (sqlite3.Error, json.JSONDecodeError) as error:
      raise CacheError(str(error)) from error
