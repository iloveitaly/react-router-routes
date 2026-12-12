"""Tests for sitemap generation, typed SitemapConfig, and CLI."""

from __future__ import annotations

import gzip
import importlib.util
import json
import logging
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from react_router_routes.generate import generate_route_types
from react_router_routes.sitemap import (
    SITEMAP_NS,
    SitemapConfig,
    SitemapEntry,
    generate_sitemap_cli,
    load_sitemap_config,
)

SAMPLE_ROUTES_JSON = [
    {
        "id": "root",
        "path": "",
        "file": "root.tsx",
        "children": [
            {"id": "routes/index", "index": True, "file": "routes/index.tsx"},
            {"id": "routes/about", "path": "/about", "file": "routes/about.tsx"},
            {"id": "routes/login", "path": "/login", "file": "routes/login.tsx"},
            {"id": "routes/admin", "path": "/admin", "file": "routes/admin.tsx"},
            {
                "id": "routes/admin-status",
                "path": "/admin/status",
                "file": "routes/admin/status.tsx",
            },
            {
                "id": "routes/internal-metrics",
                "path": "/internal/metrics",
                "file": "routes/internal/metrics.tsx",
            },
            {
                "id": "routes/internal-docs",
                "path": "/internal/docs/intro",
                "file": "routes/internal/docs/intro.tsx",
            },
            {
                "id": "routes/user",
                "path": "/users/:userId",
                "file": "routes/user.tsx",
            },
            {
                "id": "routes/blog",
                "path": "/blog/:slug",
                "file": "routes/blog.tsx",
            },
            {
                "id": "routes/docs",
                "path": "/docs/*",
                "file": "routes/docs.tsx",
            },
            {
                "id": "routes/optional",
                "path": "/archive/:year?",
                "file": "routes/archive.tsx",
            },
        ],
    }
]


def _parse_locs(xml_text: str) -> list[str]:
    root = ET.fromstring(xml_text)
    ns = {"sm": SITEMAP_NS}
    return [el.text or "" for el in root.findall("sm:url/sm:loc", ns)]


def _generate_and_import_routes(
    tmp_path: Path,
    routes_data: list[dict[str, Any]],
    module_name: str,
) -> tuple[Path, Any]:
    json_path = tmp_path / f"{module_name}.json"
    json_path.write_text(json.dumps(routes_data))
    output = tmp_path / f"{module_name}.py"

    generate_route_types(output_file=output, directory=None, json_file=json_path)

    spec = importlib.util.spec_from_file_location(module_name, output)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return output, module


def test_defaults_include_static_and_exclude_parameterized_routes() -> None:
    sitemap = SitemapConfig(
        routes=[
            "/",
            "/about",
            "/users/:userId",
            "/docs/*",
            "/archive/:year?",
        ],
        base_url="https://example.com/",
    )

    xml = sitemap.render()
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>\n')
    assert _parse_locs(xml) == [
        "https://example.com/",
        "https://example.com/about",
    ]


def test_exclude_and_include_static_and_regex_precedence() -> None:
    sitemap = SitemapConfig(
        routes=[
            "/",
            "/about",
            "/login",
            "/admin",
            "/admin/users",
            "/admin/status",
            "/internal/metrics",
            "/internal/docs/getting-started",
            "/legacy/old",
        ],
        base_url="https://example.com",
        exclude=[
            "/login",
            re.compile(r"^/legacy/"),
        ],
        exclude_regex=[
            r"^/admin(/|$)",
            r"^/internal/",
        ],
        include=[
            "/admin/status",
        ],
        include_regex=[
            r"^/internal/docs/",
        ],
    )

    assert _parse_locs(sitemap.render()) == [
        "https://example.com/",
        "https://example.com/about",
        "https://example.com/admin/status",
        "https://example.com/internal/docs/getting-started",
    ]


