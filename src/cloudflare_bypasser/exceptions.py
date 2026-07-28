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