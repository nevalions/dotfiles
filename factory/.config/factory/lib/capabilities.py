"""Host and per-repository capability probing for Master HQ fallback execution."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

from .beads import discover_local_bead_repos
from .git_freshness import RepoFreshness, probe_local_repo_freshness, probe_repo_freshness
from .herdr_backends import _probe_hc
from .kube_env import build_kubectl_env
from .repo_policy import RepoPolicy, effective_delivery_mode, resolve_repo_policy

DEFAULT_MIN_FREE_RAM_GB = 3.0
DEFAULT_MIN_FREE_DISK_GB = 10.0
HONCHO_PLACEHOLDER_KEYS: frozenset[str] = frozenset({"", "<YOUR_API_KEY>", "YOUR_API_KEY"})
_HONCHO_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

DEFAULT_PROBE_TOOLS: tuple[str, ...] = (
    "agy",
    "git",
    "bd",
    "hc",
    "python3",
    "node",
    "npm",
    "uv",
    "stow",
    "stylua",
    "docker",
    "kubectl",
    "helm",
    "flux",
    "ansible-playbook",
    "go",
    "cargo",
    "gh",
    "semgrep",
    "sops",
    "markdownlint-cli2",
)

CORE_HOST_TOOLS: tuple[str, ...] = ("agy", "git", "bd")

DEFAULT_REPO_REQUIREMENTS: dict[str, dict[str, Any]] = {
    "dotfiles": {
        "required_tools": ("python3", "stow"),
        "optional_tools": ("stylua",),
    },
    "kube-lvl47": {
        "required_tools": ("python3",),
        "optional_tools": ("kubectl", "helm", "flux", "docker", "semgrep", "sops"),
        "require_semgrep_socks": True,
    },
    "ci-images": {
        "required_tools": (),
        "optional_tools": ("docker",),
        "require_docker_unless_ci": True,
    },
    "ansible": {
        "required_tools": ("ansible-playbook",),
        "optional_tools": (),
    },
}


_DRM_VENDOR_NAMES: dict[str, str] = {
    "0x8086": "intel",
    "0x10de": "nvidia",
    "0x1002": "amd",
}


def probe_drm_gpus(drm_dir: Path = Path("/sys/class/drm")) -> dict[str, Any]:
    """Inspect sysfs DRM render nodes without subprocesses to identify GPU vendors and Intel QSV."""
    render_nodes: list[dict[str, str]] = []
    vendors: list[str] = []
    try:
        entries = sorted(drm_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return {
            "render_nodes": [],
            "gpu_vendors": [],
            "intel_qsv_capable": False,
            "nvidia_gpu": False,
        }
    for entry in entries:
        if not re.fullmatch(r"renderD\d+", entry.name):
            continue
        vendor_raw = ""
        device_raw = ""
        try:
            vendor_raw = (entry / "device" / "vendor").read_text(encoding="utf-8", errors="replace").strip().lower()
        except OSError:
            vendor_raw = ""
        try:
            device_raw = (entry / "device" / "device").read_text(encoding="utf-8", errors="replace").strip().lower()
        except OSError:
            device_raw = ""
        vendor_name = _DRM_VENDOR_NAMES.get(vendor_raw, vendor_raw)
        if vendor_name and vendor_name not in vendors:
            vendors.append(vendor_name)
        render_nodes.append(
            {
                "node": entry.name,
                "vendor_id": vendor_raw,
                "vendor": vendor_name,
                "device_id": device_raw,
            }
        )
    vendor_set = set(vendors)
    return {
        "render_nodes": render_nodes,
        "gpu_vendors": vendors,
        "intel_qsv_capable": "intel" in vendor_set,
        "nvidia_gpu": "nvidia" in vendor_set,
    }


@dataclass(frozen=True)
class HostResources:
    """Compact host compute and container readiness summary propagated in fleet snapshots."""

    cpu_count: int = 1
    free_ram_gb: float | None = None
    free_disk_gb: float | None = None
    docker_daemon_ok: bool | None = None
    docker_registry_auth: bool | None = None
    gpu_vendors: tuple[str, ...] = ()
    intel_qsv_capable: bool = False
    nvidia_gpu: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_count": int(self.cpu_count),
            "free_ram_gb": self.free_ram_gb,
            "free_disk_gb": self.free_disk_gb,
            "docker_daemon_ok": self.docker_daemon_ok,
            "docker_registry_auth": self.docker_registry_auth,
            "gpu_vendors": list(self.gpu_vendors),
            "intel_qsv_capable": bool(self.intel_qsv_capable),
            "nvidia_gpu": bool(self.nvidia_gpu),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> HostResources | None:
        if not isinstance(raw, Mapping) or not raw:
            return None
        try:
            cpu_count = max(1, int(raw.get("cpu_count") or 1))
        except (TypeError, ValueError):
            cpu_count = 1

        def _opt_float(val: Any) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        def _opt_bool(val: Any) -> bool | None:
            if isinstance(val, bool):
                return val
            return None

        raw_vendors = raw.get("gpu_vendors")
        vendors: list[str] = []
        if isinstance(raw_vendors, Sequence) and not isinstance(raw_vendors, (str, bytes)):
            for item in raw_vendors:
                v = str(item or "").strip().lower()
                if v and v not in vendors:
                    vendors.append(v)
        intel_qsv = _opt_bool(raw.get("intel_qsv_capable"))
        nvidia_gpu = _opt_bool(raw.get("nvidia_gpu"))
        return cls(
            cpu_count=cpu_count,
            free_ram_gb=_opt_float(raw.get("free_ram_gb")),
            free_disk_gb=_opt_float(raw.get("free_disk_gb")),
            docker_daemon_ok=_opt_bool(raw.get("docker_daemon_ok")),
            docker_registry_auth=_opt_bool(raw.get("docker_registry_auth")),
            gpu_vendors=tuple(vendors),
            intel_qsv_capable=("intel" in vendors) if intel_qsv is None else intel_qsv,
            nvidia_gpu=("nvidia" in vendors) if nvidia_gpu is None else nvidia_gpu,
        )


@dataclass(frozen=True)
class HostCapabilities:
    """Deterministic host-level runtime and resource readiness snapshot."""

    host_name: str
    capable: bool
    reasons: tuple[str, ...]
    hc_reachable: bool
    tools: dict[str, bool]
    free_ram_gb: float | None
    free_disk_gb: float | None
    cpu_count: int
    forgejo_token_present: bool
    kube_contexts: tuple[str, ...]
    kube_watch_ready: dict[str, bool]
    min_free_ram_gb: float = DEFAULT_MIN_FREE_RAM_GB
    min_free_disk_gb: float = DEFAULT_MIN_FREE_DISK_GB
    docker_daemon_ok: bool = True
    docker_registry_auth: bool = False
    honcho_key_present: bool = False
    honcho_plugin_present: bool = True
    semgrep_socks_ok: bool = True
    sops_age_key_present: bool = False
    agy_version: str = ""
    gpu_vendors: tuple[str, ...] = ()
    intel_qsv_capable: bool = False
    nvidia_gpu: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def host_resources_from_capabilities(caps: HostCapabilities | None) -> HostResources | None:
    """Build a `HostResources` summary from an existing `HostCapabilities` snapshot."""
    if caps is None:
        return None
    return HostResources(
        cpu_count=max(1, int(caps.cpu_count or 1)),
        free_ram_gb=caps.free_ram_gb,
        free_disk_gb=caps.free_disk_gb,
        docker_daemon_ok=caps.docker_daemon_ok,
        docker_registry_auth=caps.docker_registry_auth,
        gpu_vendors=tuple(caps.gpu_vendors),
        intel_qsv_capable=bool(caps.intel_qsv_capable),
        nvidia_gpu=bool(caps.nvidia_gpu),
    )


def probe_host_resources(
    *,
    worktrees_dir: Path | None = None,
    docker_config_file: Path | None = None,
    env: Mapping[str, str] | None = None,
    check_docker: bool = True,
    which_fn: Callable[[str], str | None] | None = None,
    cpu_count_fn: Callable[[], int | None] | None = None,
    ram_gb_fn: Callable[[], float | None] | None = None,
    disk_gb_fn: Callable[[Path | None], float | None] | None = None,
    drm_probe_fn: Callable[[], Mapping[str, Any]] | None = None,
    docker_probe_fn: Callable[[], bool] | None = None,
    docker_registry_auth_fn: Callable[[], bool] | None = None,
) -> HostResources:
    """Collect a lightweight local `HostResources` snapshot for routing and fleet discovery."""
    finder = which_fn or shutil.which
    active_env = env if env is not None else os.environ
    raw_cpu = cpu_count_fn() if cpu_count_fn is not None else os.cpu_count()
    try:
        cpu_count = max(1, int(raw_cpu or 1))
    except (TypeError, ValueError):
        cpu_count = 1
    free_ram = ram_gb_fn() if ram_gb_fn is not None else read_available_ram_gb()
    free_disk = disk_gb_fn(worktrees_dir) if disk_gb_fn is not None else read_free_disk_gb(worktrees_dir)
    drm_info = drm_probe_fn() if drm_probe_fn is not None else probe_drm_gpus()
    raw_vendors = drm_info.get("gpu_vendors") if isinstance(drm_info, Mapping) else ()
    vendors: list[str] = []
    if isinstance(raw_vendors, Sequence) and not isinstance(raw_vendors, (str, bytes)):
        for item in raw_vendors:
            v = str(item or "").strip().lower()
            if v and v not in vendors:
                vendors.append(v)
    intel_qsv = bool(drm_info.get("intel_qsv_capable", "intel" in vendors)) if isinstance(drm_info, Mapping) else False
    nvidia_gpu = bool(drm_info.get("nvidia_gpu", "nvidia" in vendors)) if isinstance(drm_info, Mapping) else False

    docker_ok: bool | None = None
    if docker_probe_fn is not None:
        docker_ok = bool(docker_probe_fn())
    elif check_docker:
        docker_ok = bool(finder("docker")) and probe_docker_daemon(which_fn=finder)

    if docker_registry_auth_fn is not None:
        docker_auth_ok: bool | None = bool(docker_registry_auth_fn())
    else:
        docker_auth_ok = has_docker_registry_auth(docker_config_file=docker_config_file, env=active_env)

    return HostResources(
        cpu_count=cpu_count,
        free_ram_gb=free_ram,
        free_disk_gb=free_disk,
        docker_daemon_ok=docker_ok,
        docker_registry_auth=docker_auth_ok,
        gpu_vendors=tuple(vendors),
        intel_qsv_capable=intel_qsv,
        nvidia_gpu=nvidia_gpu,
    )


@dataclass(frozen=True)
class RepoCapability:
    """Deterministic per-repository execution and delivery readiness verdict."""

    repo_name: str
    repo_path: str
    capable: bool
    reasons: tuple[str, ...]
    delivery_style: str = ""
    has_ci: bool = False
    has_beads: bool = False
    remote_url: str = ""
    remote_host: str = ""
    missing_tools: tuple[str, ...] = ()
    freshness: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_available_ram_gb(meminfo_path: Path = Path("/proc/meminfo")) -> float | None:
    """Return available system memory in GiB from `/proc/meminfo`, or None if unavailable."""
    try:
        text = meminfo_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    avail_kb: int | None = None
    free_kb: int | None = None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                avail_kb = int(parts[1])
                break
        elif line.startswith("MemFree:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                free_kb = int(parts[1])
    chosen = avail_kb if avail_kb is not None else free_kb
    if chosen is None:
        return None
    return round(chosen / (1024.0 * 1024.0), 2)


def read_free_disk_gb(path: Path | None = None) -> float | None:
    """Return free disk space in GiB for `path` (or `~/.herdr/worktrees` / home)."""
    target = path or (Path.home() / ".herdr" / "worktrees")
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return None
    return round(usage.free / (1024.0 ** 3), 2)


def has_forgejo_token(
    *,
    token_file: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when `FORGEJO_TOKEN` or `~/.config/forgejo/token` is present and non-empty."""
    active_env = os.environ if env is None else env
    if active_env.get("FORGEJO_TOKEN", "").strip():
        return True
    path = token_file or (Path.home() / ".config" / "forgejo" / "token")
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def has_sops_age_key(
    *,
    key_file: Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> bool:
    """Return True when `SOPS_AGE_KEY`, `SOPS_AGE_KEY_FILE`, or `~/.config/sops/age/keys.txt` is non-empty."""
    active_env = os.environ if env is None else env
    if active_env.get("SOPS_AGE_KEY", "").strip():
        return True
    env_key_file = active_env.get("SOPS_AGE_KEY_FILE", "").strip()
    if env_key_file:
        try:
            return bool(Path(env_key_file).expanduser().read_text(encoding="utf-8").strip())
        except OSError:
            return False
    base_home = (home or Path.home()).expanduser()
    path = key_file or (base_home / ".config" / "sops" / "age" / "keys.txt")
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _is_valid_honcho_key(value: Any) -> bool:
    return isinstance(value, str) and value.strip() not in HONCHO_PLACEHOLDER_KEYS


def _read_secure_env_value(path: Path, key_name: str) -> str:
    try:
        st = path.expanduser().lstat()
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o077) != 0:
        return ""
    try:
        lines = path.expanduser().read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    prefix = f"{key_name}="
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if line.startswith(prefix):
            val = line.split("=", 1)[1].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            return val.strip()
    return ""


