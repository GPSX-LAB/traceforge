#!/usr/bin/env python3
"""Fetch and verify pinned open-source KiCad corpus boards into `.oss_cache/`."""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys

import yaml

THIS_DIR = pathlib.Path(__file__).resolve().parent
ROUTER_ROOT = THIS_DIR.parent.parent
ADAPTER_DIR = ROUTER_ROOT / "adapters" / "kicad-python"
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

from router_paths import OSS_CACHE_DIR as CACHE_DIR, OSS_MANIFEST as DEFAULT_MANIFEST  # noqa: E402


def _git_head(repo_dir: pathlib.Path) -> str | None:
    if not (repo_dir / ".git").exists():
        return None
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    return res.stdout.strip() if res.returncode == 0 else None


def fetch_board(entry: dict, force: bool = False) -> dict:
    bid = entry["id"]
    url = entry["repo_url"]
    sha = entry["commit_sha"]
    pcb_rel = entry["pcb_relpath"]
    target = CACHE_DIR / bid

    if force and target.exists():
        shutil.rmtree(target)

    current_sha = _git_head(target)
    pcb_path = target / pcb_rel
    if current_sha == sha and pcb_path.exists():
        return {
            "id": bid,
            "status": "cached",
            "commit_sha": sha,
            "pcb_path": str(pcb_path),
        }

    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)

    # Try shallow fetch of exact pinned commit; fallback to full clone if server disallows direct SHA fetch.
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    subprocess.run(["git", "-C", str(target), "remote", "add", "origin", url], check=True)
    fetch_res = subprocess.run(
        ["git", "-C", str(target), "fetch", "--depth", "1", "origin", sha],
        capture_output=True,
        text=True,
    )
    if fetch_res.returncode == 0:
        subprocess.run(["git", "-C", str(target), "checkout", "-q", "FETCH_HEAD"], check=True)
    else:
        shutil.rmtree(target)
        subprocess.run(["git", "clone", "--quiet", url, str(target)], check=True)
        subprocess.run(["git", "-C", str(target), "checkout", "-q", sha], check=True)

    actual_sha = _git_head(target)
    if actual_sha != sha:
        raise RuntimeError(f"{bid}: expected SHA {sha}, got {actual_sha}")
    if not pcb_path.exists():
        raise FileNotFoundError(f"{bid}: missing pcb_relpath {pcb_rel} in {target}")

    return {
        "id": bid,
        "status": "fetched",
        "commit_sha": actual_sha,
        "pcb_path": str(pcb_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch pinned OSS KiCad corpus into .oss_cache/")
    parser.add_argument("--manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--board", default="all", help="Board ID from manifest or 'all'")
    parser.add_argument("--queue", choices=["compact", "large", "all"], default="all",
                        help="Board queue filter for --board all (default: all)")
    parser.add_argument("--force", action="store_true", help="Re-clone even if pinned SHA is cached")
    args = parser.parse_args()

    manifest = yaml.safe_load(args.manifest.read_text(encoding="utf-8"))
    boards = manifest.get("boards", [])
    if args.board == "all" and args.queue != "all":
        boards = [b for b in boards if b.get("queue", "compact") == args.queue]
    if args.board != "all":
        boards = [b for b in boards if b["id"] == args.board]
        if not boards:
            print(f"Unknown board id: {args.board}", file=sys.stderr)
            return 2

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    results = [fetch_board(b, force=args.force) for b in boards]
    print(json.dumps({"boards": results, "all_ready": True}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
