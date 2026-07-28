import os
import tempfile


TEST_DATA_DIR = tempfile.mkdtemp(prefix="mediavault-tests-")
os.environ["MEDIAVAULT_DATA_DIR"] = TEST_DATA_DIR
os.environ["MEDIAVAULT_ADMIN_PASSWORD"] = "correct-horse-battery-staple"
os.environ["MEDIAVAULT_COOKIE_SECURE"] = "false"
os.environ["MEDIAVAULT_DISABLE_WORKER"] = "true"
