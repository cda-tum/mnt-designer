#!/usr/bin/env bash
set -euo pipefail

interpreter="$(python -c 'import sys; print(sys.executable)')"
uv build --no-sources --python "$interpreter" --wheel --out-dir "$RUNNER_TEMP/wheels"
uv pip install --python "$interpreter" --only-binary=mnt.pyfiction "$RUNNER_TEMP"/wheels/*.whl
python -c "from mnt.designer import app; import mnt.pyfiction; import z3; assert str(z3.Solver().check()) == 'sat'"
mnt-designer --help
mnt.designer --help
