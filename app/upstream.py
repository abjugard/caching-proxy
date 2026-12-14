from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException, responses
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import EndpointConfig


@dataclass(frozen=True)
class Response:
  status: str
  headers: list[tuple[str, str]]
  body: bytes


class UpstreamError(Exception):
  pass


class UpstreamStatusError(UpstreamError):
  def __init__(self, status: int):
    super().__init__(f"HTTP {status}")


class NoRedirects(HTTPRedirectHandler):
  def redirect_request(self, req, fp, code, msg, headers, newurl):
    return None


class Upstream:
  def __init__(self):
    self.opener = build_opener(NoRedirects())

  def fetch(self, endpoint: EndpointConfig) -> tuple[datetime, Response]:
    try:
      request = Request(endpoint.url, data=endpoint.body, headers=endpoint.headers, method=endpoint.method)
      with self.opener.open(request, timeout=15) as response:
        if not 200 <= response.status < 300:
          raise UpstreamStatusError(response.status)
        body = response.read()
        status = f"{response.status} {responses.get(response.status, 'Success')}"
        headers = [(name, value) for name, value in response.headers.items()
                   if name.lower() in {"content-type", "content-encoding", "content-disposition", "content-range"}]
        if response.status != 204:
          headers.append(("Content-Length", str(len(body))))
        headers.append(("Cache-Control", "no-store"))
    except HTTPError as error:
      error.close()
      raise UpstreamStatusError(error.code) from error
    except (URLError, HTTPException, OSError, ValueError) as error:
      raise UpstreamError(type(error).__name__) from error

    fetched_at = datetime.now(timezone.utc)
    headers.append(("X-Cache-Fetched-At", fetched_at.isoformat().replace("+00:00", "Z")))
    return fetched_at, Response(status=status, headers=headers, body=body)
