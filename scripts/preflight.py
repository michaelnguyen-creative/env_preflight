#!/usr/bin/env python3
"""
Pluggable Environment & Workspace Preflight Checker.

Zero-dependency Python 3 utility packaged as an Antigravity Agent Skill.
Inspects host OS, hardware (CPU/RAM/Disk/GPU), toolchains, target Python
environments (venv/uv/conda/mamba/poetry/system), Git & directory structure,
plus project-defined custom checks and external Python check plugins.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Data Models & Plugin Registry
# ---------------------------------------------------------------------------

STATUS_ORDER = {"PASS": 0, "WARN": 1, "FAIL": 2}

DEFAULT_IGNORE_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    "target",
    ".idea",
    ".vscode",
}

DEFAULT_TOOLS_TO_PROBE = [
    "git",
    "python3",
    "pip",
    "uv",
    "conda",
    "mamba",
    "micromamba",
    "poetry",
    "pixi",
    "node",
    "npm",
    "gcc",
    "g++",
    "cmake",
    "make",
    "rustc",
    "cargo",
    "go",
    "docker",
    "tmux",
]

MANIFEST_FILES = [
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "setup.cfg",
    "environment.yml",
    "environment.yaml",
    "Pipfile",
    "package.json",
    "tsconfig.json",
    "Cargo.toml",
    "go.mod",
    "CMakeLists.txt",
    "Makefile",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    ".gitignore",
    ".env",
    ".env.example",
    ".preflight.json",
]

CONDA_ROOT_CANDIDATES = [
    Path.home() / "miniconda3",
    Path.home() / "miniforge3",
    Path.home() / "mambaforge",
    Path.home() / "anaconda3",
    Path.home() / ".conda",
    Path("/opt/conda"),
    Path("/opt/miniconda3"),
    Path("/opt/miniforge3"),
]

PYTHON_PROBE_SNIPPET = r"""
import importlib.metadata, importlib.util, json, platform, sys
pkgs = json.loads(sys.argv[1])
found = {}
for p in pkgs:
    ver = None
    try:
        ver = importlib.metadata.version(p)
    except importlib.metadata.PackageNotFoundError:
        spec = importlib.util.find_spec(p.replace("-", "_"))
        if spec is not None:
            ver = "installed"
    found[p] = ver
