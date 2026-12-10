#!/usr/bin/env python3
"""pre_tool_call guard: forbid writes into the Obsidian vault's RO/ folder.

Policy (see <vault>/AGENTS.md): RO/ is read-only for agents; RW/ is read-write.
Obsidian itself runs as the same user, so this cannot be enforced with file
permissions without also breaking the app -- it is enforced here, per agent tool
call. Reads of RO/ are always allowed.

Wire protocol: JSON payload on stdin, JSON decision on stdout.
  {"decision": "block", "reason": "..."}   -> tool call refused
  {}                                        -> allow
"""
from __future__ import annotations

import ast
import json
import os
import re
import shlex
import sys

MESSAGE_PREFIX = "RO-GUARD: "
VAULT = os.path.realpath(
    os.path.expanduser(os.environ.get("OBSIDIAN_VAULT_PATH") or "~/vault/linroot-wiki-code")
)
RO_DIR = os.path.join(VAULT, "RO")

WRITE_TOOLS = {"write_file", "patch", "multi_edit", "str_replace_editor", "notebook_edit"}
SHELL_TOOLS = {"terminal", "shell", "bash", "run_command"}
CODE_TOOLS = {"execute_code", "python", "run_python"}

WRITE_VERBS = {
    "rm", "rmdir", "unlink", "shred", "mv", "cp", "touch", "mkdir", "ln",
    "truncate", "dd", "tee", "install", "rsync", "sed", "perl", "chmod",
    "chown", "chgrp", "setfacl", "patch", "unzip", "tar", "gzip", "zip",
    "git", "apply_patch", "sponge", "ed", "ex",
}
INTERPRETERS = {"python", "python3", "node", "ruby", "perl", "bash", "sh", "zsh", "eval", "exec"}
_WRAPPER_VERBS = {"command", "env", "nohup", "nice", "time"}
_XARGS_VALUE_FLAGS = {"-I", "-i", "-L", "-l", "-n", "-P", "-d", "-s", "-E", "-a", "-R"}
_INTERP_VALUE_FLAGS = {"-m", "-W", "-X", "-O"}
# git subcommands that only read
GIT_READONLY = {
    "status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files",
    "blame", "describe", "config", "cat-file", "shortlog", "tag", "fetch",
}
# git global options that consume a separate value argument
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
# tools that only read; anything else that reaches this guard is treated as a
# potential write and refused (fail closed)
READ_TOOLS = {
    "read_file", "search_files", "search_file", "list_files", "list_dir",
    "glob", "grep", "read", "cat", "search", "search_content", "get_definition",
    "read_lints", "preview_url", "view", "list", "ls",
}
# shell metacharacters/keywords that are never path arguments
_SHELL_OPERATORS = {
    "&&", "||", "|", ";", ";;", "&", ">", ">>", "<", "<<", "2>", "2>>",
    "2>&1", "&>", "&>>", "(", ")", "{", "}", "!",
    "if", "then", "else", "elif", "fi", "do", "done", "for", "while", "until",
    "in", "case", "esac", "time",
}
CODE_WRITE_PATTERNS = re.compile(
    r"""open\s*\([^)]*['"][wax]\+?['"]|\.write_text\s*\(|\.write_bytes\s*\(
      |os\.remove|os\.unlink|os\.rename|os\.replace|os\.rmdir|os\.makedirs|os\.mkdir
      |shutil\.(rmtree|move|copy|copy2|copyfile)|pathlib[^\n]*unlink|\.unlink\s*\(
      |sed\s+-i|>\s*\S*/RO/""",
    re.VERBOSE,
)

# --- execute_code inspection -------------------------------------------------
# Attribute/name of a call that can mutate the filesystem.
MUTATING_CALLS = {
    "write_text", "write_bytes", "unlink", "rmdir", "mkdir", "makedirs", "touch",
    "rename", "replace", "remove", "rmtree", "move", "copy", "copy2", "copyfile",
    "chmod", "chown", "truncate", "symlink", "link", "hardlink_to", "write",
    "writelines", "dump",
}
# Calls that run a shell/child process: arg 0 is the command.
EXEC_CALLS = {"system", "popen", "run", "call", "check_call", "check_output", "Popen", "run_command"}
READ_MODES = set("rbt")


