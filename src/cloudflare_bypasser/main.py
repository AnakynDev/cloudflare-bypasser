"""Core Cloudflare Turnstile bypass logic."""

import time
from pathlib import Path

from camoufox.sync_api import Camoufox
from playwright.sync_api import ElementHandle, Error, Frame, Page, TimeoutError

from .exceptions import (
    BrowserTimeoutError,
    ClearanceNotFoundError,
    CloudflareBypasserError,
    NavigationError,
)

_VERIFY_INPUT_SELECTOR = 'input[type="checkbox"]'
_CF_IFRAME_SRC_FILTER = "challenges.cloudflare.com/cdn-cgi/challenge-platform/"
_POLL_INTERVAL_S = 0.25
_CHECKBOX_CLICK_ATTEMPTS = 3
_ADDON_PATH = str((Path(__file__).parent / "addon").resolve())

_SHADOW_ROOTS_JS = """
() => {
    const roots = [];
    function collectShadowRoots(node) {
        if (!node) return;
        const shadow = node.shadowRoot;
        if (shadow) {
            roots.push(shadow);
            collectShadowRoots(shadow);
        }
        for (const el of node.querySelectorAll("*")) {
            if (el.shadowRoot) {
                collectShadowRoots(el);
            }
        }
    }
    collectShadowRoots(document);
    return roots;
}
"""


def _get_cookie(page: Page) -> dict:
    """Read the ``cf_clearance`` cookie and matching user agent from the page.

    The ``cf_clearance`` cookie is bound by Cloudflare to the client
    fingerprint (User-Agent included) that solved the challenge, so callers
    must replay both together or the cookie will be rejected.

    Args:
        page: The Playwright page to read cookies/user agent from.

    Returns:
        A dict with the ``cf_clearance`` cookie value and the ``user_agent``
        that solved the challenge.

    Raises:
        ClearanceNotFoundError: If no ``cf_clearance`` cookie is present.
    """
    clearance = next(
        (c["value"] for c in page.context.cookies()
        if c["name"] == "cf_clearance"), None
    )

    if not clearance:
        raise ClearanceNotFoundError("cf_clearance cookie not found.")

    user_agent = page.evaluate("() => navigator.userAgent")

    return {"cf_clearance": clearance, "user_agent": user_agent}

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

def _challenge_passed(page: Page) -> bool:
    """One-shot, non-blocking check of whether the challenge already passed."""
    cloudflare_link = page.locator(
        'a[href*="cloudflare.com?utm_source=challenge"]'
    )
    return cloudflare_link.count() == 0

def _get_shadow_roots(queryable: Page | Frame | ElementHandle) -> list[ElementHandle]:
    """Collect every shadow root reachable from ``queryable``, recursively.

    Turnstile's widget wrapper normally attaches a *closed* shadow root,
    which makes ``node.shadowRoot`` return ``null`` here regardless of the
    walk below. The bundled ``addon/`` (loaded via ``Camoufox(addons=...)``
    in :func:`get_clearance`) patches ``Element.prototype.attachShadow`` to
    force ``mode: "open"`` before any page script runs, in every frame —
    without it, this always returns an empty list on Cloudflare's real
    widget.
    """
    handle = queryable.evaluate_handle(_SHADOW_ROOTS_JS)
    roots = []
    for prop_handle in handle.get_properties().values():
        element = prop_handle.as_element()
        if element:
            roots.append(element)
    return roots

def _search_shadow_root_elements(
    queryable: Page | Frame | ElementHandle, selector: str, timeout_ms: int = 1000
) -> list[ElementHandle]:
    """Find elements by ``selector`` inside any shadow root under ``queryable``.

    Falls back to a direct ``query_selector_all`` on ``queryable`` itself if
    nothing is found in any shadow root.
    """
    elements = []
    for shadow_root in _get_shadow_roots(queryable):
        try:
            element_handle = shadow_root.wait_for_selector(selector, timeout=timeout_ms)
        except TimeoutError:
            continue
        if element_handle:
            elements.append(element_handle)
    if not elements:
        try:
            elements = queryable.query_selector_all(selector)
        except Error:
            pass
    return elements

def _find_cf_iframes(page: Page) -> list[Frame]:
    """Resolve the Cloudflare challenge iframe(s), shadow-DOM-aware.

    Locates the ``<iframe>`` element itself (inside a shadow root, once the
    bundled addon has forced it open) and resolves its ``content_frame()``
    directly, instead of relying on ``page.frames`` — which does not
    reliably surface this specific iframe on Camoufox/Firefox. Falls back to
    scanning ``page.frames`` by URL if the shadow-DOM search finds nothing.
    """
    matched = []
    for iframe_element in _search_shadow_root_elements(page, "iframe"):
        src = iframe_element.get_attribute("src") or ""
        if _CF_IFRAME_SRC_FILTER not in src:
            continue
        frame = iframe_element.content_frame()
        if frame and not frame.is_detached():
            matched.append(frame)
    if not matched:
        for frame in page.frames:
            if _CF_IFRAME_SRC_FILTER in frame.url and not frame.is_detached():
                matched.append(frame)
    return matched

