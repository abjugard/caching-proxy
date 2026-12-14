# Caching proxy for caddy-snake

Each configured path caches one upstream response on disk. A cache miss or
expiry triggers a fetch on the next request. Caddy workers sharing the same
cache directory coordinate refreshes for each path. No Python packages are
required.

Clone this repository on your Caddy server. From the clone, run
`cp config.json.example config.json` once, then edit `config.json` for your
upstreams. Git ignores `config.json`, so keep server-specific settings there.

Run `mise exec -- python --version` to create `.venv` if needed. The Python
version in `mise.toml` must match the major and minor version used by
caddy-snake, and the Caddy service user must be able to access `.venv`.

Add this inside the desired site block. The `venv` directive points Caddy at
the environment without relying on shell activation:

```caddyfile
route {
  python {
    module_wsgi "main:app"
    working_dir "/absolute/path/to/caching-proxy"
    venv "/absolute/path/to/caching-proxy/.venv"
  }
}
```

If the site serves other apps, give `route` a matcher for the configured paths.
Restart Caddy after editing `config.json`. Fresh entries survive restarts.
Changing an endpoint's settings invalidates its cached response.
On startup, the proxy deletes and recreates cache files with an incompatible
schema. Stop the old workers before deploying a schema change rather than
using a rolling reload. The next request refetches the response.

The optional top-level `cache_dir` defaults to `.cache` beside
`config.json`. Relative paths are resolved from the config directory. The
cache uses one SQLite file per endpoint on a local filesystem. Use a private
directory outside any URL served by Caddy's file server, and make it writable
by the Caddy service user. If the checkout is read-only, set `cache_dir` to an
absolute writable path, such as `/var/lib/caddy/caching-proxy`.

Cache filenames start with a readable endpoint name, such as
`daily-report--<hash>.sqlite3` for `/daily-report`. The full path hash keeps names
distinct even if two paths sanitize to the same name. Older hash-only files
are left untouched; the proxy refetches into the new files as needed.

`config.json` maps exact paths under `endpoints` to settings:

| Setting | Behavior |
| --- | --- |
| `url` | Required upstream HTTP(S) URL. Use the final URL; redirects are not followed. |
| `cache_max_age` | Seconds from a successful fetch. Use `0` to disable caching. |
| `cache_expiry_time` | Daily cutoff in `HH:MM` (UTC) or `HH:MM <timezone>` format. When set, it overrides `cache_max_age`. |
| `method` | Upstream HTTP method. Defaults to `GET`, or `POST` if `json_body` is present. An explicit value always wins. |
| `headers` | Optional object of upstream header names and string values. |
| `json_body` | Optional JSON value to send upstream. Defaults the upstream `Content-Type` to `application/json` unless configured. |

Set at least one expiry option per path. Clients use `GET` or `HEAD`; their
headers, query strings, and bodies do not affect the upstream request. If an
upstream fetch returns a non-2xx status, the proxy serves the previous cached
response if one exists for the current settings and retries on every request
until a refresh succeeds. Without a cached response, or if the fetch fails
without an HTTP response, the proxy returns `502`.

Only expose these paths to clients permitted to read the upstream results,
especially if the configured headers contain credentials.

Successful `GET` and `HEAD` responses include `X-Cache-Fetched-At`, the time
the upstream fetch completed (ISO 8601 in UTC). It stays the same on cache hits.
The SQLite `hit_count` column counts `GET` and `HEAD` requests served from the
cached response across all workers. Each successful upstream refresh resets it
to zero.

Time zone names come from the server's IANA time zone database. Prefer
`18:00 Europe/Berlin`; `18:00 CET` also works if the server has that alias.
Both follow local daylight saving rules. During clock changes, a repeated
cutoff uses its first occurrence, and a skipped cutoff moves forward by the
size of the clock change.

## Running tests

Run `mise run test` from the project directory. The tests create their own
temporary configs; neither a local `config.json` nor Caddy is needed.
