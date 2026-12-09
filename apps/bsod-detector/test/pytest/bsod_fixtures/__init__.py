'''Reusable fixtures of the offline pytest suite, registered by ../conftest.py.'''
import sys

# Runs before any fixture module: modules imported from here on (including the scripts under test) leave no bytecode
#   cache in the repository.
sys.dont_write_bytecode = True

# The fixture modules; ../conftest.py registers every `fxt*` fixture in them, and test--isolation.py checks that it did.
FIXTURE_MODULES = ('bsod_fixtures.isolation', 'bsod_fixtures.artifacts', 'bsod_fixtures.components')
# Every test module requires these by name (pytestmark), so a run without ../conftest.py (for example --noconftest)
#   errors at setup instead of running unguarded.
GUARD_FIXTURES = ('fxtOfflineModuleGuard', 'fxtOfflineGuard')
