"""Start the showcase on the local machine."""

import argparse
from pathlib import Path

import uvicorn

from app.catalog import load_catalog
from app.query import QueryService
from app.warehouse.agent import WarehouseAgent
from app.warehouse.run_store import RunStore
from app.warehouse.web_api import create_app

from .sqlite_client import DemoClient


def make_demo_app(db: Path):
    catalog = load_catalog()
    source = catalog.get_sql_source("demo_category_sql")
    if catalog.check_sql_source(source.source_id, Path(__file__).resolve().parents[1]).status != "unchanged":
        raise ValueError("The demo transformation SQL does not match its Catalog evidence.")
    store = RunStore(db)
    agent = WarehouseAgent(catalog, QueryService(catalog, DemoClient()), store)
    return create_app(store, agent)


def main():
    parser = argparse.ArgumentParser(description="Run Xiaoxi with synthetic data and no external services.")
    parser.add_argument("--port", type=int, default=8038)
    parser.add_argument("--db", type=Path, default=Path(".runtime/runs.sqlite3"))
    options = parser.parse_args()
    uvicorn.run(make_demo_app(options.db), host="127.0.0.1", port=options.port)


if __name__ == "__main__":
    main()
