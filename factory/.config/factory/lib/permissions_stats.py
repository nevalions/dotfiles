"""Permission prompt parsing, redaction, aggregation, and propose-only allowlist analysis."""

from __future__ import annotations

import json
import os
import re
import shlex
import statistics
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_PERMISSIONS_PATH = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory" / "permissions.json"
)

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DIVIDER_CHARS = frozenset("─═-_=·│┌┐└┘├┤┬┴┼╭╮╰╯")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s'\"`]+"), r"\1<REDACTED>"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1<REDACTED>"),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|AUTH|COOKIE|PRIVATE_KEY)[A-Z0-9_]*\s*=\s*)(?:'[^']*'|\"[^\"]*\"|[^\s;&|]+)"
        ),
        r"\1<REDACTED>",
    ),
    (
        re.compile(r"(?i)(--(?:token|password|passwd|secret|api-key|apikey|auth)(?:=|\s+))(?:'[^']*'|\"[^\"]*\"|[^\s;&|]+)"),
        r"\1<REDACTED>",
    ),
    (re.compile(r"(https?://[^/\s:@]+:)([^/\s@]+)(@)"), r"\1<REDACTED>\3"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|glpat|sk|xoxb|xoxp)-[A-Za-z0-9_-]{16,}\b"), "<REDACTED>"),
)

_TRUST_MARKERS: tuple[str, ...] = (
    "do you trust the contents of this project?",
    "yes, i trust this folder",
    "trust this folder",
)

_PERMISSION_MARKERS: tuple[str, ...] = (
    "requesting permission for:",
    "run this command?",
    "approve bash:",
    "always allow in this conversation",
    "persist to settings.json",
    "edit command",
    "allow once",
    "allow for this session",
    "allow always",
    "approve tool",
    "permission required",
    "bypass sandbox",
    "sandbox bypass",
    "allow sandbox bypass",
    "outside the sandbox",
)

_QUESTION_ONLY_MARKERS: tuple[str, ...] = (
    "esc skip",
    "type your answer",
    "select an option",
)

_DENIED_OUTCOME_MARKERS: tuple[str, ...] = (
    "matches user-configured deny rule",
    "permission denied",
    "denied by user",
    "user denied",
    "request denied",
    "tool call denied",
)

_CANCELLED_OUTCOME_MARKERS: tuple[str, ...] = (
    "user cancelled",
    "user canceled",
    "command cancelled",
    "command canceled",
    "rejected by user",
    "request cancelled",
    "request canceled",
    "cancelled by user",
    "canceled by user",
    "declined by user",
)

_SHELL_META_RE = re.compile(r"[;&|`$<>\r\n]|\$\(")

_MULTI_WORD_CLIS: frozenset[str] = frozenset(
    {
        "git",
        "kubectl",
        "docker",
        "helm",
        "flux",
        "sops",
        "factory-ctl",
        "herdr",
        "herdr-app",
        "hc",
        "bd",
        "npm",
        "pnpm",
        "yarn",
        "uv",
        "cargo",
        "go",
        "claude",
        "gh",
        "glab",
        "systemctl",
        "journalctl",
        "ansible-playbook",
        "ansible-galaxy",
        "stow",
        "trivy",
        "podman",
        "skopeo",
        "crane",
        "cosign",
        "age",
        "gpg",
        "rbw",
        "op",
        "mise",
        "nix",
    }
)

_THREE_WORD_PREFIXES: frozenset[tuple[str, str]] = frozenset(
    {
        ("kubectl", "rollout"),
        ("kubectl", "config"),
        ("claude", "plugin"),
        ("herdr", "agent"),
        ("herdr", "workspace"),
        ("herdr", "worktree"),
        ("herdr", "server"),
        ("herdr", "notification"),
        ("herdr", "plugin"),
        ("hc", "machine"),
        ("hc", "file"),
        ("hc", "server"),
        ("factory-ctl", "skills"),
        ("factory-ctl", "experiments"),
        ("factory-ctl", "agent"),
        ("factory-ctl", "release"),
        ("factory-ctl", "wiki"),
        ("factory-ctl", "fleet"),
        ("factory-ctl", "proactive"),
        ("factory-ctl", "kube-watch"),
        ("factory-ctl", "permissions"),
        ("git", "worktree"),
        ("git", "config"),
        ("docker", "compose"),
        ("docker", "buildx"),
    }
)

_UNSAFE_COMMANDS: frozenset[str] = frozenset(
    {
        "sudo",
        "su",
        "doas",
        "ssh",
        "scp",
        "rsync",
        "rm",
        "dd",
        "mkfs",
        "fdisk",
        "parted",
        "chmod",
        "chown",
        "kill",
        "killall",
        "pkill",
        "reboot",
        "shutdown",
        "poweroff",
        "bash",
        "sh",
        "zsh",
        "fish",
        "eval",
        "exec",
        "xargs",
        "curl",
        "wget",
        "env",
        "uvx",
    }
)

_UNSAFE_COMMAND_PREFIXES: tuple[str, ...] = (
    "git push --force",
    "git push -f",
    "git reset --hard",
    "git clean",
    "git worktree remove",
    "kubectl apply",
    "kubectl delete",
    "kubectl patch",
    "kubectl replace",
    "kubectl edit",
    "kubectl scale",
    "kubectl exec",
    "kubectl create",
    "kubectl cordon",
    "kubectl drain",
    "kubectl taint",
    "kubectl rollout restart",
    "kubectl rollout undo",
    "kubectl get secret",
    "kubectl get secrets",
    "kubectl describe secret",
    "kubectl describe secrets",
    "helm install",
    "helm upgrade",
    "helm uninstall",
    "helm delete",
    "flux reconcile",
    "flux suspend",
    "flux resume",
    "sops -d",
    "sops --decrypt",
    "sops decrypt",
    "herdr server stop",
    "hc server stop",
    "hc server restart",
    "hc kill",
    "hc exec",
    "hc run",
    "herdr-app do app.quit",
    "herdr-app do window.close",
)

_CEO_EXTRA_UNSAFE_PREFIXES: tuple[str, ...] = (
    "python",
    "python3",
    "mv",
    "cp",
    "git commit",
    "git push",
    "git reset",
    "git checkout",
    "git rebase",
    "git merge",
)

_NOISE_LINES: tuple[str, ...] = (
    "navigate",
    "tab amend",
    "esc cancel",
    "esc skip",
    "enter confirm",
    "always allow in this conversation",
    "persist to settings.json",
    "allow once",
    "allow always",
    "allow for this session",
    "no, cancel",
    "yes, proceed",
    "yes, allow",
    "yes, i trust this folder",
    "do you want to proceed?",
    "run this command?",
    "edit command",
)


