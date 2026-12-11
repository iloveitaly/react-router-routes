"""Package entrypoint for the react-router-routes CLI.

Running the installed script (configured via [project.scripts]) will
invoke Typer's CLI defined in `generate.py`.
"""

from structlog_config import configure_logger

from .generate import main as _main
from .sitemap import (
    ResolvedSitemapEntry,
    SitemapConfig,
    SitemapEntry,
)
from .version import __version__

logger = configure_logger()

log = logger


def main() -> None:  # console_scripts entry point
    """Dispatch to the Typer application.

    Example:
        react-router-routes app/generated/frontend_routes.py --directory ./frontend
    """
    _main()


__all__ = [
    "ResolvedSitemapEntry",
    "SitemapConfig",
    "SitemapEntry",
    "__version__",
    "main",
]
