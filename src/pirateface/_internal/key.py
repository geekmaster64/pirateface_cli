"""The saved account key: PIRATEFACE_KEY or the saved key file. Read-only, never prompts.

Shared by the seeding side (which prompts for the key) and the API side (which reads it to
authenticate). Lives below both to keep neither importing the other."""

import os
from pathlib import Path

CONFIG = os.environ.get("APPDATA") if os.name == "nt" else os.environ.get("XDG_CONFIG_HOME")
KEY_FILE = Path(CONFIG or Path.home() / ".config") / "pirateface" / "key"


def env_key():
    """The stripped PIRATEFACE_KEY environment variable, or None when unset or blank."""
    return (os.environ.get("PIRATEFACE_KEY") or "").strip() or None


def read_key():
    """The saved account key, or None. Never prompts."""
    if env := env_key():
        return env
    try:
        key = KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""
    except (OSError, UnicodeDecodeError):
        return None
    return key or None