def redact_secrets(text: str) -> str:
    """Redact common credentials/tokens from captured permission prompt text."""
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def strip_ansi(text: str) -> str:
    cleaned = _ANSI_OSC_RE.sub("", str(text or ""))
    return _ANSI_CSI_RE.sub("", cleaned)


def _clean_line(line: str) -> str:
    return line.replace("\r", " ").replace("\t", " ").strip()


def _is_chrome_or_option_line(line: str) -> bool:
    low = line.lower().strip()
    if not low or set(low) <= _DIVIDER_CHARS:
        return True
    if low.startswith(
        (
            "↑/↓",
            "←/→",
            "factory | ",
            "ctrl+o",
            "[hc] ",
            "[░",
            "[▓",
            "● ran (",
            "● running (",
            "● explored ",
            "● spawned ",
            "○ thought ",
            "… ",
            "🔓",
            "⚠️",
            "⚠ ",
        )
    ):
        return True
    if (
        "allow sandbox bypass" in low
        or "confirm the command is" in low
        or "safe to run outside of the" in low
    ):
        return True
    if " | gemini " in low or low.rstrip().endswith((" | gem", " | gemi", " | gemin", " | gemini")):
        return True
    stripped_num = re.sub(r"^(?:[❯>●○•*-]\s*)?(?:\d+[.)]\s*)?", "", low).strip()
    if stripped_num in _NOISE_LINES:
        return True
    if stripped_num in (
        "expand)",
        "in this conversation for",
        "commands that start with",
        "for commands that start",
        "(persist",
        "to settings.json)",
        "(persist to settings.json)",
    ):
        return True
    if any(
        low.startswith(m)
        for m in (
            "↑",
            "↓",
            "❯ 1.",
            "> 1.",
            "1. yes",
            "2. yes",
            "2. always",
            "3. yes",
            "3. no",
            "3. persist",
            "4. no",
        )
    ):
        return True
    if "navigate" in low and ("tab amend" in low or "esc" in low or "enter" in low):
        return True
    return False


_NON_COMMAND_TOKENS: frozenset[str] = frozenset(
    {
        "approve",
        "allow",
        "deny",
        "cancel",
        "cannot",
        "for",
        "requesting",
        "permission",
        "confirm",
        "proceed",
        "yes",
        "no",
        "edit",
        "write",
        "read",
        "from",
        "that",
        "this",
        "the",
        "commands",
        "command",
        "mutates",
        "outside",
        "sandbox",
        "bypass",
        "tool",
        "action",
        "running",
        "run",
        "start",
        "starts",
        "with",
    }
)
_KNOWN_COMMAND_STARTS: frozenset[str] = _MULTI_WORD_CLIS | frozenset(
    {
        "curl",
        "wget",
        "python",
        "python3",
        "node",
        "npx",
        "pytest",
        "bash",
        "sh",
        "env",
        "mkdir",
        "tar",
        "diff",
        "rg",
        "fd",
        "jq",
        "grep",
        "sed",
        "awk",
        "cat",
        "ls",
        "find",
        "head",
        "tail",
        "sort",
        "uniq",
        "wc",
        "cut",
        "tr",
        "cp",
        "mv",
        "rm",
        "chmod",
        "chown",
        "ssh",
        "scp",
        "rsync",
        "sudo",
        "make",
        "cmake",
        "stylua",
        "yamllint",
        "shellcheck",
        "kubeconform",
        "gitleaks",
        "semgrep",
        "promtool",
        "markdownlint-cli2",
        "ansible",
        "ansible-lint",
        "ansible-inventory",
        "pi-team-run",
    }
)
_VALID_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "add",
        "am",
        "apply",
        "archive",
        "bisect",
        "blame",
        "branch",
        "bundle",
        "cat-file",
        "check-ignore",
        "checkout",
        "cherry-pick",
        "clean",
        "clone",
        "commit",
        "config",
        "describe",
        "diff",
        "fetch",
        "for-each-ref",
        "format-patch",
        "fsck",
        "gc",
        "grep",
        "init",
        "lfs",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge",
        "merge-base",
        "merge-tree",
        "mv",
        "name-rev",
        "notes",
        "pull",
        "push",
        "range-diff",
        "rebase",
        "reflog",
        "remote",
        "reset",
        "restore",
        "rev-list",
        "rev-parse",
        "revert",
        "rm",
        "shortlog",
        "show",
        "show-ref",
        "sparse-checkout",
        "stash",
        "status",
        "submodule",
        "switch",
        "symbolic-ref",
        "tag",
        "update-index",
        "verify-commit",
        "verify-tag",
        "worktree",
    }
)
_PLAUSIBLE_EXE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._+-]+$")
_PLAUSIBLE_REL_SCRIPT_RE = re.compile(
    r"^(?:\./|scripts/)(?:[A-Za-z0-9_-][A-Za-z0-9._-]*/)*[A-Za-z0-9_-][A-Za-z0-9._-]*$"
)


def _strip_shell_prompt(line: str) -> str:
    s = str(line or "").strip()
    if s.startswith("$ "):
        return s[2:].strip()
    return s


def _is_plausible_command_exe(exe: str) -> bool:
    """Return True when exe looks like a real CLI binary/script rather than a wrapped arg/prose fragment."""
    tok = str(exe or "").strip()
    if not tok or tok.endswith(("/", ".", ",", ":", ";")):
        return False
    if any(ch in tok for ch in ("'", '"', "?", "|", ";", "&", "(", ")", "[", "]", "{", "}", "*", "…", "=", "!", "<", ">", ",", "$", "`", "\\")):
        return False
    if ".." in Path(tok).parts:
        return False
    if tok.startswith(("./", "scripts/")):
        return bool(_PLAUSIBLE_REL_SCRIPT_RE.fullmatch(tok))
    base = Path(tok).name if "/" in tok else tok
    if not base or base.endswith((".", "-", "+")):
        return False
    if base.lower() in _NON_COMMAND_TOKENS:
        return False
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", base):
        return False
    return bool(_PLAUSIBLE_EXE_RE.fullmatch(base))


