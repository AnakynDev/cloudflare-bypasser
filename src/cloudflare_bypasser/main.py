"""Core Cloudflare Turnstile bypass logic."""

import time
from pathlib import Path

from camoufox.geolocation import get_geolocation
from camoufox.ip import public_ip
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

# A browser queried immediately after launch reports several subsystems as
# not-yet-initialized (negative Resource Timing values, WebRTC codec lists
# missing H.264 pending the GMP/OpenH264 module) -- signals a real, long-lived
# browser never shows. Settling on a blank page before the real navigation
# lets those subsystems finish warming up first.
_WARMUP_SETTLE_S = 2.5

# Firefox loads its H.264 decoder (OpenH264) as a separate GMP plugin instead
# of bundling it, so WebRTC's codec list omits H.264 until it's fetched and
# registered -- these prefs make sure that happens.
_FIREFOX_USER_PREFS = {
    "media.gmp-gmpopenh264.enabled": True,
    "media.gmp-manager.updateEnabled": True,
}


def _locale_with_english_fallback() -> list[str] | None:
    """Real Firefox installs list an en-US/en fallback after the primary
    locale (e.g. ``[pt-BR, pt, en-US, en]``); ``geoip=True`` alone only sets
    the primary locale, leaving that fallback missing. Reuses Camoufox's own
    IP-based locale detection (same result ``geoip=True`` would derive) so
    the fallback list still adapts to wherever the process actually runs,
    instead of hardcoding a region. Returns None if geoip lookup fails for
    any reason (offline, IP API down, geoip extra not installed) -- callers
    fall back to plain geoip=True with no fallback list in that case.
    """
    try:
        primary = get_geolocation(public_ip()).locale
    except Exception:
        return None
    return [primary.as_string, primary.language, "en-US", "en"]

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

def get_clearance(url: str, timeout_ms: int, headless: bool, profile_dir: str | None = None) -> dict:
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

    Beyond the widget itself, a handful of fingerprint signals only look
    right once the browser has done a real navigation: on a cold process,
    Resource Timing reports impossible negative values (e.g. ``fetchStart``
    below zero) and WebRTC's codec list is missing H.264 until the GMP
    plugin loads. Waiting longer on a blank page doesn't help — only an
    actual HTTP navigation settles those subsystems — so this hits ``url``
    once as a throwaway warm-up, waits, then reloads before searching for
    the checkbox; the reload is what the challenge (and anything else
    inspecting the page) actually sees. ``geoip=True`` also derives
    locale/timezone from the real egress IP instead of leaving Camoufox to
    pick a random one, so they don't disagree with where the request is
    actually coming from. That alone only sets the primary locale though —
    a real Firefox install's ``navigator.languages`` also lists an en-US/en
    fallback after it, so the same IP lookup is reused to build that full
    list (see ``_locale_with_english_fallback``) rather than leaving it
    short.

    Args:
        url: The page to open, expected to be protected by Cloudflare.
        timeout_ms: How long to wait, in milliseconds, at each step that
            depends on Cloudflare/the browser (challenge detection, widget
            attachment, manual-solve wait).
        headless: Whether to run the browser headless.
        profile_dir: Optional path to a persistent Firefox profile directory,
            reused across calls instead of a fresh throwaway profile every
            time. Off by default (``None``) — matches prior behavior exactly.
            Two fingerprint signals only look real with this set, and both
            also require a one-time manual change to the installed browser
            bundle's locked policies (see ``docs/browser-policies.md``):
            a fresh profile always reports a WebGPU adapter of ``null``
            (needs ``HardwareAcceleration`` unlocked), and WebRTC's codec
            list always omits H.264 (needs ``DisableSystemAddonUpdate``
            unlocked, so the GMP OpenH264 plugin can actually download —
            it's fetched once and reused, not re-downloaded per launch).
            Passing a directory here also turns on ``dom.webgpu.enabled``
            and resets the GMP manager's last-check timestamps to force an
            immediate download attempt instead of waiting on Firefox's own
            schedule — neither has any effect without both a persistent
            profile and the matching policy unlocked. Also deletes any
            existing ``xulstore.json`` in this directory before launch:
            Firefox otherwise restores the exact chrome window size/position
            from the profile's last session, which would make every call
            using this profile report identical window geometry — a stable
            cross-session correlator.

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
    firefox_user_prefs = dict(_FIREFOX_USER_PREFS)
    launch_kwargs = dict(
        headless=headless,
        i_know_what_im_doing=True,
        config={"forceScopeAccess": True},
        disable_coop=True,
        main_world_eval=True,
        addons=[_ADDON_PATH],
        geoip=True,
    )
    # geoip=True alone only sets the primary locale, missing the en-US/en
    # fallback real installs have. Only matters with locale_list resolved.
    locale_list = _locale_with_english_fallback()
    if locale_list:
        launch_kwargs["locale"] = locale_list

    if profile_dir:
        firefox_user_prefs["dom.webgpu.enabled"] = True
        # Firefox only checks for GMP plugin updates (OpenH264, Widevine) on
        # its own schedule; resetting these to 0 makes it think it has never
        # checked, so the download starts on this launch instead of waiting.
        # Only worth doing with a persistent profile -- otherwise the plugin
        # has nowhere to survive to and every launch pays the download again.
        firefox_user_prefs["media.gmp-manager.lastCheck"] = 0
        firefox_user_prefs["media.gmp-manager.lastEmptyCheck"] = 0
        launch_kwargs["persistent_context"] = True
        launch_kwargs["user_data_dir"] = profile_dir

        # Firefox persists the chrome window's last size/position for this
        # profile in xulstore.json and restores it on every future launch,
        # overriding Camoufox's per-launch randomized window fingerprint --
        # every session of this profile would otherwise report the exact
        # same geometry, a stable cross-session correlator. Deleting it
        # forces a fresh (still profile-persistent otherwise) random size
        # each call; harmless if it doesn't exist yet (first launch).
        try:
            (Path(profile_dir) / "xulstore.json").unlink(missing_ok=True)
        except OSError:
            pass
    launch_kwargs["firefox_user_prefs"] = firefox_user_prefs

    try:
        with Camoufox(**launch_kwargs) as browser:
            # No explicit viewport: Camoufox defaults new_page() to no_viewport=True
            # so the window's reported inner/outer dimensions stay internally
            # consistent with the generated fingerprint. Passing viewport= here
            # overrides that and produces an impossible inner/outer gap.
            #
            # With profile_dir set, Camoufox() returns a persistent BrowserContext
            # instead of a Browser -- it may already own a page (the profile's
            # last session), so reuse that instead of always opening a new one.
            page = browser.pages[0] if profile_dir and browser.pages else browser.new_page()

            try:
                # A real HTTP navigation, not just elapsed time, is what
                # settles the network/GMP/timing subsystems -- about:blank
                # doesn't touch them. So the first hit to url is throwaway
                # warm-up; the reload is the one Cloudflare actually sees,
                # by which point those subsystems report real values instead
                # of cold-start placeholders (e.g. a negative fetchStart).
                page.goto(url)
                time.sleep(_WARMUP_SETTLE_S)
                page.reload()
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
