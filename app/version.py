"""Apchi's own version, read from the installed package metadata.

One source of truth, `pyproject.toml`, which the OpenAPI document reports.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    VERSION = version("apchi")
except PackageNotFoundError:
    # Imported from a source tree with nothing installed: serving requests matters more than
    # knowing the version.
    VERSION = "0+unknown"
