"""Campaign app tests (pytest). Synthetic fixtures only.

These are pytest-style tests that need the packages in requirements-app.txt and
requirements-dev.txt. ``load_tests`` stops ``python -m unittest`` discovery (which several
workflows run before installing anything) from importing them; unittest would not run them
anyway, since none of them is a ``unittest.TestCase``.
"""
from __future__ import annotations

import unittest
from typing import Any


def load_tests(loader: unittest.TestLoader, standard_tests: unittest.TestSuite, pattern: Any) -> unittest.TestSuite:
    return standard_tests
