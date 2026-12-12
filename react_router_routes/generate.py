import json
import logging
import os
import re
import subprocess
from pathlib import Path

import typer
from jinja2 import Environment

from .version import __version__

logger = logging.getLogger("react_router_routes")


def configure_cli_logging(*, verbose: bool = False) -> None:
    """Configure stdlib logging for CLI commands."""
    level_name = "DEBUG" if verbose else os.environ.get("LOG_LEVEL")
    if not level_name:
        return
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s")
    logger.setLevel(level)


def version_callback(value: bool):
    """Display version information and exit."""
    if value:
        typer.echo(f"react-router-routes version {__version__}")
        raise typer.Exit()


def detect_package_manager(directory: Path) -> str:
    """Detect which package manager to use based on lockfiles and availability."""
    lockfile_to_manager = {
        "bun.lockb": "bun",
        "pnpm-lock.yaml": "pnpm",
        "package-lock.json": "npm",
        "yarn.lock": "yarn",
    }

    for lockfile, manager in lockfile_to_manager.items():
        if not (directory / lockfile).exists():
            continue

        if _is_package_manager_available(manager):
            return manager

    for manager in ["bun", "pnpm", "npm"]:
        if _is_package_manager_available(manager):
            return manager

    return "npm"


def _is_package_manager_available(manager: str) -> bool:
    """Check if package manager is available on system."""
    try:
        subprocess.run([manager, "--version"], capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def lint_generated_file(output_file: Path) -> None:
    """Automatically lint the generated file with ruff if available."""
    try:
        # Check if ruff is available
        subprocess.run(
            ["ruff", "--version"],
            capture_output=True,
            check=True,
        )

        # ruff.toml force-excludes "tmp", which also matches Linux /tmp when a path is passed explicitly.
        # check=False: ruff applies fixes in place and may still exit non-zero.
        subprocess.run(
            ["ruff", "check", "--fix", "--no-force-exclude", str(output_file)],
            capture_output=True,
            check=False,
        )

        subprocess.run(
            ["ruff", "format", "--no-force-exclude", str(output_file)],
            capture_output=True,
            check=False,
        )

    except (subprocess.CalledProcessError, FileNotFoundError):
        # ruff is not available or failed, continue silently
        pass


def _command_to_string(args: list[str] | tuple[str, ...]) -> str:
    return " ".join(str(arg) for arg in args)


def collect_route_patterns(routes: list[dict], parent_path: str = "") -> list[str]:
    patterns: list[str] = []
    for route in routes:
        # Clean up path by collapsing repeated slashes and removing trailing slashes
        raw = f"{parent_path}/{route.get('path', '')}"
        current_path = re.sub(r"/{2,}", "/", raw).rstrip("/") or "/"
        if "file" in route and ("path" in route or "index" in route):
            patterns.append(current_path)
        if "children" in route:
            patterns.extend(collect_route_patterns(route["children"], current_path))

    # De-duplicate while preserving order
    deduped: list[str] = []
    seen: set[str] = set()
    for p in patterns:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return deduped


def camel_to_snake(name: str) -> str:
    out: list[str] = []
    for ch in name:
        if ch.isupper():
            if out:
                out.append("_")
            out.append(ch.lower())
        else:
            out.append(ch)
    return "".join(out)


def segment_to_pascal(segment: str) -> str:
    if not segment:
        return ""
    parts = re.split(r"[^A-Za-z0-9]+", segment)
    return "".join(s[:1].upper() + s[1:] for s in parts if s)


def pattern_to_class_name(pattern: str) -> str:
    if pattern == "/":
        return "RootParams"
    name_parts: list[str] = []
    for seg in pattern.strip("/").split("/"):
        if not seg:
            continue
        if seg == "*":
            name_parts.append("Splat")
            continue
        if seg.startswith(":"):
            token = seg.lstrip(":").rstrip("?")
            name_parts.append(segment_to_pascal(token))
            continue
        name_parts.append(segment_to_pascal(seg))
    base = "".join(name_parts) or "Root"
    return f"{base}Params"


def parse_params(pattern: str) -> tuple[list[tuple[str, bool]], bool]:
    """Return ([(param_name, is_optional)], has_splat). param_name is the token as written (camelCase)."""
    params: list[tuple[str, bool]] = []
    for m in re.finditer(r":(\w+)(\?)?", pattern):
        name = m.group(1)
        is_optional = m.group(2) is not None
        params.append((name, is_optional))
    has_splat = "*" in pattern
    return params, has_splat


JINJA_TEMPLATE = r'''
"""AUTOGENERATED FILE: Do not edit manually.
Generated by react-router-routes from the React Router config.

- RoutePaths is a Literal of route patterns
- ROUTE_PATTERNS is a tuple of all route patterns
- Per-route TypedDicts define snake_case keys for params
- react_router_path builds a path from a pattern and params
- react_router_url prepends BASE_URL (env) or an explicit base_url
- SitemapConfig provides typed sitemap generation bound to these routes
"""
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Never, NotRequired, TypedDict, cast, overload
from urllib.parse import quote, urlencode

if TYPE_CHECKING:
    from react_router_routes.sitemap import (
        ChangeFreq,
        LastMod,
        ParamGenerator,
        PathPattern,
    )
    from react_router_routes.sitemap import (
        SitemapConfig as _BaseSitemapConfig,
    )
else:
    try:
        from react_router_routes.sitemap import SitemapConfig as _BaseSitemapConfig
    except ImportError:
        _BaseSitemapConfig = object

logger = logging.getLogger("react_router_routes.generated")

RoutePaths = Literal[{% for p in patterns %}{% if not loop.first %}, {% endif %}"{{ p }}"{% endfor %}]
ROUTE_PATTERNS: tuple[RoutePaths, ...] = ({% for p in patterns %}"{{ p }}", {% endfor %})

{% for r in routes if r.params or r.has_splat %}
class {{ r.class_name }}(TypedDict):
{% if r.has_splat %}
    splat: str
{% endif %}
{% for p in r.params %}
    {{ p.snake }}: {% if p.optional %}NotRequired[str]{% else %}str{% endif %}
{% endfor %}

{% endfor %}
{% if param_routes %}
if TYPE_CHECKING:
    SitemapParamGenerators = TypedDict(
        "SitemapParamGenerators",
        {
{% for r in param_routes %}
            "{{ r.pattern }}": ParamGenerator[{{ r.class_name }}],
{% endfor %}
        },
        total=False,
    )

{% endif %}

ALIAS_MAP: dict[str, dict[str, str]] = {
{% for r in routes if r.alias_map %}
    "{{ r.pattern }}": {
        {% for k,v in r.alias_map.items() %}"{{ k }}": "{{ v }}"{% if not loop.last %},
        {% endif %}{% endfor %}
    },
{% endfor %}
}

# overloads for path
{% for r in routes %}
{% if r.params or r.has_splat %}
@overload
def react_router_path(path: Literal["{{ r.pattern }}"], params: {{ r.class_name }}, *, url_params: dict[str, str] | None = None) -> str: ...
@overload
def react_router_path(path: Literal["{{ r.pattern }}"], params: Mapping[str, object], *, url_params: dict[str, str] | None = None) -> str: ...
{% else %}
@overload
def react_router_path(path: Literal["{{ r.pattern }}"], params: None | Mapping[str, object] = None, *, url_params: dict[str, str] | None = None) -> str: ...
{% endif %}
{% endfor %}
@overload
def react_router_path(path: RoutePaths, params: None | Mapping[str, object] = None, *, url_params: dict[str, str] | None = None) -> str: ...

def react_router_path(path: RoutePaths, params: Mapping[str, object] | None = None, *, url_params: dict[str, str] | None = None) -> str:
    """Render a URL path from a typed pattern and params.

    - Accepts snake_case or original token keys (via ALIAS_MAP)
    - Replaces required ":name" and optional ":name?" tokens
    - Replaces "*" with the "splat" param
    - Percent-encodes values (splat keeps "/")
    - Appends query parameters from url_params if provided
    """
    values: dict[str, object] = {} if params is None else dict(params)
    alias = ALIAS_MAP.get(path, {})
    # accept both snake_case and original token keys
    for k, v in list(values.items()):
        if k in alias:
            values[alias[k]] = v

    rendered = path

    def _replace_optional(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in values:
            return quote(str(values[name]), safe="")
        return ""

    rendered = re.sub(r":(\w+)\?", _replace_optional, rendered)

    def _replace_required(match: re.Match[str]) -> str:
        name = match.group(1)
        assert name in values, f"missing required param: {name}"
        return quote(str(values[name]), safe="")

    rendered = re.sub(r":(\w+)(?!\?)", _replace_required, rendered)

    if "*" in rendered:
        assert "splat" in values, "missing required param: splat"
        rendered = rendered.replace("*", quote(str(values["splat"]), safe="/"))

    rendered = re.sub(r"/{2,}", "/", rendered)
    if rendered != "/" and rendered.endswith("/"):
        rendered = rendered[:-1]

    # Append query parameters if provided
    if url_params:
        query_string = urlencode(url_params)
        rendered += f"?{query_string}"

    return rendered

# overloads for url
{% for r in routes %}
{% if r.params or r.has_splat %}
@overload
def react_router_url(path: Literal["{{ r.pattern }}"], params: {{ r.class_name }}, *, base_url: str | None = None, url_params: dict[str, str] | None = None) -> str: ...
@overload
def react_router_url(path: Literal["{{ r.pattern }}"], params: Mapping[str, object], *, base_url: str | None = None, url_params: dict[str, str] | None = None) -> str: ...
{% else %}
@overload
def react_router_url(path: Literal["{{ r.pattern }}"], params: None | Mapping[str, object] = None, *, base_url: str | None = None, url_params: dict[str, str] | None = None) -> str: ...
{% endif %}
{% endfor %}
@overload
def react_router_url(path: RoutePaths, params: None | Mapping[str, object] = None, *, base_url: str | None = None, url_params: dict[str, str] | None = None) -> str: ...

def react_router_url(path: RoutePaths, params: Mapping[str, object] | None = None, *, base_url: str | None = None, url_params: dict[str, str] | None = None) -> str:
    """Build a full URL by prepending base_url or ENV BASE_URL to the path."""
    built = react_router_path(path, params, url_params=url_params)
    base = base_url if base_url is not None else os.environ.get("BASE_URL")
    if not base:
        logger.warning("BASE_URL missing; returning path only: %s", path)
        return built

    return base.rstrip("/") + built


class SitemapConfig(_BaseSitemapConfig):
    """Typed SitemapConfig pre-bound to this project's React Router routes."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        output: Path | str | None = None,
        gzip: bool | None = None,
        exclude: Sequence["PathPattern"] = (),
        exclude_regex: Sequence["PathPattern"] = (),
        include: Sequence["PathPattern"] = (),
        include_regex: Sequence["PathPattern"] = (),
{% if param_routes %}
        param_generators: "SitemapParamGenerators | None" = None,
{% else %}
        param_generators: Mapping[Never, Any] | None = None,
{% endif %}
        default_lastmod: "LastMod | None" = None,
        default_changefreq: "ChangeFreq | None" = None,
        default_priority: float | None = None,
    ) -> None:
        if _BaseSitemapConfig is object:
            raise ImportError(
                "react-router-routes must be installed to use SitemapConfig"
            )
        super().__init__(
            routes=ROUTE_PATTERNS,
            base_url=base_url,
            output=output,
            gzip=gzip,
            exclude=exclude,
            exclude_regex=exclude_regex,
            include=include,
            include_regex=include_regex,
            param_generators=cast("Mapping[str, Any] | None", param_generators),
            default_lastmod=default_lastmod,
            default_changefreq=default_changefreq,
            default_priority=default_priority,
            path_renderer=react_router_path,
        )

{% if param_routes|length > 1 %}
{% for r in param_routes %}
    @overload
    def params(
        self,
        path: Literal["{{ r.pattern }}"],
    ) -> Callable[["ParamGenerator[{{ r.class_name }}]"], "ParamGenerator[{{ r.class_name }}]"]: ...
{% endfor %}
    def params(self, path: Any) -> Any:  # type: ignore[override]
        return super().params(path)
{% elif param_routes|length == 1 %}
{% set r = param_routes[0] %}
    def params(  # type: ignore[override]
        self,
        path: Literal["{{ r.pattern }}"],
    ) -> Callable[["ParamGenerator[{{ r.class_name }}]"], "ParamGenerator[{{ r.class_name }}]"]:
        return super().params(path)
{% else %}
    def params(self, path: Never) -> Any:  # type: ignore[override]
        return super().params(path)
{% endif %}
'''


def render_routes_module(patterns: list[str]) -> str:
    # Build context for Jinja
    routes = []
    for pattern in patterns:
        params, has_splat = parse_params(pattern)
        route = {
            "pattern": pattern,
            "class_name": pattern_to_class_name(pattern),
            "has_splat": has_splat,
            "params": [
                {
                    "name": token,
                    "snake": camel_to_snake(token),
                    "optional": is_optional,
                }
                for token, is_optional in params
            ],
            "alias_map": {camel_to_snake(token): token for token, _ in params},
        }
        routes.append(route)

    param_routes = [r for r in routes if r["params"] or r["has_splat"]]

    env = Environment()
    template = env.from_string(JINJA_TEMPLATE)
    return (
        template.render(
            patterns=patterns,
            routes=routes,
            param_routes=param_routes,
        )
        + "\n"
    )


def load_route_patterns(
    *,
    directory: Path | None = None,
    json_file: Path | None = None,
) -> list[str]:
    """Load React Router route patterns from a JSON file or by running react-router in a project directory."""
    if json_file is not None:
        routes_json = json.loads(json_file.read_text())
    else:
        if directory is None:
            directory = Path.cwd()
            logger.info("using default directory: %s", directory)

        # Detect and use appropriate package manager
        package_manager = detect_package_manager(directory)
        typer.echo(f"Using package manager: {package_manager}")

        result = subprocess.run(
            [package_manager, "react-router", "routes", "--json"],
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,  # returncode is inspected explicitly below
        )

        if result.returncode != 0:
            command = _command_to_string(result.args)
            logger.debug(
                "react-router command failed: package_manager=%s command=%s exit_code=%s stdout=%s stderr=%s",
                package_manager,
                command,
                result.returncode,
                result.stdout or "",
                result.stderr or "",
            )
            typer.echo(f"Error running react-router with {package_manager}")
            raise typer.Exit(1)

        try:
            routes_json = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            command = _command_to_string(result.args)
            typer.echo(f"Error parsing JSON from `{command}`", err=True)
            typer.echo(
                (
                    "react-router returned invalid JSON: "
                    f"{exc.msg} at line {exc.lineno}, column {exc.colno}"
                ),
                err=True,
            )
            typer.echo(
                "Run this manually in your app directory to inspect the raw output:",
                err=True,
            )
            typer.echo(f"  cd {directory}", err=True)
            typer.echo(f"  {command}", err=True)

            raise typer.Exit(1) from exc

    return collect_route_patterns(routes_json)


def generate_route_types(
    output_file: Path = typer.Argument(
        ..., help="Path to write the generated Python routes module"
    ),
    directory: Path | None = typer.Option(
        None,
        "--directory",
        "-d",
        help="Path to React Router project directory (auto-detects package manager: bun, pnpm, or npm)",
    ),
    json_file: Path | None = typer.Option(
        None,
        "--json-file",
        "-j",
        help="Path to an existing react-router routes JSON file (skips package manager detection)",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Enable debug logging",
    ),
    version_flag: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=version_callback,
        is_eager=True,
        help="Show version and exit.",
    ),
):
    """Generate Python route typings and helpers from React Router routes.

    You must supply either --json-file or --directory. If both are supplied, --json-file wins.
    """

    configure_cli_logging(verbose=verbose)

    patterns = load_route_patterns(directory=directory, json_file=json_file)
    content = render_routes_module(patterns)
    output_file.write_text(content)

    # Automatically lint the generated file with ruff if available
    lint_generated_file(output_file)

    try:
        relative_output = output_file.relative_to(Path.cwd())
    except ValueError:
        relative_output = output_file

    typer.secho(f"Generated route types: {relative_output}", fg=typer.colors.GREEN)


def main():
    typer.run(generate_route_types)


if __name__ == "__main__":
    main()
