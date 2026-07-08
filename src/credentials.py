"""Shared credential loading for the Breeze data scripts.

All credentials live in .env and are read via python-dotenv. Nothing here is
ever hardcoded -- if a value is missing the caller gets a clear error.

NOTE: this module is intentionally NOT named `config.py`. The breeze_connect
library does a bare `import config` internally, so a top-level config.py in
this folder would shadow it and break the library.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root (parent of src/) once on import, so it
# resolves no matter what directory the script is run from.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_PROJECT_ROOT / ".env")


@dataclass(frozen=True)
class Credentials:
    api_key: str
    secret_key: str
    session_token: str


def get_api_key() -> str:
    """Return the Breeze API key (the only thing login.py needs)."""
    api_key = os.getenv("BREEZE_API_KEY", "").strip()
    if not api_key:
        raise SystemExit(
            "BREEZE_API_KEY is not set. Edit .env and add your API key."
        )
    return api_key


def get_credentials() -> Credentials:
    """Return all three credentials, failing loudly if any are missing."""
    api_key = os.getenv("BREEZE_API_KEY", "").strip()
    secret_key = os.getenv("BREEZE_SECRET_KEY", "").strip()
    session_token = os.getenv("BREEZE_SESSION_TOKEN", "").strip()

    missing = [
        name
        for name, value in (
            ("BREEZE_API_KEY", api_key),
            ("BREEZE_SECRET_KEY", secret_key),
            ("BREEZE_SESSION_TOKEN", session_token),
        )
        if not value
    ]
    if missing:
        raise SystemExit(
            "Missing credentials in .env: "
            + ", ".join(missing)
            + "\nRun `python login.py` to get a fresh session token if needed."
        )

    return Credentials(
        api_key=api_key, secret_key=secret_key, session_token=session_token
    )