def _line_starts_command(line: str) -> tuple[bool, bool]:
    """Return (is_plausible, is_known_cli) for a candidate command line."""
    raw = _strip_shell_prompt(line)
    if not raw:
        return False, False
    first = raw.split()[0]
    while "=" in first and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", first):
        parts = raw.split(None, 1)
        if len(parts) < 2:
            return False, False
        raw = parts[1].strip()
        first = raw.split()[0]
    if not _is_plausible_command_exe(first):
        return False, False
    base = Path(first).name if ("/" in first and not first.startswith(("./", "scripts/"))) else first
    is_known = (
        line.strip().startswith("$ ")
        or base in _KNOWN_COMMAND_STARTS
        or first.startswith(("./", "scripts/", "/usr/", "/bin/", "/sbin/"))
    )
    return True, is_known


def _line_continues_to_next(line: str) -> bool:
    """Return True when a shell line clearly continues onto the next line (pipe, &&, \\, unclosed quote)."""
    s = line.strip()
    if not s:
        return False
    if s.endswith(("|", "||", "&&", "\\")):
        return True
    if s.count('"') % 2 == 1 or s.count("'") % 2 == 1:
        return True
    return False


def _infer_wrap_width(raw_lines: Sequence[str]) -> tuple[int | None, int | None]:
    """Infer (inner_wrap_width, pane_width) from the latest AGY divider line when present."""
    divider_lens = [
        len(ln.strip())
        for ln in raw_lines
        if ln.strip() and len(ln.strip()) >= 15 and set(ln.strip()) <= _DIVIDER_CHARS
    ]
    if not divider_lens:
        return None, None
    pane_width = divider_lens[-1]
    inner_width = pane_width - 6 if pane_width >= 20 else pane_width
    return inner_width, pane_width


def _should_join_without_space(
    prev_clean: str,
    next_clean: str,
    *,
    inner_wrap_width: int | None = None,
    pane_width: int | None = None,
) -> bool:
    """Return True when next_clean continues a mid-token hard wrap from prev_clean."""
    if not prev_clean or not next_clean:
        return False
    if prev_clean.endswith(("&&", "||", "|", ";")):
        return False
    if next_clean.startswith(("&&", "||", "|", ";", "-", ">", "<", "$ ")):
        return False
    last_tok = prev_clean.split()[-1]
    next_tok = next_clean.split()[0]
    if next_tok in ("&&", "||", "|", ";"):
        return False
    if prev_clean.endswith(("/", "\\")):
        return True
    at_wrap_margin = False
    if inner_wrap_width is not None and len(prev_clean) >= max(12, inner_wrap_width - 1):
        at_wrap_margin = True
    elif pane_width is not None and len(prev_clean) >= max(12, pane_width - 1):
        at_wrap_margin = True
    elif len(prev_clean) >= 60 and ("://" in last_tok or "/" in last_tok):
        at_wrap_margin = True
    if not at_wrap_margin:
        return False
    if "/" in next_tok or ":" in next_tok:
        return False
    if re.search(r"\.(py|sh|js|ts|mjs|yaml|yml|json|toml|md|txt|go|rs)$", last_tok, re.IGNORECASE):
        return False
    if " " not in prev_clean and next_tok in _VALID_GIT_SUBCOMMANDS and prev_clean.startswith("/"):
        return False
    has_unclosed_quote = prev_clean.count('"') % 2 == 1 or prev_clean.count("'") % 2 == 1
    if " " not in prev_clean or "/" in last_tok or ":" in last_tok:
        if next_tok in _KNOWN_COMMAND_STARTS and not has_unclosed_quote and "/" not in last_tok and ":" not in last_tok:
            return False
        return True
    return False


def _join_wrapped_lines(
    lines: Sequence[str],
    *,
    inner_wrap_width: int | None = None,
    pane_width: int | None = None,
) -> str:
    """Join wrapped command lines while unwrapping mid-token terminal hard wraps."""
    cleaned = [ln.strip() for ln in lines if ln and ln.strip()]
    if not cleaned:
        return ""
    first = _strip_shell_prompt(cleaned[0])
    joined_parts = [first]
    prev_line = first
    for cont in cleaned[1:]:
        if _should_join_without_space(
            prev_line,
            cont,
            inner_wrap_width=inner_wrap_width,
            pane_width=pane_width,
        ):
            joined_parts.append(cont)
        else:
            joined_parts.append(" " + cont)
        prev_line = cont
    return "".join(joined_parts).strip()


def _is_permission_body_terminator(line: str) -> bool:
    low = line.lower().strip()
    if not low or set(low) <= _DIVIDER_CHARS:
        return True
    if low.startswith(("🔓", "⚠️", "⚠ ")):
        return True
    if any(
        m in low
        for m in (
            "run this command?",
            "do you want to proceed?",
            "do you want to run",
            "allow this ",
            "allow sandbox bypass",
            "confirm the command is",
            "safe to run outside of the",
            "bypasssandbox",
            "bypass_sandbox",
            "outside the sandbox",
        )
    ):
        return True
    return _is_chrome_or_option_line(line)


def _extract_requesting_permission_block(
    lines: Sequence[str],
    *,
    inner_wrap_width: int | None = None,
    pane_width: int | None = None,
) -> str:
    """Extract the latest single or multi-line command following a (possibly narrow-wrapped) 'Requesting permission for:' header."""
    last_action = ""
    for idx, line in enumerate(lines):
        m_req = re.search(r"requesting permission for\s*:\s*(.*)$", line, re.IGNORECASE)
        header_end = idx
        inline_tail = ""
        if m_req:
            inline_tail = m_req.group(1).strip()
        elif line.lower().startswith("requesting"):
            combined = ""
            matched = False
            for j in range(idx, min(len(lines), idx + 4)):
                combined += re.sub(r"\s+", "", lines[j]).lower()
                if "requestingpermissionfor:" in combined:
                    header_end = j
                    after_colon = lines[j].split(":", 1)[1].strip() if ":" in lines[j] else ""
                    inline_tail = after_colon
                    matched = True
                    break
            if not matched:
                continue
        else:
            continue

        cmd_lines: list[str] = []
        if inline_tail and not _is_permission_body_terminator(inline_tail):
            cmd_lines.append(inline_tail)
        for k in range(header_end + 1, min(len(lines), header_end + 20)):
            cand = lines[k]
            if _is_permission_body_terminator(cand):
                break
            cmd_lines.append(cand)
        if cmd_lines:
            last_action = _join_wrapped_lines(
                cmd_lines,
                inner_wrap_width=inner_wrap_width,
                pane_width=pane_width,
            )
    return last_action


