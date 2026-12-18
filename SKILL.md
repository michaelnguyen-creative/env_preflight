---
name: env-preflight
description: >-
  Pluggable preflight environment and workspace inspection skill for engineering
  projects. Use this skill when starting, setting up, or onboarding onto an
  engineering project to inspect the host machine (OS, CPU, RAM, disk, GPU/CUDA),
  installed toolchains, Python/virtual/conda environments, Git status, and
  directory structure against optional project requirements before running
  builds, simulations, or experiments.
---

# Environment & Workspace Preflight Skill (`env-preflight`)

A self-contained, pluggable skill for verifying machine readiness and workspace
structure before running engineering projects — supporting `venv`, `uv`,
`conda`/`mamba`, and `poetry` seamlessly.

## When to Use

- Before initializing or executing a new engineering, ML/RL, robotics, or backend project.
- When diagnosing missing toolchains, wrong Python/venv/conda environments, insufficient disk/RAM/GPU, or incomplete directory layouts.
- When validating a workspace against a project's `.preflight.json` contract.

## Directory Layout (Pluggable)

Drop this entire `env-preflight/` folder into any project's `.agents/skills/`
directory (project-scoped), or keep it in a central Git repo registered in
`~/.gemini/config/skills.json` (global across all projects):

```text
env-preflight/
├── SKILL.md                      # Skill metadata and agent runbook
├── scripts/
│   └── preflight.py              # Zero-dependency Python 3 preflight script
└── resources/
    └── profile.example.json      # Template config for project-specific requirements
```

## Procedure

### 1. Run a Preflight Scan

Run the preflight script against the target workspace (no need to activate
`.venv` or `conda` beforehand — the script resolves the target environment
automatically):

```bash
python3 .agents/skills/env-preflight/scripts/preflight.py --root . --format markdown
```

Useful flags:

- `--python <path>`: Explicitly target a Python binary or venv/conda env directory (also supports `PREFLIGHT_PYTHON` env var).
- `--config <path>`: Load a custom JSON requirement profile (auto-loads `<root>/.preflight.json` if present).
- `--format {markdown,text,json}`: Output format (default: `markdown`).
- `--checks system,hardware,toolchains,python_env,workspace,custom`: Run only selected check modules.
- `--skip <names>`: Skip specific check modules.
- `--list-checks`: Show all available check modules.
- `--depth <N>`: Max depth for workspace directory tree snapshot (default: `3`).
- `--plugin-dir <dir>`: Dynamically load custom `*.py` check plugins exposing `run_check(ctx)`.
- `--output <path>`: Write the report to a file in addition to stdout.
- `--strict`: Exit with non-zero status on warnings as well as failures.

### 2. Target Python Environment Resolution Order

`preflight.py` inspects `python.min_version`, `python.required_packages`, and
runs `custom_checks` using the **target** Python environment resolved in this
order:

1. `--python <path>` CLI flag or `PREFLIGHT_PYTHON` environment variable.
2. `python.env_path` in `.preflight.json` (venv/conda dir or binary path).
3. `python.conda_env` in `.preflight.json` (named conda/mamba environment).
4. Active shell environment (`VIRTUAL_ENV`, or `CONDA_PREFIX` when not `base`).
5. Workspace auto-discovery: `.venv/`, `venv/`, `env/`, then conda env matching `environment.yml` `name:` or `project_name`.
6. Fallback to the current interpreter (`conda-base` is treated as non-isolated unless `python.allow_conda_base: true`).

In `custom_checks`, the target environment's `bin/` directory is prepended to
`PATH`, `PREFLIGHT_PYTHON` is set, and `{python}` is expanded to the resolved
executable path.

### 3. Plug In Project-Specific Requirements (Optional)

1. Generate a starter config in the project root (or copy
   [profile.example.json](./resources/profile.example.json)):

   ```bash
   python3 .agents/skills/env-preflight/scripts/preflight.py --init-config .preflight.json
   ```

2. Edit `.preflight.json` to match the project's requirements:
   - `toolchains.required`, `toolchains.any_of` (e.g. `[["uv", "conda", "pip"]]`), `toolchains.recommended`
   - `python.min_version`, `python.require_isolated_env` (alias `require_virtualenv`), `python.env_path`, `python.conda_env`, `python.required_packages`
   - `workspace.required_paths`, `custom_checks`
3. Re-run `preflight.py`; it auto-detects `.preflight.json` in `--root`.

### 4. Interpret Results & Remediate

| Status | Exit Code | Action |
| :----- | :-------- | :----- |
| `PASS` | `0`       | Environment is ready; proceed with setup or execution. |
| `WARN` | `0` (`2` with `--strict`) | Review warnings (e.g., `system`/`conda-base` Python, missing optional tools or paths) and confirm whether to fix before continuing. |
| `FAIL` | `1`       | Resolve every failed requirement and re-run `preflight.py` to confirm `PASS`. |

## Extending with Custom Check Plugins

Place any `.py` file inside a plugin directory and pass `--plugin-dir <dir>`.
Each plugin file should define `CHECK_NAME` (optional) and `run_check(ctx)`:

```python
CHECK_NAME = "ros2"

def run_check(ctx):
    # ctx keys: root (Path), config (dict), python (dict), helpers (dict)
    return {
        "status": "PASS",  # PASS | WARN | FAIL
        "summary": "ROS 2 workspace verified",
        "details": {"distro": "humble"},
        "issues": [],
    }
```
