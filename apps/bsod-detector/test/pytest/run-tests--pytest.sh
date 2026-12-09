#!/bin/bash
# Offline pytest suite of the BSOD detector: synthetic inputs in temporary directories only; no cluster, guest,
# network or crash. Separate from ../run-tests.sh (unittest and Bats), which it does not run or change.
# Usage: run-tests--pytest.sh [pytest arguments], e.g. -k Classify, -m 'not parser' or test--dump-header.py.
# Setup, selection and the isolation rules: README.md next to this script.
set -euxo pipefail; shopt -s inherit_errexit

typeset suiteDir=''; suiteDir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 -c 'import pytest' || { echo 'ERROR: pytest is not installed; see requirements--pytest.txt' >&2; exit 1; }

# `testpaths` in pytest--offline.ini applies only when pytest runs from this directory.
cd "${suiteDir}"
PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -c pytest--offline.ini "$@"

true
