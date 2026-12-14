"""Rebuild cross-file relationships derived from the indexed snapshot."""

from ..config import Config
from ..db import Database
from ..models import DATA_NODE_TYPES
from .data_access import index_data
from .evidence import PythonEvidence
from .operations import (
    OPERATION_EDGES,
    index_operations,
    operation_test_refs,
    refresh_polling_clients,
)
from .orm import index_orm
from .test_refs import index_test_references


def clear_derived(db: Database, *, frontend_only=False) -> None:
    with db.transaction() as conn:
        if frontend_only:
            conn.execute("DELETE FROM edges WHERE type IN ('calls_api','operation_ui')")
            conn.execute(
                "DELETE FROM edges WHERE type='tests' AND src_id IN "
                "(SELECT n.id FROM nodes n JOIN files f ON f.id=n.file_id "
                "WHERE f.language IN ('typescript','tsx','javascript','jsx'))"
            )
            return
        kinds = (
            *OPERATION_EDGES,
            "tests",
            "reads",
            "writes",
            "defines",
            "serializes",
            "response_schema",
        )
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


def enrich_frontend(db: Database, config: Config) -> None:
    refresh_polling_clients(db)
    index_test_references(db, config, None)
