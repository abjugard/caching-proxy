from pathlib import Path

from cache import MemoryCache
from config import load_config
from upstream import Upstream, UpstreamError


def create_app(config_path):
  endpoints = load_config(config_path)
  caches = {path: MemoryCache(endpoint) for path, endpoint in endpoints.items()}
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
      status, headers, body = caches[path].get(lambda: upstream.fetch(endpoint))
    except UpstreamError as error:
      print(f"Upstream fetch failed for {path!r}: {error}", file=environ["wsgi.errors"])
      return reply("502 Bad Gateway", b"Upstream fetch failed\n")

    start_response(status, headers.copy())
    return [] if method == "HEAD" else [body]

  return app


app = create_app(Path(__file__).with_name("config.json"))
