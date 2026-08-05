"""Exception hierarchy for cloudflare_bypasser."""


class CloudflareBypasserError(Exception):
    """Base exception for the library."""

class BrowserError(CloudflareBypasserError):
    """Base exception for browser-level failures (navigation, interaction)."""

class NavigationError(BrowserError):
    """Navigation to the target page failed."""

class BrowserInteractionError(BrowserError):
    """Interacting with the page (mouse movement, locators) failed."""

class BrowserTimeoutError(CloudflareBypasserError):
    """Timed out waiting for Cloudflare clearance."""

class ClearanceNotFoundError(CloudflareBypasserError):
    """The cf_clearance cookie was not found after a successful challenge."""

class ChallengeLoopError(CloudflareBypasserError):
    """The checkbox kept reappearing after repeated clicks instead of clearing.

    A cf_clearance cookie can appear after a click and still not mean the
    challenge is actually resolved -- some sites re-issue the widget shortly
    after, invalidating that cookie. Raised once retries are exhausted so
    callers don't walk away with a clearance that looks valid but isn't.
    """