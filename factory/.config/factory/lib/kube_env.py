from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Sequence

DEFAULT_KUBECONFIG_FILENAMES: tuple[str, ...] = ("config", "vas-tunnel.conf")


def _canonical_kubeconfig_key(entry: str) -> str:
    expanded = os.path.expanduser(entry)
    try:
        return os.path.realpath(expanded)
    except OSError:
        return os.path.normpath(expanded)


def _resolve_base_home(base_env: Mapping[str, str], *, env_provided: bool, home: Path | None) -> Path:
    if home is not None:
        return home
    if env_provided:
        env_home = base_env.get("HOME", "")
        if env_home:
            return Path(env_home)
    return Path.home()


def resolve_effective_kubeconfig(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
    default_files: Sequence[Path] | None = None,
) -> str | None:
    base_env = os.environ if env is None else env
    base_home = _resolve_base_home(base_env, env_provided=env is not None, home=home)

    entries: list[str] = []
    seen: set[str] = set()

    raw_kubeconfig = base_env.get("KUBECONFIG", "")
    for raw_entry in raw_kubeconfig.split(os.pathsep):
        if not raw_entry.strip():
            continue
        key = _canonical_kubeconfig_key(raw_entry)
        if key in seen:
            continue
        seen.add(key)
        entries.append(raw_entry)

    candidates: tuple[Path, ...] = (
        tuple(default_files)
        if default_files is not None
        else tuple(base_home / ".kube" / name for name in DEFAULT_KUBECONFIG_FILENAMES)
    )
    for candidate in candidates:
        try:
            if not (candidate.is_file() and os.access(candidate, os.R_OK)):
                continue
        except OSError:
            continue
        candidate_str = str(candidate)
        key = _canonical_kubeconfig_key(candidate_str)
        if key in seen:
            continue
        seen.add(key)
        entries.append(candidate_str)

    return os.pathsep.join(entries) if entries else None


def build_kubectl_env(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
    default_files: Sequence[Path] | None = None,
) -> dict[str, str]:
    out = dict(os.environ if env is None else env)
    effective = resolve_effective_kubeconfig(out, home=home, default_files=default_files)
    if effective:
        out["KUBECONFIG"] = effective
    return out
