'''Offline pytest suite for apps/bsod-detector: synthetic inputs, no cluster, guest or network (see README.md).'''
import importlib
import sys
from pathlib import Path

# The fixture package is ../bsod_fixture/libs. pytest--offline.ini puts .. on the import path for the suite's own runs;
#   a run pointed at a parent directory does not read that file and imports this one first, so the path is added here
#   as well (once).
TEST_DIR = Path(__file__).resolve().parent.parent
if TEST_DIR not in {Path(entry).resolve() for entry in sys.path}:
    sys.path.insert(0, str(TEST_DIR))
FIXTURE_MODULES = importlib.import_module('bsod_fixture.libs').FIXTURE_MODULES

# Registers every `fxt*` fixture of the fixture modules, for this directory only. Unlike `pytest_plugins`, this also
#   works when pytest is pointed at a parent directory, so such a run of the unittest modules next to this directory
#   stays as it was. Registering by prefix means a new fixture cannot be forgotten.
for moduleName in FIXTURE_MODULES:
    globals().update({
        name: value for (name, value) in vars(importlib.import_module(moduleName)).items() if name.startswith('fxt')
    })
