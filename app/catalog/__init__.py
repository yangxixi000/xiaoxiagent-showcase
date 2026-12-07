"""Python entry point for the versioned Hive warehouse catalog."""

from .catalog import Catalog, load_catalog

__all__ = ["Catalog", "load_catalog"]