def _extract_wrapped_command(
    lines: Sequence[str],
    *,
    inner_wrap_width: int | None = None,
    pane_width: int | None = None,
) -> str:
    """Reconstruct a single or wrapped multi-line command from a contiguous non-chrome block."""
    block = [ln.strip() for ln in lines if ln and ln.strip() and not _is_chrome_or_option_line(ln)]
    if not block:
        return ""
    window = block[-16:]
    known_idx: int | None = None
    plausible_idx: int | None = None
    for i in range(len(window) - 1, -1, -1):
        plausible, known = _line_starts_command(window[i])
        if known:
            known_idx = i
            if i > 0 and _line_continues_to_next(window[i - 1]):
                continue
            break
        if plausible and plausible_idx is None:
            plausible_idx = i
    start = known_idx if known_idx is not None else plausible_idx
    if start is None:
        return _strip_shell_prompt(window[-1])
    return _join_wrapped_lines(
        window[start:],
        inner_wrap_width=inner_wrap_width,
        pane_width=pane_width,
    )


def normalize_command_pattern(command: str) -> str:
    """Normalize a raw shell command into a compact, prefix-matchable command pattern."""
    raw = redact_secrets(command).strip()
    if not raw:
        return ""
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        return ""

    # Strip leading env/VAR=val wrappers only for pattern grouping, while keeping note of wrappers.
    idx = 0
    while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
        idx += 1
    if idx < len(tokens):
        tokens = tokens[idx:]
    if not tokens:
        return ""

    exe = tokens[0]
    if not _is_plausible_command_exe(exe):
        return ""
    exe_base = Path(exe).name if ("/" in exe and not exe.startswith(("./", "scripts/"))) else exe

    # Local repo scripts keep their relative script path.
    if exe.startswith(("./", "scripts/")) or (exe_base in ("bash", "sh") and len(tokens) >= 2 and tokens[1].startswith(("./", "scripts/"))):
        script = tokens[1] if exe_base in ("bash", "sh") and len(tokens) >= 2 else exe
        if not _is_plausible_command_exe(script):
            return ""
        return f"command({script})"

    # python3 -m <module>
    if exe_base in ("python", "python3") and len(tokens) >= 3 and tokens[1] == "-m" and not tokens[2].startswith("-"):
        return f"command({exe_base} -m {tokens[2]})"
    if exe_base in ("python", "python3") and len(tokens) >= 2 and not tokens[1].startswith("-"):
        script = tokens[1]
        if script.endswith(".py"):
            return f"command({exe_base} {script})"
        return f"command({exe_base})"

    # Skip global flags between exe and subcommand for tools like git/kubectl/helm/flux.
    sub_tokens: list[str] = []
    skip_next = False
    for tok in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            if tok in (
                "-C",
                "-c",
                "--git-dir",
                "--work-tree",
                "-n",
                "--namespace",
                "--context",
                "--kube-context",
                "--kubeconfig",
                "--on",
                "--db",
                "--max-lanes",
                "--backend",
            ):
                skip_next = True
            continue
        sub_tokens.append(tok)
        if len(sub_tokens) >= 2:
            break

    if exe_base in _MULTI_WORD_CLIS and sub_tokens:
        first = sub_tokens[0]
        if (exe_base, first) in _THREE_WORD_PREFIXES and len(sub_tokens) >= 2:
            return f"command({exe_base} {first} {sub_tokens[1]})"
        return f"command({exe_base} {first})"

    return f"command({exe_base})"


def normalize_path_pattern(tool_kind: str, path_str: str) -> str:
    """Group a file path into a directory-level read_file/write_file pattern."""
    raw = redact_secrets(path_str).strip().strip("'\"")
    if not raw:
        return f"{tool_kind}(unknown)"
    home = str(Path.home())
    if raw.startswith(home + "/"):
        rel = raw[len(home) + 1 :]
        parts = [p for p in rel.split("/") if p]
        prefix = "/".join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else "")
        return f"{tool_kind}({{home}}/{prefix})" if prefix else f"{tool_kind}({{home}})"
    p = Path(raw)
    if p.is_absolute():
        parts = [part for part in p.parts if part != "/"]
        prefix = "/" + "/".join(parts[:2]) if parts else "/"
        return f"{tool_kind}({prefix})"
    parts = [part for part in p.parts if part not in ("", ".")]
    prefix = parts[0] if parts else raw
    return f"{tool_kind}({prefix})"


def _is_safe_suggested_rule(rule: str, *, raw_action: str = "", role: str = "") -> bool:
    if not rule or rule.endswith("(unknown)"):
        return False
    raw_check = raw_action.replace("<REDACTED>", "REDACTED") if raw_action else ""
    if raw_check and _SHELL_META_RE.search(raw_check):
        return False
    if rule.startswith("trust(") or rule.startswith("other("):
        return False
    if rule.startswith("write_file("):
        low_r = rule.lower()
        if "(*)" in low_r or "/ro" in low_r or "/etc" in low_r or "{home})" in low_r:
            return False
        if "{home}/.herdr/worktrees)" in low_r or "{worktrees_dir})" in low_r or low_r.endswith("/.herdr/worktrees)"):
            return False
        if role in ("ceo", "proactive"):
            return False
        return True
    if rule.startswith("command(") and rule.endswith(")"):
        inner = rule[len("command(") : -1].strip()
        if not inner or _SHELL_META_RE.search(inner):
            return False
        low = inner.lower()
        raw_low = " ".join(raw_check.lower().split()) if raw_check else low
        first = low.split()[0]
        if not _is_plausible_command_exe(first):
            return False
        if first in _UNSAFE_COMMANDS:
            return False
        parts = low.split()
        if first == "git" and len(parts) >= 2 and parts[1] not in _VALID_GIT_SUBCOMMANDS:
            return False
        for candidate_str in (low, raw_low):
            if any(candidate_str == p or candidate_str.startswith(p + " ") for p in _UNSAFE_COMMAND_PREFIXES):
                return False
            if role in ("ceo", "proactive"):
                if any(candidate_str == p or candidate_str.startswith(p + " ") for p in _CEO_EXTRA_UNSAFE_PREFIXES):
                    return False
        return True
    if rule.startswith(("read_file(", "mcp(")):
        if "(*)" in rule:
            return False
        return True
    return False


