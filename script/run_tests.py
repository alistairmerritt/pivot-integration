"""Run the test suite on Home Assistant 2026.12.

pytest-homeassistant-custom-component has no release for 2026.12 yet (its
newest, 0.13.375, is built for 2026.10.4), and Pivot needs 2026.12's timer
lists. requirements_test_overrides.txt installs 2026.12 under it, and this
bridges the three places the older test harness doesn't fit 2026.12:

- Home Assistant must alias httpx before anything imports it, so it is
  imported before pytest loads the harness.
- The harness imports a logger helper that 2026.12 no longer has.
- The harness's restore-state mocks fill a field 2026.12 renamed
  (see script/restore_bridge.py).

None of this touches Pivot's code. Once a harness release for 2026.12 is
out, pin it in requirements_test.txt, drop the overrides file and this
script, and run plain `pytest` again.
"""
import sys
from pathlib import Path

import homeassistant  # noqa: F401  (aliases httpx before anything imports it)
import homeassistant.components.logger as logger_mod

if not hasattr(logger_mod, "_clear_logger_overwrites"):
    logger_mod._clear_logger_overwrites = lambda *args, **kwargs: None

sys.path.insert(0, str(Path(__file__).parent))

import pytest  # noqa: E402

sys.exit(pytest.main(["-p", "restore_bridge", *sys.argv[1:]]))
