"""My Factory: a local multi-LLM software factory."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("my-factory")
except PackageNotFoundError:  # pragma: no cover - running from a source tree without install
    __version__ = "0.0.0"