def test_param_generators_with_dicts_entries_splats_and_optionals() -> None:
    sitemap = SitemapConfig(
        routes=[
            "/",
            "/users/:userId",
            "/blog/:slug",
            "/docs/*",
            "/archive/:year?",
        ],
        base_url="https://example.com",
        default_changefreq="weekly",
        default_priority=0.5,
        exclude=["/users/banned"],
        exclude_regex=[r"^/blog/draft-"],
        include=["/blog/draft-public"],
    )

    @sitemap.params("/users/:userId")
    def user_params() -> Iterator[dict[str, str]]:
        # Supports snake_case, original camelCase, and deduplication
        yield {"user_id": "42"}
        yield {"userId": "42"}
        yield {"user_id": "banned"}
        yield {"user_id": "alice smith"}

    @sitemap.params("/blog/:slug")
    def blog_params() -> Iterator[SitemapEntry[dict[str, str]]]:
        yield SitemapEntry(
            params={"slug": "hello-world"},
            lastmod=datetime(2026, 5, 1, 12, 30, tzinfo=UTC),
            changefreq="monthly",
            priority=0.8,
            url_params={"lang": "en", "ref": "sitemap"},
        )
        yield SitemapEntry(
            params={"slug": "draft-secret"},
            lastmod=date(2026, 5, 2),
        )
        yield SitemapEntry(
            params={"slug": "draft-public"},
            lastmod="2026-05-03",
            priority=0.75,
        )

    @sitemap.params("/docs/*")
    def docs_params() -> list[dict[str, str]]:
        return [{"splat": "guides/intro"}]

    @sitemap.params("/archive/:year?")
    def archive_params() -> list[dict[str, str]]:
        return [{}, {"year": "2026"}]

    xml = sitemap.render()
    locs = _parse_locs(xml)
    assert locs == [
        "https://example.com/",
        "https://example.com/users/42",
        "https://example.com/users/alice%20smith",
        "https://example.com/blog/hello-world?lang=en&ref=sitemap",
        "https://example.com/blog/draft-public",
        "https://example.com/docs/guides/intro",
        "https://example.com/archive",
        "https://example.com/archive/2026",
    ]

    # Verify XML metadata fields and escaping
    root = ET.fromstring(xml)
    ns = {"sm": SITEMAP_NS}
    urls = root.findall("sm:url", ns)
    by_loc = {el.findtext("sm:loc", namespaces=ns): el for el in urls}

    hello_el = by_loc["https://example.com/blog/hello-world?lang=en&ref=sitemap"]
    assert hello_el.findtext("sm:lastmod", namespaces=ns) == "2026-05-01T12:30:00+00:00"
    assert hello_el.findtext("sm:changefreq", namespaces=ns) == "monthly"
    assert hello_el.findtext("sm:priority", namespaces=ns) == "0.8"

    draft_pub_el = by_loc["https://example.com/blog/draft-public"]
    assert draft_pub_el.findtext("sm:lastmod", namespaces=ns) == "2026-05-03"
    assert draft_pub_el.findtext("sm:changefreq", namespaces=ns) == "weekly"
    assert draft_pub_el.findtext("sm:priority", namespaces=ns) == "0.75"

    # Raw XML must properly escape ampersands in query strings
    assert "&amp;ref=sitemap" in xml


def test_async_param_generator() -> None:
    async def fetch_slugs() -> AsyncIterator[dict[str, str]]:
        for slug in ("first", "second"):
            yield {"slug": slug}

    sitemap = SitemapConfig(
        routes=["/", "/blog/:slug"],
        base_url="https://example.com",
        param_generators={"/blog/:slug": fetch_slugs},
    )

    assert _parse_locs(sitemap.render()) == [
        "https://example.com/",
        "https://example.com/blog/first",
        "https://example.com/blog/second",
    ]


