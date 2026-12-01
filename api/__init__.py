"""FastAPI control plane for the campaign app: ``uvicorn api.main:app --host 127.0.0.1 --port 8000``."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import unittest

__version__ = "1.0.0"


def load_tests(loader: unittest.TestLoader, standard_tests: unittest.TestSuite, pattern: Any) -> unittest.TestSuite:
    """Keep ``python -m unittest`` discovery out of this package.

    It holds no unittest tests, and its modules need requirements-app.txt, which the pilot workflows run
    unittest without. Its tests are pytest tests in tests/app.
    """
    return standard_tests
