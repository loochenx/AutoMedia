"""Commands cannot silently borrow another execution owner's connection."""

import ast
from pathlib import Path
import sqlite3

import pytest

from app.job_center.commands import JobCommands
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from app.pipeline_store import PipelineStore


def test_queries_and_commands_reject_cross_owner_repositories():
    first, second = sqlite3.connect(':memory:'), sqlite3.connect(':memory:')
    try:
        store = JobStore(first)
        tasks = PipelineStore(first)
        projection = JobReadModel(first, store, tasks=tasks)
        with pytest.raises(ValueError, match='job_read_connection_mismatch'):
            JobReadModel(first, JobStore(second), tasks=tasks)
        with pytest.raises(ValueError, match='job_read_connection_mismatch'):
            JobReadModel(first, store, tasks=PipelineStore(second))
        with pytest.raises(ValueError, match='job_commands_connection_mismatch'):
            JobCommands(second, tasks, store, projection)
        other = JobReadModel(second, JobStore(second))
        with pytest.raises(ValueError, match='job_commands_connection_mismatch'):
            JobCommands(first, tasks, store, other)
    finally:
        first.close()
        second.close()


def test_job_query_boundary_cannot_accumulate_engine_or_write_commands():
    root = Path(__file__).parents[1] / 'app/job_center'
    read = ast.parse((root / 'read_model.py').read_text())
    model = next(node for node in read.body if isinstance(node, ast.ClassDef) and node.name == 'JobReadModel')
    names = {node.name for node in model.body if isinstance(node, ast.FunctionDef)}
    assert not names & {'retry', 'cancel', 'clear_completed', 'clear_failed', 'mark_notifications_read'}
    for name in ('read_model.py', 'center.py', 'commands.py'):
        tree = ast.parse((root/name).read_text())
        assert not any(isinstance(node, ast.ImportFrom) and node.module == 'app.services.pipeline' for node in ast.walk(tree))
        assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                       and node.func.id in {'cast', 'getattr'} for node in ast.walk(tree))
