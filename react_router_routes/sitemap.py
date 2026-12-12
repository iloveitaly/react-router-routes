"""Sitemap generation support for React Router routes."""

import asyncio
import gzip as gzip_lib
import importlib
import importlib.util
import inspect
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, cast, get_args
from urllib.parse import quote, urlencode

import typer

from .generate import (
    camel_to_snake,
    configure_cli_logging,
    load_route_patterns,
    parse_params,
    version_callback,
)

SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"

logger = logging.getLogger("react_router_routes.sitemap")

type ChangeFreq = Literal[
    "always",
    "hourly",
    "daily",
    "weekly",
    "monthly",
    "yearly",
    "never",
]
type LastMod = datetime | date | str
type PathPattern = str | re.Pattern[str]
type PathRenderer = Callable[..., str]
type ParamGeneratorResult[ParamsT: Mapping[str, object]] = (
    Iterable[ParamsT | SitemapEntry[ParamsT]]
    | AsyncIterable[ParamsT | SitemapEntry[ParamsT]]
)
type ParamGenerator[ParamsT: Mapping[str, object]] = Callable[
    [],
    ParamGeneratorResult[ParamsT],
]


@dataclass(frozen=True, slots=True)
class SitemapEntry[ParamsT: Mapping[str, object]]:
    """Per-URL sitemap entry returned by a param generator."""

    params: ParamsT
    lastmod: LastMod | None = None
    changefreq: ChangeFreq | None = None
    priority: float | None = None
    url_params: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        _validate_priority(self.priority)


@dataclass(frozen=True, slots=True)
class ResolvedSitemapEntry:
    """Concrete URL entry ready to be serialized into XML."""

    loc: str
    path: str
    pattern: str
    lastmod: str | None = None
    changefreq: ChangeFreq | None = None
    priority: float | None = None


def _validate_priority(priority: float | None) -> None:
    if priority is not None and not (0.0 <= priority <= 1.0):
        raise ValueError(
            f"Sitemap priority must be between 0.0 and 1.0, got {priority}"
        )


def _format_priority(priority: float) -> str:
    if round(priority, 1) == priority:
        return f"{priority:.1f}"
    return f"{priority:.2f}".rstrip("0").rstrip(".")


def _format_lastmod(lastmod: LastMod | None) -> str | None:
    if lastmod is None:
        return None
    if isinstance(lastmod, datetime):
        return lastmod.isoformat()
    if isinstance(lastmod, date):
        return lastmod.isoformat()
    return lastmod


def _normalize_path(path: str) -> str:
    if not path:
        return "/"
    if "?" in path:
        base, query = path.split("?", 1)
        normalized_base = re.sub(r"/{2,}", "/", base).rstrip("/") or "/"
        return f"{normalized_base}?{query}"
    return re.sub(r"/{2,}", "/", path).rstrip("/") or "/"


def is_parameterized_route(pattern: str) -> bool:
    """Return True if a React Router pattern contains dynamic params or a splat."""
    params, has_splat = parse_params(pattern)
    return bool(params) or has_splat


