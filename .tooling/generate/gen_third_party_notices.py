#!/usr/bin/env python3
"""Write `THIRD_PARTY_NOTICES.md` from the dependency tree. Run by `task gen-notices`.

The lock files at the repository root and in `frontend/` choose the tool of each language:

- `uv.lock`         pip-licenses inside uv's environment
- `pnpm-lock.yaml`  `pnpm licenses list` (production dependencies)

Without a lock, Python reads the active environment's installed packages (pip-licenses) where one of those
two folders declares Python dependencies (`pyproject.toml`, `requirements*.txt`, `setup.py` or `setup.cfg`),
and Node reads `license-checker-rseidelsohn` where a `package.json` is. A language that nothing declares is
not listed, and nothing is installed for it. A tool a lock names that is missing or fails stops
the run, and nothing is written. Running it twice on an unchanged environment gives an identical file.

A repository may add `.tooling/repo/notice-notes.txt` for what those tools cannot list, such as a C library
bundled inside a wheel: one `<package> | <note>` per line (blank lines and lines starting with `#` are
skipped). The note follows the package's license in parentheses. A package named there that is not a
dependency is reported on stderr; a line of another shape stops the run, and nothing is written.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
OUTPUT = REPO_ROOT / "THIRD_PARTY_NOTICES.md"
LOCK_FOLDERS = (REPO_ROOT, REPO_ROOT / "frontend")
# Besides `uv.lock`: without one of these, the active environment holds no dependency of the repository.
PYTHON_DECLARATIONS = ("pyproject.toml", "requirements*.txt", "setup.py", "setup.cfg")
NOTES = REPO_ROOT / ".tooling" / "repo" / "notice-notes.txt"


class CollectionError(Exception):
    """A tool that a lock file names could not list the dependencies."""


class NotesError(Exception):
    """A line of the repository's notes file cannot be used."""


def have(name: str) -> bool:
    return shutil.which(name) is not None


def run(cmd: list[str], cwd: Path | None = None) -> str:
    try:
        out = subprocess.run(
            cmd, cwd=cwd, check=True, capture_output=True, text=True
        )
        return out.stdout
    except subprocess.CalledProcessError as exc:
        print(f"warning: {' '.join(cmd)} exited {exc.returncode}", file=sys.stderr)
        print(exc.stderr, file=sys.stderr)
        return ""
    except FileNotFoundError:
        return ""


def locked_folders(lock_name: str) -> list[Path]:
    """The folders that hold the lock file."""
    return [folder for folder in LOCK_FOLDERS if (folder / lock_name).is_file()]


def declares_python() -> bool:
    """Whether a file declares Python dependencies where lock files are looked for."""
    return any(any(folder.glob(pattern)) for folder in LOCK_FOLDERS for pattern in PYTHON_DECLARATIONS)


def run_locked(cmd: list[str], cwd: Path) -> str:
    """The output of a command a lock file chose; raise `CollectionError` when it cannot run or fails."""
    try:
        return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout
    except FileNotFoundError as error:
        raise CollectionError(f"{cmd[0]} is not installed, and a lock file in {cwd} needs it") from error
    except subprocess.CalledProcessError as error:
        raise CollectionError(f"{' '.join(cmd)} failed in {cwd}:\n{error.stderr}") from error


def pip_licenses_rows(raw: str) -> list[dict[str, str]]:
    """The rows of pip-licenses' JSON output."""
    return [
        {
            "package": entry.get("Name", ""),
            "version": entry.get("Version", ""),
            "license": entry.get("License", ""),
            "source": entry.get("URL", ""),
            "lang": "python",
        }
        for entry in json.loads(raw)
        if entry.get("Name")
    ]


def pnpm_rows(raw: str) -> list[dict[str, str]]:
    """The rows of `pnpm licenses list --json`: packages grouped under their license."""
    if not raw.lstrip().startswith("{"):
        return []  # pnpm answers with a sentence when there is no production dependency
    return [
        {
            "package": entry.get("name", ""),
            "version": version,
            "license": license_name,
            "source": entry.get("homepage", ""),
            "lang": "node",
        }
        for license_name, entries in json.loads(raw).items()
        for entry in entries
        for version in entry.get("versions") or [entry.get("version", "")]
    ]


