#!/usr/bin/env python3
"""Prebake Strands agent runtime into Harbor task Dockerfiles."""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT.parent / "Thanos-all-samples"
DEFAULT_TASK_LIST = ROOT / "jobs_new" / "strands_thanos_pass16_partial30" / "task_list.txt"
RUNNER_SOURCE = ROOT / "harbor_strands" / "runner.py"

MARKER = "# harbor-strands: prebuilt agent runtime"
BAKE_BLOCK = """
# harbor-strands: prebuilt agent runtime (auto-generated)
RUN mkdir -p /installed-agent
COPY strands_runner.py /installed-agent/strands_runner.py
RUN sha256sum /installed-agent/strands_runner.py | awk '{print $1}' > /installed-agent/.strands_runner.sha256 \\
 && python3 -m venv /installed-agent/venv \\
 && /installed-agent/venv/bin/pip install --no-cache-dir --disable-pip-version-check \\
    'strands-agents[litellm,anthropic]' strands-agents-tools \\
 && touch /installed-agent/.prebuilt
"""

VENV_APT_RUN = """
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv \\
    && rm -rf /var/lib/apt/lists/*
"""

PYTHON_STACK_RUN = """
RUN apt-get update && apt-get install -y --no-install-recommends \\
    python3 python3-pip python3-venv \\
    && rm -rf /var/lib/apt/lists/*
"""


def _from_python_base(text: str) -> bool:
    return bool(re.search(r"^FROM\s+python:", text, re.MULTILINE | re.IGNORECASE))


def _has_python3_venv(text: str) -> bool:
    return "python3-venv" in text or "py3-virtualenv" in text


def _has_python3(text: str) -> bool:
    return _from_python_base(text) or bool(re.search(r"\bpython3\b", text))


def _inject_pinned_venv(text: str) -> str:
    """Add python3-venv next to a pinned python3= package in an apt RUN line."""
    m = re.search(r'"python3=([^"]+)"\s*\\', text)
    if m:
        ver = m.group(1)
        if f'"python3-venv={ver}"' in text:
            return text
        insert = f'    "python3-venv={ver}" \\\n'
        return text.replace(m.group(0), f"{m.group(0)}\n{insert}", 1)

    m = re.search(r"python3=([^\s\\]+)\s*\\", text)
    if m:
        ver = m.group(1)
        pkg = f"python3-venv={ver} \\"
        if pkg in text:
            return text
        return text.replace(m.group(0), f"{m.group(0)}\n    {pkg}", 1)

    return text


def ensure_python_for_strands(text: str) -> str:
    if MARKER in text:
        return text

    if _has_python3_venv(text):
        return text

    if not _has_python3(text):
        return text.rstrip() + PYTHON_STACK_RUN

    pinned = _inject_pinned_venv(text)
    if pinned != text:
        return pinned

    if _from_python_base(text):
        return text.rstrip() + VENV_APT_RUN

    if re.search(r"apt-get install", text) and re.search(r"\bpython3\b", text):
        return text.rstrip() + VENV_APT_RUN

    return text.rstrip() + PYTHON_STACK_RUN


def patch_task_toml(toml_path: Path, dry_run: bool) -> bool:
    text = toml_path.read_text()
    if "docker_image" not in text:
        return False
    if "# harbor-strands: disabled so Dockerfile prebake is used" in text:
        return False
    new = re.sub(
        r"^(\s*docker_image\s*=.*)$",
        r"# harbor-strands: disabled so Dockerfile prebake is used\n# \1",
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if new == text:
        return False
    if not dry_run:
        toml_path.write_text(new)
    return True


def patch_dockerfile(dockerfile: Path, runner_dest: Path, dry_run: bool) -> str:
    text = dockerfile.read_text()
    if MARKER in text:
        return "skipped"

    runner_dest.parent.mkdir(parents=True, exist_ok=True)
    if not dry_run:
        shutil.copy2(RUNNER_SOURCE, runner_dest)

    updated = ensure_python_for_strands(text)
    updated = updated.rstrip() + BAKE_BLOCK + "\n"

    if not dry_run:
        dockerfile.write_text(updated)
    return "patched"


def discover_tasks(dataset: Path) -> list[str]:
    return sorted(
        p.name
        for p in dataset.iterdir()
        if p.is_dir() and (p / "environment" / "Dockerfile").is_file()
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET,
        help="Harbor task dataset root",
    )
    parser.add_argument(
        "--task-list",
        type=Path,
        help="Newline-separated task names (default: all tasks in dataset, or partial30 list)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not RUNNER_SOURCE.is_file():
        raise SystemExit(f"runner not found: {RUNNER_SOURCE}")

    if args.task_list:
        tasks = [
            line.strip()
            for line in args.task_list.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
    elif args.dataset != DEFAULT_DATASET:
        tasks = discover_tasks(args.dataset)
    elif DEFAULT_TASK_LIST.is_file():
        tasks = [
            line.strip()
            for line in DEFAULT_TASK_LIST.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
    else:
        tasks = discover_tasks(args.dataset)

    counts = {"patched": 0, "skipped": 0, "missing": 0, "toml": 0}
    for name in tasks:
        env_dir = args.dataset / name / "environment"
        dockerfile = env_dir / "Dockerfile"
        toml_path = args.dataset / name / "task.toml"
        if not dockerfile.is_file():
            print(f"MISSING {name}: {dockerfile}")
            counts["missing"] += 1
            continue
        status = patch_dockerfile(dockerfile, env_dir / "strands_runner.py", args.dry_run)
        counts[status] = counts.get(status, 0) + 1
        if toml_path.is_file() and patch_task_toml(toml_path, args.dry_run):
            counts["toml"] += 1
            status = f"{status}+toml"
        print(f"{status.upper():7} {name}")

    print(f"\nDone: {counts}")


if __name__ == "__main__":
    main()