def test_gzip_compression_and_auto_detection(tmp_path: Path) -> None:
    sitemap = SitemapConfig(
        routes=["/", "/about"],
        base_url="https://example.com",
    )

    # Auto-detect .gz extension
    gz_path = sitemap.generate(output=tmp_path / "nested" / "sitemap.xml.gz")
    assert gz_path.exists()
    raw = gz_path.read_bytes()
    assert raw[:2] == b"\x1f\x8b"
    decompressed = gzip.decompress(raw).decode("utf-8")
    assert _parse_locs(decompressed) == [
        "https://example.com/",
        "https://example.com/about",
    ]

    # Plain XML when extension is .xml and gzip is not forced
    xml_path = sitemap.generate(output=tmp_path / "sitemap.xml")
    assert xml_path.read_text(encoding="utf-8") == decompressed

    # Explicit gzip=True forces compression even for .xml path
    forced_gz_path = sitemap.generate(
        output=tmp_path / "forced.xml",
        gzip=True,
    )
    assert gzip.decompress(forced_gz_path.read_bytes()).decode("utf-8") == decompressed

    # Explicit gzip=False disables compression even for .gz path
    forced_plain_path = sitemap.generate(
        output=tmp_path / "plain.xml.gz",
        gzip=False,
    )
    assert forced_plain_path.read_text(encoding="utf-8") == decompressed


def test_base_url_resolution_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BASE_URL", raising=False)
    sitemap = SitemapConfig(routes=["/"])

    with pytest.raises(ValueError, match="base_url is required"):
        sitemap.render()

    monkeypatch.setenv("BASE_URL", "https://env.example.com")
    assert _parse_locs(sitemap.render()) == ["https://env.example.com/"]
    assert _parse_locs(sitemap.render(base_url="https://override.example.com")) == [
        "https://override.example.com/"
    ]


def test_unknown_param_generator_route_raises() -> None:
    sitemap = SitemapConfig(routes=["/", "/about"], base_url="https://example.com")

    @sitemap.params("/users/:typo")
    def bad_gen() -> list[dict[str, str]]:
        return [{"typo": "1"}]

    with pytest.raises(ValueError, match="unknown route"):
        sitemap.render()


def test_invalid_priority_raises() -> None:
    with pytest.raises(ValueError, match="between 0.0 and 1.0"):
        SitemapConfig(
            routes=["/"], base_url="https://example.com", default_priority=1.5
        )

    with pytest.raises(ValueError, match="between 0.0 and 1.0"):
        SitemapEntry(params={"slug": "a"}, priority=-0.1)


def test_generated_typed_sitemap_config_runtime(tmp_path: Path) -> None:
    _, routes_mod = _generate_and_import_routes(
        tmp_path,
        SAMPLE_ROUTES_JSON,
        "generated_routes_for_sitemap",
    )

    sitemap = routes_mod.SitemapConfig(
        base_url="https://example.com",
        exclude=["/login"],
        exclude_regex=[r"^/admin(/|$)", r"^/internal/"],
        include=["/admin/status"],
        include_regex=[r"^/internal/docs/"],
    )

    @sitemap.params("/users/:userId")
    def users() -> Iterator[dict[str, str]]:
        yield {"user_id": "101"}

    @sitemap.params("/docs/*")
    def docs() -> Iterator[dict[str, str]]:
        yield {"splat": "api/v1"}

    locs = _parse_locs(sitemap.render())
    assert locs == [
        "https://example.com/",
        "https://example.com/about",
        "https://example.com/admin/status",
        "https://example.com/internal/docs/intro",
        "https://example.com/users/101",
        "https://example.com/docs/api/v1",
    ]


def test_config_with_routes_module_parameter(tmp_path: Path) -> None:
    _, routes_mod = _generate_and_import_routes(
        tmp_path,
        SAMPLE_ROUTES_JSON,
        "generated_routes_as_arg",
    )

    sitemap = SitemapConfig(
        routes=routes_mod,
        base_url="https://example.com",
        exclude=[
            "/login",
            "/admin",
            "/admin/status",
            "/internal/metrics",
            "/internal/docs/intro",
        ],
    )

    assert _parse_locs(sitemap.render()) == [
        "https://example.com/",
        "https://example.com/about",
    ]


