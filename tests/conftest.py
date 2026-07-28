"""Shared pytest fixtures for cloudflare_bypasser."""

from collections.abc import Callable
from types import ModuleType
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def sample() -> str:
    return "sample"


@pytest.fixture
def mock_page() -> MagicMock:
    """A MagicMock standing in for a Playwright ``Page``."""
    return MagicMock()


@pytest.fixture
def patch_camoufox(
    monkeypatch: pytest.MonkeyPatch, mock_page: MagicMock
) -> Callable[[ModuleType], MagicMock]:
    """Patch ``Camoufox`` in the given module so it yields ``mock_page``.

    Returns a factory that, given a module (e.g. ``cloudflare_bypasser.main``),
    replaces its ``Camoufox`` symbol with a fake context manager whose
    ``browser.new_page()`` returns ``mock_page``. The fake browser instance is
    returned so tests can assert on it if needed.
    """

    def _patch(module: ModuleType) -> MagicMock:
        browser = MagicMock()
        browser.new_page.return_value = mock_page

        context_manager = MagicMock()
        context_manager.__enter__.return_value = browser
        context_manager.__exit__.return_value = False

        monkeypatch.setattr(module, "Camoufox", MagicMock(return_value=context_manager))
        return browser

    return _patch
