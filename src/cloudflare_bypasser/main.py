"""Core Cloudflare Turnstile bypass logic."""

import time
from pathlib import Path

from camoufox.sync_api import Camoufox
from playwright.sync_api import ElementHandle, Error, Frame, Page, TimeoutError

from .exceptions import (
    BrowserTimeoutError,
    ChallengeLoopError,
    ClearanceNotFoundError,
    CloudflareBypasserError,
    NavigationError,
)

_VERIFY_INPUT_SELECTOR = 'input[type="checkbox"]'
_CF_IFRAME_SRC_FILTER = "challenges.cloudflare.com/cdn-cgi/challenge-platform/"
_POLL_INTERVAL_S = 0.25
_CHECKBOX_CLICK_ATTEMPTS = 3
_CHALLENGE_LOOP_ATTEMPTS = 4
_CHALLENGE_LOOP_RECHECK_DELAY_S = 2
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
    """Read every cookie for the target site plus the matching user agent.

    ``cf_clearance`` alone proves the Turnstile challenge passed, but many
    sites also gate on their own application-level cookies (session,
    CSRF/XSRF tokens, custom anti-bot signals) set alongside it -- callers
    that replay only ``cf_clearance`` can still get rejected by the origin
    even though Cloudflare itself would let them through. Returning the full
    cookie jar for the page's URL is the only way to hand callers everything
    they might need, without hard-coding assumptions about any one site.

    Cookies are scoped to ``page.url`` (not the whole browser context):
    the Turnstile widget's cross-origin iframe sets its own ``cf_clearance``
    for its own domain, which is a different, unrelated cookie from the one
    the target site itself needs -- reading the whole context risks
    returning that one instead.

    Args:
        page: The Playwright page to read cookies/user agent from.

    Returns:
        A dict with the ``cf_clearance`` cookie value, the full ``cookies``
        jar (name -> value, scoped to the target URL) and the ``user_agent``
        that solved the challenge.

    Raises:
        ClearanceNotFoundError: If no ``cf_clearance`` cookie is present.
    """
    cookies = {c["name"]: c["value"] for c in page.context.cookies(page.url)}

    if "cf_clearance" not in cookies:
        raise ClearanceNotFoundError("cf_clearance cookie not found.")

    user_agent = page.evaluate("() => navigator.userAgent")

    return {
        "cf_clearance": cookies["cf_clearance"],
        "cookies": cookies,
        "user_agent": user_agent,
    }

def _has_clearance_cookie(page: Page) -> bool:
    """Check for the cf_clearance cookie -- the actual proof the challenge passed.

    Some sites keep the Cloudflare attribution widget/link on the page even
    after clearance is granted, so that link's presence/absence is not a
    reliable pass/fail signal on its own. The cookie is the one thing every
    caller of this library actually needs, so it is also the ground truth
    for whether the challenge passed. Scoped to ``page.url`` -- see
    ``_get_cookie`` for why the whole context isn't used.
    """
    return any(c["name"] == "cf_clearance" for c in page.context.cookies(page.url))

def _successful_challenge(page: Page, timeout_ms: int) -> bool:
    """Poll for the cf_clearance cookie to appear after a checkbox click.

    Args:
        page: The Playwright page currently displaying (or having passed)
            the challenge.
        timeout_ms: How long to wait, in milliseconds, for the cookie to
            appear.

    Returns:
        ``True`` if the cookie appeared within ``timeout_ms``, ``False`` if
        it timed out.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        if _has_clearance_cookie(page):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_INTERVAL_S)

def _challenge_passed(page: Page) -> bool:
    """One-shot, non-blocking check of whether the challenge already passed."""
    return _has_clearance_cookie(page)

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
    doesn't auto-pass. A cf_clearance cookie appearing is itself not
    conclusive: some sites re-issue the checkbox shortly after, silently
    invalidating that cookie. This retries the click up to
    ``_CHALLENGE_LOOP_ATTEMPTS`` times, and raises ``ChallengeLoopError``
    if the checkbox keeps coming back instead of actually clearing.

    Args:
        url: The page to open, expected to be protected by Cloudflare.
        timeout_ms: How long to wait, in milliseconds, at each step that
            depends on Cloudflare/the browser (challenge detection, widget
            attachment, manual-solve wait).
        headless: Whether to run the browser headless.

    Returns:
        A dict with the ``cf_clearance`` cookie value, the full ``cookies``
        jar for the target site, and the ``user_agent`` that solved the
        challenge. Replay ``cookies`` and ``user_agent`` together on every
        subsequent request: Cloudflare binds ``cf_clearance`` to that user
        agent, and some sites also gate on their own session/CSRF cookies
        set alongside it -- ``cf_clearance`` on its own is not always
        enough.

    Raises:
        NavigationError: If navigating to ``url`` fails.
        BrowserTimeoutError: If neither the challenge auto-passes nor the
            checkbox widget ever appears.
        ClearanceNotFoundError: If the challenge still hasn't passed after
            the manual-solve wait, or if ``cf_clearance`` is missing.
        ChallengeLoopError: If the checkbox keeps reappearing after
            ``_CHALLENGE_LOOP_ATTEMPTS`` clicks instead of actually
            clearing.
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

            for _ in range(_CHALLENGE_LOOP_ATTEMPTS):
                # Attempt the automated click regardless of outcome, then
                # fall through to the same wait used for a human click — a
                # failed or rejected click just means the timeout window is
                # spent waiting for manual intervention instead of an
                # instant pass.
                _click_checkbox(checkbox)

                if not _successful_challenge(page, timeout_ms):
                    raise ClearanceNotFoundError()

                # A cf_clearance cookie appearing doesn't always mean the
                # challenge actually cleared -- some sites re-issue the
                # widget shortly after, invalidating that cookie. Give it a
                # moment, then check whether the checkbox is back.
                time.sleep(_CHALLENGE_LOOP_RECHECK_DELAY_S)
                checkbox = _find_ready_checkbox(_find_cf_iframes(page))
                if checkbox is None:
                    return _get_cookie(page)

            raise ChallengeLoopError(
                f"Checkbox kept reappearing after {_CHALLENGE_LOOP_ATTEMPTS} clicks."
            )

    except CloudflareBypasserError:
        raise
    except Exception as e:
        raise CloudflareBypasserError(e) from e

if __name__ == "__main__":
    token = get_clearance("https://allcarmanuals.com/makesmodels.html", 10000, False)
    print(token)
