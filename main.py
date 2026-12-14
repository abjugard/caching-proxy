from pathlib import Path

from cache import CacheError, DiskCache
from config import load_config
from upstream import Upstream, UpstreamError


def create_app(config_path):
  cache_dir, endpoints = load_config(config_path)
  if any(endpoint.cache_enabled for endpoint in endpoints.values()):
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
  cache = DiskCache(cache_dir)
  upstream = Upstream()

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
      status, headers, body = cache.get(path, endpoint, lambda: upstream.fetch(endpoint))
    except CacheError as error:
      print(f"Disk cache failed for {path!r}: {error}", file=environ["wsgi.errors"])
      return reply("500 Internal Server Error", b"Disk cache unavailable\n")
    except UpstreamError as error:
      print(f"Upstream fetch failed for {path!r}: {error}", file=environ["wsgi.errors"])
      return reply("502 Bad Gateway", b"Upstream fetch failed\n")

    start_response(status, headers)
    return [] if method == "HEAD" else [body]

  return app


app = create_app(Path(__file__).with_name("config.json"))
