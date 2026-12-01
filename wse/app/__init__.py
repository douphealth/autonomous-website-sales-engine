"""Region + profession campaign app: async core (settings, database, lead state machine, jobs).

The legacy engine in ``wse`` keeps working unchanged; this package only adds to it.
See docs/CAMPAIGN_APP.md for the architecture.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import unittest


def load_tests(loader: unittest.TestLoader, standard_tests: unittest.TestSuite, pattern: Any) -> unittest.TestSuite:
    """Keep ``python -m unittest`` discovery out of this package.

    It holds no unittest tests, and its modules need requirements-app.txt, which the pilot workflows run
    unittest without. Its tests are pytest tests in tests/app.
    """
    return standard_tests
