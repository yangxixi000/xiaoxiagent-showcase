"""Public API for catalog-backed Hive category GMV queries."""

from .hive_client import BeelineHiveClient, BeelineSettings
from .models import ExecutionContext, QueryPolicy, QueryRequest, QueryResult, QueryStatus, TimeRange
from .planner import PlanningError, QueryPlan, StructuredQuery, plan_query
from .query_service import QueryService
from .sql_compiler import compile_query

__all__ = [
    "BeelineHiveClient", "BeelineSettings", "QueryPolicy", "QueryRequest",
    "QueryResult", "QueryService", "QueryStatus", "PlanningError", "QueryPlan",
    "StructuredQuery", "TimeRange", "ExecutionContext", "plan_query", "compile_query",
]
