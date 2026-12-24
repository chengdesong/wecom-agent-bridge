#!/usr/bin/env python3
"""Pre-commit security guard for wecom-agent-bridge.

Blocks sensitive local files and real secret/token literals in staged git changes.
"""
from __future__ import annotations

from pathlib import PurePosixPath
import re
import subprocess
import sys

SELF_PATH = "scripts/pre_commit_guard.py"

_CREDENTIAL_FILE_RE = re.compile(r".*credential.*\.(?:json|yaml|yml|txt)$", re.IGNORECASE)
_SECRETS_FILE_RE = re.compile(r"^(?:credentials|secrets)\.(?:json|yaml|yml)$", re.IGNORECASE)
_SENSITIVE_EXTS = frozenset({".log", ".pem", ".key", ".p12", ".pfx", ".kdbx", ".pyc", ".pyo", ".pyd"})

_DIRECT_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "WeCom bot ID literal",
        re.compile(r"(?<![A-Za-z0-9_])aib(?!ot_)[A-Za-z0-9_-]{16,}"),
    ),
    (
        "Anthropic API key",
        re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{16,}"),
    ),
    (
        "OpenAI-style API key",
        re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}"),
    ),
    (
        "GitHub classic token",
        re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{30,}"),
    ),
    (
        "GitHub fine-grained token",
        re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"),
    ),
    (
        "Google API key",
        re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{30,}"),
    ),
    (
        "AWS access key ID",
        re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ),
    (
        "Slack bot token",
        re.compile(r"(?<![A-Za-z0-9_-])xoxb-[0-9A-Za-z-]{16,}"),
    ),
    (
        "PEM private key block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
)

_SCODE_RE = re.compile(r"\bscode=([A-Za-z0-9_-]+)")
_EXTRA_IDENTITY_RE = re.compile(r"\bextra_identity_context=([^\s&\"']+)")

_ASSIGNMENT_RE = re.compile(
    r"""(?i)(?:^|[\s,{])['"]?(?:[a-z0-9_.-]*(?:secret|password|api_key|apikey|token))['"]?\s*(?:=|:)\s*(['"])([^'"\n]{8,})\1"""
)

_PLACEHOLDER_MARKERS = (
    "your_",
    "your-",
    "example",
    "placeholder",
    "redacted",
    "changeme",
    "replace_me",
    "replace-me",
    "dummy",
    "sample",
    "fake",
    "mock",
    "test_",
    "test-",
    "xxxx",
    "****",
    "<",
    ">",
    "${",
    "$(",
    "{{",
)


def is_placeholder_value(value: str) -> bool:
    """Return True if value looks like a safe placeholder or template."""
    stripped = value.strip()
    if not stripped:
        return True
    lowered = stripped.lower()
    if lowered in {"true", "false", "null", "none", "ok", "test", "secret", "password", "token"}:
        return True
    if stripped.startswith(("$", "${", "<", "[")) and not stripped.startswith("$2"):
        return True
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return True
    # Repeated single character like "aaaaaaaaaa" or "00000000"
    if len(set(lowered)) <= 2:
        return True
    return False


def is_blocked_path(raw_path: str) -> str | None:
    """Return a block reason if raw_path is a forbidden path, else None."""
    norm = raw_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    path = PurePosixPath(norm)
    parts = path.parts
    name = path.name
    lower_name = name.lower()

    if ".wecom-agent-bridge" in parts:
        return "local bridge home directory (.wecom-agent-bridge/)"

    if "__pycache__" in parts:
        return "Python bytecode cache (__pycache__/)"

    if "logs" in parts[:-1]:
        return "log directory (logs/)"

    if name == ".DS_Store":
        return "macOS metadata file (.DS_Store)"

    if lower_name.startswith(".env") and lower_name != ".env.example":
        return "environment secrets file (.env*)"

    if lower_name == "config.json":
        return "local runtime config (config.json)"

    if lower_name == "state.json":
        return "local runtime state (state.json)"

    if _SECRETS_FILE_RE.match(name) or _CREDENTIAL_FILE_RE.match(name):
        return "credentials or secrets file"

    if path.suffix.lower() in _SENSITIVE_EXTS:
        return f"disallowed file extension ({path.suffix})"

    return None


def scan_added_line(line: str) -> list[str]:
    """Scan a single added diff line and return a list of violation descriptions."""
    violations: list[str] = []

    for label, pattern in _DIRECT_SECRET_PATTERNS:
        if pattern.search(line):
            violations.append(label)

    for match in _SCODE_RE.finditer(line):
        if not is_placeholder_value(match.group(1)):
            violations.append("non-placeholder scode parameter")
            break

    for match in _EXTRA_IDENTITY_RE.finditer(line):
        if not is_placeholder_value(match.group(1)):
            violations.append("non-placeholder extra_identity_context parameter")
            break

    for match in _ASSIGNMENT_RE.finditer(line):
        assigned = match.group(2)
        if not is_placeholder_value(assigned):
            violations.append("non-placeholder secret/password/api_key/token assignment")
            break

    return violations


