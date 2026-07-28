"""Tests for cloudflare_bypasser.core.main."""

from collections.abc import Callable
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from cloudflare_bypasser import main as main_module
from cloudflare_bypasser.exceptions import (
    BrowserInteractionError,
    BrowserTimeoutError,
    ClearanceNotFoundError,
    CloudflareBypasserError,
    NavigationError,
)

CF_CLEARANCE_COOKIE = {"name": "cf_clearance", "value": "token-123"}
OTHER_COOKIE = {"name": "other", "value": "irrelevant"}
DEFAULT_BOX = {"x": 100.0, "y": 100.0, "width": 300.0, "height": 65.0}


# --- _get_cookie -------------------------------------------------------


def test_get_cookie_returns_clearance_value(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [OTHER_COOKIE, CF_CLEARANCE_COOKIE]

    assert main_module._get_cookie(mock_page) == "token-123"


def test_get_cookie_raises_when_missing(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [OTHER_COOKIE]

    with pytest.raises(ClearanceNotFoundError):
        main_module._get_cookie(mock_page)


# --- _successful_challenge ----------------------------------------------


def test_successful_challenge_true_when_link_hides(mock_page: MagicMock) -> None:
    mock_page.locator.return_value.wait_for.return_value = None

    assert main_module._successful_challenge(mock_page, 1000) is True


def test_successful_challenge_false_on_timeout(mock_page: MagicMock) -> None:
    mock_page.locator.return_value.wait_for.side_effect = PlaywrightTimeoutError(
        "timed out"
    )

    assert main_module._successful_challenge(mock_page, 1000) is False


# --- get_clearance -------------------------------------------------------


def test_get_clearance_returns_cookie_on_autopass(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: True)
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]

    result = main_module.get_clearance("https://example.com", 1000, True)

    assert result == "token-123"
    mock_page.goto.assert_called_once_with("https://example.com")
    mock_page.mouse.down.assert_not_called()


def test_get_clearance_clicks_widget_when_not_autopassed(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    responses = iter([False, True])
    monkeypatch.setattr(
        main_module, "_successful_challenge", lambda page, timeout_ms: next(responses)
    )
    mock_page.locator.return_value.locator.return_value.bounding_box.return_value = (
        DEFAULT_BOX
    )
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]

    result = main_module.get_clearance("https://example.com", 1000, True)

    assert result == "token-123"
    mock_page.mouse.move.assert_called_once()
    mock_page.mouse.down.assert_called_once()
    mock_page.mouse.up.assert_called_once()


def test_get_clearance_wraps_navigation_failure(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
) -> None:
    patch_camoufox(main_module)
    mock_page.goto.side_effect = PlaywrightError("net::ERR_FAILED")

    with pytest.raises(NavigationError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_raises_browser_timeout_when_widget_never_attaches(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: False)
    mock_page.locator.return_value.locator.return_value.wait_for.side_effect = (
        PlaywrightTimeoutError("timed out")
    )

    with pytest.raises(BrowserTimeoutError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_raises_interaction_error_without_bounding_box(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: False)
    mock_page.locator.return_value.locator.return_value.bounding_box.return_value = None

    with pytest.raises(BrowserInteractionError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_wraps_mouse_interaction_failure(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: False)
    mock_page.locator.return_value.locator.return_value.bounding_box.return_value = (
        DEFAULT_BOX
    )
    mock_page.mouse.down.side_effect = PlaywrightError("boom")

    with pytest.raises(BrowserInteractionError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_raises_clearance_not_found_when_click_does_not_pass(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: False)
    mock_page.locator.return_value.locator.return_value.bounding_box.return_value = (
        DEFAULT_BOX
    )

    with pytest.raises(ClearanceNotFoundError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_wraps_unexpected_exceptions(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)

    def _boom(page: MagicMock, timeout_ms: int) -> bool:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(main_module, "_successful_challenge", _boom)

    with pytest.raises(CloudflareBypasserError):
        main_module.get_clearance("https://example.com", 1000, True)
