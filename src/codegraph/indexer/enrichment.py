"""Rebuild cross-file relationships derived from the indexed snapshot."""

from ..config import Config
from ..db import Database
from .data_access import DATA_NODE_TYPES, index_data
from .evidence import PythonEvidence
from .operations import OPERATION_EDGES, index_operations, operation_test_refs
from .orm import index_orm
from .test_refs import index_test_references


def clear_derived(db: Database) -> None:
    with db.transaction() as conn:
        kinds = (*OPERATION_EDGES, "tests", "reads", "writes", "defines")
        placeholders = ",".join("?" for _ in kinds)
        conn.execute(f"DELETE FROM edges WHERE type IN ({placeholders})", kinds)
        node_types = ("operation", *DATA_NODE_TYPES)
        node_types_sql = ",".join("?" for _ in node_types)
        conn.execute(f"DELETE FROM nodes WHERE type IN ({node_types_sql})", node_types)
        conn.execute(
            "DELETE FROM edges WHERE type IN ('handles','calls_api','renders',"
            "'rpc_client','rpc_socket','rpc_handler')"
        )
        conn.execute("DELETE FROM nodes WHERE type IN ('endpoint','hook')")


def enrich(db: Database, config: Config) -> None:
    with db.transaction():
        python = PythonEvidence(db, config)
        index_data(db, python)
        index_orm(db, python)
        index_operations(db, config, python)
        index_test_references(db, config, python)
        operation_test_refs(db, python, config)