def suggest_allow_rule(
    tool_kind: str,
    requested_action: str,
    *,
    normalized_pattern: str = "",
    role: str = "",
) -> str:
    """Return a conservative candidate permissions.json allow rule, or '' if unsafe."""
    cand = normalized_pattern.strip()
    if not cand:
        if tool_kind == "command":
            cand = normalize_command_pattern(requested_action)
        elif tool_kind in ("read_file", "write_file"):
            cand = normalize_path_pattern(tool_kind, requested_action)
        elif tool_kind == "mcp" and requested_action:
            cand = f"mcp({requested_action.strip()})"
    if not _is_safe_suggested_rule(cand, raw_action=requested_action, role=role):
        return ""
    return cand


def parse_permission_prompt(
    raw_output: str,
    *,
    status_kind: str | None = None,
    status_msg: str | None = None,
    role: str = "",
) -> dict[str, Any]:
    """Parse a blocked pane's recent output and status metadata into structured permission data."""
    cleaned = strip_ansi(raw_output or "")
    lowered = cleaned.lower()
    kind_norm = str(status_kind or "").strip().lower()
    msg_clean = redact_secrets(_clean_line(str(status_msg or "")))

    is_trust = any(m in lowered for m in _TRUST_MARKERS) or kind_norm == "trust"
    has_perm_marker = any(m in lowered for m in _PERMISSION_MARKERS)
    has_question_only = any(m in lowered for m in _QUESTION_ONLY_MARKERS) and not has_perm_marker and not is_trust

    if is_trust:
        prompt_kind = "trust"
        is_physical = True
    elif kind_norm == "permission" or has_perm_marker:
        prompt_kind = "permission"
        is_physical = True
    elif has_question_only or kind_norm == "question":
        prompt_kind = "question"
        is_physical = False
    else:
        prompt_kind = "other"
        is_physical = False

    bypass_sandbox = any(
        m in lowered
        for m in (
            "bypasssandbox",
            "bypass_sandbox",
            "outside the sandbox",
            "unsandboxed",
            "sandbox bypass",
        )
    )

    raw_lines = cleaned.splitlines()
    inner_wrap_width, pane_width = _infer_wrap_width(raw_lines)
    lines = [_clean_line(ln) for ln in raw_lines]
    lines = [ln for ln in lines if ln]

    tool_kind = "trust" if prompt_kind == "trust" else "other"
    requested_action = ""

    # 1. Look for explicit labeled prompt lines in AGY / Claude / Codex / Herdr prompts.
    req_block_action = _extract_requesting_permission_block(
        lines,
        inner_wrap_width=inner_wrap_width,
        pane_width=pane_width,
    )
    if req_block_action:
        requested_action = req_block_action

    for idx, line in enumerate(lines):
        low = line.lower()

        m_edit_approve = re.search(
            r"approve\s+(?:edit|write)\s*:\s*(?:(?:write|edit|modify)\s*:\s*)?([^\s)]+)",
            line,
            re.IGNORECASE,
        )
        if m_edit_approve and not requested_action:
            tool_kind = "write_file"
            requested_action = m_edit_approve.group(1).strip().strip("'\"")

        m_read_approve = re.search(
            r"approve\s+(?:read|view)\s*:\s*(?:(?:read|view)\s*:\s*)?([^\s)]+)",
            line,
            re.IGNORECASE,
        )
        if m_read_approve and not requested_action:
            tool_kind = "read_file"
            requested_action = m_read_approve.group(1).strip().strip("'\"")

        m_bash = re.search(r"(?:approve bash|run command|run_command|execute command|command)\s*[:(]\s*(.+?)\)?$", line, re.IGNORECASE)
        if m_bash and not requested_action:
            val = m_bash.group(1).strip().strip("'\"")
            if val and not _is_chrome_or_option_line(val):
                tool_kind = "command"
                requested_action = val

        m_write = re.search(r"(?:write_file|edit_file|write to|edit file|modify file)\s*[:(]\s*([^\s)]+)", line, re.IGNORECASE)
        if m_write and tool_kind == "other" and not requested_action:
            tool_kind = "write_file"
            requested_action = m_write.group(1).strip().strip("'\"")

        m_read = re.search(r"(?:read_file|view_file|read file)\s*[:(]\s*([^\s)]+)", line, re.IGNORECASE)
        if m_read and tool_kind == "other" and not requested_action:
            tool_kind = "read_file"
            requested_action = m_read.group(1).strip().strip("'\"")

        m_mcp = re.search(r"\bmcp[:(\s]+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", line, re.IGNORECASE)
        if m_mcp and tool_kind == "other" and not requested_action:
            tool_kind = "mcp"
            requested_action = m_mcp.group(1).strip()

        if low.startswith("$ ") and not requested_action:
            tool_kind = "command"
            requested_action = line[2:].strip()

        if ("run this command?" in low or "allow sandbox bypass" in low) and not requested_action:
            before_lines: list[str] = []
            for cand in reversed(lines[max(0, idx - 16) : idx]):
                if set(cand.strip()) <= _DIVIDER_CHARS:
                    break
                if cand.lower().startswith("requesting") or cand.lower() == "command":
                    break
                if not _is_permission_body_terminator(cand):
                    before_lines.append(cand)
            before_lines.reverse()
            cand_cmd = _extract_wrapped_command(
                before_lines,
                inner_wrap_width=inner_wrap_width,
                pane_width=pane_width,
            )
            if not cand_cmd:
                after_lines = [
                    cand
                    for cand in lines[idx + 1 : min(len(lines), idx + 6)]
                    if not _is_permission_body_terminator(cand)
                ]
                cand_cmd = _extract_wrapped_command(
                    after_lines,
                    inner_wrap_width=inner_wrap_width,
                    pane_width=pane_width,
                )
            if cand_cmd:
                tool_kind = "command"
                requested_action = cand_cmd

    # 2. Fall back to status_msg if pane scrollback had no explicit action line.
    if not requested_action and msg_clean:
        m_msg_edit = re.match(
            r"^approve\s+(?:edit|write)\s*:\s*(?:(?:write|edit|modify)\s*:\s*)?([^\s)]+)",
            msg_clean,
            re.IGNORECASE,
        )
        m_msg_read = re.match(
            r"^approve\s+(?:read|view)\s*:\s*(?:(?:read|view)\s*:\s*)?([^\s)]+)",
            msg_clean,
            re.IGNORECASE,
        )
        m_msg = re.match(
            r"^(?:requesting permission for|approve bash|run command|run_command|execute command|permission required)\s*:\s*(.+)$",
            msg_clean,
            re.IGNORECASE,
        )
        if m_msg_edit:
            tool_kind = "write_file"
            requested_action = m_msg_edit.group(1).strip().strip("'\"")
        elif m_msg_read:
            tool_kind = "read_file"
            requested_action = m_msg_read.group(1).strip().strip("'\"")
        elif m_msg:
            tool_kind = "command" if "bash" in msg_clean.lower() or "command" in msg_clean.lower() else tool_kind
            requested_action = m_msg.group(1).strip()
        else:
            requested_action = msg_clean

    # 3. Infer tool_kind from requested_action if still generic.
    if tool_kind == "other" and requested_action:
        low_act = requested_action.lower()
        if low_act.startswith(("approve edit:", "approve write:")):
            m_ed = re.search(r"approve\s+(?:edit|write)\s*:\s*(?:(?:write|edit|modify)\s*:\s*)?([^\s)]+)", requested_action, re.IGNORECASE)
            tool_kind = "write_file"
            if m_ed:
                requested_action = m_ed.group(1).strip().strip("'\"")
        elif low_act.startswith(("approve read:", "approve view:")):
            m_rd = re.search(r"approve\s+(?:read|view)\s*:\s*(?:(?:read|view)\s*:\s*)?([^\s)]+)", requested_action, re.IGNORECASE)
            tool_kind = "read_file"
            if m_rd:
                requested_action = m_rd.group(1).strip().strip("'\"")
        elif low_act.startswith(("read_file(", "read file")):
            tool_kind = "read_file"
            m = re.search(r"\(([^)]+)\)", requested_action)
            if m:
                requested_action = m.group(1).strip()
        elif low_act.startswith(("write_file(", "edit_file(", "write file", "edit file")):
            tool_kind = "write_file"
            m = re.search(r"\(([^)]+)\)", requested_action)
            if m:
                requested_action = m.group(1).strip()
        elif low_act.startswith("mcp("):
            tool_kind = "mcp"
            m = re.search(r"\(([^)]+)\)", requested_action)
            if m:
                requested_action = m.group(1).strip()
        elif low_act.startswith("command("):
            tool_kind = "command"
            m = re.search(r"\(([^)]+)\)", requested_action)
            if m:
                requested_action = m.group(1).strip()
        elif prompt_kind == "permission":
            tool_kind = "command"

    # 4. If still empty on a permission prompt, extract the most informative non-chrome command block.
    substantive = [ln for ln in lines if not _is_chrome_or_option_line(ln)]
    if not requested_action and substantive:
        requested_action = _extract_wrapped_command(
            substantive,
            inner_wrap_width=inner_wrap_width,
            pane_width=pane_width,
        )
        if prompt_kind == "permission" and tool_kind == "other":
            tool_kind = "command"

    redacted_action = redact_secrets(requested_action)[:240]
    if prompt_kind == "trust":
        norm_pat = normalize_path_pattern("trust", redacted_action) if redacted_action else "trust(workspace)"
    elif tool_kind == "command":
        norm_pat = normalize_command_pattern(redacted_action) or "command(unknown)"
    elif tool_kind in ("read_file", "write_file"):
        norm_pat = normalize_path_pattern(tool_kind, redacted_action)
    elif tool_kind == "mcp":
        norm_pat = f"mcp({redacted_action})" if redacted_action else "mcp(unknown)"
    else:
        norm_pat = f"other({redacted_action[:48]})" if redacted_action else "other(unknown)"

    suggested_rule = suggest_allow_rule(
        tool_kind,
        redacted_action,
        normalized_pattern=norm_pat,
        role=role,
    )

    excerpt_parts: list[str] = []
    if redacted_action:
        excerpt_parts.append(redacted_action)
    elif substantive:
        excerpt_parts.append(redact_secrets(" | ".join(substantive[-2:])))
    elif msg_clean:
        excerpt_parts.append(msg_clean)
    excerpt = (excerpt_parts[0] if excerpt_parts else "Interactive permission approval required")[:200]

    return {
        "is_physical_permission": is_physical,
        "prompt_kind": prompt_kind,
        "tool_kind": tool_kind,
        "requested_action": redacted_action,
        "normalized_pattern": norm_pat,
        "suggested_rule": suggested_rule,
        "bypass_sandbox": bypass_sandbox,
        "excerpt": excerpt,
    }