def test_load_sitemap_config_variants(tmp_path: Path) -> None:
    config_file = tmp_path / "my_sitemap.py"
    config_file.write_text(
        """
from react_router_routes.sitemap import SitemapConfig

sitemap = SitemapConfig(routes=["/", "/from-default"], base_url="https://example.com")
other = SitemapConfig(routes=["/", "/from-other"], base_url="https://example.com")

def make_config() -> SitemapConfig:
    return SitemapConfig(routes=["/", "/from-factory"], base_url="https://example.com")
"""
    )

    # Preferred name "sitemap" auto-discovered
    loaded_default = load_sitemap_config(str(config_file))
    assert _parse_locs(loaded_default.render()) == [
        "https://example.com/",
        "https://example.com/from-default",
    ]

    # Explicit attribute
    loaded_other = load_sitemap_config(f"{config_file}:other")
    assert _parse_locs(loaded_other.render()) == [
        "https://example.com/",
        "https://example.com/from-other",
    ]

    # Factory hook
    loaded_factory = load_sitemap_config(f"{config_file}:make_config")
    assert _parse_locs(loaded_factory.render()) == [
        "https://example.com/",
        "https://example.com/from-factory",
    ]


def test_cli_generates_sitemap_from_config_and_json(tmp_path: Path) -> None:
    routes_file, _ = _generate_and_import_routes(
        tmp_path,
        SAMPLE_ROUTES_JSON,
        "cli_routes_typing",
    )
    config_file = tmp_path / "sitemap_config.py"
    output_file = tmp_path / "dist" / "sitemap.xml.gz"
    config_file.write_text(
        f"""
import cli_routes_typing
from react_router_routes.sitemap import SitemapEntry

sitemap = cli_routes_typing.SitemapConfig(
    base_url="https://example.com",
    output={str(output_file)!r},
    gzip=True,
    exclude=["/login"],
    exclude_regex=[r"^/admin(/|$)", r"^/internal/"],
)

@sitemap.params("/blog/:slug")
def blog_posts():
    yield SitemapEntry(params={{"slug": "launch"}}, priority=0.9)
"""
    )
    assert routes_file.exists()

    app = typer.Typer()
    app.command()(generate_sitemap_cli)
    runner = CliRunner()

    result = runner.invoke(app, ["--config", str(config_file)])
    assert result.exit_code == 0, result.output
    assert output_file.exists()

    xml = gzip.decompress(output_file.read_bytes()).decode("utf-8")
    assert _parse_locs(xml) == [
        "https://example.com/",
        "https://example.com/about",
        "https://example.com/blog/launch",
    ]

    # Zero-config CLI directly from --json-file
    json_path = Path(__file__).parent / "react-router.json"
    plain_output = tmp_path / "static-sitemap.xml"
    result_static = runner.invoke(
        app,
        [
            "--json-file",
            str(json_path),
            "--base-url",
            "https://static.example.com",
            "--output",
            str(plain_output),
        ],
    )
    assert result_static.exit_code == 0, result_static.output
    assert _parse_locs(plain_output.read_text(encoding="utf-8")) == [
        "https://static.example.com/",
        "https://static.example.com/home",
        "https://static.example.com/form",
    ]


def _run_pyright(target: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            "pyright",
            "--pythonpath",
            sys.executable,
            "--outputjson",
            str(target),
        ],
        cwd=target.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    return json.loads(proc.stdout)