def render_route_path(
    pattern: str,
    params: Mapping[str, object] | None = None,
    *,
    url_params: Mapping[str, str] | None = None,
) -> str:
    """Render a concrete URL path from a React Router route pattern and params."""
    values: dict[str, object] = {} if params is None else dict(params)
    parsed_params, _ = parse_params(pattern)
    alias = {camel_to_snake(token): token for token, _ in parsed_params}
    for key, value in list(values.items()):
        if key in alias:
            values[alias[key]] = value

    rendered = pattern

    def _replace_optional(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in values:
            return quote(str(values[name]), safe="")
        return ""

    rendered = re.sub(r":(\w+)\?", _replace_optional, rendered)

    def _replace_required(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise KeyError(f"missing required param {name!r} for route {pattern!r}")
        return quote(str(values[name]), safe="")

    rendered = re.sub(r":(\w+)(?!\?)", _replace_required, rendered)

    if "*" in rendered:
        if "splat" not in values:
            raise KeyError(f"missing required param 'splat' for route {pattern!r}")
        rendered = rendered.replace("*", quote(str(values["splat"]), safe="/"))

    rendered = re.sub(r"/{2,}", "/", rendered)
    if rendered != "/" and rendered.endswith("/"):
        rendered = rendered[:-1]

    if url_params:
        rendered += f"?{urlencode(url_params)}"

    return rendered


class _PathRuleSet:
    """Compiled static-string and regex matchers for include/exclude filtering."""

    def __init__(
        self,
        exact_or_patterns: Sequence[PathPattern],
        regex_patterns: Sequence[PathPattern],
    ) -> None:
        self._exact_with_query: set[str] = set()
        self._exact_paths: set[str] = set()
        self._regexes: list[re.Pattern[str]] = []

        for item in exact_or_patterns:
            if isinstance(item, re.Pattern):
                self._regexes.append(item)
            else:
                normalized = _normalize_path(item)
                if "?" in normalized:
                    self._exact_with_query.add(normalized)
                else:
                    self._exact_paths.add(normalized)

        for item in regex_patterns:
            if isinstance(item, re.Pattern):
                self._regexes.append(item)
            else:
                self._regexes.append(re.compile(item))

    @property
    def is_empty(self) -> bool:
        return not (self._exact_paths or self._exact_with_query or self._regexes)

    def matches(self, path: str) -> bool:
        normalized = _normalize_path(path)
        if normalized in self._exact_with_query:
            return True

        base_path = normalized.split("?", 1)[0]
        if base_path in self._exact_paths:
            return True

        return any(pattern.search(normalized) is not None for pattern in self._regexes)


def _extract_routes_from_module(
    module: ModuleType,
) -> tuple[list[str], PathRenderer | None]:
    patterns: list[str]
    if hasattr(module, "ROUTE_PATTERNS"):
        patterns = list(module.ROUTE_PATTERNS)
    elif hasattr(module, "RoutePaths"):
        patterns = [str(p) for p in get_args(module.RoutePaths)]
    else:
        raise ValueError(
            f"Module {module.__name__!r} does not define ROUTE_PATTERNS or RoutePaths"
        )

    renderer = getattr(module, "react_router_path", None)
    return patterns, cast(PathRenderer, renderer) if callable(renderer) else None


def _materialize_generator_items(
    generator: ParamGenerator[Any],
) -> list[Mapping[str, object] | SitemapEntry[Any]]:
    result = generator()

    if inspect.isawaitable(result):

        async def _resolve_awaitable() -> list[
            Mapping[str, object] | SitemapEntry[Any]
        ]:
            awaited = await result
            if isinstance(awaited, AsyncIterable):
                return [item async for item in awaited]
            return list(awaited)

        return asyncio.run(_resolve_awaitable())

    if isinstance(result, AsyncIterable):

        async def _collect_async() -> list[Mapping[str, object] | SitemapEntry[Any]]:
            return [item async for item in result]

        return asyncio.run(_collect_async())

    return list(result)


class SitemapConfig:
    """Configuration object for generating XML sitemaps from React Router routes."""

    def __init__(
        self,
        *,
        routes: ModuleType | Sequence[str] | None = None,
        directory: Path | str | None = None,
        json_file: Path | str | None = None,
        base_url: str | None = None,
        output: Path | str | None = None,
        gzip: bool | None = None,
        exclude: Sequence[PathPattern] = (),
        exclude_regex: Sequence[PathPattern] = (),
        include: Sequence[PathPattern] = (),
        include_regex: Sequence[PathPattern] = (),
        param_generators: Mapping[str, ParamGenerator[Any]] | None = None,
        default_lastmod: LastMod | None = None,
        default_changefreq: ChangeFreq | None = None,
        default_priority: float | None = None,
        path_renderer: PathRenderer | None = None,
    ) -> None:
        _validate_priority(default_priority)

        self.routes = routes
        self.directory = Path(directory) if directory is not None else None
        self.json_file = Path(json_file) if json_file is not None else None
        self.base_url = base_url
        self.output = Path(output) if output is not None else None
        self.gzip = gzip
        self.default_lastmod: LastMod | None = default_lastmod
        self.default_changefreq: ChangeFreq | None = default_changefreq
        self.default_priority: float | None = default_priority
        self._path_renderer = path_renderer

        self._exclude_rules = _PathRuleSet(exclude, exclude_regex)
        self._include_rules = _PathRuleSet(include, include_regex)
        self._param_generators: dict[str, ParamGenerator[Any]] = dict(
            param_generators or {}
        )

    def params(
        self,
        path: str,
    ) -> Callable[[ParamGenerator[Any]], ParamGenerator[Any]]:
        """Register a param generator function for a parameterized route."""

        def _decorator(fn: ParamGenerator[Any]) -> ParamGenerator[Any]:
            self._param_generators[path] = fn
            return fn

        return _decorator

    def _resolve_routes(
        self,
        *,
        directory: Path | None = None,
        json_file: Path | None = None,
    ) -> tuple[list[str], PathRenderer]:
        effective_json = json_file if json_file is not None else self.json_file
        effective_dir = directory if directory is not None else self.directory

        if json_file is not None or directory is not None:
            patterns = load_route_patterns(
                directory=effective_dir,
                json_file=effective_json,
            )
            return patterns, self._path_renderer or render_route_path

        if isinstance(self.routes, ModuleType):
            patterns, module_renderer = _extract_routes_from_module(self.routes)
            return patterns, self._path_renderer or module_renderer or render_route_path

        if self.routes is not None:
            return list(self.routes), self._path_renderer or render_route_path

        if effective_json is not None or effective_dir is not None:
            patterns = load_route_patterns(
                directory=effective_dir,
                json_file=effective_json,
            )
            return patterns, self._path_renderer or render_route_path

        raise ValueError(
            "No route source configured. Pass routes=..., directory=..., or json_file=... "
            "(or use the generated SitemapConfig from routes_typing.py)."
        )

    def _resolve_base_url(self, base_url: str | None = None) -> str:
        resolved = (
            base_url
            if base_url is not None
            else (
                self.base_url
                if self.base_url is not None
                else os.environ.get("BASE_URL")
            )
        )
        if not resolved:
            raise ValueError(
                "base_url is required for sitemap generation "
                "(pass base_url, set SitemapConfig.base_url, or set the BASE_URL environment variable)."
            )
        return resolved.rstrip("/")

    def _should_include(self, path: str, pattern: str) -> bool:
        if self._include_rules.matches(path) or self._include_rules.matches(pattern):
            return True
        return not (
            self._exclude_rules.matches(path) or self._exclude_rules.matches(pattern)
        )

    def collect_entries(
        self,
        *,
        base_url: str | None = None,
        directory: Path | None = None,
        json_file: Path | None = None,
    ) -> list[ResolvedSitemapEntry]:
        """Collect all resolved sitemap entries after applying defaults, generators, and filters."""
        resolved_base_url = self._resolve_base_url(base_url)
        patterns, renderer = self._resolve_routes(
            directory=directory,
            json_file=json_file,
        )

        known_patterns = set(patterns)
        unknown_generators = [
            p for p in self._param_generators if p not in known_patterns
        ]
        if unknown_generators:
            unknown_str = ", ".join(repr(p) for p in unknown_generators)
            raise ValueError(
                f"Param generator registered for unknown route(s): {unknown_str}"
            )

        entries: list[ResolvedSitemapEntry] = []
        seen_locs: set[str] = set()

        for pattern in patterns:
            if not is_parameterized_route(pattern):
                rendered_path = _normalize_path(pattern)
                if not self._should_include(rendered_path, pattern):
                    continue
                loc = resolved_base_url + rendered_path
                if loc in seen_locs:
                    continue
                seen_locs.add(loc)
                entries.append(
                    ResolvedSitemapEntry(
                        loc=loc,
                        path=rendered_path,
                        pattern=pattern,
                        lastmod=_format_lastmod(self.default_lastmod),
                        changefreq=self.default_changefreq,
                        priority=self.default_priority,
                    )
                )
                continue

            # Parameterized routes are excluded by default unless a param generator is registered.
            generator = self._param_generators.get(pattern)
            if generator is None:
                continue

            # Short-circuit if the pattern is excluded and no include rules could override it.
            if self._include_rules.is_empty and self._exclude_rules.matches(pattern):
                continue

            route_entry_count = 0
            for item in _materialize_generator_items(generator):
                if isinstance(item, SitemapEntry):
                    params_mapping = item.params
                    url_params = (
                        dict(item.url_params) if item.url_params is not None else None
                    )
                    lastmod = (
                        item.lastmod
                        if item.lastmod is not None
                        else self.default_lastmod
                    )
                    changefreq = (
                        item.changefreq
                        if item.changefreq is not None
                        else self.default_changefreq
                    )
                    priority = (
                        item.priority
                        if item.priority is not None
                        else self.default_priority
                    )
                else:
                    params_mapping = item
                    url_params = None
                    lastmod = self.default_lastmod
                    changefreq = self.default_changefreq
                    priority = self.default_priority

                rendered_path = renderer(
                    pattern,
                    params_mapping,
                    url_params=url_params,
                )
                if not self._should_include(rendered_path, pattern):
                    continue

                loc = resolved_base_url + rendered_path
                if loc in seen_locs:
                    continue
                seen_locs.add(loc)
                entries.append(
                    ResolvedSitemapEntry(
                        loc=loc,
                        path=rendered_path,
                        pattern=pattern,
                        lastmod=_format_lastmod(lastmod),
                        changefreq=changefreq,
                        priority=priority,
                    )
                )
                route_entry_count += 1

            logger.debug(
                "expanded sitemap route %s (%d urls)",
                pattern,
                route_entry_count,
            )

        return entries

    def render(
        self,
        *,
        base_url: str | None = None,
        directory: Path | None = None,
        json_file: Path | None = None,
    ) -> str:
        """Render the sitemap as a UTF-8 XML string."""
        entries = self.collect_entries(
            base_url=base_url,
            directory=directory,
            json_file=json_file,
        )
        return render_sitemap_xml(entries)

    def render_bytes(
        self,
        *,
        base_url: str | None = None,
        gzip: bool | None = None,
        directory: Path | None = None,
        json_file: Path | None = None,
    ) -> bytes:
        """Render the sitemap as UTF-8 bytes, optionally gzip-compressed."""
        xml_bytes = self.render(
            base_url=base_url,
            directory=directory,
            json_file=json_file,
        ).encode("utf-8")

        use_gzip = self.gzip if gzip is None else gzip
        if use_gzip:
            return gzip_lib.compress(xml_bytes)
        return xml_bytes

    def generate(
        self,
        *,
        output: Path | str | None = None,
        base_url: str | None = None,
        gzip: bool | None = None,
        directory: Path | None = None,
        json_file: Path | None = None,
    ) -> Path:
        """Generate and write the sitemap file to disk, returning the output Path."""
        output_path = (
            Path(output)
            if output is not None
            else (self.output if self.output is not None else Path("sitemap.xml"))
        )

        effective_gzip = gzip if gzip is not None else self.gzip
        if effective_gzip is None:
            effective_gzip = output_path.suffix.lower() == ".gz"

        start = time.perf_counter()
        entries = self.collect_entries(
            base_url=base_url,
            directory=directory,
            json_file=json_file,
        )
        xml_bytes = render_sitemap_xml(entries).encode("utf-8")
        content = gzip_lib.compress(xml_bytes) if effective_gzip else xml_bytes

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(content)

        elapsed_ms = (time.perf_counter() - start) * 1000
        logger.info(
            "generated sitemap %s (%d urls, %d bytes, gzip=%s, %.1fms)",
            output_path,
            len(entries),
            len(content),
            effective_gzip,
            elapsed_ms,
        )
        return output_path


def render_sitemap_xml(entries: Sequence[ResolvedSitemapEntry]) -> str:
    """Serialize resolved sitemap entries into a formatted sitemaps.org XML document."""
    ET.register_namespace("", SITEMAP_NS)
    urlset = ET.Element(f"{{{SITEMAP_NS}}}urlset")

    for entry in entries:
        url_el = ET.SubElement(urlset, f"{{{SITEMAP_NS}}}url")
        loc_el = ET.SubElement(url_el, f"{{{SITEMAP_NS}}}loc")
        loc_el.text = entry.loc

        if entry.lastmod is not None:
            lastmod_el = ET.SubElement(url_el, f"{{{SITEMAP_NS}}}lastmod")
            lastmod_el.text = entry.lastmod

        if entry.changefreq is not None:
            changefreq_el = ET.SubElement(url_el, f"{{{SITEMAP_NS}}}changefreq")
            changefreq_el.text = entry.changefreq

        if entry.priority is not None:
            priority_el = ET.SubElement(url_el, f"{{{SITEMAP_NS}}}priority")
            priority_el.text = _format_priority(entry.priority)

    ET.indent(urlset, space="  ")
    xml_body = ET.tostring(urlset, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_body}\n'


def _split_config_spec(spec: str) -> tuple[str, str | None]:
    if ":" in spec:
        target, attr = spec.rsplit(":", 1)
        if attr.isidentifier():
            return target, attr
    return spec, None


def load_sitemap_config(spec: str) -> SitemapConfig:
    """Load a SitemapConfig from a Python file path or module reference (e.g. 'app.sitemap:sitemap')."""
    target, attr_name = _split_config_spec(spec)
    target_path = Path(target)

    if target_path.suffix == ".py" or target_path.exists():
        resolved_path = target_path.resolve()
        if not resolved_path.is_file():
            raise FileNotFoundError(f"Sitemap config file not found: {resolved_path}")

        added_paths: list[str] = []
        for candidate in (str(resolved_path.parent), str(Path.cwd())):
            if candidate not in sys.path:
                sys.path.insert(0, candidate)
                added_paths.append(candidate)

        module_name = f"_react_router_sitemap_config_{abs(hash(str(resolved_path)))}"
        file_spec = importlib.util.spec_from_file_location(module_name, resolved_path)
        if file_spec is None or file_spec.loader is None:
            raise ImportError(f"Unable to load sitemap config from {resolved_path}")

        module = importlib.util.module_from_spec(file_spec)
        sys.modules[module_name] = module
        file_spec.loader.exec_module(module)
    else:
        cwd_str = str(Path.cwd())
        if cwd_str not in sys.path:
            sys.path.insert(0, cwd_str)
        module = importlib.import_module(target)

    if attr_name is not None:
        if not hasattr(module, attr_name):
            raise AttributeError(
                f"Sitemap config attribute {attr_name!r} not found in {target!r}"
            )
        obj = getattr(module, attr_name)
        if callable(obj) and not isinstance(obj, SitemapConfig):
            obj = obj()
        if not isinstance(obj, SitemapConfig):
            raise TypeError(
                f"Expected {spec!r} to resolve to a SitemapConfig instance, got {type(obj).__name__}"
            )
        return obj

    for preferred_name in ("sitemap", "config", "sitemap_config"):
        candidate_obj = getattr(module, preferred_name, None)
        if isinstance(candidate_obj, SitemapConfig):
            return candidate_obj

    discovered = [
        (name, value)
        for name, value in vars(module).items()
        if not name.startswith("_") and isinstance(value, SitemapConfig)
    ]
    if len(discovered) == 1:
        return discovered[0][1]
    if len(discovered) > 1:
        names = ", ".join(name for name, _ in discovered)
        raise ValueError(
            f"Multiple SitemapConfig instances found in {target!r} ({names}). "
            f"Specify one explicitly with '{target}:<name>'."
        )

    raise ValueError(
        f"No SitemapConfig instance found in {target!r}. "
        "Define a SitemapConfig instance (e.g. `sitemap = SitemapConfig(...)`) "
        f"or specify one explicitly with '{target}:<name>'."
    )


def generate_sitemap_cli(
    config: str | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Path to sitemap config Python file or module reference (e.g. ./sitemap_config.py or app.sitemap:sitemap)",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Output path for the generated sitemap (e.g. public/sitemap.xml or public/sitemap.xml.gz)",
    ),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        "-b",
        help="Base URL to prepend to routes (overrides config.base_url and BASE_URL env var)",
    ),
    gzip: bool | None = typer.Option(
        None,
        "--gzip/--no-gzip",
        help="Compress sitemap output with gzip (auto-detected from .gz extension when omitted)",
    ),
    directory: Path | None = typer.Option(
        None,
        "--directory",
        "-d",
        help="Path to React Router project directory (auto-detects package manager)",
    ),
    json_file: Path | None = typer.Option(
        None,
        "--json-file",
        "-j",
        help="Path to an existing react-router routes JSON file",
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
) -> None:
    """Generate an XML sitemap from React Router routes."""
    configure_cli_logging(verbose=verbose)

    try:
        if config is not None:
            sitemap_config = load_sitemap_config(config)
        elif directory is not None or json_file is not None:
            sitemap_config = SitemapConfig(
                directory=directory,
                json_file=json_file,
                base_url=base_url,
                output=output,
                gzip=gzip,
            )
        else:
            typer.echo(
                "Error: specify --config, or provide --directory / --json-file.",
                err=True,
            )
            raise typer.Exit(1)

        output_path = sitemap_config.generate(
            output=output,
            base_url=base_url,
            gzip=gzip,
            directory=directory,
            json_file=json_file,
        )
    except typer.Exit:
        raise
    except Exception as exc:
        typer.echo(f"Error generating sitemap: {exc}", err=True)
        raise typer.Exit(1) from exc

    try:
        relative_output = output_path.relative_to(Path.cwd())
    except ValueError:
        relative_output = output_path

    typer.secho(f"Generated sitemap: {relative_output}", fg=typer.colors.GREEN)


def main() -> None:
    typer.run(generate_sitemap_cli)


__all__ = [
    "ChangeFreq",
    "LastMod",
    "ParamGenerator",
    "PathPattern",
    "ResolvedSitemapEntry",
    "SitemapConfig",
    "SitemapEntry",
    "generate_sitemap_cli",
    "is_parameterized_route",
    "load_sitemap_config",
    "main",
    "render_route_path",
    "render_sitemap_xml",
]

if __name__ == "__main__":
    main()
