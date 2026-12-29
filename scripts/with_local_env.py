import os
import sys
from pathlib import Path

from surecall_backend.api.local import load_local_environment

if len(sys.argv) < 3:
    raise SystemExit("Usage: with_local_env.py ENV_FILE COMMAND [ARG ...]")

load_local_environment(Path(sys.argv[1]))
os.execvp(sys.argv[2], sys.argv[2:])
