import json
import re
from dataclasses import dataclass
from datetime import timezone, tzinfo
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class EndpointConfig:
  url: str
  method: str
  headers: dict[str, str]
  body: bytes | None
  max_age: int
  expiry: tuple[int, int, tzinfo] | None
  config_key: str

  @property
  def cache_enabled(self):
    return self.expiry is not None or self.max_age != 0


def parse_endpoint(settings):
  url = settings["url"]
  if not isinstance(url, str):
    raise ValueError("url must be an HTTP or HTTPS URL")
  parsed_url = urlsplit(url)
  if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
    raise ValueError("url must be an HTTP or HTTPS URL")

  expiry_time = settings.get("cache_expiry_time")
  expiry = None
  max_age = 0
  if expiry_time is not None:
    match = isinstance(expiry_time, str) and re.fullmatch(
      r"([01][0-9]|2[0-3]):([0-5][0-9])(?: (\S+))?", expiry_time
    )
    if not match:
      raise ValueError("cache_expiry_time must be HH:MM or HH:MM <timezone>")
    hour, minute, zone = match.groups()
    try:
      expiry_zone = timezone.utc if zone in (None, "UTC") else ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as error:
      raise ValueError(f"Unknown cache_expiry_time timezone {zone!r}; check IANA timezone data") from error
    expiry = int(hour), int(minute), expiry_zone
  else:
    max_age = settings.get("cache_max_age")
    if type(max_age) is not int or max_age < 0:
      raise ValueError("cache_max_age must be a nonnegative integer in seconds")

  headers = settings.get("headers", {})
  if not isinstance(headers, dict) or not all(isinstance(value, str) for value in headers.values()):
    raise ValueError("headers must be an object with string values")
  headers = {name.lower(): value for name, value in headers.items()}
  body = None
  if "json_body" in settings:
    body = json.dumps(settings["json_body"], allow_nan=False).encode("utf-8")
    headers.setdefault("content-type", "application/json")
  method = settings.get("method", "POST" if body is not None else "GET")
  if not isinstance(method, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", method):
    raise ValueError("method must be an HTTP method token")
  config_key = sha256(json.dumps(settings, separators=(",", ":")).encode()).hexdigest()
  return EndpointConfig(url, method, headers, body, max_age, expiry, config_key)


def load_config(config_path) -> tuple[Path, dict[str, EndpointConfig]]:
  config_path = Path(config_path).resolve()
  with config_path.open(encoding="utf-8") as file:
    config = json.load(file)
  if not isinstance(config, dict) or not isinstance(config.get("endpoints"), dict):
    raise ValueError("config must contain an endpoints object")

  cache_dir = config.get("cache_dir", ".cache/caching-proxy")
  if not isinstance(cache_dir, str) or not cache_dir:
    raise ValueError("cache_dir must be a nonempty directory path")

  endpoints = {}
  for path, settings in config["endpoints"].items():
    if not path.startswith("/") or "?" in path or "#" in path:
      raise ValueError(f"Invalid endpoint path: {path!r}")
    if not isinstance(settings, dict):
      raise ValueError(f"Endpoint {path!r} must be an object")
    try:
      endpoints[path] = parse_endpoint(settings)
    except (KeyError, ValueError) as error:
      raise ValueError(f"Invalid configuration for {path!r}: {error}") from error
  return config_path.parent / cache_dir, endpoints
