'''Offline pytest suite for apps/bsod-detector: synthetic inputs, no cluster, guest or network (see README.md).'''
import importlib

from bsod_fixtures import FIXTURE_MODULES

# Registers every `fxt*` fixture of the fixture modules, for this directory only. Unlike `pytest_plugins`, this also
#   works when pytest is pointed at a parent directory, so such a run of the unittest modules next to this directory
#   stays as it was. Registering by prefix means a new fixture cannot be forgotten.
for moduleName in FIXTURE_MODULES:
    globals().update({
        name: value for (name, value) in vars(importlib.import_module(moduleName)).items() if name.startswith('fxt')
    })