def has_honcho_plugin(
    *,
    plugin_dir: Path | None = None,
    home: Path | None = None,
) -> bool:
    """Return True when the AGY Honcho MCP plugin files are installed locally."""
    base = (
        Path(plugin_dir).expanduser()
        if plugin_dir is not None
        else ((home or Path.home()).expanduser() / ".gemini" / "config" / "plugins" / "honcho")
    )
    return (base / "mcp_server.py").is_file() and (base / "mcp_config.json").is_file()


def has_honcho_api_key(
    *,
    env: Mapping[str, str] | None = None,
    env_files: Sequence[Path] | None = None,
    config_path: Path | None = None,
    home: Path | None = None,
) -> bool:
    """Return True when a non-placeholder HONCHO_API_KEY is available from env, 0600 .env, or 0600 ~/.honcho/config.json."""
    active_env = os.environ if env is None else env
    if _is_valid_honcho_key(active_env.get("HONCHO_API_KEY", "")):
        return True

    base_home = (home or Path.home()).expanduser()
    files = (
        tuple(Path(p) for p in env_files)
        if env_files is not None
        else (
            base_home / ".config" / "factory" / ".env",
            base_home / ".honcho" / ".env",
            base_home / ".codex" / ".env",
        )
    )
    for env_file in files:
        if _is_valid_honcho_key(_read_secure_env_value(env_file, "HONCHO_API_KEY")):
            return True

    cfg_path = (Path(config_path) if config_path is not None else (base_home / ".honcho" / "config.json")).expanduser()
    try:
        st = cfg_path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0:
        return False
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(cfg, Mapping):
        return False
    candidates: list[Any] = [cfg.get("apiKey")]
    auth = cfg.get("auth")
    if isinstance(auth, Mapping):
        candidates.append(auth.get("apiKey"))
    hosts = cfg.get("hosts")
    if isinstance(hosts, Mapping):
        for host_name in ("agy", "antigravity", "pi", "hermes"):
            host_cfg = hosts.get(host_name)
            if isinstance(host_cfg, Mapping):
                candidates.append(host_cfg.get("apiKey"))
        for host_cfg in hosts.values():
            if isinstance(host_cfg, Mapping):
                candidates.append(host_cfg.get("apiKey"))
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        expanded = _HONCHO_ENV_VAR_RE.sub(lambda m: str(active_env.get(m.group(1), "")), raw).strip()
        if _is_valid_honcho_key(expanded):
            return True
    return False