print(json.dumps({
    "executable": sys.executable,
    "version": platform.python_version(),
    "prefix": sys.prefix,
    "base_prefix": getattr(sys, "base_prefix", sys.prefix),
    "packages": found,
}))
"""


@dataclass
class Issue:
    level: str  # "WARN" | "FAIL"
    message: str
    hint: str = ""


@dataclass
class CheckResult:
    name: str
    status: str  # "PASS" | "WARN" | "FAIL"
    summary: str
    details: Dict[str, Any] = field(default_factory=dict)
    issues: List[Issue] = field(default_factory=list)


CheckFn = Callable[[Dict[str, Any]], CheckResult]
CHECK_REGISTRY: Dict[str, Tuple[str, CheckFn]] = {}


def register_check(name: str, description: str) -> Callable[[CheckFn], CheckFn]:
    def decorator(fn: CheckFn) -> CheckFn:
        CHECK_REGISTRY[name] = (description, fn)
        return fn

    return decorator


# ---------------------------------------------------------------------------
# Utility Helpers
# ---------------------------------------------------------------------------


def run_cmd(
    cmd: List[str] | str,
    cwd: Optional[Path] = None,
    timeout: int = 4,
    shell: bool = False,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
            shell=shell,
            env=env,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "command not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as exc:
        return 1, "", str(exc)


def parse_version_tuple(version_str: str) -> Tuple[int, ...]:
    match = re.search(r"(\d+(?:\.\d+)+)", version_str)
    if not match:
        return ()
    return tuple(int(p) for p in match.group(1).split("."))


def bytes_to_gb(num_bytes: int) -> float:
    return round(num_bytes / (1024 ** 3), 2)


def compute_status(issues: List[Issue]) -> str:
    if any(i.level == "FAIL" for i in issues):
        return "FAIL"
    if any(i.level == "WARN" for i in issues):
        return "WARN"
    return "PASS"


def detect_linux_distro() -> Optional[str]:
    os_release = Path("/etc/os-release")
    if not os_release.is_file():
        return None
    data: Dict[str, str] = {}
    try:
        for line in os_release.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip().strip('"')
    except OSError:
        return None
    return data.get("PRETTY_NAME") or data.get("NAME")


def detect_runtime_env() -> List[str]:
    flags: List[str] = []
    if Path("/.dockerenv").exists():
        flags.append("docker")
    if Path("/run/.containerenv").exists():
        flags.append("podman/container")
    try:
        proc_version = Path("/proc/version").read_text(encoding="utf-8", errors="replace").lower()
        if "microsoft" in proc_version or "wsl" in proc_version:
            flags.append("wsl")
    except OSError:
        pass
    if os.environ.get("SSH_CONNECTION"):
        flags.append("ssh")
    if os.environ.get("TMUX"):
        flags.append("tmux")
    return flags


def read_memory_info() -> Dict[str, Optional[float]]:
    mem_total_gb: Optional[float] = None
    mem_avail_gb: Optional[float] = None
    swap_total_gb: Optional[float] = None

    proc_mem = Path("/proc/meminfo")
    if proc_mem.is_file():
        parsed: Dict[str, int] = {}
        try:
            for line in proc_mem.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split(":")
                if len(parts) == 2:
                    key = parts[0].strip()
                    val_parts = parts[1].strip().split()
                    if val_parts and val_parts[0].isdigit():
                        parsed[key] = int(val_parts[0]) * 1024  # kB -> bytes
            if "MemTotal" in parsed:
                mem_total_gb = bytes_to_gb(parsed["MemTotal"])
            if "MemAvailable" in parsed:
                mem_avail_gb = bytes_to_gb(parsed["MemAvailable"])
            elif "MemFree" in parsed:
                mem_avail_gb = bytes_to_gb(parsed["MemFree"])
            if "SwapTotal" in parsed:
                swap_total_gb = bytes_to_gb(parsed["SwapTotal"])
        except OSError:
            pass
    elif sys.platform == "darwin":
        rc, out, _ = run_cmd(["sysctl", "-n", "hw.memsize"])
        if rc == 0 and out.isdigit():
            mem_total_gb = bytes_to_gb(int(out))
    elif hasattr(os, "sysconf"):
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            phys_pages = os.sysconf("SC_PHYS_PAGES")
            if isinstance(page_size, int) and isinstance(phys_pages, int):
                mem_total_gb = bytes_to_gb(page_size * phys_pages)
        except (ValueError, OSError):
            pass

    return {
        "ram_total_gb": mem_total_gb,
        "ram_available_gb": mem_avail_gb,
        "swap_total_gb": swap_total_gb,
    }


def read_cpu_model() -> str:
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        try:
            for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    if sys.platform == "darwin":
        rc, out, _ = run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"])
        if rc == 0 and out:
            return out
    return platform.processor() or platform.machine() or "unknown"


def probe_gpu() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "detected": False,
        "vendor": None,
        "devices": [],
        "cuda_version": None,
    }
    if shutil.which("nvidia-smi"):
        rc, out, _ = run_cmd(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader",
            ]
        )
        if rc == 0 and out:
            info["detected"] = True
            info["vendor"] = "NVIDIA"
            for line in out.splitlines():
                cols = [c.strip() for c in line.split(",")]
                if len(cols) >= 3:
                    info["devices"].append(
                        {"name": cols[0], "memory": cols[1], "driver": cols[2]}
                    )
                elif line.strip():
                    info["devices"].append({"raw": line.strip()})
    if shutil.which("nvcc"):
        rc, out, _ = run_cmd(["nvcc", "--version"])
        if rc == 0:
            m = re.search(r"release\s+([\d.]+)", out)
            if m:
                info["cuda_version"] = m.group(1)
    if not info["detected"] and shutil.which("rocm-smi"):
        rc, out, _ = run_cmd(["rocm-smi", "--showproductname"])
        if rc == 0 and out:
            info["detected"] = True
            info["vendor"] = "AMD"
            info["devices"].append({"raw": out.splitlines()[0]})
    return info


def probe_tool_version(tool: str) -> Optional[Dict[str, str]]:
    path = shutil.which(tool)
    if not path:
        return None
    version_flag = "--version"
    if tool == "go":
        version_flag = "version"
    elif tool == "tmux":
        version_flag = "-V"
    rc, out, err = run_cmd([tool, version_flag], timeout=3)
    raw = out or err
    first_line = raw.splitlines()[0].strip() if raw else ("available" if rc == 0 else "unknown")
    return {"path": path, "version": first_line}


def check_python_package(pkg: str) -> Tuple[bool, Optional[str]]:
    try:
        ver = importlib.metadata.version(pkg)
        return True, ver
    except importlib.metadata.PackageNotFoundError:
        pass
    normalized = pkg.replace("-", "_")
    spec = importlib.util.find_spec(normalized)
    if spec is not None:
        return True, "installed"
    return False, None


# ---------------------------------------------------------------------------
# Multi-Manager Python Environment Resolution (venv / uv / conda / poetry)
# ---------------------------------------------------------------------------


def _python_in_env_dir(env_dir: Path) -> Optional[Path]:
    if env_dir.is_file():
        return env_dir
    for rel in (
        Path("bin/python"),
        Path("bin/python3"),
        Path("Scripts/python.exe"),
        Path("python.exe"),
    ):
        cand = env_dir / rel
        if cand.is_file():
            return cand
    return None


def _env_prefix_from_python(py_exe: Path) -> Path:
    parent = py_exe.parent
    if parent.name in ("bin", "Scripts"):
        return parent.parent
    return parent


def _classify_python_env(py_exe: Path, allow_conda_base: bool = False) -> Dict[str, Any]:
    prefix = _env_prefix_from_python(py_exe)
    env_type = "system"
    env_name = "system"
    is_isolated = False

    if (prefix / "conda-meta").is_dir():
        is_base = (
            (prefix / "condabin").is_dir()
            or (prefix / "envs").is_dir()
            or prefix.name in ("miniconda3", "miniforge3", "mambaforge", "anaconda3", "conda")
            or (
                os.environ.get("CONDA_PREFIX")
                and Path(os.environ["CONDA_PREFIX"]).resolve() == prefix.resolve()
                and os.environ.get("CONDA_DEFAULT_ENV") == "base"
            )
        )
        if is_base:
            env_type = "conda-base"
            env_name = "base"
            is_isolated = allow_conda_base
        else:
            env_type = "conda"
            env_name = prefix.name
            is_isolated = True
    elif (prefix / "pyvenv.cfg").is_file():
        env_type = "venv"
        try:
            cfg_txt = (prefix / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace").lower()
            if "uv =" in cfg_txt or "uv=" in cfg_txt:
                env_type = "uv-venv"
        except OSError:
            pass
        env_name = prefix.name
        is_isolated = True
    elif py_exe.resolve() == Path(sys.executable).resolve() and sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        env_type = "venv"
        env_name = Path(sys.prefix).name
        is_isolated = True

    return {
        "executable": str(py_exe),
        "prefix": str(prefix),
        "bin_dir": str(py_exe.parent),
        "env_type": env_type,
        "env_name": env_name,
        "is_isolated": is_isolated,
    }


def _find_conda_env(env_name: str) -> Optional[Path]:
    if not env_name:
        return None
    # Fast check in standard conda roots & CONDA_PREFIX parent
    roots: List[Path] = list(CONDA_ROOT_CANDIDATES)
    conda_prefix = os.environ.get("CONDA_PREFIX")
    if conda_prefix:
        cp = Path(conda_prefix)
        roots.insert(0, cp)
        if cp.parent.name == "envs":
            roots.insert(0, cp.parent.parent)

    seen: set[str] = set()
    for base in roots:
        cand_dir = base / "envs" / env_name
        key = str(cand_dir)
        if key in seen:
            continue
        seen.add(key)
        py = _python_in_env_dir(cand_dir)
        if py:
            return py

    # Fallback: ask conda/mamba CLI
    for cli in ("conda", "mamba", "micromamba"):
        if shutil.which(cli):
            rc, out, _ = run_cmd([cli, "info", "--envs", "--json"], timeout=5)
            if rc == 0 and out:
                try:
                    data = json.loads(out)
                    for env_path in data.get("envs", []):
                        ep = Path(env_path)
                        if ep.name == env_name:
                            py = _python_in_env_dir(ep)
                            if py:
                                return py
                except json.JSONDecodeError:
                    pass
            break
    return None


def _read_environment_yml_name(root: Path) -> Optional[str]:
    for fname in ("environment.yml", "environment.yaml"):
        fpath = root / fname
        if fpath.is_file():
            try:
                for line in fpath.read_text(encoding="utf-8", errors="replace").splitlines():
                    m = re.match(r"^\s*name\s*:\s*([^\s#]+)", line)
                    if m:
                        return m.group(1).strip("'\"")
            except OSError:
                pass
    return None


def resolve_target_python(
    root: Path,
    config: Dict[str, Any],
    cli_python: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolve the project's target Python interpreter in priority order:
      1. --python CLI flag or PREFLIGHT_PYTHON env var
      2. config python.env_path
      3. config python.conda_env
      4. Active shell environment (VIRTUAL_ENV or non-base CONDA_PREFIX)
      5. Workspace auto-discovery (.venv / venv / env, then conda env matching environment.yml or project_name)
      6. Fallback to current interpreter (marking conda-base vs system)
    """
    py_cfg: Dict[str, Any] = config.get("python", {})
    allow_conda_base = bool(py_cfg.get("allow_conda_base", False))
    resolution_source = "fallback-current"
    resolution_error: Optional[str] = None
    chosen: Optional[Path] = None

    # 1. Explicit CLI flag or env var
    explicit = cli_python or os.environ.get("PREFLIGHT_PYTHON")
    if explicit:
        raw_p = Path(explicit).expanduser()
        cand = _python_in_env_dir(raw_p if raw_p.is_absolute() else (root / raw_p))
        if cand:
            chosen = cand
            resolution_source = "cli:--python" if cli_python else "env:PREFLIGHT_PYTHON"
        else:
            resolution_error = f"Configured Python not found at `{explicit}`"

    # 2. Config python.env_path
    if chosen is None and not resolution_error and py_cfg.get("env_path"):
        raw_p = Path(str(py_cfg["env_path"])).expanduser()
        cand = _python_in_env_dir(raw_p if raw_p.is_absolute() else (root / raw_p))
        if cand:
            chosen = cand
            resolution_source = "config:python.env_path"
        else:
            resolution_error = f"Configured python.env_path not found: `{py_cfg['env_path']}`"

    # 3. Config python.conda_env
    if chosen is None and not resolution_error and py_cfg.get("conda_env"):
        cname = str(py_cfg["conda_env"])
        cand = _find_conda_env(cname)
        if cand:
            chosen = cand
            resolution_source = f"config:python.conda_env({cname})"
        else:
            resolution_error = f"Configured conda env `{cname}` not found"

    # 4. Active shell environment (VIRTUAL_ENV or non-base CONDA_PREFIX)
    if chosen is None and not resolution_error:
        venv_env = os.environ.get("VIRTUAL_ENV")
        if venv_env:
            cand = _python_in_env_dir(Path(venv_env))
            if cand:
                chosen = cand
                resolution_source = "shell:VIRTUAL_ENV"

    if chosen is None and not resolution_error:
        conda_prefix = os.environ.get("CONDA_PREFIX")
        conda_name = os.environ.get("CONDA_DEFAULT_ENV")
        if conda_prefix and (conda_name != "base" or allow_conda_base):
            cand = _python_in_env_dir(Path(conda_prefix))
            if cand:
                chosen = cand
                resolution_source = f"shell:CONDA_PREFIX({conda_name or Path(conda_prefix).name})"

    # 5. Workspace auto-discovery: local venv folders
    if chosen is None and not resolution_error:
        for folder in (".venv", "venv", "env"):
            cand_dir = root / folder
            if cand_dir.is_dir():
                cand = _python_in_env_dir(cand_dir)
                if cand:
                    chosen = cand
                    resolution_source = f"auto:workspace/{folder}"
                    break

    # 5b. Workspace auto-discovery: conda env matching environment.yml or project_name
    if chosen is None and not resolution_error:
        yml_name = _read_environment_yml_name(root)
        candidates = [n for n in (yml_name, config.get("project_name")) if n]
        for cname in candidates:
            cand = _find_conda_env(str(cname))
            if cand:
                chosen = cand
                resolution_source = f"auto:conda({cname})"
                break

    # 6. Fallback to current interpreter
    if chosen is None:
        chosen = Path(sys.executable)

    info = _classify_python_env(chosen, allow_conda_base=allow_conda_base)
    info["resolution_source"] = resolution_source
    info["resolution_error"] = resolution_error
    return info