def test_pyright_type_checking_for_generated_sitemap_config(tmp_path: Path) -> None:
    """Verify pyright validates route literals and param TypedDicts on @sitemap.params."""
    try:
        subprocess.run(["pyright", "--version"], capture_output=True, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.skip("pyright not installed")

    # Configure pyright in tmp_path so it resolves sibling routes_typing and the local package
    (tmp_path / "pyrightconfig.json").write_text(
        json.dumps({"extraPaths": [str(tmp_path), str(Path.cwd())]})
    )

    # 1. Generate routes with multiple parameterized routes and verify 0 errors on generated module
    multi_json = tmp_path / "multi.json"
    multi_json.write_text(json.dumps(SAMPLE_ROUTES_JSON))
    routes_py = tmp_path / "routes_typing.py"
    generate_route_types(output_file=routes_py, directory=None, json_file=multi_json)

    # Also verify 0 errors on static-only and single-param generated modules
    static_py = tmp_path / "static_routes.py"
    generate_route_types(
        output_file=static_py,
        directory=None,
        json_file=Path(__file__).parent / "react-router.json",
    )
    single_json = tmp_path / "single.json"
    single_json.write_text(
        json.dumps(
            [
                {
                    "id": "root",
                    "path": "",
                    "file": "root.tsx",
                    "children": [
                        {
                            "id": "routes/user",
                            "path": "/users/:userId",
                            "file": "routes/user.tsx",
                        }
                    ],
                }
            ]
        )
    )
    single_py = tmp_path / "single_routes.py"
    generate_route_types(output_file=single_py, directory=None, json_file=single_json)

    for generated_file in (routes_py, static_py, single_py):
        report = _run_pyright(generated_file)
        assert report["summary"]["errorCount"] == 0, report["generalDiagnostics"]

    # 2. Valid user config should pass pyright with 0 errors
    valid_cfg = tmp_path / "valid_sitemap.py"
    valid_cfg.write_text(
        """
from collections.abc import Iterator
import routes_typing
from react_router_routes.sitemap import SitemapEntry

sitemap = routes_typing.SitemapConfig(
    base_url="https://example.com",
    exclude=["/login"],
    exclude_regex=[r"^/admin(/|$)"],
    include=["/admin/status"],
)

@sitemap.params("/users/:userId")
def user_params() -> Iterator[routes_typing.UsersUserIdParams]:
    yield {"user_id": "123"}

@sitemap.params("/blog/:slug")
def blog_params() -> Iterator[SitemapEntry[routes_typing.BlogSlugParams]]:
    yield SitemapEntry(params={"slug": "hello"}, priority=0.8)

@sitemap.params("/docs/*")
def docs_params() -> Iterator[routes_typing.DocsSplatParams]:
    yield {"splat": "intro"}
"""
    )
    valid_report = _run_pyright(valid_cfg)
    assert valid_report["summary"]["errorCount"] == 0, valid_report[
        "generalDiagnostics"
    ]

    # 3. Typo in route string must produce a pyright error (overload mismatch, not import error)
    bad_route_cfg = tmp_path / "bad_route_sitemap.py"
    bad_route_cfg.write_text(
        """
from collections.abc import Iterator
import routes_typing

sitemap = routes_typing.SitemapConfig(base_url="https://example.com")

@sitemap.params("/users/:typo")
def bad_params() -> Iterator[routes_typing.UsersUserIdParams]:
    yield {"user_id": "123"}
"""
    )
    bad_route_report = _run_pyright(bad_route_cfg)
    assert bad_route_report["summary"]["errorCount"] > 0
    assert any(
        "No overloads for" in d["message"] or "/users/:typo" in d["message"]
        for d in bad_route_report["generalDiagnostics"]
    ), bad_route_report["generalDiagnostics"]

    # 4. Static route passed to @sitemap.params must produce a pyright error
    static_in_params_cfg = tmp_path / "static_in_params.py"
    static_in_params_cfg.write_text(
        """
from collections.abc import Iterator
import routes_typing

sitemap = routes_typing.SitemapConfig(base_url="https://example.com")

@sitemap.params("/about")
def bad_params() -> Iterator[routes_typing.UsersUserIdParams]:
    yield {"user_id": "123"}
"""
    )
    static_in_params_report = _run_pyright(static_in_params_cfg)
    assert static_in_params_report["summary"]["errorCount"] > 0
    assert any(
        "No overloads for" in d["message"] or "/about" in d["message"]
        for d in static_in_params_report["generalDiagnostics"]
    ), static_in_params_report["generalDiagnostics"]

    # 5. Wrong param key yielded from generator must produce a pyright error
    bad_key_cfg = tmp_path / "bad_key_sitemap.py"
    bad_key_cfg.write_text(
        """
from collections.abc import Iterator
import routes_typing

sitemap = routes_typing.SitemapConfig(base_url="https://example.com")

@sitemap.params("/users/:userId")
def bad_params() -> Iterator[routes_typing.UsersUserIdParams]:
    yield {"wrong_key": "123"}
"""
    )
    bad_key_report = _run_pyright(bad_key_cfg)
    assert bad_key_report["summary"]["errorCount"] > 0
    assert any(
        "user_id" in d["message"] or "wrong_key" in d["message"]
        for d in bad_key_report["generalDiagnostics"]
    ), bad_key_report["generalDiagnostics"]

    # 6. Wrong TypedDict used for a different route must produce a pyright error
    mismatched_typeddict_cfg = tmp_path / "mismatched_typeddict.py"
    mismatched_typeddict_cfg.write_text(
        """
from collections.abc import Iterator
import routes_typing

sitemap = routes_typing.SitemapConfig(base_url="https://example.com")

@sitemap.params("/users/:userId")
def bad_params() -> Iterator[routes_typing.BlogSlugParams]:
    yield {"slug": "oops"}
"""
    )
    mismatched_report = _run_pyright(mismatched_typeddict_cfg)
    assert mismatched_report["summary"]["errorCount"] > 0
    assert any(
        "UsersUserIdParams" in d["message"] or "BlogSlugParams" in d["message"]
        for d in mismatched_report["generalDiagnostics"]
    ), mismatched_report["generalDiagnostics"]

    # 7. Invalid route key in declarative param_generators must produce a pyright error
    bad_dict_cfg = tmp_path / "bad_dict_sitemap.py"
    bad_dict_cfg.write_text(
        """
from collections.abc import Iterator
import routes_typing

def user_params() -> Iterator[routes_typing.UsersUserIdParams]:
    yield {"user_id": "123"}

sitemap = routes_typing.SitemapConfig(
    base_url="https://example.com",
    param_generators={"/users/:typo": user_params},
)
"""
    )
    bad_dict_report = _run_pyright(bad_dict_cfg)
    assert bad_dict_report["summary"]["errorCount"] > 0
    assert any(
        "/users/:typo" in d["message"] or "SitemapParamGenerators" in d["message"]
        for d in bad_dict_report["generalDiagnostics"]
    ), bad_dict_report["generalDiagnostics"]


def test_cli_error_cases(tmp_path: Path) -> None:
    app = typer.Typer()
    app.command()(generate_sitemap_cli)
    runner = CliRunner()

    # Neither --config nor --directory/--json-file
    res = runner.invoke(app, [])
    assert res.exit_code == 1

    # Ambiguous multiple SitemapConfig instances
    ambiguous_file = tmp_path / "ambiguous.py"
    ambiguous_file.write_text(
        """
from react_router_routes.sitemap import SitemapConfig
first = SitemapConfig(routes=["/"], base_url="https://example.com")
second = SitemapConfig(routes=["/"], base_url="https://example.com")
"""
    )
    with pytest.raises(ValueError, match="Multiple SitemapConfig"):
        load_sitemap_config(str(ambiguous_file))

    # No SitemapConfig instance
    empty_file = tmp_path / "empty.py"
    empty_file.write_text("x = 1\n")
    with pytest.raises(ValueError, match="No SitemapConfig"):
        load_sitemap_config(str(empty_file))

    # Missing config file
    with pytest.raises(FileNotFoundError):
        load_sitemap_config(str(tmp_path / "does_not_exist.py"))


def test_sitemap_generation_logging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sitemap = SitemapConfig(
        routes=["/", "/blog/:slug"],
        base_url="https://example.com",
    )

    @sitemap.params("/blog/:slug")
    def blog_posts() -> list[dict[str, str]]:
        return [{"slug": "first"}, {"slug": "second"}]

    output = tmp_path / "sitemap.xml.gz"
    with caplog.at_level(logging.DEBUG, logger="react_router_routes.sitemap"):
        sitemap.generate(output=output)

    debug_messages = [
        r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG
    ]
    info_messages = [
        r.getMessage() for r in caplog.records if r.levelno == logging.INFO
    ]

    assert any(
        "expanded sitemap route /blog/:slug (2 urls)" in m for m in debug_messages
    )
    assert any(
        f"generated sitemap {output} (3 urls," in m and "gzip=True" in m
        for m in info_messages
    )
