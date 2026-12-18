#!/usr/bin/env python3
"""Cwd-safe pytest entry: chdir to repo root then run pytest.main.

Bash tool keeps stripping `cd` prefixes on long commands; this script makes
the cwd dependency explicit and immune. Usage (absolute path only):

  .venv/bin/python scripts/run_pytest/run_pytest.py <pytest args...>

Env passthrough: set SDP_E2E_API_TUNNEL=1 in the shell env as usual.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
sys.argv[0] = "pytest"

import pytest

sys.exit(pytest.main(sys.argv[1:]))