def list_kube_contexts(
    *,
    kubectl_binary: str = "kubectl",
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[str, ...]:
    """List configured kubectl context names without contacting clusters."""
    finder = which_fn or shutil.which
    if not finder(kubectl_binary):
        return ()
    try:
        if run_fn is not None:
            proc = run_fn([kubectl_binary, "config", "get-contexts", "-o", "name"], 3.0)
        else:
            proc = subprocess.run(
                [kubectl_binary, "config", "get-contexts", "-o", "name"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
                env=build_kubectl_env(),
            )
    except (OSError, subprocess.SubprocessError):
        return ()
    if proc.returncode != 0:
        return ()
    return tuple(line.strip() for line in (proc.stdout or "").splitlines() if line.strip())


def probe_docker_daemon(
    *,
    docker_binary: str = "docker",
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """Return True when the Docker CLI is installed and `docker info` reaches a daemon."""
    finder = which_fn or shutil.which
    if not finder(docker_binary):
        return False
    cmd = [docker_binary, "info", "--format", "{{.ServerVersion}}"]
    try:
        if run_fn is not None:
            proc = run_fn(cmd, 3.0)
        else:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _resolve_script_python(script_path: Path) -> str | None:
    try:
        first_line = script_path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        first_line = ""
    if first_line.startswith("#!"):
        interp = first_line[2:].strip().split()
        if interp:
            cand = Path(interp[0])
            if cand.name == "env" and len(interp) > 1:
                return interp[1]
            if cand.is_file():
                return str(cand)
    for sib in ("python3", "python"):
        cand = script_path.parent / sib
        if cand.is_file():
            return str(cand)
    return None


def probe_semgrep_socks_support(
    *,
    semgrep_binary: str = "semgrep",
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """Return False when a SOCKS proxy is configured and semgrep's Python lacks `pysocks` (`socks`)."""
    active_env = os.environ if env is None else env
    has_socks_proxy = any(
        "socks" in str(active_env.get(k) or "").lower()
        for k in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )
    if not has_socks_proxy:
        return True
    finder = which_fn or shutil.which
    semgrep_path = finder(semgrep_binary)
    if not semgrep_path:
        return True
    if run_fn is not None:
        try:
            proc = run_fn([semgrep_path, "-c", "import socks"], 2.0)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    raw_bin = Path(semgrep_path)
    if not raw_bin.exists():
        return True
    resolved_bin = raw_bin.resolve()
    interp = _resolve_script_python(resolved_bin)
    if not interp:
        return True
    try:
        proc = subprocess.run(
            [interp, "-c", "import socks"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _normalize_registry_host(entry: str) -> str:
    raw = (entry or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        return (urlparse(raw).hostname or "").lower()
    return raw.split("/", 1)[0].lower()


def has_docker_registry_auth(
    registry_host: str = "docker.butakov.su",
    *,
    docker_config_file: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when Docker config contains non-empty auth or helper config for `registry_host`."""
    active_env = os.environ if env is None else env
    if docker_config_file is not None:
        cfg_path = docker_config_file
    elif active_env.get("DOCKER_CONFIG", "").strip():
        cfg_path = Path(active_env["DOCKER_CONFIG"]).expanduser() / "config.json"
    else:
        cfg_path = Path.home() / ".docker" / "config.json"
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, Mapping):
        return False

    target = _normalize_registry_host(registry_host)
    creds_store = str(data.get("credsStore") or "").strip()
    cred_helpers = data.get("credHelpers")
    if isinstance(cred_helpers, Mapping):
        for host_key, helper in cred_helpers.items():
            if not str(helper or "").strip():
                continue
            if not target or _normalize_registry_host(str(host_key)) == target:
                return True

    auths = data.get("auths")
    if isinstance(auths, Mapping):
        for host_key, entry in auths.items():
            if target and _normalize_registry_host(str(host_key)) != target:
                continue
            if not isinstance(entry, Mapping):
                continue
            if (
                str(entry.get("auth") or "").strip()
                or str(entry.get("identitytoken") or "").strip()
                or creds_store
            ):
                return True
    return False


def _parse_remote_host_and_scheme(remote_url: str) -> tuple[str, str]:
    url = (remote_url or "").strip()
    if not url:
        return ("", "")
    if "://" in url:
        parsed = urlparse(url)
        return ((parsed.scheme or "").lower(), (parsed.hostname or "").lower())
    if ":" in url and not url.startswith("/"):
        head = url.split(":", 1)[0]
        host = head.split("@", 1)[-1].lower()
        return ("ssh", host)
    return ("local", "")


def _check_https_git_auth(
    remote_url: str,
    remote_host: str,
    *,
    repo_path: Path,
    forgejo_token_present: bool,
    env: Mapping[str, str] | None = None,
) -> bool:
    parsed = urlparse(remote_url)
    if parsed.username and parsed.password:
        return True
    if forgejo_token_present and remote_host and remote_host != "github.com":
        return True
    active_env = dict(os.environ if env is None else env)
    active_env["GIT_TERMINAL_PROMPT"] = "0"
    active_env["GCM_INTERACTIVE"] = "never"
    fill_input = f"protocol={parsed.scheme or 'https'}\nhost={remote_host}\n"
    if parsed.path:
        fill_input += f"path={parsed.path.lstrip('/')}\n"
    fill_input += "\n"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "credential", "fill"],
            input=fill_input,
            capture_output=True,
            text=True,
            timeout=3.0,
            env=active_env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _resolve_script_python(script_path: Path) -> str | None:
    try:
        first_line = script_path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        first_line = ""
    if first_line.startswith("#!"):
        interp = first_line[2:].strip().split()
        if interp:
            cand = Path(interp[0])
            if cand.name == "env" and len(interp) > 1:
                return interp[1]
            if cand.is_file():
                return str(cand)
    for sib in ("python3", "python"):
        cand = script_path.parent / sib
        if cand.is_file():
            return str(cand)
    return None


def probe_semgrep_socks_support(
    *,
    semgrep_binary: str = "semgrep",
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """Return False when a SOCKS proxy is configured and semgrep's Python lacks `pysocks` (`socks`)."""
    active_env = os.environ if env is None else env
    has_socks_proxy = any(
        "socks" in str(active_env.get(k) or "").lower()
        for k in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )
    if not has_socks_proxy:
        return True
    finder = which_fn or shutil.which
    semgrep_path = finder(semgrep_binary)
    if not semgrep_path:
        return True
    if run_fn is not None:
        try:
            proc = run_fn([semgrep_path, "-c", "import socks"], 2.0)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    raw_bin = Path(semgrep_path)
    if not raw_bin.exists():
        return True
    resolved_bin = raw_bin.resolve()
    interp = _resolve_script_python(resolved_bin)
    if not interp:
        return True
    try:
        proc = subprocess.run(
            [interp, "-c", "import socks"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    fields: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            fields[k.strip()] = v.strip()
    return bool(fields.get("password"))


def _check_ssh_git_auth(
    remote_host: str,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    active_env = os.environ if env is None else env
    if active_env.get("SSH_AUTH_SOCK", "").strip():
        try:
            proc = subprocess.run(
                ["ssh-add", "-l"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                return True
        except (OSError, subprocess.SubprocessError):
            pass

    base_home = (home or Path.home()).expanduser()
    ssh_dir = base_home / ".ssh"
    if remote_host and shutil.which("ssh"):
        try:
            proc = subprocess.run(
                ["ssh", "-G", remote_host],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
                    if line.lower().startswith("identityfile "):
                        raw_id = line.split(" ", 1)[1].strip()
                        cand = Path(raw_id).expanduser()
                        if cand.is_file():
                            return True
        except (OSError, subprocess.SubprocessError):
            pass

    for key_name in ("id_ed25519", "id_rsa", "id_ecdsa"):
        if (ssh_dir / key_name).is_file():
            return True
    return False


def check_git_push_auth(
    repo_path: Path,
    remote_url: str,
    *,
    forgejo_token_present: bool = False,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Non-interactively determine whether `repo_path` has push auth for `remote_url`."""
    scheme, host = _parse_remote_host_and_scheme(remote_url)
    if not scheme or scheme == "local":
        return (True, "")
    if scheme in ("http", "https"):
        if _check_https_git_auth(
            remote_url,
            host,
            repo_path=repo_path,
            forgejo_token_present=forgejo_token_present,
            env=env,
        ):
            return (True, "")
        return (False, "missing_git_push_auth")
    if scheme == "ssh":
        if _check_ssh_git_auth(host, home=home, env=env):
            return (True, "")
        return (False, "missing_git_push_auth")
    return (True, "")


def has_remote_factory_branch(repo_path: str | Path, issue_id: str) -> bool:
    """Return True if local git remote-tracking refs already contain `origin/factory/<slug>`."""
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_.") else "-" for ch in (issue_id or "").strip().lower()).strip("-")
    if not cleaned:
        return False
    ref = f"refs/remotes/origin/factory/{cleaned}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(Path(repo_path).expanduser()), "show-ref", "--verify", "--quiet", ref],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _resolve_script_python(script_path: Path) -> str | None:
    try:
        first_line = script_path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        first_line = ""
    if first_line.startswith("#!"):
        interp = first_line[2:].strip().split()
        if interp:
            cand = Path(interp[0])
            if cand.name == "env" and len(interp) > 1:
                return interp[1]
            if cand.is_file():
                return str(cand)
    for sib in ("python3", "python"):
        cand = script_path.parent / sib
        if cand.is_file():
            return str(cand)
    return None


def probe_semgrep_socks_support(
    *,
    semgrep_binary: str = "semgrep",
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """Return False when a SOCKS proxy is configured and semgrep's Python lacks `pysocks` (`socks`)."""
    active_env = os.environ if env is None else env
    has_socks_proxy = any(
        "socks" in str(active_env.get(k) or "").lower()
        for k in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )
    if not has_socks_proxy:
        return True
    finder = which_fn or shutil.which
    semgrep_path = finder(semgrep_binary)
    if not semgrep_path:
        return True
    if run_fn is not None:
        try:
            proc = run_fn([semgrep_path, "-c", "import socks"], 2.0)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    raw_bin = Path(semgrep_path)
    if not raw_bin.exists():
        return True
    resolved_bin = raw_bin.resolve()
    interp = _resolve_script_python(resolved_bin)
    if not interp:
        return True
    try:
        proc = subprocess.run(
            [interp, "-c", "import socks"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def probe_agy_version(
    *,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout_s: float = 3.0,
) -> str:
    """Return the installed `agy --version` string (e.g. '1.6.0'), or '' if unavailable."""
    finder = which_fn or shutil.which
    agy_bin = finder("agy")
    if not agy_bin:
        return ""
    runner = run_fn or subprocess.run
    try:
        proc = runner(
            [agy_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    first_non_empty = ""
    for line in (proc.stdout or "").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        if not first_non_empty:
            first_non_empty = cleaned
        m = re.search(r"\b(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?)\b", cleaned)
        if m:
            return m.group(1)
    return first_non_empty


def probe_host_capabilities(
    *,
    host_name: str = "",
    hc_binary: str = "hc",
    min_free_ram_gb: float = DEFAULT_MIN_FREE_RAM_GB,
    min_free_disk_gb: float = DEFAULT_MIN_FREE_DISK_GB,
    worktrees_dir: Path | None = None,
    kube_repo: Path | None = None,
    token_file: Path | None = None,
    docker_config_file: Path | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    hc_probe_fn: Callable[[str], bool] | None = None,
    ram_gb_fn: Callable[[], float | None] | None = None,
    disk_gb_fn: Callable[[Path | None], float | None] | None = None,
    kube_contexts_fn: Callable[[], Sequence[str]] | None = None,
    docker_probe_fn: Callable[[], bool] | None = None,
    docker_registry_auth_fn: Callable[[], bool] | None = None,
    honcho_plugin_dir: Path | None = None,
    honcho_env_files: Sequence[Path] | None = None,
    honcho_config_path: Path | None = None,
    honcho_key_fn: Callable[[], bool] | None = None,
    honcho_plugin_fn: Callable[[], bool] | None = None,
    require_honcho: bool | None = None,
    semgrep_socks_probe_fn: Callable[[], bool] | None = None,
    sops_age_key_file: Path | None = None,
    sops_age_key_fn: Callable[[], bool] | None = None,
    agy_version_fn: Callable[[], str] | None = None,
    drm_probe_fn: Callable[[], Mapping[str, Any]] | None = None,
) -> HostCapabilities:
    """Probe local host runtime, tools, resources, and credentials for Master fallback."""
    active_env = os.environ if env is None else env
    finder = which_fn or shutil.which
    tools: dict[str, bool] = {tool: bool(finder(tool)) for tool in DEFAULT_PROBE_TOOLS}
    hc_ok = bool(hc_probe_fn(hc_binary)) if hc_probe_fn is not None else _probe_hc(hc_binary)
    free_ram = ram_gb_fn() if ram_gb_fn is not None else read_available_ram_gb()
    free_disk = disk_gb_fn(worktrees_dir) if disk_gb_fn is not None else read_free_disk_gb(worktrees_dir)
    forgejo_ok = has_forgejo_token(token_file=token_file, env=active_env)
    contexts = tuple(kube_contexts_fn()) if kube_contexts_fn is not None else list_kube_contexts(which_fn=finder)
    docker_ok = (
        bool(docker_probe_fn())
        if docker_probe_fn is not None
        else (probe_docker_daemon(which_fn=finder) if tools.get("docker") else False)
    )
    docker_auth_ok = (
        bool(docker_registry_auth_fn())
        if docker_registry_auth_fn is not None
        else has_docker_registry_auth(docker_config_file=docker_config_file, env=active_env)
    )
    honcho_plugin_ok = (
        bool(honcho_plugin_fn())
        if honcho_plugin_fn is not None
        else has_honcho_plugin(plugin_dir=honcho_plugin_dir)
    )
    honcho_key_ok = (
        bool(honcho_key_fn())
        if honcho_key_fn is not None
        else has_honcho_api_key(env=active_env, env_files=honcho_env_files, config_path=honcho_config_path)
    )
    semgrep_socks_ok = (
        bool(semgrep_socks_probe_fn())
        if semgrep_socks_probe_fn is not None
        else probe_semgrep_socks_support(env=active_env, which_fn=finder)
    )
    sops_age_key_ok = (
        bool(sops_age_key_fn())
        if sops_age_key_fn is not None
        else has_sops_age_key(key_file=sops_age_key_file, env=active_env)
    )
    if agy_version_fn is not None:
        agy_ver = str(agy_version_fn() or "").strip()
    elif tools.get("agy"):
        resolved_agy = finder("agy")
        agy_ver = (
            probe_agy_version(which_fn=lambda _name: resolved_agy)
            if (resolved_agy and (which_fn is None or Path(resolved_agy).is_file()))
            else ""
        )
    else:
        agy_ver = ""
    cpu_count = os.cpu_count() or 1

    reasons: list[str] = []
    for tool in CORE_HOST_TOOLS:
        if not tools.get(tool):
            reasons.append(f"missing_tool:{tool}")
    if not hc_ok:
        reasons.append("hc_unreachable")
    if free_ram is not None and min_free_ram_gb > 0 and free_ram < min_free_ram_gb:
        reasons.append(f"low_ram:{free_ram:.1f}gb<{min_free_ram_gb:.1f}gb")
    if free_disk is not None and min_free_disk_gb > 0 and free_disk < min_free_disk_gb:
        reasons.append(f"low_disk:{free_disk:.1f}gb<{min_free_disk_gb:.1f}gb")
    strict_honcho = (
        bool(require_honcho)
        if require_honcho is not None
        else active_env.get("FACTORY_REQUIRE_HONCHO", "").strip().lower() in ("1", "true", "yes", "on")
    )
    if strict_honcho:
        if not honcho_plugin_ok:
            reasons.append("missing_honcho_plugin")
        if not honcho_key_ok:
            reasons.append("missing_honcho_api_key")

    kube_root = (kube_repo or (Path.home() / "code" / "kube-lvl47")).expanduser()
    has_cve_script = (kube_root / "scripts" / "cve-triage.py").is_file()
    kube_watch_ready = {
        "alerts": bool(tools.get("kubectl") and contexts),
        "renovate": bool(forgejo_ok),
        "cves": bool(tools.get("python3") and has_cve_script and (tools.get("kubectl") and contexts)),
    }

    drm_info = drm_probe_fn() if drm_probe_fn is not None else probe_drm_gpus()
    raw_gpu_vendors = drm_info.get("gpu_vendors") if isinstance(drm_info, Mapping) else ()
    gpu_vendors: list[str] = []
    if isinstance(raw_gpu_vendors, Sequence) and not isinstance(raw_gpu_vendors, (str, bytes)):
        for item in raw_gpu_vendors:
            v = str(item or "").strip().lower()
            if v and v not in gpu_vendors:
                gpu_vendors.append(v)
    intel_qsv_capable = (
        bool(drm_info.get("intel_qsv_capable", "intel" in gpu_vendors))
        if isinstance(drm_info, Mapping)
        else False
    )
    nvidia_gpu = (
        bool(drm_info.get("nvidia_gpu", "nvidia" in gpu_vendors))
        if isinstance(drm_info, Mapping)
        else False
    )

    return HostCapabilities(
        host_name=host_name.strip() or socket.gethostname(),
        capable=len(reasons) == 0,
        reasons=tuple(reasons),
        hc_reachable=hc_ok,
        tools=tools,
        free_ram_gb=free_ram,
        free_disk_gb=free_disk,
        cpu_count=cpu_count,
        forgejo_token_present=forgejo_ok,
        kube_contexts=contexts,
        kube_watch_ready=kube_watch_ready,
        min_free_ram_gb=min_free_ram_gb,
        min_free_disk_gb=min_free_disk_gb,
        docker_daemon_ok=docker_ok,
        docker_registry_auth=docker_auth_ok,
        honcho_key_present=honcho_key_ok,
        honcho_plugin_present=honcho_plugin_ok,
        semgrep_socks_ok=semgrep_socks_ok,
        sops_age_key_present=sops_age_key_ok,
        agy_version=agy_ver,
        gpu_vendors=tuple(gpu_vendors),
        intel_qsv_capable=intel_qsv_capable,
        nvidia_gpu=nvidia_gpu,
    )


def _git_origin_url(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def check_repo_capability(
    repo_path: str | Path,
    host_caps: HostCapabilities,
    *,
    requested_mode: str = "auto",
    repo_requirements: Mapping[str, Mapping[str, Any]] | None = None,
    policy_resolver: Callable[[str | Path], RepoPolicy] | None = None,
    git_auth_fn: Callable[[Path, str, bool], tuple[bool, str]] | None = None,
    require_beads: bool = True,
    probe_freshness: bool = True,
    fetch_freshness: bool = False,
    freshness_fn: Callable[[Path, str], RepoFreshness] | None = None,
) -> RepoCapability:
    """Check whether `host_caps` can execute and deliver Factory lanes for `repo_path`."""
    raw_path = Path(repo_path).expanduser()
    try:
        resolved = raw_path.resolve()
    except OSError:
        resolved = raw_path
    repo_name = resolved.name or str(resolved)
    reasons: list[str] = list(host_caps.reasons)

    if not resolved.is_dir():
        if "missing_repo" not in reasons:
            reasons.append("missing_repo")
        return RepoCapability(
            repo_name=repo_name,
            repo_path=str(resolved),
            capable=False,
            reasons=tuple(reasons),
        )

    beads_dir = resolved / ".beads"
    has_beads = beads_dir.is_dir() and not (beads_dir / "redirect").is_file()
    if require_beads and not has_beads:
        reasons.append("missing_beads")

    resolver = policy_resolver or resolve_repo_policy
    try:
        policy = resolver(resolved)
    except Exception:
        reasons.append("not_a_git_repo")
        return RepoCapability(
            repo_name=repo_name,
            repo_path=str(resolved),
            capable=False,
            reasons=tuple(reasons),
            has_beads=has_beads,
        )

    repo_name = policy.repo_name or repo_name
    delivery_mode = effective_delivery_mode(policy, requested_mode)
    remote_url = _git_origin_url(resolved)
    _scheme, remote_host = _parse_remote_host_and_scheme(remote_url)

    if delivery_mode not in ("local-only", "commit-only"):
        if policy.delivery_style == "pr_ci":
            if remote_host and remote_host != "github.com":
                if not host_caps.forgejo_token_present:
                    reasons.append("missing_forgejo_token")
            elif remote_host == "github.com":
                if not host_caps.tools.get("gh"):
                    reasons.append("missing_tool:gh")
        if remote_url:
            if git_auth_fn is not None:
                auth_ok, auth_reason = git_auth_fn(resolved, remote_url, host_caps.forgejo_token_present)
            else:
                auth_ok, auth_reason = check_git_push_auth(
                    resolved,
                    remote_url,
                    forgejo_token_present=host_caps.forgejo_token_present,
                )
            if not auth_ok:
                reasons.append(auth_reason or "missing_git_push_auth")

    merged_reqs: dict[str, Mapping[str, Any]] = dict(DEFAULT_REPO_REQUIREMENTS)
    if repo_requirements:
        for k, v in repo_requirements.items():
            if isinstance(v, Mapping):
                merged_reqs[str(k)] = v

    req = merged_reqs.get(repo_name) or {}
    missing_tools: list[str] = []
    for tool in req.get("required_tools") or ():
        tool_name = str(tool).strip()
        if not tool_name:
            continue
        if not host_caps.tools.get(tool_name, False):
            missing_tools.append(tool_name)
            reasons.append(f"missing_tool:{tool_name}")
        elif tool_name == "docker" and not host_caps.docker_daemon_ok:
            reasons.append("docker_daemon_unreachable")

    if req.get("require_docker_unless_ci") and not policy.has_ci:
        if not host_caps.tools.get("docker", False):
            if "docker" not in missing_tools:
                missing_tools.append("docker")
            reasons.append("missing_tool:docker")
        elif not host_caps.docker_daemon_ok:
            reasons.append("docker_daemon_unreachable")

    if (req.get("require_semgrep_socks") or (resolved / "scripts" / "semgrep-scan.sh").is_file()) and (
        host_caps.tools.get("semgrep", False) and not host_caps.semgrep_socks_ok
    ):
        reasons.append("missing_semgrep_pysocks")

    freshness_dict: dict[str, Any] | None = None
    if probe_freshness:
        try:
            rf = (
                freshness_fn(resolved, policy.default_branch)
                if freshness_fn is not None
                else probe_repo_freshness(
                    resolved,
                    default_branch=policy.default_branch,
                    fetch=fetch_freshness,
                    repo_name=repo_name,
                )
            )
            freshness_dict = rf.to_dict() if hasattr(rf, "to_dict") else dict(rf)
        except Exception:
            freshness_dict = None

    deduped_reasons = tuple(dict.fromkeys(reasons))
    return RepoCapability(
        repo_name=repo_name,
        repo_path=str(resolved),
        capable=len(deduped_reasons) == 0,
        reasons=deduped_reasons,
        delivery_style=policy.delivery_style,
        has_ci=policy.has_ci,
        has_beads=has_beads,
        remote_url=remote_url,
        remote_host=remote_host,
        missing_tools=tuple(missing_tools),
        freshness=freshness_dict,
    )


def _resolve_repo_hint(entry: str, home: Path | None = None) -> Path:
    base_home = (home or Path.home()).expanduser()
    raw = str(entry or "").strip()
    if "/" in raw or raw.startswith("~") or raw.startswith("."):
        return Path(raw).expanduser()
    if raw in ("dotfiles", "ansible"):
        return base_home / raw
    return base_home / "code" / raw


def evaluate_local_repo_capabilities(
    host_caps: HostCapabilities,
    *,
    repos: Sequence[str | Path] | None = None,
    extra_repos: Sequence[str | Path] = (),
    repo_requirements: Mapping[str, Mapping[str, Any]] | None = None,
    policy_resolver: Callable[[str | Path], RepoPolicy] | None = None,
    git_auth_fn: Callable[[Path, str, bool], tuple[bool, str]] | None = None,
    probe_freshness: bool = True,
    fetch_freshness: bool = False,
    freshness_fn: Callable[[Path, str], RepoFreshness] | None = None,
) -> list[RepoCapability]:
    """Evaluate capability for all discovered (or explicitly listed) local repositories."""
    if repos is not None:
        targets = [_resolve_repo_hint(str(p)) for p in repos]
    else:
        targets = discover_local_bead_repos()
        seen = {t.resolve() for t in targets if t.exists()}
        home_dotfiles = (Path.home() / "dotfiles").resolve()
        if home_dotfiles.is_dir() and home_dotfiles not in seen:
            targets = [home_dotfiles, *targets]
            seen.add(home_dotfiles)
        for extra in extra_repos:
            cand = _resolve_repo_hint(str(extra))
            norm = cand.resolve() if cand.exists() else cand
            if norm not in seen and cand not in targets:
                targets.append(cand)
                seen.add(norm)
    return [
        check_repo_capability(
            repo_path,
            host_caps,
            repo_requirements=repo_requirements,
            policy_resolver=policy_resolver,
            git_auth_fn=git_auth_fn,
            probe_freshness=probe_freshness,
            fetch_freshness=fetch_freshness,
            freshness_fn=freshness_fn,
        )
        for repo_path in targets
    ]


def evaluate_local_freshness(
    *,
    repos: Sequence[str | Path | tuple[str, Path]] | None = None,
    extra_repos: Sequence[str | Path] = (),
    wiki_dir: str | Path | None = None,
    fetch: bool = False,
    home: Path | None = None,
) -> list[RepoFreshness]:
    """Probe read-only git freshness for ~/dotfiles, ~/ansible, ~/code/*, and wiki."""
    return probe_local_repo_freshness(
        repos=repos,
        extra_repos=extra_repos,
        wiki_dir=wiki_dir,
        fetch=fetch,
        home=home,
    )


def _format_freshness_dict_label(raw: Mapping[str, Any] | None) -> str:
    if not isinstance(raw, Mapping):
        return "-"
    status = str(raw.get("status") or "")
    behind = raw.get("behind_count")
    ahead = raw.get("ahead_count")
    dirty = bool(raw.get("dirty"))
    parts: list[str] = []
    if status == "offline":
        if isinstance(behind, int) and behind > 0:
            parts.append(f"offline(behind {behind})")
        else:
            parts.append("offline")
    elif status == "no_remote":
        parts.append("no-remote")
    elif status == "error":
        parts.append("error")
    elif isinstance(behind, int) and behind > 0:
        parts.append(f"behind {behind}")
        if isinstance(ahead, int) and ahead > 0:
            parts.append(f"ahead {ahead}")
    elif isinstance(ahead, int) and ahead > 0:
        parts.append(f"ahead {ahead}")
    elif status:
        parts.append(status)
    else:
        parts.append("-")
    if dirty:
        parts.append("dirty")
    return ", ".join(parts)


def format_capabilities_text(
    host_caps: HostCapabilities,
    repo_caps: Sequence[RepoCapability],
    *,
    freshness: Sequence[RepoFreshness] | None = None,
) -> str:
    """Render a compact human-readable report for `factory-ctl fleet capabilities`."""
    status = "READY" if host_caps.capable else f"BLOCKED ({', '.join(host_caps.reasons)})"
    ram_str = f"{host_caps.free_ram_gb:.1f} GiB" if host_caps.free_ram_gb is not None else "unknown"
    disk_str = f"{host_caps.free_disk_gb:.1f} GiB" if host_caps.free_disk_gb is not None else "unknown"
    present_tools = [k for k, v in sorted(host_caps.tools.items()) if v]
    missing_tools = [k for k, v in sorted(host_caps.tools.items()) if not v]
    kw = host_caps.kube_watch_ready
    kw_str = ", ".join(f"{k}:{'ok' if v else 'no'}" for k, v in sorted(kw.items()))

    gpu_tokens: list[str] = []
    for vendor in host_caps.gpu_vendors:
        if vendor == "intel" and host_caps.intel_qsv_capable:
            gpu_tokens.append("intel(qsv)")
        else:
            gpu_tokens.append(vendor)
    if host_caps.intel_qsv_capable and "intel(qsv)" not in gpu_tokens:
        gpu_tokens.append("intel(qsv)")
    if host_caps.nvidia_gpu and "nvidia" not in gpu_tokens:
        gpu_tokens.append("nvidia")
    gpu_str = ",".join(gpu_tokens) if gpu_tokens else "none"

    agy_str = f", agy={host_caps.agy_version}" if host_caps.agy_version else ""
    lines = [
        f"Host: {host_caps.host_name}  |  Status: {status}",
        f"Resources: {host_caps.cpu_count} vCPU, RAM avail {ram_str} (min {host_caps.min_free_ram_gb:.1f}), Disk free {disk_str} (min {host_caps.min_free_disk_gb:.1f}), gpu={gpu_str}",
        f"Runtime: hc={'ok' if host_caps.hc_reachable else 'unreachable'}{agy_str}, docker_daemon={'ok' if host_caps.docker_daemon_ok else 'no'}, harbor_auth={'yes' if host_caps.docker_registry_auth else 'no'}, forgejo_token={'yes' if host_caps.forgejo_token_present else 'no'}, honcho_plugin={'yes' if host_caps.honcho_plugin_present else 'no'}, honcho_key={'yes' if host_caps.honcho_key_present else 'no'}, semgrep_socks={'ok' if host_caps.semgrep_socks_ok else 'missing_pysocks'}, sops_age_key={'yes' if host_caps.sops_age_key_present else 'no'}, kube_contexts={','.join(host_caps.kube_contexts) or 'none'}",
        f"Kube-Watch readiness: {kw_str}",
        f"Tools present: {', '.join(present_tools) or 'none'}",
        f"Tools missing: {', '.join(missing_tools) or 'none'}",
        "",
        f"{'REPO':<22} {'READY':<8} {'STYLE':<20} {'BEADS':<6} {'FRESHNESS':<24} DETAIL",
        "-" * 114,
    ]
    if not repo_caps:
        lines.append("(no local repositories found)")
    else:
        for rc in repo_caps:
            ready = "yes" if rc.capable else "no"
            beads_s = "yes" if rc.has_beads else "no"
            fresh_s = _format_freshness_dict_label(rc.freshness)
            detail = "ok" if rc.capable else ", ".join(rc.reasons)
            lines.append(
                f"{rc.repo_name[:22]:<22} {ready:<8} {(rc.delivery_style or '-')[:20]:<20} {beads_s:<6} {fresh_s[:24]:<24} {detail}"
            )
    if freshness:
        dotfiles_entry = next(
            (e for e in freshness if e.repo_name == "dotfiles" or Path(e.repo_path).name == "dotfiles"),
            None,
        )
        wiki_entry = next(
            (e for e in freshness if e.repo_name == "wiki" or Path(e.repo_path).name == "linroot-wiki-code"),
            None,
        )
        stale_other = sorted(
            [
                e
                for e in freshness
                if e is not dotfiles_entry
                and e is not wiki_entry
                and (e.needs_attention or e.dirty)
            ],
            key=lambda e: (0 if e.is_behind else 1, -(e.behind_count or 0), e.repo_name),
        )
        behind_total = sum(1 for e in freshness if e.is_behind)
        dirty_total = sum(1 for e in freshness if e.dirty)
        offline_total = sum(1 for e in freshness if e.is_offline)
        lines.extend(
            [
                "",
                f"Git Freshness (~/dotfiles, ~/code/*, wiki): {len(freshness)} repos | behind={behind_total}, dirty={dirty_total}, offline={offline_total}",
            ]
        )
        if dotfiles_entry is not None:
            lines.append(f"  dotfiles: {dotfiles_entry.summary_label()} ({dotfiles_entry.default_branch})")
            if dotfiles_entry.is_behind or dotfiles_entry.is_offline:
                lines.append(
                    "    note: safe fast-forward pulls run automatically in watch (only conflicts/divergence alert); manual sync: factory-ctl fleet sync-dotfiles"
                )
        if wiki_entry is not None:
            lines.append(f"  wiki:     {wiki_entry.summary_label()} ({wiki_entry.default_branch})")
        if stale_other:
            other_summary = ", ".join(f"{e.repo_name}={e.summary_label()}" for e in stale_other)
            lines.append(f"  repos:    {other_summary}")
        else:
            lines.append("  repos:    all clean & fresh")
    return "\n".join(lines)