def infer_resolution_outcome(raw_output: str, *, next_status: str | None = None) -> str:
    """Infer whether an unblocked permission prompt was approved, denied, or cancelled."""
    cleaned = strip_ansi(raw_output or "")
    tail = "\n".join(cleaned.splitlines()[-12:]).lower()
    if any(m in tail for m in _DENIED_OUTCOME_MARKERS):
        return "denied"
    if any(m in tail for m in _CANCELLED_OUTCOME_MARKERS):
        return "cancelled"
    st = str(next_status or "").strip().lower()
    if st in ("working", "done", "idle"):
        return "approved"
    return "unknown"


def load_permissions_config(path: Path | None = None) -> dict[str, Any]:
    target = path or DEFAULT_PERMISSIONS_PATH
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _rule_in_section(rule: str, rules: Sequence[str]) -> bool:
    if not rule:
        return False
    norm = rule.strip()
    for existing in rules:
        if not isinstance(existing, str):
            continue
        ex = existing.strip()
        if ex == norm:
            return True
        if norm.startswith("command(") and ex.startswith("command(") and not ex.startswith("command(regex:"):
            inner_n = norm[len("command(") : -1].strip()
            inner_e = ex[len("command(") : -1].strip()
            if inner_e and (inner_n == inner_e or inner_n.startswith(inner_e + " ")):
                return True
    return False


def _existing_rule_status(
    rule: str,
    *,
    scope_bucket: str,
    repo_name: str,
    perms_cfg: Mapping[str, Any],
) -> tuple[bool, bool]:
    """Return `(already_allowed, blocked_by_deny)` against permissions.json."""
    if not rule or not perms_cfg:
        return False, False
    section = perms_cfg.get(scope_bucket) if isinstance(perms_cfg.get(scope_bucket), Mapping) else {}
    allow_list = list(section.get("allow") or [])
    deny_list = list(section.get("deny") or [])
    if scope_bucket == "lane" and repo_name:
        repos = perms_cfg.get("repos") if isinstance(perms_cfg.get("repos"), Mapping) else {}
        rcfg = repos.get(repo_name) if isinstance(repos.get(repo_name), Mapping) else {}
        allow_list.extend(rcfg.get("allow") or [])
        deny_list.extend(rcfg.get("deny") or [])
    return _rule_in_section(rule, allow_list), _rule_in_section(rule, deny_list)


def _as_perm_dict(rec: Any) -> dict[str, Any]:
    if isinstance(rec, Mapping):
        return dict(rec)
    if hasattr(rec, "to_dict"):
        return dict(rec.to_dict())
    return {}


