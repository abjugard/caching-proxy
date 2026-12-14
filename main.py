import json
import re
import time
from datetime import datetime, timedelta, timezone
from http.client import HTTPException, responses
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class NoRedirects(HTTPRedirectHandler):
  def redirect_request(self, req, fp, code, msg, headers, newurl):
    return None


class Endpoint:
  def __init__(self, config):
    url = config["url"]
    if not isinstance(url, str):
      raise ValueError("url must be an HTTP or HTTPS URL")
    parsed_url = urlsplit(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
      raise ValueError("url must be an HTTP or HTTPS URL")

    self.expiry = config.get("cache_expiry_time")
    self.max_age = config.get("cache_max_age")
    if self.expiry is not None:
      match = isinstance(self.expiry, str) and re.fullmatch(
        r"([01][0-9]|2[0-3]):([0-5][0-9])(?: (\S+))?", self.expiry
      )
      if not match:
        raise ValueError("cache_expiry_time must be HH:MM or HH:MM <timezone>")
      hour, minute, zone = match.groups()
      try:
        expiry_zone = timezone.utc if zone in (None, "UTC") else ZoneInfo(zone)
      except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"Unknown cache_expiry_time timezone {zone!r}; check IANA timezone data") from error
      self.expiry = int(hour), int(minute), expiry_zone
    elif type(self.max_age) is not int or self.max_age < 0:
      raise ValueError("cache_max_age must be a nonnegative integer in seconds")

    headers = config.get("headers", {})
    if not isinstance(headers, dict) or not all(isinstance(value, str) for value in headers.values()):
      raise ValueError("headers must be an object with string values")
    self.headers = {name.lower(): value for name, value in headers.items()}
    self.body = None
    if "json_body" in config:
      self.body = json.dumps(config["json_body"], allow_nan=False).encode("utf-8")
      self.headers.setdefault("content-type", "application/json")
    self.method = config.get("method", "POST" if self.body is not None else "GET")
    if not isinstance(self.method, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", self.method):
      raise ValueError("method must be an HTTP method token")
    self.url = url
    self.lock = Lock()
    self.cached = None
    self.cache_time = None

  def fresh(self):
    if self.expiry is not None:
      return datetime.now(timezone.utc) < self.cache_time
    return time.monotonic() - self.cache_time < self.max_age

  def get(self, opener):
    with self.lock:
      if self.cached is not None and self.fresh():
        return self.cached

      request = Request(self.url, data=self.body, headers=self.headers, method=self.method)
      with opener.open(request, timeout=15) as response:
        body = response.read()
        status = f"{response.status} {responses.get(response.status, 'Success')}"
        headers = [(name, value) for name, value in response.headers.items()
                   if name.lower() in {"content-type", "content-encoding", "content-disposition", "content-range"}]
        if response.status != 204:
          headers.append(("Content-Length", str(len(body))))
        headers.append(("Cache-Control", "no-store"))

      fetched_at = datetime.now(timezone.utc)
      headers.append(("X-Cache-Fetched-At", fetched_at.isoformat().replace("+00:00", "Z")))
      if self.expiry is not None:
        hour, minute, zone = self.expiry
        cutoff = fetched_at.astimezone(zone).replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
        if cutoff.astimezone(timezone.utc) <= fetched_at:
          cutoff += timedelta(days=1)
        self.cache_time = cutoff.astimezone(timezone.utc)
      else:
        self.cache_time = time.monotonic()
      self.cached = status, headers, body
      return self.cached


def create_app(config_path):
  with Path(config_path).open(encoding="utf-8") as file:
    config = json.load(file)
  if not isinstance(config, dict) or not isinstance(config.get("endpoints"), dict):
    raise ValueError("config must contain an endpoints object")

  endpoints = {}
  for path, settings in config["endpoints"].items():
    if not path.startswith("/") or "?" in path or "#" in path:
      raise ValueError(f"Invalid endpoint path: {path!r}")
    if not isinstance(settings, dict):
      raise ValueError(f"Endpoint {path!r} must be an object")
    try:
      endpoints[path] = Endpoint(settings)
    except (KeyError, ValueError) as error:
      raise ValueError(f"Invalid configuration for {path!r}: {error}") from error
  opener = build_opener(NoRedirects())

  def app(environ, start_response):
    method = environ["REQUEST_METHOD"]

    def reply(status, body, extra_headers=()):
      headers = [("Content-Type", "text/plain; charset=utf-8"),
                 ("Content-Length", str(len(body))), ("Cache-Control", "no-store")]
      start_response(status, headers + list(extra_headers))
      return [] if method == "HEAD" else [body]

    path = environ["PATH_INFO"]
    endpoint = endpoints.get(path)
    if endpoint is None:
      return reply("404 Not Found", b"Unknown endpoint\n")
    if method not in {"GET", "HEAD"}:
      return reply("405 Method Not Allowed", b"Use GET or HEAD\n", [("Allow", "GET, HEAD")])
    try:
      status, headers, body = endpoint.get(opener)
    except (URLError, HTTPException, OSError, ValueError) as error:
      detail = type(error).__name__
      if isinstance(error, HTTPError):
        detail = f"HTTP {error.code}"
        error.close()
      print(f"Upstream fetch failed for {path!r}: {detail}", file=environ["wsgi.errors"])
      return reply("502 Bad Gateway", b"Upstream fetch failed\n")

    start_response(status, headers.copy())
    return [] if method == "HEAD" else [body]

  return app


app = create_app(Path(__file__).with_name("config.json"))
