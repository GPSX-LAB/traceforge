#!/usr/bin/env python3
"""Self-contained path resolution helpers for `traceforge`.

All paths inside `traceforge` are anchored to `ROUTER_ROOT` (relative to this file),
so scripts work identically whether opened as a sub-workspace inside a monorepo or
split into a standalone repository via `git subtree split`.

Optional external hardware baselines are resolved via:
  1. Environment variable `TRACEFORGE_HARDWARE_ROOT` (when set)
  2. Sibling monorepo directory `ROUTER_ROOT.parent.parent / "hardware"` (only if it exists)

Never raises `IndexError` regardless of directory depth and never returns a silent
non-existent path for external hardware lookups.
"""

from __future__ import annotations

import os
import pathlib
import shutil
from typing import Mapping

ADAPTER_DIR: pathlib.Path = pathlib.Path(__file__).resolve().parent
ROUTER_ROOT: pathlib.Path = ADAPTER_DIR.parent.parent
BENCHMARKS_DIR: pathlib.Path = ROUTER_ROOT / "benchmarks"
OSS_CORPUS_DIR: pathlib.Path = BENCHMARKS_DIR / "oss_corpus"
OSS_CACHE_DIR: pathlib.Path = BENCHMARKS_DIR / ".oss_cache"
OSS_MANIFEST: pathlib.Path = OSS_CORPUS_DIR / "corpus_manifest.yaml"
MICRO_ECO_DIR: pathlib.Path = BENCHMARKS_DIR / "micro_eco"

DEFAULT_ROUTER_RELEASE: pathlib.Path = ROUTER_ROOT / "target" / "release" / "router-cli"
DEFAULT_ROUTER_DEBUG: pathlib.Path = ROUTER_ROOT / "target" / "debug" / "router-cli"

ROUTER_BIN_ENVS: tuple[str, ...] = ("TRACEFORGE_BIN", "PCB_ROUTER_BIN")

HARDWARE_ROOT_ENV: str = "TRACEFORGE_HARDWARE_ROOT"



def _monorepo_hardware_candidate(router_root: pathlib.Path) -> pathlib.Path | None:
    """Return `router_root.parent.parent / 'hardware'` without risking `IndexError`."""
    resolved = router_root.resolve()
    parent = resolved.parent
    if parent == resolved:
        return None
    grandparent = parent.parent
    if grandparent == parent:
        return None
    return grandparent / "hardware"


