"""Construct a fictional Catalog for unit tests of the Hive adapter."""

from app.catalog import Catalog, load_catalog


def hive_fixture_catalog():
    snapshot = load_catalog().snapshot
    return Catalog(snapshot.model_copy(update={
        "data_source_id": None,
        "sources": tuple(source.model_copy(update={"kind": "scheduler_job"}) for source in snapshot.sources),
    }))
