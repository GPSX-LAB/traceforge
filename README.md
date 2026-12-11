# <img src="./docs/assets/logo-spider.svg" width="44" height="44" align="absmiddle" alt="TraceForge Logo" /> TraceForge

[中文](./README.zh-CN.md) · [What It Is](#what-it-is) · [Why Use It](#why-use-it) · [What It Can Do](#what-it-can-do) · [What Is Working Today](#what-is-working-today) · [Quick Start](#quick-start) · [Ecosystem](#gpsx-lab-hardware-and-eda-ecosystem)

![TraceForge KiCad 10 PCB Auto-Router and Benchmark Suite](./docs/assets/traceforge-banner.svg)

<p align="center">
  <a href="https://www.kicad.org/"><img alt="KiCad 10" src="https://img.shields.io/badge/KiCad-10%20pcbnew-374151?style=for-the-badge&logo=kicad&logoColor=white&labelColor=111827"></a>
  <a href="./docs/IR_V1_SPEC.md"><img alt="JSON IR v1.0" src="https://img.shields.io/badge/JSON%20IR-v1.0-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./benchmarks/oss_corpus/corpus_manifest.yaml"><img alt="OSS Corpus" src="https://img.shields.io/badge/OSS%20Corpus-14%20Boards-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="https://gpsx.io"><img alt="GPSX LAB" src="https://img.shields.io/badge/GPSX%20LAB-gpsx.io-2563eb?style=for-the-badge&labelColor=111827"></a>
</p>

## What It Is

**TraceForge** is a deterministic PCB auto-router for KiCad 10 by **[GPSX LAB LLC](https://gpsx.io)**. Give it a KiCad board, and it routes tracks and vias automatically and verifies the output against KiCad's official DRC (`kicad-cli pcb drc`).

---

## Why Use It

Auto-routing a KiCad board often runs into three practical snags:

- **Java and DSN/SES roundtrip friction**: Traditional tools like FreeRouting require Java plus Specctra DSN/SES export and import steps, which can drop rule nuances. TraceForge connects directly to KiCad 10 via `pcbnew` and `router-cli` with no Java runtime or DSN/SES conversion.
- **Silent rule drift**: Copying only `.kicad_pcb` into `/tmp` causes KiCad to fall back to default clearances, hiding shorts or splitting copper pours. TraceForge stages `.kicad_pcb`, `.kicad_pro`, and `.kicad_dru` together (`staged_board.py`).
- **Unrepeatable runs and DRC surprises**: Randomness inside a router makes debugging hard, and an internal check can still fail `kicad-cli pcb drc`. TraceForge keeps runs deterministic when `perturb_seed` is unset and cross-checks results directly against `kicad-cli`.

---

## What It Can Do

- **Route KiCad 10 Boards Automatically**: Read pads, nets, rules, and zones from `pcbnew`, run automated routing via `router-cli`, and write routed tracks and vias back into `.kicad_pcb`.
- **Stage Temp Boards Safely**: Copy the board file triplet (`.kicad_pcb`, `.kicad_pro`, `.kicad_dru`) together before zone refills or DRC checks.
- **Fix Silkscreen Overlaps**: Reposition reference designators clear of pads and board edges with `silkscreen_solver.py`.
- **Cross-Check Official KiCad DRC**: Compare `router-cli verify-drc` item-by-item against `kicad-cli pcb drc` using `diff_drc_harness.py`.
- **Run 14-Board Open Benchmarks**: Fetch 14 pinned open-source KiCad boards (2-layer, 4-layer, and 6-layer) and evaluate `S1` hotspot repair or `S2` full-board reroutes.
- **Verify Binary Downloads**: Install precompiled `router-cli` binaries with SHA-256 checksum validation via `scripts/install_router_cli.py`.

---

## What Is Working Today

All items below are verified directly inside this repository:

- **29/29 Adapter Regression Tests Pass**: Verified on KiCad 10 Python (`adapters/kicad-python/test_m5_framework.py`) covering `pcbnew` IR roundtrips, `/tmp` triplet staging, silkscreen clearance, and differential DRC parsing.
- **Versioned `JSON IR v1.0` Contract**: Typed millimeter schema (`BoardIr` and `RouteResultIr`) documented in [`docs/IR_V1_SPEC.md`](./docs/IR_V1_SPEC.md).
- **14-Board Open Corpus Manifest**: Exact commit SHAs pinned for 3 two-layer, 9 four-layer, and 2 six-layer KiCad boards in [`benchmarks/oss_corpus/corpus_manifest.yaml`](./benchmarks/oss_corpus/corpus_manifest.yaml).
- **Benchmark and Multi-Seed Tooling**: Ready-to-run scripts for `S1`/`S2` scoring (`oss_scorecard.py`), differential DRC (`diff_drc_harness.py`), multi-seed perturbation runs (`multi_run_eval.py`), and failure breakdown (`analyze_failure_pareto.py`).

> **Scope Note**: This repository contains the MIT-licensed KiCad adapter, `JSON IR v1.0` specification, benchmark scripts, and `router-cli` installer. Install `router-cli` via `scripts/install_router_cli.py` or set `TRACEFORGE_BIN` to run full PCB auto-routing end-to-end. For neutral router-vs-router scores and hidden-ground PCB comparison images across all 14 boards, see **[Open PCB Routing Benchmarks](https://github.com/GPSX-LAB/open-pcb-routing-benchmarks)**.`

---

## Architecture

![TraceForge Architecture: JSON IR v1 Contract Boundary](./docs/assets/traceforge-architecture.svg)

---

## Routing and Official DRC Flow

![TraceForge Routing and Differential DRC Pipeline](./docs/assets/traceforge-pipeline.svg)

---

## 14-Board Open-Source KiCad Benchmark Corpus

![TraceForge Benchmark Corpus and Spec Dashboard](./docs/assets/traceforge-corpus-dashboard.svg)

All 14 boards are pinned by Git commit SHA in [`benchmarks/oss_corpus/corpus_manifest.yaml`](./benchmarks/oss_corpus/corpus_manifest.yaml):

<details>
<summary>View all 14 pinned benchmark boards (3 x 2-Layer, 9 x 4-Layer, 2 x 6-Layer)</summary>

| ID | Board | Layers | Source |
| :--- | :--- | :---: | :--- |
| `l1_2l_sensor` | SparkFun Qwiic IMU BMI330 | 2L | SparkFun |
| `l2_dcdc_power` | Smart Battery Charger (Buck Power) | 2L | hasanberkdasar |
| `l3_4l_mcu_qfn` | SparkFun Thing Plus ESP32-S3 | 4L | SparkFun |
| `l4_dense_interface` | SparkFun Particulate Matter Sensor BMV080 | 2L | SparkFun |
| `l5_4l_usbc_power` | Antmicro USB-C Power Adapter | 4L | Antmicro |
| `l6_4l_audio_qfn` | SparkFun Audio Player Breakout MY1690X-16S | 4L | SparkFun |
| `l7_4l_touch_bga` | SparkFun Red Vision Touch Display | 4L | SparkFun |
| `l8_4l_cam_hm01b0` | SparkFun Camera Board HM01B0 | 4L | SparkFun |
| `l9_4l_imu_usbc` | SparkFun IM19 IMU Breakout | 4L | SparkFun |
| `l10_4l_gnss_m8q` | SparkFun Qwiic GNSS SAM-M8Q | 4L | SparkFun |
| `l11_4l_stepper_qfn` | SparkFun Stepper Motor Breakout TC78H670FTG | 4L | SparkFun |
| `l12_6l_lpddr4_testbed` | Antmicro LPDDR4 Testbed | 6L | Antmicro |
| `l13_6l_xrp_controller` | SparkFun XRP Controller | 6L | SparkFun |
| `l14_4l_pico_ice` | tinyVision.ai pico-ice (Rev3) | 4L | tinyVision.ai |

</details>

---

## Quick Start

### 1. Run Adapter Tests (No `router-cli` Binary Required)

```bash
PY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
"$PY" -m unittest discover -s adapters/kicad-python -p 'test_m5_framework.py' -v
```

### 2. Install or Point to `router-cli`

```bash
python3 scripts/install_router_cli.py --version latest
# Or use a local binary:
python3 scripts/install_router_cli.py --from-local /path/to/router-cli
```

You can also export `TRACEFORGE_BIN=/path/to/router-cli` without copying files into `bin/`.

### 3. Run Benchmarks and Differential DRC

```bash
# Fetch a pinned open-source KiCad board into benchmarks/.oss_cache/
python3 benchmarks/oss_corpus/fetch_oss_corpus.py --board l3_4l_mcu_qfn

# Cross-check router-cli verify-drc against kicad-cli pcb drc
"$PY" benchmarks/diff_drc_harness.py --boards l3_4l_mcu_qfn --out /tmp/diff_drc_report.json

# Run S1/S2 scorecard evaluation
"$PY" benchmarks/oss_corpus/oss_scorecard.py --mode s2 --board l3_4l_mcu_qfn --output /tmp/l3_s2.json
```

---

## Repository Layout

```text
traceforge/
├── adapters/kicad-python/     # KiCad pcbnew bridge, /tmp triplet staging, silkscreen solver & tests
├── benchmarks/
│   ├── oss_corpus/            # 14-board corpus_manifest.yaml, fetcher & S1/S2 scorecard
│   ├── diff_drc_harness.py    # Differential DRC check: router-cli verify-drc vs kicad-cli
│   ├── multi_run_eval.py      # Multi-seed perturbation benchmark harness
│   └── analyze_failure_pareto.py
├── docs/
│   ├── IR_V1_SPEC.md          # Full JSON IR v1.0 contract (BoardIr & RouteResultIr)
│   └── assets/                # Spider logo, banner, and bilingual workflow SVGs
└── scripts/
    └── install_router_cli.py  # Cross-platform SHA-256 binary installer
```

## GPSX LAB Hardware and EDA Ecosystem

| Project | Role | What It Solves | License |
| :--- | :--- | :--- | :---: |
| **[OhMyHardware](https://github.com/GPSX-LAB/ohmyhardware)** | Early Product Spec Alignment | Syncs 3D enclosures, 2D engineering sketches, PCB clearance checks, screen states, and offline HTML spec exports from one `ProductSpec` JSON file. | `MIT` |
| **TraceForge** *(this repository)* | KiCad 10 PCB Auto-Router | Routes KiCad 10 boards without Java or DSN/SES roundtrips, stages rules safely in `/tmp`, cleans silkscreen, and verifies against `kicad-cli` DRC. | `MIT` |
| **[Open PCB Routing Benchmarks](https://github.com/GPSX-LAB/open-pcb-routing-benchmarks)** | 14-Board Fair Benchmark | Grades any PCB router on 14 real open-source KiCad boards (2L/4L/6L) using KiCad 10 official DRC, `99 mm` canary checks, and `S1`/`S2` tasks. | `MIT` |

## License

- All Python adapters, benchmark scripts, manifests, and specifications in this repository use the **[MIT License](./LICENSE)** (Copyright (c) 2026 [GPSX LAB LLC](https://gpsx.io)).
- Precompiled `router-cli` / `traceforge` binaries follow their separate release terms.