def python_deps() -> list[dict[str, str]]:
    """Collect Python deps via pip-licenses (= JSON output)."""
    uv_folders = locked_folders("uv.lock")
    if uv_folders:
        command = ["uv", "run", "--with", "pip-licenses", "pip-licenses", "--format", "json", "--with-urls"]
        return [row for folder in uv_folders for row in pip_licenses_rows(run_locked(command, folder))]
    if not declares_python():
        return []
    if not have("pip-licenses"):
        if have("pip"):
            print("info: installing pip-licenses into the active env", file=sys.stderr)
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet", "pip-licenses"],
                check=False,
            )
        if not have("pip-licenses"):
            return []
    raw = run(["pip-licenses", "--format", "json", "--with-urls"])
    if not raw:
        return []
    try:
        return pip_licenses_rows(raw)
    except json.JSONDecodeError:
        return []


def node_deps() -> list[dict[str, str]]:
    """Collect Node deps via pnpm, or license-checker-rseidelsohn without a pnpm lock."""
    pnpm_folders = locked_folders("pnpm-lock.yaml")
    if pnpm_folders:
        command = ["pnpm", "licenses", "list", "--prod", "--json"]
        return [row for folder in pnpm_folders for row in pnpm_rows(run_locked(command, folder))]
    # An installed checker is used as is; otherwise npx runs it from its own cache, so
    # nothing is installed machine-wide.
    if have("license-checker-rseidelsohn"):
        checker = ["license-checker-rseidelsohn"]
    elif have("npx"):
        checker = ["npx", "--yes", "license-checker-rseidelsohn"]
    else:
        return []

    # Search candidate roots for a node project.
    for candidate in LOCK_FOLDERS:
        if (candidate / "package.json").is_file():
            raw = run([*checker, "--json", "--production"], cwd=candidate)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            out: list[dict[str, str]] = []
            for key, entry in data.items():
                name, _, version = key.rpartition("@")
                out.append({
                    "package": name or key,
                    "version": version,
                    "license": entry.get("licenses", ""),
                    "source": entry.get("repository", ""),
                    "lang": "node",
                })
            return out
    return []



def load_notes(path: Path) -> dict[str, str]:
    """The note of each package in the notes file; none when there is no file."""
    if not path.is_file():
        return {}
    notes: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        package, _, note = (part.strip() for part in line.partition("|"))
        # A second `|` would add a column to the table; a second line would replace the first note unseen.
        if not package or not note or "|" in note or package in notes:
            where = f"{path.relative_to(REPO_ROOT)}:{number}"
            raise NotesError(f"{where}: expected one `<package> | <note>` line per package, got: {line}")
        notes[package] = note
    return notes


def with_notes(rows: list[dict[str, str]], notes: dict[str, str]) -> list[dict[str, str]]:
    """The rows with each noted package's license followed by its note in parentheses."""
    return [
        {**row, "license": f"{row['license'] or 'UNKNOWN'} ({notes[row['package']]})"}
        if row["package"] in notes
        else row
        for row in rows
    ]


def render(rows: Iterable[dict[str, str]]) -> str:
    rows = sorted(rows, key=lambda r: (r["lang"], r["package"].lower(), r["version"]))
    lines = [
        "# Third-Party Notices",
        "",
        "This file is **auto-generated** by `task gen-notices` (=",
        f"`{Path(__file__).resolve().relative_to(REPO_ROOT)}`). Do not edit by hand;",
        "re-run the generator and commit the diff.",
        "",
        "| lang | package | version | license | source |",
        "|---|---|---|---|---|",
    ]
    for r in rows:
        src = r["source"] or ""
        if src and src.startswith("http"):
            src = f"[link]({src})"
        lines.append(
            f"| {r['lang']} | {r['package']} | {r['version']} | "
            f"{r['license'] or 'UNKNOWN'} | {src} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    rows: list[dict[str, str]] = []
    try:
        notes = load_notes(NOTES)
        rows.extend(python_deps())
        rows.extend(node_deps())
    except (CollectionError, NotesError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if not rows:
        print(
            f"warning: no deps collected, {OUTPUT.name} is left as it is (= no Python / Node dependency\n"
            "declared or installed). Run after `task setup` so pip-licenses / npm see installed deps.",
            file=sys.stderr,
        )
        return 1
    for package in sorted(notes.keys() - {row["package"] for row in rows}):
        print(f"warning: {NOTES.relative_to(REPO_ROOT)} names {package}, which is not a dependency", file=sys.stderr)
    OUTPUT.write_text(render(with_notes(rows, notes)), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(REPO_ROOT)} ({len(rows)} entries)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
