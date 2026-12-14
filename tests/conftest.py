"""Headless Qt, and logs kept out of ~/printer_data/logs on a dev machine."""

import atexit
import os
import shutil
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if "BS_LOG_DIR" not in os.environ:
    os.environ["BS_LOG_DIR"] = tempfile.mkdtemp(prefix="bs-test-logs-")
    atexit.register(shutil.rmtree, os.environ["BS_LOG_DIR"], ignore_errors=True)
