"""Shared pytest fixtures.

Currently scoped to test-isolation hooks for module-level caches that would
otherwise leak state across test files. Add more fixtures here only when the
need is genuinely cross-test; keep test-local helpers in the test file.
"""
from __future__ import annotations

import pytest

from aeuf.core.capabilities import CapabilityCatalog


@pytest.fixture(autouse=True)
def _reset_capability_catalog_cache() -> None:
    """Reset the ``CapabilityCatalog.load_cached`` memoised entry.

    The cache is module-level, so without this fixture a test that
    monkey-patches ``data/model_capabilities.yaml`` (or runs first and
    populates the cache) bleeds into every later test. Autouse keeps the
    invariant cheap and invisible.
    """
    CapabilityCatalog.clear_cache()
