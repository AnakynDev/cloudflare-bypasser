"""Core Cloudflare Turnstile bypass logic."""

import random
import time

from camoufox.sync_api import Camoufox
from playwright.sync_api import Error, Page, TimeoutError

from .exceptions import (
    BrowserInteractionError,
    BrowserTimeoutError,
    ClearanceNotFoundError,
    CloudflareBypasserError,
    NavigationError,
)


def _get_cookie(page: Page) -> str:
    """Read the ``cf_clearance`` cookie from the page's browser context.

    Args:
        page: The Playwright page to read cookies from.

    Returns:
        The value of the ``cf_clearance`` cookie.

    Raises:
        ClearanceNotFoundError: If no ``cf_clearance`` cookie is present.
    """
    clearance = next(
        (c["value"] for c in page.context.cookies()
        if c["name"] == "cf_clearance"), None
    )

    if not clearance:
        raise ClearanceNotFoundError("cf_clearance cookie not found.")

    return clearance

def _successful_challenge(page: Page, timeout_ms: int) -> bool:
    """Check whether the Cloudflare challenge has already been passed.

    Args:
        page: The Playwright page currently displaying (or having passed)
            the challenge.
        timeout_ms: How long to wait, in milliseconds, for the Cloudflare
            attribution link to disappear.

    Returns:
        ``True`` if the challenge attribution link disappeared within
        ``timeout_ms`` (challenge passed), ``False`` if it timed out.
    """
    cloudflare_link = page.locator(
        'a[href*="cloudflare.com?utm_source=challenge"]'
    )
    try:
        cloudflare_link.wait_for(state="hidden", timeout=timeout_ms)
        return True
    except TimeoutError:
        return False

def get_clearance(url: str, timeout_ms: int, headless: bool) -> str:
    """Navigate to ``url`` and return its Cloudflare ``cf_clearance`` cookie.

    If the Cloudflare Turnstile challenge is not passed automatically, this
    simulates a human-like click on the Turnstile checkbox and waits for the
    challenge to clear.

    Args:
        url: The page to open, expected to be protected by Cloudflare.
        timeout_ms: How long to wait, in milliseconds, at each step that
            depends on Cloudflare/the browser (challenge detection, widget
            attachment, post-click verification).
        headless: Whether to run the browser headless.

    Returns:
        The value of the ``cf_clearance`` cookie once the challenge is
        passed.

    Raises:
        NavigationError: If navigating to ``url`` fails.
        BrowserTimeoutError: If the Turnstile widget never attaches to the
            page.
        BrowserInteractionError: If the widget has no bounding box, or if
            moving/clicking the mouse fails.
        ClearanceNotFoundError: If the challenge still hasn't passed after
            clicking the widget, or if ``cf_clearance`` is missing.
        CloudflareBypasserError: For any other unexpected failure.
    """
    try:

        with Camoufox(headless=headless) as browser:

            page = browser.new_page(viewport={"width": 1280, "height": 720})

            try:
                page.goto(url)
            except Error as e:
                raise NavigationError(e) from e

            if _successful_challenge(page, timeout_ms):
                return _get_cookie(page)

            cf_input = page.locator('input[name="cf-turnstile-response"]')
            cf_widget = cf_input.locator("..")

            try:
                cf_widget.wait_for(state="attached", timeout=timeout_ms)
            except TimeoutError as e:
                raise BrowserTimeoutError(e) from e

            box = cf_widget.bounding_box()

            if not box:
                raise BrowserInteractionError("Widget has no bounding box.")

            try:
                target_x = box["x"] + 25 + random.uniform(0, 10)
                target_y = box["y"] + (box["height"] / 2) + random.uniform(-5, 5)

                page.mouse.move(target_x, target_y, steps=20)

                time.sleep(random.uniform(0.3, 0.7))

                page.mouse.down()
                time.sleep(random.uniform(0.05, 0.15))
                page.mouse.up()
                
            except Error as e:
                raise BrowserInteractionError(e) from e

            if _successful_challenge(page, timeout_ms):
                return _get_cookie(page)
            else:
                raise ClearanceNotFoundError()

    except CloudflareBypasserError:
        raise
    except Exception as e:
        raise CloudflareBypasserError(e) from e

if __name__ == "__main__":

    token = get_clearance("https://2captcha.com/demo/cloudflare-turnstile-challenge", 10000, False)

    print(token)