def resolve_hardware_root(
    *,
    router_root: pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path | None:
    """Locate optional external `hardware/` root, or return `None` if unavailable.

    Resolution order:
      1. `TRACEFORGE_HARDWARE_ROOT` environment variable (if set and non-empty).
         When explicitly set to a missing directory, returns `None` rather than
         silently falling back to a sibling directory.
      2. Sibling `ROUTER_ROOT.parent.parent / "hardware"` if that directory exists.
    """
    env_map = os.environ if env is None else env
    raw = env_map.get(HARDWARE_ROOT_ENV, "").strip()
    if raw:
        cand = pathlib.Path(raw).expanduser()
        return cand.resolve() if cand.is_dir() else None

    sibling = _monorepo_hardware_candidate(router_root or ROUTER_ROOT)
    if sibling is not None and sibling.is_dir():
        return sibling.resolve()
    return None


def require_hardware_root(
    purpose: str,
    *,
    router_root: pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
    hint: str | None = None,
) -> pathlib.Path:
    """Resolve external hardware root or raise a clear `FileNotFoundError`."""
    env_map = os.environ if env is None else env
    hw_root = resolve_hardware_root(router_root=router_root, env=env_map)
    if hw_root is not None:
        return hw_root

    raw = env_map.get(HARDWARE_ROOT_ENV, "").strip()
    extra = f" {hint}" if hint else ""
    if raw:
        raise FileNotFoundError(
            f"{purpose} requires an external hardware directory, but "
            f"{HARDWARE_ROOT_ENV}={raw!r} does not exist or is not a directory.{extra}"
        )

    sibling = _monorepo_hardware_candidate(router_root or ROUTER_ROOT)
    sibling_note = f" (sibling probe {sibling} not found)" if sibling is not None else ""
    raise FileNotFoundError(
        f"{purpose} requires an external hardware directory{sibling_note}. "
        f"Set {HARDWARE_ROOT_ENV}=/path/to/hardware to enable external hardware baselines.{extra}"
    )


def resolve_hardware_path(
    relpath: str | pathlib.Path,
    *,
    purpose: str = "external hardware asset",
    required: bool = False,
    router_root: pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
    hint: str | None = None,
) -> pathlib.Path | None:
    """Resolve a path relative to the external hardware root."""
    if required:
        hw_root = require_hardware_root(purpose, router_root=router_root, env=env, hint=hint)
        target = hw_root / relpath
        if not target.exists():
            extra = f" {hint}" if hint else ""
            raise FileNotFoundError(
                f"{purpose} not found at {target} (hardware root: {hw_root}).{extra}"
            )
        return target

    hw_root = resolve_hardware_root(router_root=router_root, env=env)
    if hw_root is None:
        return None
    target = hw_root / relpath
    return target if target.exists() else None



def find_router_bin(
    explicit: pathlib.Path | str | None = None,
    *,
    allow_debug: bool = True,
    router_root: pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Locate the `router-cli` / `traceforge` binary across source, installed, and PATH locations."""
    if explicit is not None:
        cand = pathlib.Path(explicit).expanduser().resolve()
        if not cand.exists():
            raise FileNotFoundError(f"router-cli binary not found at {cand}")
        return cand

    env_map = os.environ if env is None else env
    for env_key in ROUTER_BIN_ENVS:
        raw = env_map.get(env_key, "").strip()
        if raw:
            cand = pathlib.Path(raw).expanduser()
            if not cand.exists():
                raise FileNotFoundError(
                    f"{env_key}={raw!r} does not exist. Provide a valid router-cli/traceforge binary path."
                )
            return cand.resolve()

    root = router_root or ROUTER_ROOT
    bin_candidates = [
        root / "bin" / "router-cli",
        root / "bin" / "router-cli.exe",
        root / "bin" / "traceforge",
        root / "bin" / "traceforge.exe",
        root / "target" / "release" / "router-cli",
        root / "target" / "release" / "router-cli.exe",
    ]
    if allow_debug:
        bin_candidates.extend(
            [
                root / "target" / "debug" / "router-cli",
                root / "target" / "debug" / "router-cli.exe",
            ]
        )
    cache_home = pathlib.Path.home() / ".cache" / "traceforge" / "bin"
    bin_candidates.extend(
        [
            cache_home / "router-cli",
            cache_home / "router-cli.exe",
            cache_home / "traceforge",
            cache_home / "traceforge.exe",
        ]
    )
    for cand in bin_candidates:
        if cand.exists():
            return cand.resolve()

    for cmd_name in ("traceforge", "router-cli"):
        which_hit = shutil.which(cmd_name)
        if which_hit:
            return pathlib.Path(which_hit).resolve()

    release = root / "target" / "release" / "router-cli"
    debug = root / "target" / "debug" / "router-cli"
    if allow_debug:
        raise FileNotFoundError(
            f"router-cli not found; checked bin/, {release}, {debug}, {cache_home}, and PATH. "
            f"Set TRACEFORGE_BIN=/path/to/router-cli, install via scripts/install_router_cli.py, or build with `cargo build --release` in {root}."
        )
    raise FileNotFoundError(
        f"router-cli release binary not found; expected {root / 'bin' / 'router-cli'} or {release}."
    )


def format_relative_to_router(
    path: pathlib.Path,
    *,
    router_root: pathlib.Path | None = None,
) -> str:
    """Return path relative to `ROUTER_ROOT` when contained inside it, else full path."""
    root = (router_root or ROUTER_ROOT).resolve()
    try:
        return str(path.resolve().relative_to(root))
    except ValueError:
        return str(path)
