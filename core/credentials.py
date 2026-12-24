"""
core/credentials.py - per-build lab credentials.

Nothing secret lives in the config or in git.  The first `build` generates strong random
passwords (administrator, Directory Services restore mode, and one per lab user) and keeps
them in `.secrets/<lab_id>.json`, which is gitignored and restricted to the current Windows
user.  Later commands (resume, verify, destroy ...) only READ that file, so a resumed build
always uses the same passwords the machines were installed with; only `build` ever creates
them, so importing a module or running a test can never invent credentials.

A literal password in the config still works (a class may want fixed student accounts) but
is flagged by preflight, because that file is public once committed.  Writing "@generate" -
or leaving the field out - selects generated passwords.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import config_loader as cl
from utils.logger import get_logger
from utils.powershell_runner import register_secret

log = get_logger("credentials")

GENERATE = "@generate"

# Characters people can read and type (no 0/O/1/l/I), and none that PowerShell, XML, cmd or a
# shell treats specially (no quotes, $, backtick, &, <, >, |, ;, \, braces, parentheses, commas).
_LOWER = "abcdefghijkmnopqrstuvwxyz"
_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_DIGIT = "23456789"
_SYMBOL = "!#%*+-=?@_"
ALPHABET = _LOWER + _UPPER + _DIGIT + _SYMBOL
MIN_LENGTH = 12


class CredentialsError(RuntimeError):
    """Lab credentials are missing or unusable."""


# ── Generation ───────────────────────────────────────────────────────────────

def generate_password(length: int = 20) -> str:
    """A random password with at least two characters from each class (satisfies AD complexity)."""
    if length < MIN_LENGTH:
        raise ValueError(f"refusing to generate a password shorter than {MIN_LENGTH} characters")
    chars = [secrets.choice(pool) for pool in (_LOWER, _LOWER, _UPPER, _UPPER, _DIGIT, _DIGIT, _SYMBOL, _SYMBOL)]
    chars += [secrets.choice(ALPHABET) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


# ── Storage ──────────────────────────────────────────────────────────────────

def store_path() -> Path:
    """`.secrets/<lab_id>.json`, always inside the project folder."""
    directory = cl._abs(cl.get_paths().get("secrets_dir", ".secrets"))
    return Path(directory) / f"{cl.get_lab_id()}.json"


def exists() -> bool:
    return store_path().is_file()


def _read() -> dict:
    p = store_path()
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise CredentialsError(f"Cannot read {p}: {e}") from e


def _restrict_to_current_user(path: Path) -> None:
    """Best effort: drop inherited permissions so only the current user can read the secrets."""
    user = os.environ.get("USERNAME")
    if os.name != "nt" or not user:
        return
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F"],
                       capture_output=True, text=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning(f"[CREDENTIALS] Could not restrict permissions on {path}: {e}")


def _write(data: dict) -> None:
    p = store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    _restrict_to_current_user(p.parent)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, p)                                     # atomic: never a half-written secrets file


def _register_all(data: dict) -> None:
    for v in data.get("passwords", {}).values():
        register_secret(v)


def ensure(keys=None) -> dict:
    """
    Create whichever of `keys` is missing (default: every key the config asks to have
    generated) and persist it.  Existing values are never changed.  This is the ONLY function
    that creates credentials, and only `build` calls it.  Returns the stored data.
    """
    keys = list(cl.generated_credential_keys() if keys is None else keys)
    data = _read() or {"lab_id": cl.get_lab_id(),
                       "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "passwords": {}}
    pw = data.setdefault("passwords", {})
    created = [k for k in keys if k not in pw]
    for key in created:
        pw[key] = generate_password()
    if created or (keys and not exists()):
        _write(data)
        log.info(f"[CREDENTIALS] Generated {len(created)} credential(s) in {store_path()}")
    _register_all(data)
    return data


_OVERRIDE: dict = {}


def overridden(key: str) -> str | None:
    """The in-memory override for `key`, if a session_override() block is active."""
    return _OVERRIDE.get(key)


@contextmanager
def session_override(values: dict):
    """
    Use `values` instead of the stored credentials for the duration of the block, in this process
    only.  Nothing is written anywhere.  A golden image is built with a throwaway administrator
    password (every VM made from it gets its own, from the lab's credentials), so building one
    needs neither the lab's passwords nor a lab.
    """
    for value in values.values():
        register_secret(value)
    saved = dict(_OVERRIDE)
    _OVERRIDE.update(values)
    try:
        yield
    finally:
        _OVERRIDE.clear()
        _OVERRIDE.update(saved)


def get(key: str) -> str:
    """One stored password.  Never creates anything."""
    if key in _OVERRIDE:
        return _OVERRIDE[key]
    data = _read()
    value = data.get("passwords", {}).get(key)
    if not value:
        raise CredentialsError(
            f"No generated credential '{key}' ({store_path()}). Run 'python main.py build' to create "
            f"them, or set a literal value for it in the config.")
    register_secret(value)
    return value


def all_credentials() -> dict:
    """{account label: password} for display by `python main.py credentials`."""
    data = _read()
    if not data:
        raise CredentialsError(f"No credentials stored ({store_path()}); nothing has been built yet.")
    _register_all(data)
    return dict(data.get("passwords", {}))


def clear() -> bool:
    """Delete the stored credentials (they are useless once the lab is gone)."""
    p = store_path()
    if p.is_file():
        p.unlink()
        log.info("[CREDENTIALS] Removed stored lab credentials")
        return True
    return False
