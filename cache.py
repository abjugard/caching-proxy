import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from threading import Lock

from config import EndpointConfig
from upstream import Response


class MemoryCache:
  def __init__(self, endpoint: EndpointConfig):
    self.endpoint = endpoint
    self.lock = Lock()
    self.cached: Response | None = None
    self.cutoff: datetime | None = None
    self.fetched_at = 0.0

  def fresh(self):
    if self.cutoff is not None:
      return datetime.now(timezone.utc) < self.cutoff
    return time.monotonic() - self.fetched_at < self.endpoint.max_age

  def get(self, fetch: Callable[[], tuple[datetime, Response]]) -> Response:
    with self.lock:
      if self.cached is not None and self.fresh():
        return self.cached

      fetched_at, response = fetch()
      if self.endpoint.expiry is not None:
        hour, minute, zone = self.endpoint.expiry
        cutoff = fetched_at.astimezone(zone).replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
        if cutoff.astimezone(timezone.utc) <= fetched_at:
          cutoff += timedelta(days=1)
        self.cutoff = cutoff.astimezone(timezone.utc)
      else:
        self.fetched_at = time.monotonic()
      self.cached = response
      return response
