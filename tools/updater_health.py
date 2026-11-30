"""Health is tied to this process/container, never another owner's heartbeat."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path


def healthy(path=Path('/tmp/updater-health.json')):
    value = json.loads(path.read_bytes())
    stamp = datetime.fromisoformat(value['heartbeat'])
    return (value['pid'] == 1 and value['container'] == os.environ.get('HOSTNAME')
            and -10 <= (datetime.now(timezone.utc) - stamp).total_seconds() < 60)


if __name__ == '__main__':
    raise SystemExit(0 if healthy() else 1)
