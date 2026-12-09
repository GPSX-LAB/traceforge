# <img src="./docs/assets/logo-spider.svg" width="36" height="36" align="absmiddle" alt="TraceForge Logo" /> TraceForge

[中文](./README.zh-CN.md) · [Architecture](#open-core-architecture) · [Pipeline](#deterministic-routing--differential-drc-loop) · [14-Board Corpus](#14-board-open-source-kicad-benchmark-corpus) · [Quick Start](#quick-start) · [Layout](#repository-layout) · [License](#license--open-core-boundary)

![TraceForge — KiCad 10 PCB Routing Adapter & Open Benchmark Suite](./docs/assets/traceforge-banner.png)

<p align="center">
  <a href="https://www.kicad.org/"><img alt="KiCad 10" src="https://img.shields.io/badge/KiCad-10%20pcbnew-374151?style=for-the-badge&logo=kicad&logoColor=white&labelColor=111827"></a>
  <a href="./docs/IR_V1_SPEC.md"><img alt="JSON IR v1.0" src="https://img.shields.io/badge/JSON%20IR-v1.0-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./benchmarks/oss_corpus/corpus_manifest.yaml"><img alt="OSS Corpus" src="https://img.shields.io/badge/OSS%20Corpus-14%20Boards-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./LICENSE"><img alt="Open-Core MIT" src="https://img.shields.io/badge/Adapter%20%26%20Bench-MIT-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="https://gpsx.io"><img alt="GPSX LAB" src="https://img.shields.io/badge/GPSX%20LAB-gpsx.io-2563eb?style=for-the-badge&labelColor=111827"></a>
</p>

**TraceForge** is a deterministic, KiCad 10-compatible PCB routing adapter, open benchmark suite, and binary distribution wrapper by **[GPSX LAB LLC](https://gpsx.io)**.

- **Versioned `JSON IR v1.0` Boundary**: Decouples EDA frontends (`pcbnew`) from the routing and DRC engine via a typed millimeter-unit schema ([`docs/IR_V1_SPEC.md`](./docs/IR_V1_SPEC.md)).
- **Bit-Reproducible Deterministic Routing**: When `perturb_seed` is unset (`null`), `router-cli` executes deterministically across runs with bounded A* and stage budgets.
- **Safe `/tmp` Triplet Staging (`staged_board.py`)**: Always copies `.kicad_pcb`, `.kicad_pro`, and `.kicad_dru` together before zone refills or DRC so clearance rules never silently drift.
- **Differential DRC Oracle (`diff_drc_harness.py`)**: Cross-checks `router-cli verify-drc` directly against `kicad-cli pcb drc` across real 2-layer, 4-layer, and 6-layer open-source KiCad boards.

---

## Open-Core Architecture

![TraceForge Open-Core Architecture — JSON IR v1 Contract Boundary](./docs/assets/traceforge-architecture.svg)

TraceForge separates open adapters and reproducible benchmarks (MIT) from the compiled `router-cli` core binary:

- **Open Source (`MIT`, this repository)**: `adapters/kicad-python/` (`router_bridge.py`, `staged_board.py`, `silkscreen_solver.py`, `test_m5_framework.py`), `benchmarks/` (14-board OSS corpus, `diff_drc_harness.py`, `multi_run_eval.py`, `analyze_failure_pareto.py`), `docs/IR_V1_SPEC.md`, and `scripts/install_router_cli.py`.
- **Closed-Source Core Binary (`router-cli`)**: Multi-resolution 3D PathFinder negotiation, `rstar` continuous DRC kernel (`verify-drc`), staged bus-aware routing, `reference_plane` / `split_power_plane` protection, octilinear `gloss`, and `micro-eco`.

---

## Deterministic Routing & Differential DRC Loop

![TraceForge Deterministic Routing & Differential DRC Loop](./docs/assets/traceforge-pipeline.svg)

---

## 14-Board Open-Source KiCad Benchmark Corpus

![TraceForge Benchmark Corpus & Spec Dashboard](./docs/assets/traceforge-corpus-dashboard.svg)

All 14 boards are pinned by Git commit SHA and licensed open-source repositories in [`benchmarks/oss_corpus/corpus_manifest.yaml`](./benchmarks/oss_corpus/corpus_manifest.yaml):

<details>
<summary>View all 14 pinned benchmark boards (3 × 2-Layer, 9 × 4-Layer, 2 × 6-Layer)</summary>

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

### 1. Install the `router-cli` Binary

From GitHub Releases (once published) or from a local binary path:

```bash
python3 scripts/install_router_cli.py --version latest
# Or offline / custom binary:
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
│   └── assets/                # Banner PNG and bilingual architecture/pipeline/dashboard SVGs
└── scripts/
    └── install_router_cli.py  # Cross-platform SHA-256 binary installer
```

## License & Open-Core Boundary

- All Python adapters, benchmark harnesses, manifests, scripts, and specifications in this repository are licensed under the **[MIT License](./LICENSE)** — Copyright (c) 2026 [GPSX LAB LLC](https://gpsx.io).
- The precompiled `router-cli` / `traceforge` routing core binary is distributed separately as closed-source native software.
