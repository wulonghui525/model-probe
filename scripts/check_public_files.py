"""Check Git candidate or staged contents and optionally export a clean source tree."""

import argparse
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_DIRS = {"artifacts", "node_modules", "dist", "runs", "runtime", ".venv", "__pycache__", ".git"}
PATTERNS = {
    "credential pattern": re.compile(r"sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}"),
    "private key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "personal absolute path": re.compile(r"/" r"Users/[^/\s]+/|/" r"var/folders/"),
    "credential in URL": re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
}


def candidate_files(staged):
    """Read the Git index for staged checks so uncommitted edits cannot hide staged secrets."""
    if not (ROOT / ".git").exists():
        raise ValueError("请先初始化本地 Git 仓库，再检查准备公开的文件。")
    args = ["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"] if staged else ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]
    result = subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True)
    for name in sorted(set(result.stdout.decode().split("\0")) - {""}):
        path = ROOT / name
        if staged:
            data = subprocess.run(["git", "-C", str(ROOT), "show", ":" + name], check=True, capture_output=True).stdout
        elif path.is_file():
            data = path.read_bytes()
        else:
            continue
        yield name, data


def check_file(name, data):
    """Report locations and categories only, never matched secret values."""
    path = Path(name)
    if (any(part in FORBIDDEN_DIRS or part.startswith("dist-") for part in path.parts)
            or path.name in {"auth.json", ".DS_Store"}
            or (path.name.startswith("credentials") and path.suffix == ".json")
            or any(ending in path.name for ending in (".db-", ".sqlite-", ".sqlite3-"))
            or path.suffix in {".db", ".sqlite", ".sqlite3", ".log", ".pyc", ".pem", ".key", ".p12", ".pfx"}
            or (path.name.startswith(".env") and path.name != ".env.example")):
        return [f"{name}: private/runtime file cannot be published"]
    try:
        source = data.decode("utf-8")
    except UnicodeError:
        return []  # Public images require separate visual inspection.
    return [f"{name}:{number}: {label}" for number, line in enumerate(source.splitlines(), 1)
            for label, pattern in PATTERNS.items() if pattern.search(line)]


def main():
    """Verify candidates before exporting; no partial export is created when checks fail."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true")
    parser.add_argument("--export", type=Path)
    args = parser.parse_args()
    try:
        files = list(candidate_files(args.staged))
    except (ValueError, subprocess.CalledProcessError) as error:
        print(str(error) if isinstance(error, ValueError) else "Git 文件清单读取失败。", file=sys.stderr)
        return 2
    errors = [error for name, data in files for error in check_file(name, data)]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    if args.export:
        destination = args.export.expanduser().resolve()
        if destination.exists():
            print("导出目录必须尚不存在。", file=sys.stderr)
            return 2
        destination.mkdir(parents=True)
        for name, data in files:
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if target.suffix == ".command":
                target.chmod(0o755)
    print(f"Public-file check passed: {len(files)} files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
