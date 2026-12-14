"""Normalize shell commands into reusable dictionary keys.

Replaces concrete paths, URLs, IP addresses, numeric IDs, and quoted strings with
stable placeholders so a saved explanation for ``rm -rf /tmp/foo`` also matches
``rm -rf /tmp/bar``.
"""

from __future__ import annotations

import re
import shlex
from typing import List

_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://\S+$")
_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_UNIX_PATH_RE = re.compile(r"^(?:/|~(?:/|$)|\.\.?/|\$\{?HOME\}?(?:/|$)).*")
_WIN_PATH_RE = re.compile(r"^[A-Za-z]:[/\\].*")
_OCTAL_MODE_RE = re.compile(r"^[0-7]{3,4}$")
_FLAG_RE = re.compile(r"^-{1,2}[A-Za-z0-9][A-Za-z0-9_-]*(?:=.*)?$")
_INTEGER_RE = re.compile(r"^\d+$")
_PLACEHOLDER_RE = re.compile(r"^<[A-Z][A-Z0-9_]*>$")
_SHELL_OPS = frozenset({"|", "||", "&&", ";", ">", ">>", "<", "2>", "2>&1", "&"})

_GIT_SUBCOMMANDS = frozenset({
    "push", "pull", "reset", "clean", "branch", "checkout", "switch",
    "rebase", "merge", "tag", "remote", "stash", "filter-branch", "config",
})
_DOCKER_SUBCOMMANDS = frozenset({
    "rm", "rmi", "stop", "kill", "restart", "down", "prune", "volume",
    "system", "compose", "context", "exec", "run",
})
_SERVICE_SUBCOMMANDS = frozenset({
    "stop", "restart", "reload", "disable", "mask", "kill", "poweroff", "reboot", "halt",
})
_PKG_MANAGERS = frozenset({
    "apt", "apt-get", "brew", "dnf", "yum", "pacman", "apk", "pip", "pip3",
    "uv", "npm", "pnpm", "yarn", "cargo", "winget", "choco",
})
_PKG_SUBCOMMANDS = frozenset({
    "remove", "purge", "uninstall", "autoremove", "install", "upgrade", "delete",
})


def normalize_rule_key(description: str) -> str:
    """Normalize a Hermes approval rule description for dictionary lookup."""
    text = re.sub(r"\s+", " ", (description or "").strip())
    return text.lower()


def _normalize_flag(token: str) -> str:
    if "=" in token:
        flag, val = token.split("=", 1)
        if _URL_RE.match(val):
            return f"{flag}=<URL>"
        if _UNIX_PATH_RE.match(val) or _WIN_PATH_RE.match(val):
            return f"{flag}=<PATH>"
        return f"{flag}=<VALUE>"
    return token


def _is_path_like(token: str) -> bool:
    if _UNIX_PATH_RE.match(token) or _WIN_PATH_RE.match(token):
        return True
    if "/" in token and not token.startswith("-") and not _URL_RE.match(token):
        return True
    return False


