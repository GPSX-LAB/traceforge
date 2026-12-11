# <img src="./docs/assets/logo-spider.svg" width="44" height="44" align="absmiddle" alt="TraceForge Logo" /> TraceForge

[English](./README.md) · [分层架构](#分层架构) · [布线与 DRC 闭环](#确定性布线与差分-drc-闭环) · [14 块开源板语料](#14-块开源-kicad-基准语料库) · [快速开始](#快速开始) · [工具链生态](#gpsx-lab-开源硬件工具链) · [开源协议](#开源协议)

![TraceForge — KiCad 10 PCB 自动布线适配层与开源基准套件](./docs/assets/traceforge-banner-zh.svg)

<p align="center">
  <a href="https://www.kicad.org/"><img alt="KiCad 10" src="https://img.shields.io/badge/KiCad-10%20pcbnew-374151?style=for-the-badge&logo=kicad&logoColor=white&labelColor=111827"></a>
  <a href="./docs/IR_V1_SPEC.md"><img alt="JSON IR v1.0" src="https://img.shields.io/badge/JSON%20IR-v1.0-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./benchmarks/oss_corpus/corpus_manifest.yaml"><img alt="OSS Corpus" src="https://img.shields.io/badge/OSS%20Corpus-14%20Boards-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="https://gpsx.io"><img alt="GPSX LAB" src="https://img.shields.io/badge/GPSX%20LAB-gpsx.io-2563eb?style=for-the-badge&labelColor=111827"></a>
</p>

**TraceForge** 是 **[GPSX LAB LLC](https://gpsx.io)** 打造的确定性 KiCad 10 PCB 自动布线适配层、14 块开源板卡基准套件与二进制分发工具。

- **版本化 `JSON IR v1.0` 契约边界**：通过精确毫米坐标与显式叠层/规则 Schema（[`docs/IR_V1_SPEC.md`](./docs/IR_V1_SPEC.md)）将 EDA 前端（`pcbnew`）与底层布线/DRC 内核解耦。
- **确定性可复现布线**：当 `perturb_seed` 置空（`null`）时，核心求解器按固定预算与网格策略输出比特一致的布线结果。
- **`/tmp` 三件套安全暂存（`staged_board.py`）**：在重铺铜皮或跑 DRC 前成套复制 `.kicad_pcb`、`.kicad_pro` 与 `.kicad_dru`，杜绝规则静默回退导致假短路或铜皮撕裂。
- **差分 DRC 裁判机制（`diff_drc_harness.py`）**：在 2 层、4 层与 6 层开源实板上将 `router-cli verify-drc` 与 `kicad-cli pcb drc` 逐项对照核验。

---

## 分层架构

![TraceForge 分层架构 — 版本化 JSON IR v1 契约边界](./docs/assets/traceforge-architecture-zh.svg)

TraceForge 通过版本化 `JSON IR v1.0` 契约将开源 KiCad 10 适配层与基准工具（`MIT`，本仓库）和原生 `router-cli` 引擎二进制清晰解耦：

- **开源适配与基准层（本仓库 · `MIT`）**：`adapters/kicad-python/`（`router_bridge.py`、`staged_board.py`、`silkscreen_solver.py`、`test_m5_framework.py`）、`benchmarks/`（14 块开源 KiCad 板语料、`diff_drc_harness.py`、`multi_run_eval.py`、`analyze_failure_pareto.py`）、`docs/IR_V1_SPEC.md` 及 `scripts/install_router_cli.py`。
- **预编译引擎二进制（`router-cli`）**：通过 `scripts/install_router_cli.py` 单独获取，基于 `JSON IR v1.0` 契约提供确定性自动布线、几何 DRC 校验（`verify-drc`）、参考平面规则守护、走线整理与布局诊断能力。

---

## 确定性布线与差分 DRC 闭环

![TraceForge 确定性布线与差分 DRC 验证流水线](./docs/assets/traceforge-pipeline-zh.svg)

---

## 14 块开源 KiCad 基准语料库

![TraceForge 基准语料库与规则规格总览](./docs/assets/traceforge-corpus-dashboard-zh.svg)

全部 14 块测试板卡均在 [`benchmarks/oss_corpus/corpus_manifest.yaml`](./benchmarks/oss_corpus/corpus_manifest.yaml) 中锁定了上游开源仓库与 Git Commit SHA：

<details>
<summary>展开查看全部 14 块基准板卡（3 块 2 层板 · 9 块 4 层板 · 2 块 6 层板）</summary>

| ID | 板卡名称 | 层数 | 来源 |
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

## 快速开始

### 1. 安装 `router-cli` 二进制

从 GitHub Releases 下载或指定本地离线二进制：

```bash
python3 scripts/install_router_cli.py --version latest
# 或使用本地预编译二进制：
python3 scripts/install_router_cli.py --from-local /path/to/router-cli
```

也可直接设置环境变量 `TRACEFORGE_BIN=/path/to/router-cli`，无需复制到 `bin/` 目录。

### 2. 运行适配层回归测试

```bash
PY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
"$PY" -m unittest discover -s adapters/kicad-python -p 'test_m5_framework.py' -v
```

### 3. 复现开源 KiCad 基准与差分 DRC

```bash
# 拉取指定开源 KiCad 板卡到 benchmarks/.oss_cache/
python3 benchmarks/oss_corpus/fetch_oss_corpus.py --board l3_4l_mcu_qfn

# 运行差分 DRC 校验（router-cli verify-drc 对比 kicad-cli pcb drc）
"$PY" benchmarks/diff_drc_harness.py --boards l3_4l_mcu_qfn --out /tmp/diff_drc_report.json

# 运行 S1/S2 基准评分
"$PY" benchmarks/oss_corpus/oss_scorecard.py --mode s2 --board l3_4l_mcu_qfn --output /tmp/l3_s2.json
```

---

## 目录结构

```text
traceforge/
├── adapters/kicad-python/     # KiCad pcbnew 桥接、/tmp 三件套暂存、丝印求解器与测试
├── benchmarks/
│   ├── oss_corpus/            # 14 块开源板清单 corpus_manifest.yaml、拉取器与 S1/S2 评分
│   ├── diff_drc_harness.py    # 差分 DRC 校验：router-cli verify-drc vs kicad-cli
│   ├── multi_run_eval.py      # 多随机种子扰动鲁棒性评估
│   └── analyze_failure_pareto.py
├── docs/
│   ├── IR_V1_SPEC.md          # 完整 JSON IR v1.0 契约（BoardIr 与 RouteResultIr）
│   └── assets/                # 视觉 Banner 与中英架构/流水线/仪表盘 SVG
└── scripts/
    └── install_router_cli.py  # 跨平台 SHA-256 校验二进制安装器
```

## GPSX LAB 开源硬件工具链

| 项目 | 定位与分工 | 核心能力 | 开源协议 |
| :--- | :--- | :--- | :---: |
| **[OhMyHardware](https://github.com/GPSX-LAB/ohmyhardware)** | 硬件概念定义与外观对齐 | 单一 `ProductSpec` JSON 联动 3D 外壳、手绘草图、PCB 空间干涉校验、屏幕 UX 模拟与离线 HTML 规格书。 | `MIT` |
| **TraceForge** *（本仓库）* | KiCad 10 布线适配与差分 DRC | 确定性 `pcbnew` 桥接、`JSON IR v1.0` 契约、`/tmp` 三件套安全暂存、丝印求解器与 `router-cli` 安装器。 | `MIT` |
| **[Open PCB Routing Benchmarks](https://github.com/GPSX-LAB/open-pcb-routing-benchmarks)** | 中立 14 板布线公平基准 | 路由无关 KiCad 10 官方 DRC + `99 mm` 金丝雀裁判、`S1`/`S2` 考题、人类原板基线与通用选手接口。 | `MIT` |

## 开源协议

- 本仓库内全部 Python 适配层代码、基准脚本、板卡清单与规范文档均基于 **[MIT License](./LICENSE)** 开源 — Copyright (c) 2026 [GPSX LAB LLC](https://gpsx.io)。
- 预编译的 `router-cli` / `traceforge` 引擎发布包按其各自发布条款单独提供。
