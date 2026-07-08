"""Session-token login helper for ICICI Breeze.

Breeze session tokens are short-lived (they expire daily). To get one:

  1. Run this script. It prints a login URL built from your BREEZE_API_KEY.
  2. Open that URL in a browser and log in with your ICICI Direct credentials.
  3. After login you are redirected. The redirect URL contains the session
     token as the `apisession` query parameter, e.g.:
         https://<your-redirect>/?apisession=12345678
     (depending on your app's configured redirect, the token may also be
     shown on the page itself).
  4. Copy that value into BREEZE_SESSION_TOKEN in your .env file.

This script does NOT capture the token automatically -- the redirect goes to
whatever URL is registered for your API app, not back here, so you paste it in
yourself. The API key is read from .env; nothing is hardcoded.
"""

from __future__ import annotations

from urllib.parse import quote_plus

from credentials import get_api_key

LOGIN_BASE = "https://api.icicidirect.com/apiuser/login"


def build_login_url(api_key: str) -> str:
    return f"{LOGIN_BASE}?api_key={quote_plus(api_key)}"


def main() -> None:
    api_key = get_api_key()
    url = build_login_url(api_key)

    print()
    print("=" * 70)
    print("ICICI Breeze -- session token login")
    print("=" * 70)
    print()
    print("1. Open this URL in your browser and log in:")
    print()
    print(f"   {url}")
    print()
    print("2. After logging in you'll be redirected. Copy the value of the")
    print("   `apisession` query parameter from the redirect URL -- that is")
    print("   your session token.")
    print()
    print("3. Paste it into .env as:")
    print()
    print("   BREEZE_SESSION_TOKEN=<the apisession value>")
    print()
    print("Session tokens are short-lived -- re-run this whenever API calls")
    print("start failing with an authentication error.")
    print("=" * 70)


if __name__ == "__main__":
    main()
