[![Release Notes](https://img.shields.io/github/release/iloveitaly/react-router-routes)](https://github.com/iloveitaly/react-router-routes/releases)
[![Downloads](https://static.pepy.tech/badge/react-router-routes/month)](https://pepy.tech/project/react-router-routes)
![GitHub CI Status](https://github.com/iloveitaly/react-router-routes/actions/workflows/build_and_publish.yml/badge.svg)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

# Generate Typed Python URL Helpers from React Router Routes

Generate strongly-typed Python helpers (TypedDict param objects + overloads) from a React Router v6+ route tree. This is useful when a Python backend, worker, or test suite needs to construct URLs that stay in sync with a JavaScript/TypeScript frontend using React Router.

[Take a look at this project for a live usage example.](https://github.com/iloveitaly/python-starter-template/blob/0946513b9430c1cd4eb2b115ea596ae2ffc6994a/just/python.just#L61-L62)

## How it works

Given a React Router project, the CLI either:

* Auto-detects your package manager (bun, pnpm, or npm) and runs `<package-manager> react-router routes --json` (if you pass `--directory`), or
* Reads a pre-generated JSON file (if you pass `--json-file`)

It walks the returned route objects and produces a Python module containing:

* `RoutePaths` Literal of every concrete route pattern (e.g. `/users/:userId?`, `/files/*`).
* Per-route `TypedDict` classes containing snake_case parameter keys.
* Overloaded `react_router_path()` to build a relative path with validation + percent-encoding.
* Overloaded `react_router_url()` to prepend a base URL (explicit argument or `BASE_URL` env var).
* Optional `url_params` argument on both functions to append query string parameters.
* A typed `SitemapConfig` class pre-bound to your routes for generating XML sitemaps.

## Installation

Using uv (recommended):

```bash
uv add react-router-routes
```

## Local CLI development

Run `just install_editable` to install this checkout globally in editable mode. Source changes are reflected without reinstalling.

This requires `uv`, `just`, `zsh`, and `jq`. If mise is available, the recipe also updates every installed `pipx:react-router-routes` environment so mise can use the local checkout. Re-run after mise upgrades, which replace those editable installations.

## Prerequisites

Your JS project must have `react-router` and a package manager with the `react-router routes --json` command available (React Router v6+ data APIs). The tool automatically detects your package manager (bun, pnpm, or npm) based on lockfiles and availability. The Python process must run inside (or have access to) that project directory so the CLI can execute the command.

## CLI Usage

The script entry point is named `react-router-routes` (see `pyproject.toml`):

```bash
react-router-routes <output_file> [--directory <path> | --json-file <path>]
```

`<output_file>` is the path to write the generated Python routes module (created or overwritten, and formatted with `ruff` if available).

Two ways to supply routes:

1. Have the tool invoke `<package-manager> react-router routes --json` by providing a directory (auto-detects bun, pnpm, or npm):

```bash
react-router-routes app/generated/frontend_routes.py --directory ./frontend
```

2. Provide an existing JSON file (output of `pnpm react-router routes --json`):

```bash
react-router-routes app/generated/frontend_routes.py --json-file tests/react-router.json
```

Then import the generated module in Python code:

```python
from app.generated.frontend_routes import (
    RoutePaths,
    react_router_path,
    react_router_url,
)

# Basic path generation
react_router_path("/users/:userId", {"user_id": 123})  # -> '/users/123'

# URL generation with base URL
react_router_url(
    "/files/*", {"splat": "docs/readme.md"}, base_url="https://example.com"
)
# -> 'https://example.com/files/docs/readme.md'

# Adding query parameters with url_params
react_router_path(
    "/users/:userId", {"user_id": 123}, url_params={"tab": "profile", "edit": "true"}
)
# -> '/users/123?tab=profile&edit=true'

react_router_url(
    "/home", base_url="https://example.com", url_params={"page": "1", "sort": "name"}
)
# -> 'https://example.com/home?page=1&sort=name'
```


## Sitemap Generation Support

Generate XML sitemaps (`.xml` or `.xml.gz`) directly from your React Router routes using a Python config module and the `react-router-sitemap` CLI.

Sitemap generation is intentionally stateless with no built-in caching or automatic regeneration—run the CLI on a schedule (e.g. via cron, a scheduled worker, or a build step) whenever you want to refresh your sitemap.

### Default Route Behavior

* **Static routes** (routes without `:param` or `*` segments) are **included** by default.
* **Parameterized routes** (routes containing `:param`, `:param?`, or `*`) are **excluded** by default. To include them, register a param generator function that yields parameter dictionaries to substitute into the route.

### Configuration

Create a Python module (e.g. `sitemap_config.py`) using the generated `SitemapConfig` class from your routes module so route paths and param dictionaries get full static type checking:

```python
from collections.abc import Iterator

from app.generated import frontend_routes
from react_router_routes.sitemap import SitemapEntry

sitemap = frontend_routes.SitemapConfig(
    # Falls back to the BASE_URL environment variable if omitted.
    base_url="https://example.com",
    # Output path (can also be overridden via CLI --output).
    output="public/sitemap.xml.gz",
    # Enable gzip compression (also enabled automatically when output ends with .gz).
    gzip=True,
    # Optional sitemap metadata defaults
    default_changefreq="weekly",
    default_priority=0.5,
    # Exclude routes by exact static path string (also accepts re.Pattern)
    exclude=["/login", "/settings"],
    # Exclude routes by regex pattern using raw string literals
    exclude_regex=[
        r"^/admin(/|$)",
        r"^/internal/",
    ],
    # Explicit includes always override excludes
    include=["/admin/status"],
    include_regex=[
        r"^/internal/docs/",
    ],
)


# Register a param generator for a parameterized route.
# Both the route pattern string ("/users/:userId") and the yielded TypedDict
# are type-checked by pyright/mypy—typos in the route path or param keys fail type checking.
@sitemap.params("/users/:userId")
def user_profile_params() -> Iterator[frontend_routes.UsersUserIdParams]:
    for user in get_public_users():
        yield {"user_id": str(user.id)}


# Yield SitemapEntry for per-URL metadata (lastmod, changefreq, priority, url_params).
@sitemap.params("/blog/:slug")
def blog_post_params() -> Iterator[SitemapEntry[frontend_routes.BlogSlugParams]]:
    for post in get_published_posts():
        yield SitemapEntry(
            params={"slug": post.slug},
            lastmod=post.updated_at,  # datetime, date, or ISO 8601 string
            changefreq="monthly",
            priority=0.8,
        )


# Splat routes use the "splat" param key, matching react_router_path/react_router_url.
@sitemap.params("/docs/*")
def docs_params() -> Iterator[frontend_routes.DocsSplatParams]:
    for doc_path in list_doc_paths():
        yield {"splat": doc_path}
```

Param generators can also be async generators (`async def ... -> AsyncIterator[...]`), return lists/iterables, or be passed declaratively on `SitemapConfig` via `param_generators={"/users/:userId": user_profile_params}` (which is also type-checked).

If you aren't using a generated routes module, you can import `SitemapConfig` directly from `react_router_routes.sitemap` and supply `routes`, `directory`, or `json_file` (or pass `--directory` / `--json-file` on the CLI).

### Include / Exclude Precedence

Filtering is evaluated in this order for every candidate route/URL:

1. If any rule in `include` or `include_regex` matches, the URL is **included** (overrides `exclude` / `exclude_regex`).
2. Otherwise, if any rule in `exclude` or `exclude_regex` matches, the URL is **excluded**.
3. Otherwise, static routes are **included**, and parameterized routes are **included** only if a param generator is registered for them.

### CLI Usage

Run the `react-router-sitemap` CLI pointing at your config file (or `module.path:attribute` reference):

```bash
# Uses output, base_url, and gzip settings from sitemap_config.py
react-router-sitemap --config ./sitemap_config.py

# Target a specific config object (or zero-arg factory function) by module path
react-router-sitemap --config app.sitemap:sitemap

# Override output path, base URL, or gzip compression from the CLI
react-router-sitemap \
  --config ./sitemap_config.py \
  --output ./public/sitemap.xml.gz \
  --base-url https://example.com \
  --gzip

# Generate directly from a React Router project or JSON file without a generated routes module
react-router-sitemap --directory ./frontend --base-url https://example.com --output ./public/sitemap.xml
react-router-sitemap --json-file ./tests/react-router.json --base-url https://example.com --output ./public/sitemap.xml
```

### Programmatic Usage

You can also invoke generation directly from Python (for example, inside an existing cron task or management command):

```python
from sitemap_config import sitemap

# Writes to sitemap.output and returns the generated Path
output_path = sitemap.generate()

# Or render the XML string/bytes directly without writing to disk
xml_content = sitemap.render()
gz_bytes = sitemap.render_bytes(gzip=True)
```

### Example Cron Setup

```cron
# Regenerate compressed sitemap daily at 3:00 AM
0 3 * * * BASE_URL=https://example.com /path/to/.venv/bin/react-router-sitemap --config /app/sitemap_config.py
```

## Environment Variables

* `BASE_URL` (optional) – If set and you omit `base_url` when calling `react_router_url` or generating a sitemap, this value is prepended. For `react_router_url`, if missing the function returns the path and logs a warning; for sitemap generation, `base_url` is required.
* `LOG_LEVEL` (optional) – Standard Python logging level (INFO, DEBUG, etc.).

## [MIT License](LICENSE)

---

*This project was created from [iloveitaly/python-package-template](https://github.com/iloveitaly/python-package-template)*