def _literal(node) -> str | None:
    """String value of a literal / f-string-with-no-placeholders node, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        v = node.value
        return v.decode() if isinstance(v, bytes) else v
    if isinstance(node, ast.JoinedStr) and all(
        isinstance(getattr(v, "value", None), str) for v in node.values
    ):
        return "".join(str(getattr(v, "value", "")) for v in node.values)
    return None


def _looks_like_path(s: str) -> bool:
    return "/" in s or s.endswith(".md") or s.startswith("~")


def _mentions_ro(code: str) -> bool:
    """Does the snippet reference the RO folder -- absolute, relative, or as a path segment?"""
    if RO_DIR in code:
        return True
    return bool(re.search(r"""['"/\\]RO['"/\\]""", code) or re.search(r"""['"]RO['"]""", code))


def _cmd_from_argv(node) -> str | None:
    """Join a literal list/tuple argv (subprocess style) into a command string."""
    if isinstance(node, (ast.List, ast.Tuple)):
        parts = [_literal(el) for el in node.elts]
        if parts and all(isinstance(p, str) for p in parts):
            return " ".join(parts)  # type: ignore[arg-type]
    return _literal(node)


def _mode_writes(node) -> bool:
    """open() mode -- absent means read; any of wax+ writes."""
    lit = _literal(node)
    if lit is None:
        return True  # unknown mode: assume it writes
    return any(ch in lit for ch in "wax+")


