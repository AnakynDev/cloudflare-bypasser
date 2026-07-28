"""Tests for the cloudflare_bypasser exception hierarchy."""

import pytest

from cloudflare_bypasser.exceptions import (
    BrowserError,
    BrowserInteractionError,
    BrowserTimeoutError,
    ClearanceNotFoundError,
    CloudflareBypasserError,
    NavigationError,
)


@pytest.mark.parametrize(
    "exc_type",
    [
        BrowserError,
        NavigationError,
        BrowserInteractionError,
        BrowserTimeoutError,
        ClearanceNotFoundError,
    ],
)
def test_all_exceptions_derive_from_base(exc_type: type[Exception]) -> None:
    assert issubclass(exc_type, CloudflareBypasserError)


@pytest.mark.parametrize("exc_type", [NavigationError, BrowserInteractionError])
def test_browser_level_exceptions_derive_from_browser_error(
    exc_type: type[Exception],
) -> None:
    assert issubclass(exc_type, BrowserError)


@pytest.mark.parametrize(
    "exc_type", [BrowserTimeoutError, ClearanceNotFoundError]
)
def test_non_browser_exceptions_do_not_derive_from_browser_error(
    exc_type: type[Exception],
) -> None:
    assert not issubclass(exc_type, BrowserError)


def test_exceptions_can_wrap_an_underlying_cause() -> None:
    cause = ValueError("boom")

    try:
        raise NavigationError(cause) from cause
    except NavigationError as raised:
        assert raised.__cause__ is cause
