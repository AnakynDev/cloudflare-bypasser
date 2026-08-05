"""Tests for cloudflare_bypasser.main."""

from collections.abc import Callable
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from cloudflare_bypasser import main as main_module
from cloudflare_bypasser.exceptions import (
    BrowserTimeoutError,
    ChallengeLoopError,
    ClearanceNotFoundError,
    CloudflareBypasserError,
    NavigationError,
)

CF_CLEARANCE_COOKIE = {"name": "cf_clearance", "value": "token-123"}
OTHER_COOKIE = {"name": "other", "value": "irrelevant"}


# --- _get_cookie -------------------------------------------------------


def test_get_cookie_returns_clearance_value(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [OTHER_COOKIE, CF_CLEARANCE_COOKIE]
    mock_page.evaluate.return_value = "ua-string"

    assert main_module._get_cookie(mock_page) == {
        "cf_clearance": "token-123",
        "cookies": {"other": "irrelevant", "cf_clearance": "token-123"},
        "user_agent": "ua-string",
    }


def test_get_cookie_raises_when_missing(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [OTHER_COOKIE]

    with pytest.raises(ClearanceNotFoundError):
        main_module._get_cookie(mock_page)


# --- _successful_challenge ----------------------------------------------


def test_successful_challenge_true_when_cookie_appears(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [OTHER_COOKIE, CF_CLEARANCE_COOKIE]

    assert main_module._successful_challenge(mock_page, 1000) is True


def test_successful_challenge_false_on_timeout(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [OTHER_COOKIE]

    assert main_module._successful_challenge(mock_page, 1) is False


# --- _challenge_passed ----------------------------------------------------


def test_challenge_passed_true_when_cookie_present(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]

    assert main_module._challenge_passed(mock_page) is True


def test_challenge_passed_false_when_cookie_absent(mock_page: MagicMock) -> None:
    mock_page.context.cookies.return_value = [OTHER_COOKIE]

    assert main_module._challenge_passed(mock_page) is False


# --- _get_shadow_roots -----------------------------------------------------


def test_get_shadow_roots_filters_non_element_properties(mock_page: MagicMock) -> None:
    element_prop = MagicMock()
    element_prop.as_element.return_value = "root-element"
    non_element_prop = MagicMock()
    non_element_prop.as_element.return_value = None

    handle = MagicMock()
    handle.get_properties.return_value = {"0": element_prop, "1": non_element_prop}
    mock_page.evaluate_handle.return_value = handle

    assert main_module._get_shadow_roots(mock_page) == ["root-element"]
    mock_page.evaluate_handle.assert_called_once_with(main_module._SHADOW_ROOTS_JS)


# --- _search_shadow_root_elements ------------------------------------------


def test_search_shadow_root_elements_finds_in_shadow_root(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    shadow_root = MagicMock()
    shadow_root.wait_for_selector.return_value = "found-element"
    monkeypatch.setattr(main_module, "_get_shadow_roots", lambda queryable: [shadow_root])

    result = main_module._search_shadow_root_elements(mock_page, "input")

    assert result == ["found-element"]


def test_search_shadow_root_elements_skips_shadow_root_timeout(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    shadow_root = MagicMock()
    shadow_root.wait_for_selector.side_effect = PlaywrightTimeoutError("nope")
    monkeypatch.setattr(main_module, "_get_shadow_roots", lambda queryable: [shadow_root])
    mock_page.query_selector_all.return_value = []

    assert main_module._search_shadow_root_elements(mock_page, "input") == []


def test_search_shadow_root_elements_falls_back_to_direct_query(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_get_shadow_roots", lambda queryable: [])
    mock_page.query_selector_all.return_value = ["direct-element"]

    result = main_module._search_shadow_root_elements(mock_page, "input")

    assert result == ["direct-element"]


def test_search_shadow_root_elements_returns_empty_when_direct_query_errors(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_get_shadow_roots", lambda queryable: [])
    mock_page.query_selector_all.side_effect = PlaywrightError("boom")

    assert main_module._search_shadow_root_elements(mock_page, "input") == []


# --- _find_cf_iframes -------------------------------------------------------


def test_find_cf_iframes_resolves_content_frame_from_shadow_dom(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = MagicMock()
    frame.is_detached.return_value = False
    iframe_element = MagicMock()
    iframe_element.get_attribute.return_value = (
        "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/x"
    )
    iframe_element.content_frame.return_value = frame
    monkeypatch.setattr(
        main_module, "_search_shadow_root_elements", lambda queryable, selector: [iframe_element]
    )

    assert main_module._find_cf_iframes(mock_page) == [frame]


def test_find_cf_iframes_ignores_non_matching_src(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    iframe_element = MagicMock()
    iframe_element.get_attribute.return_value = "https://example.com/other"
    monkeypatch.setattr(
        main_module, "_search_shadow_root_elements", lambda queryable, selector: [iframe_element]
    )
    mock_page.frames = []

    assert main_module._find_cf_iframes(mock_page) == []
    iframe_element.content_frame.assert_not_called()


def test_find_cf_iframes_falls_back_to_page_frames(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_search_shadow_root_elements", lambda queryable, selector: [])
    matching_frame = MagicMock(url="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x")
    matching_frame.is_detached.return_value = False
    other_frame = MagicMock(url="https://example.com")
    other_frame.is_detached.return_value = False
    mock_page.frames = [other_frame, matching_frame]

    assert main_module._find_cf_iframes(mock_page) == [matching_frame]


def test_find_cf_iframes_skips_detached_frame(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = MagicMock()
    frame.is_detached.return_value = True
    iframe_element = MagicMock()
    iframe_element.get_attribute.return_value = (
        "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x"
    )
    iframe_element.content_frame.return_value = frame
    monkeypatch.setattr(
        main_module, "_search_shadow_root_elements", lambda queryable, selector: [iframe_element]
    )
    mock_page.frames = []

    assert main_module._find_cf_iframes(mock_page) == []


# --- _find_ready_checkbox ---------------------------------------------------


def test_find_ready_checkbox_returns_first_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    iframe = MagicMock()
    iframe.is_detached.return_value = False
    hidden = MagicMock()
    hidden.is_visible.return_value = False
    visible = MagicMock()
    visible.is_visible.return_value = True
    monkeypatch.setattr(
        main_module, "_search_shadow_root_elements", lambda queryable, selector: [hidden, visible]
    )

    assert main_module._find_ready_checkbox([iframe]) is visible


def test_find_ready_checkbox_skips_detached_iframe(monkeypatch: pytest.MonkeyPatch) -> None:
    iframe = MagicMock()
    iframe.is_detached.return_value = True
    search_mock = MagicMock()
    monkeypatch.setattr(main_module, "_search_shadow_root_elements", search_mock)

    assert main_module._find_ready_checkbox([iframe]) is None
    search_mock.assert_not_called()


def test_find_ready_checkbox_returns_none_when_nothing_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    iframe = MagicMock()
    iframe.is_detached.return_value = False
    hidden = MagicMock()
    hidden.is_visible.return_value = False
    monkeypatch.setattr(
        main_module, "_search_shadow_root_elements", lambda queryable, selector: [hidden]
    )

    assert main_module._find_ready_checkbox([iframe]) is None


# --- _wait_for_challenge_or_checkbox ----------------------------------------


def test_wait_for_challenge_or_checkbox_returns_none_on_autopass(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_challenge_passed", lambda page: True)

    assert main_module._wait_for_challenge_or_checkbox(mock_page, 1000) is None


def test_wait_for_challenge_or_checkbox_returns_checkbox_when_found(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkbox = MagicMock()
    monkeypatch.setattr(main_module, "_challenge_passed", lambda page: False)
    monkeypatch.setattr(main_module, "_find_cf_iframes", lambda page: [])
    monkeypatch.setattr(main_module, "_find_ready_checkbox", lambda iframes: checkbox)

    assert main_module._wait_for_challenge_or_checkbox(mock_page, 1000) is checkbox


def test_wait_for_challenge_or_checkbox_returns_none_on_timeout(
    mock_page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_challenge_passed", lambda page: False)
    monkeypatch.setattr(main_module, "_find_cf_iframes", lambda page: [])
    monkeypatch.setattr(main_module, "_find_ready_checkbox", lambda iframes: None)

    assert main_module._wait_for_challenge_or_checkbox(mock_page, 1) is None


# --- _click_checkbox ---------------------------------------------------------


def test_click_checkbox_succeeds_on_first_attempt() -> None:
    checkbox = MagicMock()

    assert main_module._click_checkbox(checkbox) is True
    checkbox.click.assert_called_once()


def test_click_checkbox_retries_then_succeeds() -> None:
    checkbox = MagicMock()
    checkbox.click.side_effect = [PlaywrightError("boom"), None]

    assert main_module._click_checkbox(checkbox) is True
    assert checkbox.click.call_count == 2


def test_click_checkbox_returns_false_after_exhausting_attempts() -> None:
    checkbox = MagicMock()
    checkbox.click.side_effect = PlaywrightError("boom")

    assert main_module._click_checkbox(checkbox) is False
    assert checkbox.click.call_count == main_module._CHECKBOX_CLICK_ATTEMPTS


# --- get_clearance -------------------------------------------------------


def test_get_clearance_returns_cookie_on_autopass(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: None)
    monkeypatch.setattr(main_module, "_challenge_passed", lambda page: True)
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]
    mock_page.evaluate.return_value = "ua-string"

    result = main_module.get_clearance("https://example.com", 1000, True)

    assert result == {
        "cf_clearance": "token-123",
        "cookies": {"cf_clearance": "token-123"},
        "user_agent": "ua-string",
    }
    mock_page.goto.assert_called_once_with("https://example.com")


def test_get_clearance_clicks_checkbox_and_returns_cookie_on_success(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    checkbox = MagicMock()
    click_mock = MagicMock(return_value=True)
    monkeypatch.setattr(
        main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: checkbox
    )
    monkeypatch.setattr(main_module, "_click_checkbox", click_mock)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: True)
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]
    mock_page.evaluate.return_value = "ua-string"

    result = main_module.get_clearance("https://example.com", 1000, True)

    assert result == {
        "cf_clearance": "token-123",
        "cookies": {"cf_clearance": "token-123"},
        "user_agent": "ua-string",
    }
    click_mock.assert_called_once_with(checkbox)


def test_get_clearance_falls_back_to_manual_wait_when_click_fails(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checkbox that couldn't actually be clicked (``_click_checkbox``
    exhausted its retries) still falls through to the same wait used for a
    human to solve it by hand, instead of crashing immediately."""
    patch_camoufox(main_module)
    checkbox = MagicMock()
    monkeypatch.setattr(
        main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: checkbox
    )
    monkeypatch.setattr(main_module, "_click_checkbox", lambda checkbox: False)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: True)
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]
    mock_page.evaluate.return_value = "ua-string"

    result = main_module.get_clearance("https://example.com", 1000, True)

    assert result == {
        "cf_clearance": "token-123",
        "cookies": {"cf_clearance": "token-123"},
        "user_agent": "ua-string",
    }


def test_get_clearance_retries_after_checkbox_reappears_then_succeeds(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cf_clearance cookie can appear and still not mean the challenge
    cleared -- if the checkbox comes back, this must click again rather than
    trusting the first cookie."""
    patch_camoufox(main_module)
    first_checkbox = MagicMock()
    reappeared_checkbox = MagicMock()
    click_mock = MagicMock(return_value=True)
    monkeypatch.setattr(
        main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: first_checkbox
    )
    monkeypatch.setattr(main_module, "_click_checkbox", click_mock)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: True)
    monkeypatch.setattr(main_module, "_find_cf_iframes", lambda page: [])
    monkeypatch.setattr(
        main_module, "_find_ready_checkbox", MagicMock(side_effect=[reappeared_checkbox, None])
    )
    monkeypatch.setattr(main_module.time, "sleep", lambda seconds: None)
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]
    mock_page.evaluate.return_value = "ua-string"

    result = main_module.get_clearance("https://example.com", 1000, True)

    assert result == {
        "cf_clearance": "token-123",
        "cookies": {"cf_clearance": "token-123"},
        "user_agent": "ua-string",
    }
    assert click_mock.call_args_list == [
        ((first_checkbox,),),
        ((reappeared_checkbox,),),
    ]


def test_get_clearance_raises_challenge_loop_error_when_checkbox_keeps_reappearing(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    checkbox = MagicMock()
    click_mock = MagicMock(return_value=True)
    monkeypatch.setattr(
        main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: checkbox
    )
    monkeypatch.setattr(main_module, "_click_checkbox", click_mock)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: True)
    monkeypatch.setattr(main_module, "_find_cf_iframes", lambda page: [])
    monkeypatch.setattr(main_module, "_find_ready_checkbox", lambda iframes: checkbox)
    monkeypatch.setattr(main_module.time, "sleep", lambda seconds: None)
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]
    mock_page.evaluate.return_value = "ua-string"

    with pytest.raises(ChallengeLoopError):
        main_module.get_clearance("https://example.com", 1000, True)

    assert click_mock.call_count == main_module._CHALLENGE_LOOP_ATTEMPTS


def test_get_clearance_wraps_navigation_failure(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
) -> None:
    patch_camoufox(main_module)
    mock_page.goto.side_effect = PlaywrightError("net::ERR_FAILED")

    with pytest.raises(NavigationError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_raises_browser_timeout_when_neither_autopass_nor_checkbox(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: None)
    monkeypatch.setattr(main_module, "_challenge_passed", lambda page: False)

    with pytest.raises(BrowserTimeoutError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_raises_clearance_not_found_when_click_does_not_clear(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    checkbox = MagicMock()
    monkeypatch.setattr(
        main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: checkbox
    )
    monkeypatch.setattr(main_module, "_click_checkbox", lambda checkbox: True)
    monkeypatch.setattr(main_module, "_successful_challenge", lambda page, timeout_ms: False)

    with pytest.raises(ClearanceNotFoundError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_wraps_unexpected_exceptions(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)

    def _boom(page: MagicMock, timeout_ms: int) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(main_module, "_wait_for_challenge_or_checkbox", _boom)

    with pytest.raises(CloudflareBypasserError):
        main_module.get_clearance("https://example.com", 1000, True)


def test_get_clearance_loads_the_bundled_addon(
    mock_page: MagicMock,
    patch_camoufox: Callable[[ModuleType], MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_camoufox(main_module)
    monkeypatch.setattr(main_module, "_wait_for_challenge_or_checkbox", lambda page, timeout_ms: None)
    monkeypatch.setattr(main_module, "_challenge_passed", lambda page: True)
    mock_page.context.cookies.return_value = [CF_CLEARANCE_COOKIE]
    mock_page.evaluate.return_value = "ua-string"

    main_module.get_clearance("https://example.com", 1000, True)

    _, kwargs = main_module.Camoufox.call_args
    assert kwargs["addons"] == [main_module._ADDON_PATH]
    assert kwargs["main_world_eval"] is True
    assert kwargs["disable_coop"] is True