def _ast_ro_risk(code: str) -> str | None:
    """Return a reason string when the snippet would write into RO/, else None."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None  # handled by the text fallback
    mentions_ro = _mentions_ro(code)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        args = list(node.args) + [kw.value for kw in node.keywords]

        # open(...) — only interesting when the mode writes
        if name == "open":
            mode = args[1] if len(args) > 1 else next(
                (kw.value for kw in node.keywords if kw.arg == "mode"), None
            )
            if mode is not None and not _mode_writes(mode):
                continue
            if mode is None and len(node.keywords) == 0 and len(args) < 2:
                continue  # plain read
            if mode is None:
                continue
            if args:
                lit = _literal(args[0])
                if lit is not None:
                    if inside_ro(lit, "") or lit.startswith(RO_DIR):
                        return f"open({lit!r}, write mode)"
                    continue
            if mentions_ro:
                return "open() with a non-literal path while RO/ is referenced"
            continue

        if name in ("eval", "exec", "compile"):
            if mentions_ro:
                return f"{name}() over dynamic code while RO/ is referenced"
            continue

        if name in EXEC_CALLS:
            cmd = _cmd_from_argv(args[0]) if args else None
            if cmd is None:
                if mentions_ro:
                    return f"{name}() with a non-literal command while RO/ is referenced"
                continue
            if not mentions_ro:
                continue
            tokens = cmd.split()
            write_verb = any(t in WRITE_VERBS or t in INTERPRETERS for t in tokens)
            touches_ro = RO_DIR in cmd or re.search(r"(^|[\s'\"=])RO/", cmd)
            if write_verb and touches_ro:
                return f"{name}() would run a writing command against RO/"
            continue

        if name not in MUTATING_CALLS:
            continue
        # A mutating call: does any literal argument land inside RO/?
        literals = [s for s in (_literal(a) for a in args) if isinstance(s, str)]
        receiver = func.value if isinstance(func, ast.Attribute) else None
        if receiver is not None:
            recv = _literal(receiver)
            if isinstance(recv, str):
                literals.append(recv)
        hit = next((s for s in literals if _looks_like_path(s) and (RO_DIR in s or inside_ro(s, ""))), None)
        if hit:
            return f"{name}() targets {hit!r} in RO/"
        if mentions_ro and not literals:
            return f"{name}() with a non-literal path while RO/ is referenced"
    return None


def block(reason: str) -> None:
    print(json.dumps({"decision": "block", "reason": MESSAGE_PREFIX + reason}))
    sys.exit(0)


def resolve(path: str, cwd: str) -> str:
    p = os.path.expanduser(str(path))
    if not os.path.isabs(p):
        p = os.path.join(cwd or os.getcwd(), p)
    # realpath on a non-existent leaf still normalises the parent; that is enough
    return os.path.realpath(p)


def inside_ro(path: str, cwd: str) -> bool:
    return resolve(path, cwd) == RO_DIR or resolve(path, cwd).startswith(RO_DIR + os.sep)


def check_path_tool(tool: str, args: dict) -> None:
    cwd = args.get("cwd") or ""
    candidates = []
    for key in ("path", "file_path", "file", "target", "target_file", "filename"):
        val = args.get(key)
        if isinstance(val, str) and val:
            candidates.append(val)
    if isinstance(args.get("paths"), list):
        candidates.extend([p for p in args["paths"] if isinstance(p, str)])
    for cand in candidates:
        if inside_ro(cand, cwd):
            block(
                f"{tool} refused: '{cand}' is inside {RO_DIR} (read-only for agents). "
                f"Read it, or write the change into {os.path.join(VAULT, 'RW')} instead."
            )


def shell_command_of(args: dict) -> str:
    for key in ("command", "cmd", "script", "input"):
        val = args.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _split_shell_segments_raw(command: str) -> list[tuple[str, str]]:
    """Split a shell command string into (segment, trailing_operator) tuples."""
    segments: list[tuple[str, str]] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(command[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if command[i:i + 2] in ("&&", "||", ";;"):
            op = command[i:i + 2]
            seg = "".join(buf).strip()
            if seg:
                segments.append((seg, op))
            buf = []
            i += 2
            continue
        if ch in ("|", ";", "\n") or (ch == "&" and (i == 0 or command[i - 1] not in (">", "<")) and (i + 1 >= n or command[i + 1] != ">")):
            seg = "".join(buf).strip()
            if seg:
                segments.append((seg, ch))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        segments.append((seg, ""))
    return segments


def _command_position_index(tokens: list[str]) -> int | None:
    """Return index of the leading command verb after env assignments and wrappers."""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("(", "{"):
            i += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            i += 1
            continue
        base = os.path.basename(tok)
        if base in _WRAPPER_VERBS:
            i += 1
            if base == "env":
                while i < len(tokens) and (tokens[i].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[i])):
                    i += 1
            continue
        return i
    return None


def _git_subcommand(tokens: list[str], start: int = 0) -> str | None:
    """First non-option token after 'git' at `start` (the subcommand), else None."""
    if start >= len(tokens) or os.path.basename(tokens[start]) != "git":
        return None
    i = start + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            continue
        if tok.startswith("-"):
            i += 2 if tok in GIT_OPTIONS_WITH_VALUE else 1
            continue
        return tok
    return None


def _find_write(tokens: list[str]) -> bool:
    """Does a `find` invocation delete or exec a write command?"""
    cmd_idx = _command_position_index(tokens)
    if cmd_idx is None or os.path.basename(tokens[cmd_idx]) != "find":
        return False
    if "-delete" in tokens[cmd_idx + 1:]:
        return True
    for i in range(cmd_idx + 1, len(tokens)):
        tok = tokens[i]
        if tok in ("-exec", "-execdir", "-ok", "-okdir") and i + 1 < len(tokens):
            target = os.path.basename(tokens[i + 1])
            if target in WRITE_VERBS or target in INTERPRETERS:
                return True
    return False


def _xargs_write(tokens: list[str]) -> bool:
    """Does an `xargs` invocation run a write command or interpreter?"""
    cmd_idx = _command_position_index(tokens)
    if cmd_idx is None or os.path.basename(tokens[cmd_idx]) != "xargs":
        return False
    i = cmd_idx + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in _XARGS_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if i >= len(tokens):
        return False
    target = os.path.basename(tokens[i])
    if target == "git":
        sub = _git_subcommand(tokens, i)
        return sub is not None and sub not in GIT_READONLY
    return target in WRITE_VERBS or target in INTERPRETERS


def _strip_quotes_mask(command: str) -> str:
    """Replace quoted literal contents with spaces so regexes inspect only unquoted shell syntax."""
    out: list[str] = []
    quote: str | None = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n:
                out.extend((" ", " "))
                i += 2
                continue
            if ch == quote:
                quote = None
            out.append(" ")
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(" ")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _redirect_into_ro(command: str, cwd: str) -> bool:
    """True when an unquoted shell `>` / `>>` redirection targets RO/."""
    unquoted = _strip_quotes_mask(command)
    for m in re.finditer(r"(?:^|[\s(;&|])(?:\d+|&)?>>?\s*", unquoted):
        rest = command[m.end():].lstrip()
        if not rest:
            continue
        if rest[0] in "'\"":
            quote = rest[0]
            end = rest.find(quote, 1)
            if end == -1:
                continue
            target = rest[1:end]
        else:
            mm = re.match(r"([^\s|;&<>()]+)", rest)
            if not mm:
                continue
            target = mm.group(1)
        target = target.strip()
        if not target:
            continue
        if target in ("/dev/null", "&1", "&2") or target.startswith("&"):
            continue
        if inside_ro(target, cwd):
            return True
    return False


def _resolve_ro_references(tokens: list, cwd: str):
    """Resolve plausible path tokens (including symlink aliases and key=path) into RO/."""
    ro_tokens = []
    cd_into_ro = False
    for idx, tok in enumerate(tokens):
        if tok in ("cd", "pushd") and idx + 1 < len(tokens):
            if inside_ro(tokens[idx + 1], cwd):
                cd_into_ro = True
            continue
        t = tok
        if len(t) >= 2 and t[0] == t[-1] and t[0] in "'\"":
            t = t[1:-1]
        if not t or t in _SHELL_OPERATORS:
            continue
        if "=" in t:
            _, rhs = t.split("=", 1)
            if rhs and inside_ro(rhs, cwd):
                ro_tokens.append(rhs)
            if t.startswith("-"):
                continue
        if t.startswith("-"):
            continue
        if inside_ro(t, cwd):
            ro_tokens.append(t)
    return ro_tokens, cd_into_ro


def _awk_system_write(command: str, cwd: str) -> bool:
    """Does an awk `system()` call or quoted `>`/`>>` redirection write into RO/?"""
    for m in re.finditer(r"system\s*\(\s*(['\"])(.*?)\1\s*\)", command):
        payload = m.group(2)
        if _shell_script_writes_ro(payload, cwd):
            return True
    for m in re.finditer(r">>\s*(['\"])([^'\"]+)\1|>\s*(['\"])([^'\"]+)\3", command):
        target = (m.group(2) or m.group(4) or "").strip()
        if target and target not in ("/dev/null", "&1", "&2") and not target.startswith("&"):
            if inside_ro(target, cwd):
                return True
    return False


def _segment_writes_ro(
    segment: str, cwd: str, inherited_ro_cwd: bool, piped_ro_input: bool
) -> tuple[bool, bool, bool]:
    """Evaluate one shell segment; return (writes_ro, ends_in_ro_cwd, emits_ro_refs)."""
    try:
        tokens = shlex.split(segment, comments=False)
    except ValueError:
        tokens = segment.split()

    ro_tokens, cd_into_ro = _resolve_ro_references(tokens, cwd)
    effective_ro_cwd = inherited_ro_cwd or inside_ro(cwd, cwd) or cd_into_ro
    redirect_into_ro = _redirect_into_ro(segment, cwd)

    cmd_idx = _command_position_index(tokens)
    cmd_name = os.path.basename(tokens[cmd_idx]) if cmd_idx is not None else ""
    write_verb = False
    if cmd_name == "git":
        git_sub = _git_subcommand(tokens, cmd_idx)
        write_verb = git_sub is not None and git_sub not in GIT_READONLY
    elif cmd_name in WRITE_VERBS:
        write_verb = True

    awk_write = _awk_system_write(segment, cwd) if cmd_name == "awk" else False
    xargs_write = _xargs_write(tokens)
    has_write = write_verb or _find_write(tokens) or xargs_write or awk_write
    target_is_ro = bool(
        ro_tokens
        or redirect_into_ro
        or effective_ro_cwd
        or awk_write
        or (xargs_write and piped_ro_input)
    )
    emits_ro = bool(ro_tokens or effective_ro_cwd or piped_ro_input)
    return bool(has_write or redirect_into_ro) and target_is_ro, effective_ro_cwd, emits_ro


def _shell_script_writes_ro(command: str, cwd: str) -> bool:
    """Does a shell command string write into RO/?"""
    inherited_ro_cwd = inside_ro(cwd, cwd)
    piped_ro_input = False
    for segment, op in _split_shell_segments_raw(command):
        writes, inherited_ro_cwd, emits_ro = _segment_writes_ro(
            segment, cwd, inherited_ro_cwd, piped_ro_input
        )
        if writes:
            return True
        piped_ro_input = emits_ro if op == "|" else False
    return False


def _interpreter_payloads(command: str):
    """Yield (interpreter, payload) for `interp [flags] -c/-e payload` and `eval`/`exec`."""
    for segment, _op in _split_shell_segments_raw(command):
        try:
            tokens = shlex.split(segment, comments=False)
        except ValueError:
            tokens = segment.split()
        cmd_idx = _command_position_index(tokens)
        if cmd_idx is None:
            continue
        base = os.path.basename(tokens[cmd_idx])
        if base not in INTERPRETERS:
            continue
        if base in ("eval", "exec"):
            if cmd_idx + 1 < len(tokens):
                yield (base, " ".join(tokens[cmd_idx + 1:]))
            continue
        i = cmd_idx + 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                break
            if tok in ("-c", "-e", "--eval"):
                if i + 1 < len(tokens):
                    yield (base, tokens[i + 1])
                break
            if tok in _INTERP_VALUE_FLAGS:
                i += 2
                continue
            if tok.startswith("-") and len(tok) > 2 and ("c" in tok[1:] and base in ("python", "python3", "bash", "sh", "zsh")):
                if i + 1 < len(tokens):
                    yield (base, tokens[i + 1])
                break
            if tok.startswith("-"):
                i += 1
                continue
            break


def _payload_writes_ro(interpreter: str, payload: str, cwd: str) -> bool:
    """Does an interpreter one-liner payload write into RO/?"""
    if interpreter in ("python", "python3") and _ast_ro_risk(payload) is not None:
        return True
    if interpreter in ("bash", "sh", "zsh", "eval", "exec") and _shell_script_writes_ro(payload, cwd):
        return True
    return bool(_mentions_ro(payload) and CODE_WRITE_PATTERNS.search(payload))


def check_shell(args: dict) -> None:
    command = shell_command_of(args)
    if not command:
        return
    cwd = args.get("cwd") or os.getcwd()

    if _shell_script_writes_ro(command, cwd):
        block(
            "terminal refused: this command would modify "
            f"{RO_DIR} (read-only for agents). Reads are fine; put the write in "
            f"{os.path.join(VAULT, 'RW')} or ask the user to change RO/ by hand."
        )

    for interpreter, payload in _interpreter_payloads(command):
        if _payload_writes_ro(interpreter, payload, cwd):
            block(
                f"terminal refused: {interpreter} -c payload would modify "
                f"{RO_DIR} (read-only for agents). Do the write in RW/ instead."
            )


def check_code(args: dict) -> None:
    code = args.get("code") or ""
    if not isinstance(code, str) or not code:
        return
    reason = _ast_ro_risk(code)
    if reason is None and _mentions_ro(code):
        # Unparseable snippet or context we could not resolve: fall back to the
        # narrower text heuristic (write operations only, no blanket exec match).
        if CODE_WRITE_PATTERNS.search(code):
            reason = "snippet contains a write operation while RO/ is referenced"
    if reason:
        block(f"execute_code refused: {reason}. Do the write in RW/ instead.")


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        block("invalid JSON payload on stdin; refusing by default")
        return
    if not isinstance(payload, dict):
        block("payload must be a JSON object; refusing by default")
        return

    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool:
        block(f"unknown tool_name {tool!r}; refusing to allow a write by default")
        return
    raw = payload.get("tool_input")
    if raw is None:
        raw = payload.get("args")
    args = raw if isinstance(raw, dict) else {}
    if not args.get("cwd") and payload.get("cwd"):
        args.setdefault("cwd", payload["cwd"])

    is_write_tool = tool in WRITE_TOOLS or tool in SHELL_TOOLS or tool in CODE_TOOLS
    if is_write_tool and not isinstance(raw, dict):
        block(f"{tool} refused: tool_input must be a JSON object (fail closed)")
        return

    if tool in WRITE_TOOLS:
        check_path_tool(tool, args)
    elif tool in SHELL_TOOLS:
        check_shell(args)
    elif tool in CODE_TOOLS:
        check_code(args)
    elif tool in READ_TOOLS:
        pass
    else:
        block(f"unknown tool_name {tool!r}; refusing to allow a write by default")

    print("{}")


if __name__ == "__main__":
    main()
