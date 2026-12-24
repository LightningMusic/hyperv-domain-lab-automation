"""
utils/powershell_runner.py
Runs PowerShell commands and scripts from Python.
Always uses absolute paths so CWD doesn't matter.
"""
import subprocess
import ctypes
import json
import re
import sys
import os
from pathlib import Path
from datetime import datetime

# Resolve project root from this file's location
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_LOG_DIR  = _PROJECT_ROOT / "logs"
_LOG_FILE = _LOG_DIR / "deployment.log"


_SECRET_PATTERNS = (
    re.compile(r'(ConvertTo-SecureString\s+")[^"]*(")', re.IGNORECASE),
    re.compile(r"(ConvertTo-SecureString\s+')[^']*(')", re.IGNORECASE),
    re.compile(r"(<Value>)[^<]*(</Value>)", re.IGNORECASE),
)


# Literal secret values known to this process (generated or configured lab passwords).
# Anything printed, logged or put in an error has every occurrence masked, in addition
# to the pattern-based masking above, so a password cannot leak through some other string.
_KNOWN_SECRETS: set = set()
_MIN_SECRET_LEN = 6          # shorter values would mask ordinary text


def register_secret(value) -> None:
    if value and len(str(value)) >= _MIN_SECRET_LEN:
        _KNOWN_SECRETS.add(str(value))


def redact(text):
    """Mask passwords before anything is printed, logged or put in an error."""
    if not text:
        return text
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1********\2", text)
    # longest first, so a secret that contains a shorter one is masked whole
    for secret in sorted(_KNOWN_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "********")
    return text


def child_env() -> dict:
    """
    Environment for the powershell.exe (Windows PowerShell 5.1) child.

    When this tool is launched from PowerShell 7 (e.g. the VS Code terminal) the
    inherited PSModulePath lists PowerShell 7's module folders first; 5.1 then
    tries to load pwsh-7-only builds of core modules and fails with
    "ConvertTo-SecureString ... module could not be loaded".  Dropping the
    variable lets 5.1 compute its own default.
    """
    return {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}


class PowerShellRunner:
    def __init__(self, verbose=True, log_file=None, timeout=600):
        self.verbose  = verbose
        self.timeout  = timeout
        self.log_file = str(log_file) if log_file else None

    def log(self, message):
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] {message}"
        if self.verbose:
            print(line)
        if self.log_file:
            try:
                os.makedirs(os.path.dirname(self.log_file), exist_ok=True)
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    @staticmethod
    def ensure_admin():
        if sys.platform != "win32":
            return  # skip on non-Windows (dev/test)
        if not ctypes.windll.shell32.IsUserAnAdmin():
            print("ERROR: Must be run as Administrator.")
            sys.exit(1)

    def run(self, command, return_output=False, ignore_stderr=False, timeout=None, quiet=False):
        """quiet=True: do not write the command's stdout to the log or console."""
        timeout = timeout or self.timeout
        self.log(f"PS> {redact(command)[:300].strip()}")
        wrapped_command = (
            "$ErrorActionPreference = 'Stop'; "
            "$ProgressPreference = 'SilentlyContinue'; "
            + command
        )
        full_cmd = [
            "powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Command", wrapped_command
        ]
        try:
            result = subprocess.run(
                full_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=child_env(),
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"PowerShell timed out after {timeout}s:\n{redact(command)[:200]}")

        stdout = result.stdout.strip()
        stderr = result.stderr.strip()

        if stdout and not quiet:
            self.log(f"OUT: {redact(stdout)}")
        if stderr:
            self.log(f"ERR: {redact(stderr)}")

        if result.returncode != 0 and not ignore_stderr:
            raise RuntimeError(
                f"PowerShell failed (exit {result.returncode}).\n"
                f"CMD: {redact(command)[:300]}\nERR: {redact(stderr)}"
            )

        return stdout if return_output else None

    def run_script(self, script_path):
        p = Path(script_path).resolve()
        if not p.exists():
            raise FileNotFoundError(f"Script not found: {p}")
        # Use & with full absolute path; no CWD dependency
        return self.run(f"& '{p}'", return_output=True)


_runner = PowerShellRunner(verbose=True, log_file=_LOG_FILE)


def run_ps(command, return_output=False, ignore_stderr=False, timeout=None, quiet=False):
    """quiet=True keeps the command's stdout out of the console and the log."""
    return _runner.run(command, return_output=return_output,
                       ignore_stderr=ignore_stderr, timeout=timeout, quiet=quiet)


def ps_quote(value) -> str:
    """A PowerShell single-quoted string literal for `value` (embedded quotes doubled)."""
    return "'" + str(value).replace("'", "''") + "'"


def ps_array(values) -> str:
    """A PowerShell array literal of single-quoted strings: @('a','b')."""
    return "@(" + ",".join(ps_quote(v) for v in values) + ")"


def _unwrap_arrays(data):
    """
    Windows PowerShell 5.1 writes an array held in a calculated property (Select-Object @{N=..;E={@(...)}})
    as {"value": [...], "Count": n} instead of [...].  Found live: `destroy` crashed on a VM with three disks.
    Turn that shape back into the plain list, at any depth.
    """
    if isinstance(data, dict):
        if set(data) == {"value", "Count"} and isinstance(data["value"], list):
            return [_unwrap_arrays(v) for v in data["value"]]
        return {k: _unwrap_arrays(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_unwrap_arrays(v) for v in data]
    return data


def run_ps_json(command, timeout=None):
    """
    Run a PowerShell snippet whose last pipeline emits objects, and return them
    parsed from JSON (None for no output, a list if several objects).
    The snippet must NOT call ConvertTo-Json itself.
    """
    out = _runner.run(
        f"$__r = & {{ {command} }}; if ($null -ne $__r) {{ ConvertTo-Json -InputObject @($__r) -Compress -Depth 4 }}",
        return_output=True, timeout=timeout, quiet=True,
    )
    if not out:
        return None
    data = _unwrap_arrays(json.loads(out))
    return data[0] if isinstance(data, list) and len(data) == 1 else data


def run_ps_script(path):
    return _runner.run_script(path)


def require_admin():
    PowerShellRunner.ensure_admin()