def _run_git(args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def check_staged() -> list[str]:
    """Check staged files and diff; return list of human-readable errors."""
    errors: list[str] = []

    staged_files_out = _run_git(["diff", "--cached", "--name-only", "--diff-filter=ACMR"])
    staged_files = [line.strip() for line in staged_files_out.splitlines() if line.strip()]

    for file_path in staged_files:
        reason = is_blocked_path(file_path)
        if reason:
            errors.append(f"[BLOCKED FILE] {file_path}: {reason}")

    diff_out = _run_git(["diff", "--cached", "--unified=0", "--no-color"])
    current_file = ""
    for raw_line in diff_out.splitlines():
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[6:].strip()
            continue
        if raw_line.startswith("+++ ") or raw_line.startswith("--- "):
            continue
        if not raw_line.startswith("+"):
            continue
        if current_file == SELF_PATH:
            continue

        added_content = raw_line[1:]
        for violation in scan_added_line(added_content):
            errors.append(f"[SECRET] {current_file}: {violation}")

    return errors


def run_self_test() -> int:
    """Run built-in assertions covering blocked and allowed paths and lines."""
    blocked_paths = [
        ".wecom-agent-bridge/credentials.json",
        ".wecom-agent-bridge/notes.txt",
        "./.wecom-agent-bridge/anything.md",
        "subdir/.wecom-agent-bridge/state.json",
        "my_credentials.json",
        "bot-credential.yaml",
        "credential_backup.txt",
        "secrets.yml",
        "credentials.yaml",
        ".env",
        ".env.local",
        ".env.production",
        "config.json",
        "nested/config.json",
        "state.json",
        "logs/bridge.out",
        "var/logs/app.txt",
        "debug.log",
        "cert.pem",
        "private.key",
        "bundle.p12",
        "store.pfx",
        "vault.kdbx",
        ".DS_Store",
        "src/__pycache__/config.cpython-312.pyc",
        "module.pyc",
        "module.pyo",
        "module.pyd",
    ]
    for path in blocked_paths:
        assert is_blocked_path(path) is not None, f"Expected blocked path: {path}"

    allowed_paths = [
        ".env.example",
        "config.example.json",
        "src/wecom_agent_bridge/config.py",
        "README.md",
        "tests/test_config_and_scrubber.py",
    ]
    for path in allowed_paths:
        assert is_blocked_path(path) is None, f"Expected allowed path: {path}"

    blocked_lines = [
        "bot_id = '" + "aib" + "9xK2mPqR7tVwYz1234" + "'",
        "key = '" + "sk-ant-" + "AbCdEfGh1234567890" + "'",
        "key = '" + "sk-" + "1234567890abcdefghijkl" + "'",
        "tok = '" + "ghp_" + "aBcDeFgHiJkLmNoPqRsTuVwXyZ123456" + "'",
        "tok = '" + "github_pat_" + "1234567890_abcdefghijkl" + "'",
        "gkey = '" + "AIza" + "SyB1234567890abcdefghijklmno1234" + "'",
        "aws = '" + "AKIA" + "IOSFODNN7EXAMPLE" + "'",
        "slack = '" + "xoxb-" + "1234567890-abcdef123456" + "'",
        "-----BEGIN " + "RSA PRIVATE KEY-----",
        "url = 'https://example.invalid/?scode=RealCode98765'",
        "url = 'https://example.invalid/?extra_identity_context=OpaqueCtx98765'",
        '{"secret": "RealProdSecretValue99"}',
        'api_key = "LiveApiKeyValue123456"',
        'password: "RealUserPass2026!"',
        'access_token = "LiveBearerTokenValue99"',
    ]
    for line in blocked_lines:
        findings = scan_added_line(line)
        assert findings, f"Expected violation for line: {line!r}"

    allowed_lines = [
        'bot_id = "aibot_example_bot_id_1234567890"',
        '{"secret": "YOUR_BOT_SECRET_HERE"}',
        'api_key = "${OPENAI_API_KEY}"',
        'password = ""',
        'token = "[REDACTED]"',
        "url = 'https://example.invalid/?scode=YOUR_SCODE'",
        "url = 'https://example.invalid/?extra_identity_context=placeholder'",
        'secret = "example_secret_value"',
        'api_key = "changeme_before_deploy"',
        'token = "dummy_token_for_unit_test"',
        "def scrub(self, text: str) -> str:",
    ]
    for line in allowed_lines:
        findings = scan_added_line(line)
        assert not findings, f"Unexpected violation for safe line {line!r}: {findings}"

    print("pre_commit_guard self-test PASSED")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--self-test" in args:
        return run_self_test()

    try:
        errors = check_staged()
    except subprocess.CalledProcessError as exc:
        print(f"pre_commit_guard: git command failed: {exc}", file=sys.stderr)
        return 2

    if errors:
        print("pre_commit_guard blocked this commit:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
