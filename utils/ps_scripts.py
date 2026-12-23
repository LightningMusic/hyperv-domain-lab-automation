"""
utils/ps_scripts.py - load the PowerShell scripts that live in scripts/.

PowerShell used to be Python strings (f-strings full of `{{` escapes).  It now lives in real
`.ps1` files, so it has syntax highlighting, can be parsed and linted on its own, and is
reviewed as PowerShell.

Conventions
  scripts/host/    run on the Hyper-V host (create VMs, read host facts ...)
  scripts/guest/   run INSIDE a lab VM through PowerShell Direct and change things
  scripts/probes/  run inside a lab VM by `verify`; strictly READ-ONLY (a test enforces it)

  * `__TOKEN__` (upper case) is a placeholder.  render() requires every placeholder in the
    script to be given a value and every value given to match a placeholder, so a typo
    fails loudly and immediately instead of reaching a VM.  Values are inserted verbatim:
    pass PowerShell literals (see utils.powershell_runner.ps_quote / ps_array) for strings.
  * A line `#include guest/_name` is replaced by that fragment's text (fragments may not
    contain placeholders themselves).  It is an ordinary comment to PowerShell.
"""
from __future__ import annotations

import re
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"

_TOKEN = re.compile(r"__[A-Z][A-Z0-9_]*__")
_INCLUDE = re.compile(r"^[ \t]*#include[ \t]+(\S+)[ \t]*$", re.MULTILINE)


class ScriptError(RuntimeError):
    """A script is missing, or its placeholders and the supplied values do not match."""


def path_of(name: str) -> Path:
    return SCRIPTS_DIR / f"{name}.ps1"


def _read(name: str) -> str:
    p = path_of(name)
    if not p.is_file():
        raise ScriptError(f"PowerShell script not found: {p}")
    return p.read_text(encoding="utf-8")


def _strip_leading_comments(text: str) -> str:
    lines = text.splitlines()
    while lines and (lines[0].lstrip().startswith("#") or not lines[0].strip()):
        lines.pop(0)
    return "\n".join(lines)


def load(name: str) -> str:
    """
    The script's code: `#include` fragments expanded, the leading documentation header removed
    (it is for readers of the .ps1 file; it need not travel to a VM or fill the logs).
    Placeholders are untouched.
    """
    def expand(match):
        fragment = _strip_leading_comments(_read(match.group(1)))   # the fragment's own header stays out of the script
        if _TOKEN.search(fragment):
            raise ScriptError(f"fragment {match.group(1)} contains a placeholder; fragments must be static")
        return fragment
    return _strip_leading_comments(_INCLUDE.sub(expand, _read(name))) + "\n"


def placeholders(name: str) -> set:
    return set(_TOKEN.findall(load(name)))


def render(name: str, /, **values) -> str:
    """
    Load `name` and substitute its placeholders: render('guest/dc_network', ip='192.168.4.3', ...).
    `name` is positional-only so a placeholder may itself be called NAME.
    """
    text = load(name)
    wanted = set(_TOKEN.findall(text))
    given = {f"__{k.upper()}__": str(v) for k, v in values.items()}
    missing, extra = wanted - set(given), set(given) - wanted
    if missing or extra:
        raise ScriptError(f"{name}: placeholders missing a value {sorted(missing)}; values with no placeholder {sorted(extra)}")
    return _TOKEN.sub(lambda mo: given[mo.group(0)], text)


def all_scripts() -> list:
    """Every script name under scripts/ (e.g. 'guest/router_nat'), fragments included."""
    return sorted(p.relative_to(SCRIPTS_DIR).with_suffix("").as_posix() for p in SCRIPTS_DIR.rglob("*.ps1"))
