"""Test package: isolate every in-process import of agy_gemini under a throwaway home."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

TEST_ROOT = Path(tempfile.mkdtemp(prefix="agyg-tests-"))
os.environ["AGYG_TEST_ROOT"] = str(TEST_ROOT)

# Never inherit server or agent settings from the machine running the tests.
for _key in list(os.environ):
    _up = _key.upper()
    if _up.startswith("AGY_GEMINI_") or _up in {
        "PORT", "ACCESS", "WORKSPACE", "PUBLIC_URL", "STATE_DIR", "ALLOW_NETWORK",
    }:
        os.environ.pop(_key, None)

TEST_HOME = TEST_ROOT / "home"
TEST_WS = TEST_ROOT / "ws"
TEST_HOME.mkdir(parents=True, exist_ok=True)
TEST_WS.mkdir(parents=True, exist_ok=True)
os.environ["AGY_GEMINI_HOME"] = str(TEST_HOME)
# Keep every in-process CDP probe away from real browsers (WSL Chrome uses 9226, the default is 9333).
os.environ["AGY_GEMINI_CDP_PORT"] = "19444"

atexit.register(shutil.rmtree, str(TEST_ROOT), True)
