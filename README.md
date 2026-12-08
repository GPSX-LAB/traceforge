# TraceForge

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**TraceForge** is a deterministic, KiCad 10-compatible PCB routing adapter, open benchmark suite, and binary distribution wrapper by **[GPSX LAB LLC](https://gpsx.io)** (`@gpsxlab`).

TraceForge follows an **Open-Core** architecture around the versioned **[JSON IR v1 (`schema_version = "1.0"`)](docs/IR_V1_SPEC.md)** boundary:

- **Open Source (this repository, MIT)**:
  - `adapters/kicad-python/`: KiCad `pcbnew` rules/geometry bridge, safe `/tmp` triplet staging (`staged_board.py`), vectorized in-memory silkscreen solver (`silkscreen_solver.py`), and regression tests (`test_m5_framework.py`).
  - `benchmarks/`: Reproducible 14-board open-source KiCad benchmark corpus (`oss_corpus/`), differential KiCad DRC harness (`diff_drc_harness.py`), multi-seed perturbation evaluator (`multi_run_eval.py`), and failure Pareto classifier (`analyze_failure_pareto.py`).
  - `docs/IR_V1_SPEC.md`: Full specification of the EDA-agnostic JSON IR v1 contract.
  - `scripts/install_router_cli.py`: Cross-platform installer with SHA-256 verification for the precompiled `router-cli` / `traceforge` binary.
- **Closed-Source Core Binary (`router-cli` / `traceforge`)**:
  - Multi-resolution 3D grid PathFinder negotiation, `rstar` continuous DRC kernel (`verify-drc`), staged bus-aware routing, reference/split-plane protection, and octilinear `gloss` distributed as stripped native binaries.

---

## Quick Start

### 1. Install the `router-cli` Binary

From GitHub Releases (once published):

```bash
python3 scripts/install_router_cli.py --version latest
```

Or install from a local binary path (useful for offline or custom builds):

```bash
python3 scripts/install_router_cli.py --from-local /path/to/router-cli
```

You can also point `TRACEFORGE_BIN=/path/to/router-cli` directly without copying files into `bin/`.

### 2. Run Adapter Regression Tests

```bash
PY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
"$PY" -m unittest discover -s adapters/kicad-python -p 'test_m5_framework.py' -v
```

### 3. Reproduce the Open-Source KiCad Benchmarks

```bash
# Fetch open-source KiCad benchmark boards into benchmarks/.oss_cache/
python3 benchmarks/oss_corpus/fetch_oss_corpus.py --board l3_4l_mcu_qfn

# Run differential DRC check (router-cli verify-drc vs kicad-cli pcb drc)
"$PY" benchmarks/diff_drc_harness.py --boards l3_4l_mcu_qfn --out /tmp/diff_drc_report.json

# Run S1/S2 scorecard evaluation
"$PY" benchmarks/oss_corpus/oss_scorecard.py --mode s2 --board l3_4l_mcu_qfn --output /tmp/l3_s2.json
```

---

## Links

- Organization: <https://github.com/GPSX-LAB>
- Website: <https://gpsx.io>
- License: [MIT](LICENSE) (for all code, adapters, and benchmark scripts in this repository)
