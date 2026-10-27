"""The repository facade must be safe as the first application import."""
import os
from pathlib import Path
import subprocess
import sys


def test_repositories_can_be_imported_before_database_without_initializing_it(tmp_path):
    script = '''
import app.repositories as repositories
from app.db import Database, SubscriptionRepo
from app.services.pipeline_matching import PipelineFileMatcher
assert SubscriptionRepo is repositories.SubscriptionRepo
assert not Database._connection
'''
    result = subprocess.run([sys.executable, '-c', script], cwd=Path(__file__).resolve().parents[1],
                            env={**os.environ, 'MEDIAAUTO_DATA_DIR': str(tmp_path / 'untouched')},
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / 'untouched').exists()
