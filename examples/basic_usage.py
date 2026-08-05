"""Basic usage example for cloudflare_bypasser."""

from cloudflare_bypasser import CloudflareBypasserError, get_clearance

URL = "https://2captcha.com/demo/cloudflare-turnstile-challenge"


def main() -> None:
    try:
        clearance = get_clearance(URL, timeout_ms=15000, headless=False)
    except CloudflareBypasserError as e:
        print(f"Failed to bypass Cloudflare: {e}")
    else:
        print(f"cf_clearance: {clearance['cf_clearance']}")
        print(f"cookies: {clearance['cookies']}")
        print(f"user_agent: {clearance['user_agent']}")


if __name__ == "__main__":
    main()