def compute_permission_stats(
    source: Any,
    *,
    since: float | None = None,
    repo: str | None = None,
    role: str | None = None,
    existing_permissions: Mapping[str, Any] | None = None,
    extra_records: Sequence[Any] | None = None,
    min_candidate_count: int = 2,
    now: float | None = None,
) -> dict[str, Any]:
    """Aggregate permission prompt telemetry and propose conservative permissions.json candidates."""
    ref_now = time.time() if now is None else float(now)
    if hasattr(source, "list_permission_requests"):
        raw_records: list[Any] = list(source.list_permission_requests(since=since))
    elif isinstance(source, Sequence) and not isinstance(source, (str, bytes)):
        raw_records = list(source)
    else:
        raw_records = []
    if extra_records:
        raw_records.extend(extra_records)

    # Dedupe by request_id when merging local + fleet records.
    seen_ids: set[str] = set()
    records: list[dict[str, Any]] = []
    repo_filter = (repo or "").strip().lower()
    role_filter = (role or "").strip().lower()
    for item in raw_records:
        d = _as_perm_dict(item)
        rid = str(d.get("request_id") or "")
        if rid:
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
        req_at = float(d.get("requested_at") or 0.0)
        if since is not None and req_at < since:
            continue
        rec_repo = str(d.get("repo_name") or "").strip()
        if repo_filter and rec_repo.lower() != repo_filter and not rec_repo.lower().endswith("/" + repo_filter):
            continue
        rec_role = str(d.get("role") or "").strip().lower()
        if role_filter and rec_role != role_filter:
            continue
        records.append(d)

    perms_cfg = dict(existing_permissions) if existing_permissions is not None else load_permissions_config()

    by_outcome: dict[str, int] = defaultdict(int)
    by_tool_kind: dict[str, int] = defaultdict(int)
    by_role_acc: dict[str, dict[str, Any]] = {}
    by_repo_acc: dict[str, dict[str, Any]] = {}
    pattern_acc: dict[tuple[str, str, str], dict[str, Any]] = {}
    all_waits: list[float] = []
    open_requests: list[dict[str, Any]] = []

    for d in records:
        status = str(d.get("status") or "open").strip().lower()
        outcome = str(d.get("outcome") or ("open" if status == "open" else "unknown")).strip().lower()
        rec_role = str(d.get("role") or "unknown").strip().lower() or "unknown"
        rec_repo = str(d.get("repo_name") or "").strip() or "(hq)"
        tool_kind = str(d.get("tool_kind") or "other").strip().lower() or "other"
        pattern = str(d.get("normalized_pattern") or "").strip() or f"{tool_kind}(unknown)"
        action = str(d.get("requested_action") or "").strip()
        suggested = str(d.get("suggested_rule") or "").strip()
        if suggested:
            if not _is_safe_suggested_rule(suggested, raw_action=action, role=rec_role):
                suggested = ""
        else:
            suggested = suggest_allow_rule(tool_kind, action, normalized_pattern=pattern, role=rec_role)

        wait_s = d.get("wait_seconds")
        if wait_s is not None:
            wait_val = max(0.0, float(wait_s))
            all_waits.append(wait_val)
        elif status == "open" and d.get("requested_at"):
            wait_val = max(0.0, ref_now - float(d["requested_at"]))
        else:
            wait_val = None

        by_outcome[outcome] += 1
        by_tool_kind[tool_kind] += 1

        if status == "open":
            open_requests.append(d)

        r_entry = by_role_acc.setdefault(
            rec_role,
            {"role": rec_role, "count": 0, "open": 0, "approved": 0, "denied": 0, "cancelled": 0, "_waits": []},
        )
        r_entry["count"] += 1
        if status == "open":
            r_entry["open"] += 1
        elif outcome == "approved":
            r_entry["approved"] += 1
        elif outcome == "denied":
            r_entry["denied"] += 1
        elif outcome == "cancelled":
            r_entry["cancelled"] += 1
        if wait_val is not None and status != "open":
            r_entry["_waits"].append(wait_val)

        rp_entry = by_repo_acc.setdefault(
            rec_repo,
            {"repo": rec_repo, "count": 0, "open": 0, "approved": 0, "denied": 0, "cancelled": 0},
        )
        rp_entry["count"] += 1
        if status == "open":
            rp_entry["open"] += 1
        elif outcome == "approved":
            rp_entry["approved"] += 1
        elif outcome == "denied":
            rp_entry["denied"] += 1
        elif outcome == "cancelled":
            rp_entry["cancelled"] += 1

        scope_bucket = "ceo" if rec_role in ("ceo", "proactive") else "lane"
        pkey = (scope_bucket, rec_repo if scope_bucket == "lane" else "", pattern)
        p_entry = pattern_acc.setdefault(
            pkey,
            {
                "scope": scope_bucket,
                "repo": rec_repo if scope_bucket == "lane" else "",
                "pattern": pattern,
                "tool_kind": tool_kind,
                "count": 0,
                "open": 0,
                "approved": 0,
                "denied": 0,
                "cancelled": 0,
                "bypass_sandbox_count": 0,
                "roles": set(),
                "sample_action": "",
                "suggested_rule": "",
                "last_requested_at": 0.0,
                "_waits": [],
            },
        )
        p_entry["count"] += 1
        if status == "open":
            p_entry["open"] += 1
        elif outcome == "approved":
            p_entry["approved"] += 1
        elif outcome == "denied":
            p_entry["denied"] += 1
        elif outcome == "cancelled":
            p_entry["cancelled"] += 1
        if d.get("bypass_sandbox"):
            p_entry["bypass_sandbox_count"] += 1
        p_entry["roles"].add(rec_role)
        if action and not p_entry["sample_action"]:
            p_entry["sample_action"] = action
        if suggested and not p_entry["suggested_rule"]:
            p_entry["suggested_rule"] = suggested
        req_ts = float(d.get("requested_at") or 0.0)
        if req_ts > p_entry["last_requested_at"]:
            p_entry["last_requested_at"] = req_ts
        if wait_val is not None and status != "open":
            p_entry["_waits"].append(wait_val)

    by_role_rows: list[dict[str, Any]] = []
    for entry in sorted(by_role_acc.values(), key=lambda x: (-x["count"], x["role"])):
        waits = entry.pop("_waits")
        entry["avg_wait_s"] = round(sum(waits) / len(waits), 1) if waits else None
        entry["median_wait_s"] = round(statistics.median(waits), 1) if waits else None
        by_role_rows.append(entry)

    by_repo_rows = sorted(by_repo_acc.values(), key=lambda x: (-x["count"], x["repo"]))

    top_patterns: list[dict[str, Any]] = []
    candidate_rules: list[dict[str, Any]] = []

    for entry in sorted(pattern_acc.values(), key=lambda x: (-x["count"], -x["last_requested_at"], x["pattern"])):
        waits = entry.pop("_waits")
        roles_sorted = sorted(entry.pop("roles"))
        resolved_known = entry["approved"] + entry["denied"] + entry["cancelled"]
        approval_rate = round(entry["approved"] / resolved_known, 4) if resolved_known > 0 else None
        total_wait_s = round(sum(waits), 1) if waits else 0.0
        avg_wait_s = round(sum(waits) / len(waits), 1) if waits else None
        already_allowed, blocked_by_deny = _existing_rule_status(
            entry["suggested_rule"] or entry["pattern"],
            scope_bucket=entry["scope"],
            repo_name="" if entry["repo"] == "(hq)" else entry["repo"],
            perms_cfg=perms_cfg,
        )
        row = {
            **entry,
            "roles": roles_sorted,
            "approval_rate": approval_rate,
            "total_wait_s": total_wait_s,
            "avg_wait_s": avg_wait_s,
            "already_allowed": already_allowed,
            "blocked_by_deny": blocked_by_deny,
        }
        top_patterns.append(row)

        if (
            row["suggested_rule"]
            and not already_allowed
            and not blocked_by_deny
            and row["denied"] == 0
            and row["cancelled"] == 0
            and row["approved"] >= 1
            and (row["count"] >= min_candidate_count or total_wait_s >= 60.0)
        ):
            repo_clean = "" if row["repo"] in ("", "(hq)") else row["repo"]
            if row["scope"] == "ceo":
                target_section = "ceo.allow"
            elif repo_clean and repo_clean in (perms_cfg.get("repos") or {}):
                target_section = f"repos.{repo_clean}.allow"
            elif repo_clean and row["suggested_rule"].startswith(("command(./", "command(scripts/")):
                target_section = f"repos.{repo_clean}.allow"
            else:
                target_section = "lane.allow"
            candidate_rules.append(
                {
                    "rule": row["suggested_rule"],
                    "target_section": target_section,
                    "scope": row["scope"],
                    "repo": repo_clean,
                    "roles": roles_sorted,
                    "count": row["count"],
                    "approved": row["approved"],
                    "approval_rate": approval_rate,
                    "total_wait_s": total_wait_s,
                    "sample_action": row["sample_action"],
                    "rationale": (
                        f"Prompted {row['count']}x ({row['approved']} approved, 0 denied"
                        f"{f', {total_wait_s:.0f}s waited' if total_wait_s > 0 else ''}) "
                        f"for {', '.join(roles_sorted)}"
                        f"{f' in {repo_clean}' if repo_clean else ''}"
                    ),
                }
            )

    open_requests.sort(key=lambda d: float(d.get("requested_at") or 0.0))

    wait_summary = {
        "total": round(sum(all_waits), 1) if all_waits else 0.0,
        "avg": round(sum(all_waits) / len(all_waits), 1) if all_waits else None,
        "median": round(statistics.median(all_waits), 1) if all_waits else None,
        "p95": round(sorted(all_waits)[min(len(all_waits) - 1, int(len(all_waits) * 0.95))], 1) if all_waits else None,
    }

    return {
        "total_requests": len(records),
        "open_count": len(open_requests),
        "resolved_count": len(records) - len(open_requests),
        "by_outcome": dict(by_outcome),
        "by_tool_kind": dict(by_tool_kind),
        "by_role": by_role_rows,
        "by_repo": by_repo_rows,
        "wait_seconds": wait_summary,
        "top_patterns": top_patterns[:30],
        "candidate_rules": candidate_rules[:20],
        "open_requests": open_requests,
    }


