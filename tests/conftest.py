import os
import tempfile


TEST_DATA_DIR = tempfile.mkdtemp(prefix="mediaauto-tests-")
os.environ["MEDIAAUTO_DATA_DIR"] = TEST_DATA_DIR
os.environ["MEDIAAUTO_ADMIN_PASSWORD"] = "correct-horse-battery-staple"
os.environ["MEDIAAUTO_COOKIE_SECURE"] = "false"
os.environ["MEDIAAUTO_DISABLE_WORKER"] = "true"
