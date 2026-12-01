"""Start exactly one backend from the release selected by the update controller."""
import json
import os
from pathlib import Path
import re
import sys


def main():
    image = json.loads(Path("/opt/automedia/code-release.json").read_bytes())
    base = image["revision"]
    root = Path("/run/automedia-updates/status/code") / base
    release = Path("/app")
    record = image
    if re.fullmatch(r"[a-f0-9]{40}", base) and not os.environ.get("AUTOMEDIA_CODE_DISABLED"):
        os.environ["AUTOMEDIA_CODE_ROOT"] = str(root)
        if (root / "current").is_symlink():
            revision = os.readlink(root / "current")
            if not re.fullmatch(r"[a-f0-9]{40}", revision):
                raise ValueError("invalid_active_release")
            release = root / revision
            record = json.loads((release / "code-release.json").read_bytes())
            if record["revision"] != revision or record["runtime"] != image["runtime"]:
                raise ValueError("incompatible_active_release")
    os.environ["AUTOMEDIA_PROCESS_RELEASE"] = record["revision"]
    os.environ["AUTOMEDIA_PROCESS_BACKEND"] = record["backend"]
    os.chdir(release)
    os.execv(sys.executable, [sys.executable, "-m", "app.main"])


if __name__ == "__main__":
    main()