def _fmt_sec(val: float | None) -> str:
    if val is None:
        return "n/a"
    s = int(round(float(val)))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m{rem:02d}s"
    h, rem_m = divmod(m, 60)
    return f"{h}h{rem_m:02d}m"


def render_permission_stats(report: Mapping[str, Any], *, candidates_only: bool = False) -> str:
    """Format permission stats and propose-only allowlist candidates for terminal output."""
    lines: list[str] = []
    total = int(report.get("total_requests") or 0)
    open_c = int(report.get("open_count") or 0)
    outcomes = report.get("by_outcome") or {}
    waits = report.get("wait_seconds") or {}

    if not candidates_only:
        lines.append(
            f"Permission prompts: total={total} open={open_c} "
            f"approved={int(outcomes.get('approved', 0))} "
            f"denied={int(outcomes.get('denied', 0))} "
            f"cancelled={int(outcomes.get('cancelled', 0))} "
            f"wait_total={_fmt_sec(waits.get('total'))} median={_fmt_sec(waits.get('median'))}"
        )
        by_role = report.get("by_role") or []
        if by_role:
            lines.append("")
            lines.append("By role:")
            for r in by_role:
                lines.append(
                    f"  {r['role']:<12} total={r['count']:<4} open={r['open']:<3} "
                    f"approved={r['approved']:<4} denied={r['denied']:<3} med_wait={_fmt_sec(r.get('median_wait_s'))}"
                )
        top_patterns = report.get("top_patterns") or []
        if top_patterns:
            lines.append("")
            lines.append("Top requested permissions:")
            for p in top_patterns[:15]:
                repo_lbl = f" [{p['repo']}]" if p.get("repo") else ""
                roles_lbl = ",".join(p.get("roles") or ())
                flag = " (in deny)" if p.get("blocked_by_deny") else (" (allowed)" if p.get("already_allowed") else "")
                lines.append(
                    f"  {p['count']:>3}x  {p['pattern']}{repo_lbl} ({roles_lbl}) "
                    f"appr={p['approved']} deny={p['denied']} wait={_fmt_sec(p.get('total_wait_s'))}{flag}"
                )

    candidates = report.get("candidate_rules") or []
    if lines:
        lines.append("")
    if candidates:
        lines.append("Candidate allowlist additions (propose-only — review before adding to permissions.json):")
        for c in candidates:
            lines.append(f"  [{c['target_section']}] {c['rule']}")
            lines.append(f"    {c['rationale']}")
    else:
        lines.append("Candidate allowlist additions: none (need repeated approved safe patterns).")
    return "\n".join(lines)