def _normalize_segment(tokens: List[str]) -> str:
    if not tokens:
        return ""

    out: List[str] = []
    idx = 0

    # Leading VAR=value assignments
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        name = tokens[idx].split("=", 1)[0]
        out.append(f"{name}=<VALUE>")
        idx += 1

    if idx >= len(tokens):
        return " ".join(out)

    # Preserve sudo / env wrappers
    while idx < len(tokens) and tokens[idx] in {"sudo", "env", "command", "nohup"}:
        out.append(tokens[idx])
        idx += 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            out.append(_normalize_flag(tokens[idx]))
            idx += 1

    if idx >= len(tokens):
        return " ".join(out)

    cmd = tokens[idx]
    cmd_base = cmd.rsplit("/", 1)[-1].lower()
    out.append(cmd_base)
    idx += 1

    # Subcommand preservation for common multi-verb CLIs
    subcmd = ""
    if idx < len(tokens) and not tokens[idx].startswith("-"):
        cand = tokens[idx].lower()
        if (
            (cmd_base == "git" and cand in _GIT_SUBCOMMANDS)
            or (cmd_base in {"docker", "podman"} and cand in _DOCKER_SUBCOMMANDS)
            or (cmd_base in {"systemctl", "service", "launchctl"} and cand in _SERVICE_SUBCOMMANDS)
            or (cmd_base in _PKG_MANAGERS and cand in _PKG_SUBCOMMANDS)
            or (cmd_base == "hermes" and cand in {"config", "gateway", "update", "plugins"})
        ):
            subcmd = cand
            out.append(cand)
            idx += 1
            # Two-level subcommands (e.g. docker compose down, docker volume rm, hermes config set)
            if idx < len(tokens) and not tokens[idx].startswith("-"):
                cand2 = tokens[idx].lower()
                if (
                    (cmd_base in {"docker", "podman"} and subcmd in {"compose", "volume", "system", "context"} and cand2 in _DOCKER_SUBCOMMANDS | {"use", "rm", "prune", "down", "stop", "restart"})
                    or (cmd_base == "hermes" and subcmd == "config" and cand2 in {"set", "unset"})
                ):
                    out.append(cand2)
                    idx += 1

    # Remaining flags and operands
    positional_seen = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1

        if tok.startswith("-") and tok != "-":
            out.append(_normalize_flag(tok))
            continue

        if _PLACEHOLDER_RE.match(tok):
            out.append(tok)
        elif _URL_RE.match(tok):
            out.append("<URL>")
        elif _IPV4_RE.match(tok):
            out.append("<HOST>")
        elif cmd_base == "chmod" and positional_seen == 0 and (_OCTAL_MODE_RE.match(tok) or re.match(r"^[ugoa]*[+-=][rwxXst]+$", tok)):
            out.append(tok)
        elif cmd_base == "chown" and positional_seen == 0:
            out.append(tok if tok in {"root", "root:root", "root:wheel"} else "<OWNER>")
        elif cmd_base in {"kill", "killall", "pkill"} and _INTEGER_RE.match(tok):
            out.append("<PID>")
        elif cmd_base == "git" and subcmd == "push":
            out.append("<REMOTE>" if positional_seen == 0 else "<BRANCH>")
        elif cmd_base == "git" and subcmd in {"branch", "checkout", "switch", "rebase", "merge"}:
            out.append("<REF>")
        elif cmd_base in {"systemctl", "service"}:
            out.append("<SERVICE>")
        elif cmd_base in _PKG_MANAGERS and subcmd in _PKG_SUBCOMMANDS:
            out.append("<PACKAGE>")
        elif cmd_base == "dd" and "=" in tok:
            k, v = tok.split("=", 1)
            out.append(f"{k}=<DEVICE>" if v.startswith("/dev/") else f"{k}=<PATH>")
        elif _is_path_like(tok):
            out.append("<PATH>")
        elif _INTEGER_RE.match(tok):
            out.append("<NUM>")
        else:
            out.append("<ARG>")

        positional_seen += 1

    # Collapse repeated trailing placeholders (e.g. rm -rf <PATH> <PATH> -> rm -rf <PATH>)
    collapsed: List[str] = []
    for item in out:
        if collapsed and item == collapsed[-1] and item.startswith("<") and item.endswith(">"):
            continue
        collapsed.append(item)
    return " ".join(collapsed)


def _split_shell_tokens(command: str) -> List[str]:
    """Tokenize shell command while keeping pipe/chain operators separate
    without splitting ``<PLACEHOLDER>`` tokens."""
    placeholders: List[str] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(placeholders)
        placeholders.append(match.group(0))
        return f"__AE_PH_{idx}__"

    protected = re.sub(r"<[A-Z][A-Z0-9_]*>", _stash, command)
    spaced = re.sub(r"(\|\||&&|2>&1|>>|2>|[|;<>])", r" \1 ", protected)
    try:
        tokens = shlex.split(spaced, posix=True)
    except ValueError:
        tokens = spaced.split()
    return [
        re.sub(r"__AE_PH_(\d+)__", lambda m: placeholders[int(m.group(1))], tok)
        for tok in tokens
    ]


def normalize_command(command: str) -> str:
    """Convert a concrete shell command into a normalized dictionary key.

    Examples:
        ``rm -rf /tmp/hermes-approval-test`` -> ``rm -rf <PATH>``
        ``chmod 777 /tmp/a /tmp/b`` -> ``chmod 777 <PATH>``
        ``git push --force origin main`` -> ``git push --force <REMOTE> <BRANCH>``
    """
    raw = (command or "").strip()
    if not raw:
        return ""

    # Normalize inline comments and redact placeholders cleanly:
    # strip trailing shell comments starting with unquoted '#' so comments do not pollute keys.
    raw = re.sub(r"(?:^|\s)#[^\n]*$", "", raw).strip()
    if not raw:
        return ""

    tokens = _split_shell_tokens(raw)
    segments: List[str] = []
    current: List[str] = []

    for tok in tokens:
        if tok in _SHELL_OPS:
            if current:
                segments.append(_normalize_segment(current))
                current = []
            segments.append(tok)
        else:
            current.append(tok)
    if current:
        segments.append(_normalize_segment(current))

    normalized = " ".join(s for s in segments if s).strip()
    return normalized[:200]