def inspect_python_interpreter(
    py_exe: str,
    packages: List[str],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    # Fast in-process path ONLY when the exact (un-resolved) executable path
    # matches, because venv binaries are often symlinks to system python3.
    same_exe = os.path.abspath(py_exe) == os.path.abspath(sys.executable)

    if same_exe:
        pkg_map: Dict[str, Optional[str]] = {}
        for p in packages:
            _, ver = check_python_package(p)
            pkg_map[p] = ver
        return (
            {
                "executable": sys.executable,
                "version": platform.python_version(),
                "prefix": sys.prefix,
                "base_prefix": getattr(sys, "base_prefix", sys.prefix),
                "packages": pkg_map,
            },
            None,
        )

    rc, out, err = run_cmd(
        [py_exe, "-c", PYTHON_PROBE_SNIPPET, json.dumps(packages)],
        timeout=10,
    )
    if rc != 0:
        return None, err or out or f"exit code {rc}"
    try:
        return json.loads(out), None
    except json.JSONDecodeError as exc:
        return None, f"invalid probe output: {exc}"


def build_subprocess_env(python_info: Dict[str, Any]) -> Dict[str, str]:
    env = os.environ.copy()
    bin_dir = python_info.get("bin_dir")
    if bin_dir and Path(bin_dir).is_dir():
        old_path = env.get("PATH", "")
        parts = old_path.split(os.pathsep) if old_path else []
        if bin_dir not in parts:
            env["PATH"] = bin_dir + (os.pathsep + old_path if old_path else "")
    env["PREFLIGHT_PYTHON"] = python_info["executable"]
    if python_info.get("env_type") in ("venv", "uv-venv"):
        env["VIRTUAL_ENV"] = python_info["prefix"]
    elif python_info.get("env_type") in ("conda", "conda-base"):
        env["CONDA_PREFIX"] = python_info["prefix"]
        env["CONDA_DEFAULT_ENV"] = python_info["env_name"]
    return env


def build_tree(
    root: Path,
    max_depth: int,
    ignore_dirs: set[str],
    max_entries: int = 120,
) -> Tuple[List[str], int, bool]:
    lines: List[str] = [f"{root.name}/"]
    count = 0
    truncated = False

    def _walk(current: Path, prefix: str, depth: int) -> None:
        nonlocal count, truncated
        if depth > max_depth or truncated:
            return
        try:
            entries = sorted(
                current.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except OSError:
            return

        visible = [
            e for e in entries if not (e.is_dir() and e.name in ignore_dirs)
        ]
        for idx, entry in enumerate(visible):
            if count >= max_entries:
                truncated = True
                return
            is_last = idx == len(visible) - 1
            connector = "└── " if is_last else "├── "
            suffix = "/" if entry.is_dir() else ""
            lines.append(f"{prefix}{connector}{entry.name}{suffix}")
            count += 1
            if entry.is_dir() and depth < max_depth:
                extension = "    " if is_last else "│   "
                _walk(entry, prefix + extension, depth + 1)

    _walk(root, "", 1)
    return lines, count, truncated


# ---------------------------------------------------------------------------
# Built-in Pluggable Check Modules
# ---------------------------------------------------------------------------


@register_check("system", "OS, kernel, architecture, shell, user, and runtime flags")
def check_system(ctx: Dict[str, Any]) -> CheckResult:
    distro = detect_linux_distro()
    runtime_flags = detect_runtime_env()
    details = {
        "os": platform.system(),
        "distro": distro or platform.platform(),
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "hostname": socket.gethostname(),
        "user": os.environ.get("USER") or os.environ.get("USERNAME") or "unknown",
        "shell": os.environ.get("SHELL", "unknown"),
        "cwd": str(Path.cwd()),
        "runtime_flags": runtime_flags,
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    summary = f"{details['distro']} ({details['architecture']}, kernel {details['kernel']})"
    return CheckResult(name="system", status="PASS", summary=summary, details=details)


@register_check("hardware", "CPU cores, RAM, disk space on workspace mount, and GPU/CUDA")
def check_hardware(ctx: Dict[str, Any]) -> CheckResult:
    root: Path = ctx["root"]
    hw_cfg: Dict[str, Any] = ctx["config"].get("hardware", {})
    issues: List[Issue] = []

    cpu_cores = os.cpu_count() or 0
    cpu_model = read_cpu_model()
    mem = read_memory_info()
    disk = shutil.disk_usage(root)
    disk_total_gb = bytes_to_gb(disk.total)
    disk_free_gb = bytes_to_gb(disk.free)
    disk_used_pct = round((disk.used / disk.total) * 100, 1) if disk.total else 0.0
    gpu = probe_gpu()

    min_cores = hw_cfg.get("min_cpu_cores")
    if min_cores is not None and cpu_cores < int(min_cores):
        issues.append(
            Issue("FAIL", f"CPU cores ({cpu_cores}) < required minimum ({min_cores})")
        )

    min_ram = hw_cfg.get("min_ram_gb")
    if min_ram is not None and mem["ram_total_gb"] is not None:
        if mem["ram_total_gb"] < float(min_ram):
            issues.append(
                Issue(
                    "FAIL",
                    f"Total RAM ({mem['ram_total_gb']} GB) < required minimum ({min_ram} GB)",
                )
            )
    if mem["ram_available_gb"] is not None and mem["ram_available_gb"] < 1.0:
        issues.append(
            Issue(
                "WARN",
                f"Low available RAM ({mem['ram_available_gb']} GB)",
                "Close memory-heavy processes before launching large runs.",
            )
        )

    min_disk = hw_cfg.get("min_disk_gb", 2.0)
    if min_disk is not None and disk_free_gb < float(min_disk):
        level = "FAIL" if "min_disk_gb" in hw_cfg else "WARN"
        issues.append(
            Issue(
                level,
                f"Free disk space ({disk_free_gb} GB) < threshold ({min_disk} GB)",
            )
        )

    if hw_cfg.get("require_gpu") and not gpu["detected"]:
        issues.append(
            Issue(
                "FAIL",
                "GPU required by project profile, but no GPU was detected",
                "Verify GPU drivers (nvidia-smi / rocm-smi) or run on a GPU node.",
            )
        )

    details = {
        "cpu_model": cpu_model,
        "cpu_cores": cpu_cores,
        "ram_total_gb": mem["ram_total_gb"],
        "ram_available_gb": mem["ram_available_gb"],
        "swap_total_gb": mem["swap_total_gb"],
        "disk_total_gb": disk_total_gb,
        "disk_free_gb": disk_free_gb,
        "disk_used_pct": disk_used_pct,
        "gpu": gpu,
    }

    gpu_str = (
        f"{len(gpu['devices'])}x {gpu['vendor']}"
        if gpu["detected"]
        else "no GPU detected"
    )
    ram_str = (
        f"{mem['ram_available_gb']}/{mem['ram_total_gb']} GB RAM avail"
        if mem["ram_total_gb"] is not None
        else "RAM unknown"
    )
    summary = f"{cpu_cores} cores, {ram_str}, {disk_free_gb} GB disk free, {gpu_str}"
    return CheckResult(
        name="hardware",
        status=compute_status(issues),
        summary=summary,
        details=details,
        issues=issues,
    )


@register_check("toolchains", "Installed compilers, runtimes, VCS, env managers, and container CLIs")
def check_toolchains(ctx: Dict[str, Any]) -> CheckResult:
    tc_cfg: Dict[str, Any] = ctx["config"].get("toolchains", {})
    required: List[str] = tc_cfg.get("required", [])
    recommended: List[str] = tc_cfg.get("recommended", [])
    any_of_groups: List[List[str]] = tc_cfg.get("any_of", [])

    flat_any_of = [t for group in any_of_groups for t in group]
    tools_to_check = list(
        dict.fromkeys(required + flat_any_of + recommended + DEFAULT_TOOLS_TO_PROBE)
    )
    found: Dict[str, Dict[str, str]] = {}
    missing_required: List[str] = []
    missing_recommended: List[str] = []
    missing_any_of: List[List[str]] = []
    issues: List[Issue] = []

    for tool in tools_to_check:
        info = probe_tool_version(tool)
        if info:
            found[tool] = info
        else:
            if tool in required:
                missing_required.append(tool)
                issues.append(Issue("FAIL", f"Required tool missing: `{tool}`"))
            elif tool in recommended:
                missing_recommended.append(tool)
                issues.append(Issue("WARN", f"Recommended tool missing: `{tool}`"))

    for group in any_of_groups:
        if group and not any(t in found for t in group):
            missing_any_of.append(group)
            joined = " | ".join(f"`{t}`" for t in group)
            issues.append(
                Issue("FAIL", f"At least one tool required from: {joined}")
            )

    details = {
        "found": found,
        "missing_required": missing_required,
        "missing_any_of": missing_any_of,
        "missing_recommended": missing_recommended,
    }
    summary = f"{len(found)}/{len(tools_to_check)} probed tools available"
    if missing_required or missing_any_of:
        summary += f" ({len(missing_required) + len(missing_any_of)} required missing)"
    return CheckResult(
        name="toolchains",
        status=compute_status(issues),
        summary=summary,
        details=details,
        issues=issues,
    )


@register_check("python_env", "Target Python interpreter (venv/uv/conda/poetry) and packages")
def check_python_env(ctx: Dict[str, Any]) -> CheckResult:
    py_cfg: Dict[str, Any] = ctx["config"].get("python", {})
    py_info: Dict[str, Any] = ctx["python"]
    issues: List[Issue] = []

    if py_info.get("resolution_error"):
        issues.append(
            Issue(
                "FAIL",
                py_info["resolution_error"],
                "Pass `--python <path>` or create the configured venv/conda environment.",
            )
        )

    req_pkgs: List[str] = list(py_cfg.get("required_packages", []))
    rec_pkgs: List[str] = [p for p in py_cfg.get("recommended_packages", []) if p not in req_pkgs]
    all_pkgs = req_pkgs + rec_pkgs

    probe, probe_err = inspect_python_interpreter(py_info["executable"], all_pkgs)
    if probe_err or probe is None:
        issues.append(
            Issue(
                "FAIL",
                f"Failed to inspect target Python `{py_info['executable']}`: {probe_err}",
            )
        )
        py_ver = "unknown"
        pkg_results: Dict[str, Optional[str]] = {p: None for p in all_pkgs}
    else:
        py_ver = probe["version"]
        pkg_results = probe["packages"]

    require_isolated = bool(
        py_cfg.get("require_isolated_env", py_cfg.get("require_virtualenv", False))
    )
    is_isolated = bool(py_info["is_isolated"])
    env_type = py_info["env_type"]
    env_name = py_info["env_name"]

    min_ver = py_cfg.get("min_version")
    if min_ver and py_ver != "unknown":
        if parse_version_tuple(py_ver) < parse_version_tuple(str(min_ver)):
            issues.append(
                Issue(
                    "FAIL",
                    f"Target Python version ({py_ver}) < required minimum ({min_ver})",
                )
            )

    if not is_isolated:
        level = "FAIL" if require_isolated else "WARN"
        if env_type == "conda-base":
            msg = "Target Python is Conda `base` (not an isolated project environment)"
            hint = "Create a dedicated env (`conda create -n <name> python=...` or `uv venv`) or set `python.allow_conda_base: true`."
        else:
            msg = "No isolated Python environment detected (using system Python)"
            hint = "Create `.venv` (`uv venv` / `python3 -m venv .venv`), activate a conda env, or pass `--python <path>`."
        issues.append(Issue(level, msg, hint))

    for pkg in req_pkgs:
        if not pkg_results.get(pkg):
            issues.append(
                Issue(
                    "FAIL",
                    f"Required Python package missing in `{env_type}:{env_name}`: `{pkg}`",
                    f"Install into `{py_info['executable']}` (e.g., `uv pip install {pkg}` / `pip install {pkg}` / `conda install {pkg}`).",
                )
            )
    for pkg in rec_pkgs:
        if not pkg_results.get(pkg):
            issues.append(
                Issue(
                    "WARN",
                    f"Recommended Python package missing in `{env_type}:{env_name}`: `{pkg}`",
                )
            )

    details = {
        "executable": py_info["executable"],
        "version": py_ver,
        "env_type": env_type,
        "env_name": env_name,
        "is_isolated": is_isolated,
        "resolution_source": py_info["resolution_source"],
        "packages": pkg_results,
    }
    summary = (
        f"Python {py_ver} ({env_type}:{env_name}, via {py_info['resolution_source']})"
    )
    return CheckResult(
        name="python_env",
        status=compute_status(issues),
        summary=summary,
        details=details,
        issues=issues,
    )


@register_check("workspace", "Workspace permissions, Git status, manifests, and directory tree")
def check_workspace(ctx: Dict[str, Any]) -> CheckResult:
    root: Path = ctx["root"]
    ws_cfg: Dict[str, Any] = ctx["config"].get("workspace", {})
    issues: List[Issue] = []

    readable = os.access(root, os.R_OK)
    writable = os.access(root, os.W_OK)
    if not readable or not writable:
        issues.append(
            Issue(
                "FAIL",
                f"Workspace permissions insufficient (readable={readable}, writable={writable})",
            )
        )

    git_info: Dict[str, Any] = {"is_repo": False}
    rc, top, _ = run_cmd(["git", "rev-parse", "--show-toplevel"], cwd=root)
    if rc == 0 and top:
        git_info["is_repo"] = True
        git_info["toplevel"] = top
        _, branch, _ = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
        _, commit, _ = run_cmd(["git", "rev-parse", "--short", "HEAD"], cwd=root)
        _, status_out, _ = run_cmd(["git", "status", "--porcelain"], cwd=root)
        _, remote, _ = run_cmd(["git", "remote", "get-url", "origin"], cwd=root)
        git_info["branch"] = branch or "unborn"
        git_info["commit"] = commit or "none"
        git_info["dirty_files"] = len(status_out.splitlines()) if status_out else 0
        git_info["remote_origin"] = remote or None
    else:
        if ws_cfg.get("require_git"):
            issues.append(
                Issue("FAIL", "Workspace is not a Git repository", "Run `git init`.")
            )
        else:
            issues.append(
                Issue(
                    "WARN",
                    "Workspace is not initialized as a Git repository",
                    "Consider running `git init` and adding a `.gitignore`.",
                )
            )

    manifests_found = [m for m in MANIFEST_FILES if (root / m).exists()]
    if (root / ".agents").is_dir():
        manifests_found.append(".agents/")

    missing_required_paths: List[str] = []
    missing_recommended_paths: List[str] = []
    for rel in ws_cfg.get("required_paths", []):
        if not (root / rel).exists():
            missing_required_paths.append(rel)
            issues.append(Issue("FAIL", f"Required path missing: `{rel}`"))
    for rel in ws_cfg.get("recommended_paths", []):
        if not (root / rel).exists():
            missing_recommended_paths.append(rel)
            issues.append(Issue("WARN", f"Recommended path missing: `{rel}`"))

    depth = int(ctx.get("depth") or ws_cfg.get("tree_depth") or 3)
    ignore_dirs = set(ws_cfg.get("ignore_dirs", DEFAULT_IGNORE_DIRS))
    tree_lines, entry_count, truncated = build_tree(root, depth, ignore_dirs)

    details = {
        "root": str(root),
        "readable": readable,
        "writable": writable,
        "git": git_info,
        "manifests_found": manifests_found,
        "missing_required_paths": missing_required_paths,
        "missing_recommended_paths": missing_recommended_paths,
        "tree_depth": depth,
        "tree_entries": entry_count,
        "tree_truncated": truncated,
        "tree": tree_lines,
    }
    git_summary = (
        f"git:{git_info['branch']} ({git_info['dirty_files']} dirty)"
        if git_info["is_repo"]
        else "not a git repo"
    )
    summary = f"{entry_count} entries shown (depth {depth}), {git_summary}, {len(manifests_found)} manifests"
    return CheckResult(
        name="workspace",
        status=compute_status(issues),
        summary=summary,
        details=details,
        issues=issues,
    )


@register_check("custom", "Project-defined custom shell checks (executed with resolved Python env)")
def check_custom(ctx: Dict[str, Any]) -> CheckResult:
    custom_defs: List[Dict[str, Any]] = ctx["config"].get("custom_checks", [])
    if not custom_defs:
        return CheckResult(
            name="custom",
            status="PASS",
            summary="No custom checks configured",
            details={"checks": []},
        )

    sub_env = build_subprocess_env(ctx["python"])
    py_exe = ctx["python"]["executable"]
    issues: List[Issue] = []
    results_list: List[Dict[str, Any]] = []
    passed = 0

    for item in custom_defs:
        cname = str(item.get("name", "unnamed-check"))
        raw_cmd = str(item.get("command", "")).strip()
        required = bool(item.get("required", True))
        timeout = int(item.get("timeout", 10))
        if not raw_cmd:
            issues.append(Issue("WARN", f"Custom check `{cname}` has empty command"))
            continue
        cmd = raw_cmd.replace("{python}", py_exe)
        rc, out, err = run_cmd(cmd, cwd=ctx["root"], timeout=timeout, shell=True, env=sub_env)
        ok = rc == 0
        if ok:
            passed += 1
        else:
            level = "FAIL" if required else "WARN"
            issues.append(
                Issue(
                    level,
                    f"Custom check `{cname}` failed (exit {rc})",
                    (err or out)[:200],
                )
            )
        results_list.append(
            {
                "name": cname,
                "required": required,
                "exit_code": rc,
                "stdout": out[:300],
                "stderr": err[:300],
            }
        )

    summary = f"{passed}/{len(results_list)} custom checks passed"
    return CheckResult(
        name="custom",
        status=compute_status(issues),
        summary=summary,
        details={"checks": results_list, "python_executable": py_exe},
        issues=issues,
    )


# ---------------------------------------------------------------------------
# External Python Plugin Loader
# ---------------------------------------------------------------------------


def load_external_plugins(plugin_dir: Path) -> List[Tuple[str, CheckFn]]:
    loaded: List[Tuple[str, CheckFn]] = []
    if not plugin_dir.is_dir():
        return loaded
    for py_file in sorted(plugin_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        mod_name = f"preflight_plugin_{py_file.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, py_file)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fn = getattr(module, "run_check", None)
        if callable(fn):
            check_name = str(getattr(module, "CHECK_NAME", f"plugin:{py_file.stem}"))

            def _wrapped(ctx: Dict[str, Any], _fn: Any = fn, _name: str = check_name) -> CheckResult:
                raw = _fn(ctx)
                if isinstance(raw, CheckResult):
                    return raw
                if isinstance(raw, dict):
                    raw_issues = [
                        Issue(
                            level=str(i.get("level", "WARN")),
                            message=str(i.get("message", "")),
                            hint=str(i.get("hint", "")),
                        )
                        if isinstance(i, dict)
                        else Issue("WARN", str(i))
                        for i in raw.get("issues", [])
                    ]
                    return CheckResult(
                        name=_name,
                        status=str(raw.get("status", compute_status(raw_issues))),
                        summary=str(raw.get("summary", "Plugin completed")),
                        details=dict(raw.get("details", {})),
                        issues=raw_issues,
                    )
                return CheckResult(name=_name, status="WARN", summary=str(raw))

            loaded.append((check_name, _wrapped))
    return loaded


# ---------------------------------------------------------------------------
# Report Formatters
# ---------------------------------------------------------------------------


def overall_status(results: List[CheckResult]) -> str:
    worst = "PASS"
    for r in results:
        if STATUS_ORDER.get(r.status, 0) > STATUS_ORDER.get(worst, 0):
            worst = r.status
    return worst


def format_markdown(results: List[CheckResult], root: Path, config_path: Optional[Path]) -> str:
    overall = overall_status(results)
    lines: List[str] = [
        f"# Environment & Workspace Preflight Report — `{overall}`",
        "",
        f"- **Workspace:** `{root}`",
        f"- **Profile Config:** `{config_path}`" if config_path else "- **Profile Config:** _(default built-in scan)_",
        "",
        "## Summary",
        "",
        "| Check | Status | Summary |",
        "| :--- | :--- | :--- |",
    ]
    for r in results:
        lines.append(f"| `{r.name}` | **{r.status}** | {r.summary} |")

    all_issues: List[Tuple[str, Issue]] = [
        (r.name, iss) for r in results for iss in r.issues
    ]
    if all_issues:
        lines.extend(["", "## Issues & Action Items", ""])
        for cname, iss in all_issues:
            hint_part = f" — *Hint:* {iss.hint}" if iss.hint else ""
            lines.append(f"- **[{iss.level}]** (`{cname}`) {iss.message}{hint_part}")

    lines.extend(["", "## Detailed Findings", ""])
    for r in results:
        lines.append(f"### `{r.name}` ({r.status})")
        lines.append("")
        if r.name == "toolchains":
            found = r.details.get("found", {})
            if found:
                lines.append("| Tool | Version | Path |")
                lines.append("| :--- | :--- | :--- |")
                for tname, tinfo in found.items():
                    lines.append(
                        f"| `{tname}` | `{tinfo['version']}` | `{tinfo['path']}` |"
                    )
            else:
                lines.append("_No probed tools found._")
        elif r.name == "workspace":
            git = r.details.get("git", {})
            lines.append(
                f"- **Permissions:** readable=`{r.details['readable']}`, writable=`{r.details['writable']}`"
            )
            if git.get("is_repo"):
                lines.append(
                    f"- **Git:** branch `{git['branch']}` @ `{git['commit']}`, dirty files: `{git['dirty_files']}`"
                )
            else:
                lines.append("- **Git:** not a repository")
            manifests = r.details.get("manifests_found", [])
            lines.append(
                f"- **Detected Manifests:** {', '.join(f'`{m}`' for m in manifests) if manifests else '_none_'}"
            )
            lines.append("")
            lines.append("```text")
            lines.extend(r.details.get("tree", []))
            if r.details.get("tree_truncated"):
                lines.append("... (truncated)")
            lines.append("```")
        elif r.name == "hardware":
            d = r.details
            lines.append(f"- **CPU:** {d['cpu_model']} ({d['cpu_cores']} logical cores)")
            lines.append(
                f"- **Memory:** total={d['ram_total_gb']} GB, available={d['ram_available_gb']} GB, swap={d['swap_total_gb']} GB"
            )
            lines.append(
                f"- **Disk (workspace mount):** {d['disk_free_gb']} GB free / {d['disk_total_gb']} GB total ({d['disk_used_pct']}% used)"
            )
            gpu = d.get("gpu", {})
            if gpu.get("detected"):
                dev_str = "; ".join(
                    f"{dev.get('name', dev.get('raw', 'GPU'))} ({dev.get('memory', '?')}, driver {dev.get('driver', '?')})"
                    for dev in gpu.get("devices", [])
                )
                cuda_str = f", CUDA {gpu['cuda_version']}" if gpu.get("cuda_version") else ""
                lines.append(f"- **GPU:** {gpu['vendor']} — {dev_str}{cuda_str}")
            else:
                lines.append("- **GPU:** none detected")
        else:
            for k, v in r.details.items():
                if isinstance(v, (dict, list)):
                    lines.append(f"- **{k}:** `{json.dumps(v, ensure_ascii=False)}`")
                else:
                    lines.append(f"- **{k}:** `{v}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def format_text(results: List[CheckResult], root: Path, config_path: Optional[Path]) -> str:
    overall = overall_status(results)
    lines = [
        f"=== PREFLIGHT REPORT [{overall}] ===",
        f"Workspace : {root}",
        f"Config    : {config_path if config_path else 'default'}",
        "",
    ]
    for r in results:
        lines.append(f"[{r.status:4}] {r.name:12} | {r.summary}")
        for iss in r.issues:
            hint = f" (hint: {iss.hint})" if iss.hint else ""
            lines.append(f"       -> {iss.level}: {iss.message}{hint}")
    return "\n".join(lines) + "\n"


def format_json(results: List[CheckResult], root: Path, config_path: Optional[Path]) -> str:
    payload = {
        "overall_status": overall_status(results),
        "workspace": str(root),
        "config": str(config_path) if config_path else None,
        "results": [asdict(r) for r in results],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def init_starter_config(target: Path) -> None:
    template = Path(__file__).resolve().parent.parent / "resources" / "profile.example.json"
    if template.is_file():
        content = template.read_text(encoding="utf-8")
    else:
        content = json.dumps(
            {
                "project_name": target.parent.name,
                "hardware": {"min_cpu_cores": 2, "min_ram_gb": 4.0, "min_disk_gb": 5.0},
                "toolchains": {
                    "required": ["git", "python3"],
                    "any_of": [["uv", "conda", "mamba", "pip"]],
                },
                "python": {
                    "min_version": "3.10",
                    "require_isolated_env": True,
                    "required_packages": [],
                },
                "workspace": {"require_git": False, "required_paths": [], "tree_depth": 3},
                "custom_checks": [],
            },
            indent=2,
        ) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    print(f"Starter preflight config written to: {target}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pluggable environment & workspace preflight checker for engineering projects."
    )
    parser.add_argument("--root", default=".", help="Target workspace directory (default: .)")
    parser.add_argument(
        "--config",
        default=None,
        help="Path to JSON profile config (auto-loads <root>/.preflight.json if present)",
    )
    parser.add_argument(
        "--python",
        dest="target_python",
        default=None,
        help="Target Python interpreter or venv/conda env directory to inspect (overrides auto-detection)",
    )
    parser.add_argument(
        "--checks",
        default=None,
        help="Comma-separated check names to run (default: all)",
    )
    parser.add_argument(
        "--skip",
        default=None,
        help="Comma-separated check names to skip",
    )
    parser.add_argument(
        "--plugin-dir",
        default=None,
        help="Directory containing external *.py check plugins exposing run_check(ctx)",
    )
    parser.add_argument(
        "--depth",
        type=int,
        default=None,
        help="Max directory tree depth for workspace check (default: 3)",
    )
    parser.add_argument(
        "--format",
        choices=["markdown", "text", "json"],
        default="markdown",
        help="Output format (default: markdown)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional file path to save the report",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return exit code 2 if any WARN issues are present",
    )
    parser.add_argument(
        "--list-checks",
        action="store_true",
        help="List all built-in check modules and exit",
    )
    parser.add_argument(
        "--init-config",
        default=None,
        help="Write a starter .preflight.json config to the given path and exit",
    )

    args = parser.parse_args(argv)

    if args.list_checks:
        for name, (desc, _) in CHECK_REGISTRY.items():
            print(f"{name:14} - {desc}")
        return 0

    if args.init_config:
        init_starter_config(Path(args.init_config).resolve())
        return 0

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"Error: workspace root does not exist or is not a directory: {root}", file=sys.stderr)
        return 1

    config: Dict[str, Any] = {}
    config_path: Optional[Path] = None
    if args.config:
        config_path = Path(args.config).resolve()
    elif (root / ".preflight.json").is_file():
        config_path = root / ".preflight.json"

    if config_path is not None:
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Error loading config {config_path}: {exc}", file=sys.stderr)
            return 1

    selected = (
        [c.strip() for c in args.checks.split(",") if c.strip()]
        if args.checks
        else list(CHECK_REGISTRY.keys())
    )
    skipped = (
        {c.strip() for c in args.skip.split(",") if c.strip()}
        if args.skip
        else set()
    )

    python_info = resolve_target_python(root, config, cli_python=args.target_python)

    ctx: Dict[str, Any] = {
        "root": root,
        "config": config,
        "depth": args.depth,
        "python": python_info,
        "helpers": {
            "run_cmd": run_cmd,
            "check_python_package": check_python_package,
            "probe_tool_version": probe_tool_version,
            "build_subprocess_env": build_subprocess_env,
        },
    }

    results: List[CheckResult] = []
    for name in selected:
        if name in skipped:
            continue
        entry = CHECK_REGISTRY.get(name)
        if not entry:
            results.append(
                CheckResult(
                    name=name,
                    status="FAIL",
                    summary=f"Unknown check module: `{name}`",
                    issues=[Issue("FAIL", f"Unknown check module `{name}`")],
                )
            )
            continue
        _, fn = entry
        results.append(fn(ctx))

    if args.plugin_dir:
        for pname, pfn in load_external_plugins(Path(args.plugin_dir).resolve()):
            if pname not in skipped:
                results.append(pfn(ctx))

    if args.format == "json":
        report = format_json(results, root, config_path)
    elif args.format == "text":
        report = format_text(results, root, config_path)
    else:
        report = format_markdown(results, root, config_path)

    print(report, end="")

    if args.output:
        out_path = Path(args.output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report, encoding="utf-8")

    overall = overall_status(results)
    if overall == "FAIL":
        return 1
    if overall == "WARN" and args.strict:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