def _find_ready_checkbox(iframes: list[Frame]) -> ElementHandle | None:
    """Return the first visible Turnstile checkbox across ``iframes``, if any."""
    for iframe in iframes:
        if iframe.is_detached():
            continue
        for checkbox in _search_shadow_root_elements(iframe, _VERIFY_INPUT_SELECTOR):
            if checkbox.is_visible():
                return checkbox
    return None

def _wait_for_challenge_or_checkbox(page: Page, timeout_ms: int) -> ElementHandle | None:
    """Poll until the challenge auto-passes or the checkbox becomes clickable.

    Whichever of the two happens first short-circuits the wait, instead of
    always blocking for the full ``timeout_ms`` on the autopass check alone.

    Returns:
        ``None`` if the challenge auto-passed (or on timeout with no
        checkbox found — callers must re-check pass state themselves), or
        the checkbox's :class:`ElementHandle` once it's ready to click.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        if _challenge_passed(page):
            return None
        checkbox = _find_ready_checkbox(_find_cf_iframes(page))
        if checkbox is not None:
            return checkbox
        if time.monotonic() >= deadline:
            return None
        time.sleep(_POLL_INTERVAL_S)

def _click_checkbox(checkbox: ElementHandle) -> bool:
    """Click ``checkbox`` with a few retries. Returns whether a click landed."""
    for _ in range(_CHECKBOX_CLICK_ATTEMPTS):
        try:
            checkbox.click()
            return True
        except Error:
            continue
    return False

def get_clearance(url: str, timeout_ms: int, headless: bool) -> dict:
    """Navigate to ``url`` and return its Cloudflare ``cf_clearance`` cookie.

    If the Cloudflare Turnstile challenge isn't passed automatically, this
    locates the checkbox and clicks it directly. Two separate obstacles
    stand between a plain Playwright click and Cloudflare's real widget:

    1. The checkbox's iframe isn't reliably surfaced through Playwright's
       own frame tracking (``page.frames``) on Camoufox/Firefox — worked
       around by walking the shadow DOM to find the ``<iframe>`` element
       itself and resolving its ``content_frame()`` directly (see
       ``_find_cf_iframes``).
    2. The widget's wrapper attaches a *closed* shadow root, which hides it
       from that walk too — worked around by the bundled ``addon/``, loaded
       into Camoufox below, which forces every shadow root open before any
       page script runs (see ``_get_shadow_roots``).

    If the automated click still doesn't clear the challenge (or the
    checkbox can't be found/clicked at all), this falls back to waiting for
    a human to solve it by hand in the visible browser window, so
    ``headless=False`` remains the reliable mode for a challenge that
    doesn't auto-pass.

    Args:
        url: The page to open, expected to be protected by Cloudflare.
        timeout_ms: How long to wait, in milliseconds, at each step that
            depends on Cloudflare/the browser (challenge detection, widget
            attachment, manual-solve wait).
        headless: Whether to run the browser headless.

    Returns:
        A dict with the ``cf_clearance`` cookie value and the ``user_agent``
        that solved the challenge — both must be replayed together, since
        Cloudflare binds the cookie to that user agent.

    Raises:
        NavigationError: If navigating to ``url`` fails.
        BrowserTimeoutError: If neither the challenge auto-passes nor the
            checkbox widget ever appears.
        ClearanceNotFoundError: If the challenge still hasn't passed after
            the manual-solve wait, or if ``cf_clearance`` is missing.
        CloudflareBypasserError: For any other unexpected failure.
    """
    try:
        with Camoufox(
            headless=headless,
            i_know_what_im_doing=True,
            config={"forceScopeAccess": True},
            disable_coop=True,
            main_world_eval=True,
            addons=[_ADDON_PATH],
        ) as browser:
            page = browser.new_page(viewport={"width": 1280, "height": 720})

            try:
                page.goto(url)
            except Error as e:
                raise NavigationError(e) from e

            checkbox = _wait_for_challenge_or_checkbox(page, timeout_ms)

            if checkbox is None and _challenge_passed(page):
                return _get_cookie(page)

            if checkbox is None:
                raise BrowserTimeoutError(
                    "Neither challenge auto-pass nor the checkbox widget "
                    "appeared within the timeout."
                )

            # Attempt the automated click regardless of outcome, then fall
            # through to the same wait used for a human click — a failed or
            # rejected click just means the timeout window is spent waiting
            # for manual intervention instead of an instant pass.
            _click_checkbox(checkbox)

            if _successful_challenge(page, timeout_ms):
                return _get_cookie(page)
            raise ClearanceNotFoundError()

    except CloudflareBypasserError:
        raise
    except Exception as e:
        raise CloudflareBypasserError(e) from e

if __name__ == "__main__":
    token = get_clearance("https://2captcha.com/demo/cloudflare-turnstile-challenge", 10000, False)
    print(token)
