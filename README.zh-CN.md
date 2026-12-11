# <img src="./docs/assets/logo-spider.svg" width="44" height="44" align="absmiddle" alt="TraceForge Logo" /> TraceForge

[English](./README.md) · [项目是什么](#项目是什么) · [有什么用](#有什么用) · [能实现什么](#能实现什么) · [目前实现了什么](#目前实现了什么) · [快速开始](#快速开始) · [工具链生态](#gpsx-lab-开源硬件工具链)

![TraceForge KiCad 10 PCB 自动布线器与基准套件](./docs/assets/traceforge-banner-zh.svg)

<p align="center">
  <a href="https://www.kicad.org/"><img alt="KiCad 10" src="https://img.shields.io/badge/KiCad-10%20pcbnew-374151?style=for-the-badge&logo=kicad&logoColor=white&labelColor=111827"></a>
  <a href="./docs/IR_V1_SPEC.md"><img alt="JSON IR v1.0" src="https://img.shields.io/badge/JSON%20IR-v1.0-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./benchmarks/oss_corpus/corpus_manifest.yaml"><img alt="OSS Corpus" src="https://img.shields.io/badge/OSS%20Corpus-14%20Boards-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="./LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-374151?style=for-the-badge&labelColor=111827"></a>
  <a href="https://gpsx.io"><img alt="GPSX LAB" src="https://img.shields.io/badge/GPSX%20LAB-gpsx.io-2563eb?style=for-the-badge&labelColor=111827"></a>
</p>

## 项目是什么

**TraceForge** 是 **[GPSX LAB LLC](https://gpsx.io)** 开源的 KiCad 10 PCB 自动布线器。把 KiCad 电路板交给它，它会自动完成走线与过孔布通，并用官方 `kicad-cli pcb drc` 核对结果。

---

## 有什么用

用传统自动布线器跑 KiCad 工程时，常见三个问题：

- **依赖 Java 与 DSN/SES 来回转换**：FreeRouting 等传统工具需要先装 Java，再通过 Specctra DSN/SES 导出导入，容易丢失规则细节。TraceForge 直接对接 KiCad 10 `pcbnew` 与 `router-cli`，无需 Java，也不用格式中转。
- **规则悄悄失效**：只把 `.kicad_pcb` 复制到 `/tmp` 跑测试时，KiCad 会回退到默认线距，导致铜皮被误切或报出假短路。TraceForge 把 `.kicad_pcb`、`.kicad_pro`、`.kicad_dru` 三件套一起暂存（`staged_board.py`），锁住原板设计规则。
- **结果不可复现、DRC 对不上**：同板重跑结果漂移会增加排查难度，内部自检过关也不代表能过官方检查。TraceForge 在未设随机种子时保持确定性输出，并用官方 `kicad-cli` 逐项复核。

---

## 能实现什么

- **直接对 KiCad 10 自动布线**：从 `pcbnew` 读取焊盘、网络、板框、规则与铺铜区，调用 `router-cli` 完成走线与过孔布局并写回 `.kicad_pcb`。
- **安全暂存防规则回退**：跑重铺铜皮或 DRC 前自动成套复制工程三件套文件。
- **自动避让丝印位置**：使用 `silkscreen_solver.py` 调整元器件位号丝印，避开焊盘和板边。
- **对照官方 DRC 查错**：通过 `diff_drc_harness.py` 把 `router-cli verify-drc` 和 `kicad-cli pcb drc` 逐条比对。
- **运行 14 块开源板评测**：拉取 14 块锁版本开源 KiCad 电路板（2/4/6 层），测试局部重布（`S1`）或整板重布（`S2`）。
- **带校验下载引擎二进制**：通过 `scripts/install_router_cli.py` 下载并校验 `router-cli` 的 SHA-256 哈希。

---

## 目前实现了什么

以下功能均已在本仓库实测或锁版本交付：

- **29/29 适配层测试通过**：在 KiCad 10 Python 下实测通过 `adapters/kicad-python/test_m5_framework.py`（覆盖 `pcbnew` 导入导出、`/tmp` 三件套暂存、丝印避让与差分 DRC 解析）。
- **`JSON IR v1.0` 协议定稿**：毫米级精度的电路板与布线结果契约文档已发布在 [`docs/IR_V1_SPEC.md`](./docs/IR_V1_SPEC.md)。
- **14 块开源板卡清单**：已在 [`benchmarks/oss_corpus/corpus_manifest.yaml`](./benchmarks/oss_corpus/corpus_manifest.yaml) 锁定 3 块 2 层板、9 块 4 层板与 2 块 6 层板的 Git Commit SHA。
- **评测与失败分析脚本**：提供 `S1`/`S2` 评分（`oss_scorecard.py`）、差分 DRC（`diff_drc_harness.py`）、多种子测试（`multi_run_eval.py`）和失败统计（`analyze_failure_pareto.py`）。

> **使用边界**：本仓库开源 MIT 协议的 KiCad 集成层、`JSON IR v1.0` 规范、评测脚本与 `router-cli` 安装器；通过 `scripts/install_router_cli.py` 装好 `router-cli`（或指定 `TRACEFORGE_BIN`）即可执行完整自动布线。14 块板子的原板实测基线与隐铜对比图，请见 **[Open PCB Routing Benchmarks](https://github.com/GPSX-LAB/open-pcb-routing-benchmarks)**。

---

## 分层架构

![TraceForge 分层架构：JSON IR v1 契约边界](./docs/assets/traceforge-architecture-zh.svg)

---

## 布线与官方 DRC 核对流程

![TraceForge 布线与差分 DRC 验证流水线](./docs/assets/traceforge-pipeline-zh.svg)

---

## 14 块开源 KiCad 基准板

![TraceForge 基准板卡与规则总览](./docs/assets/traceforge-corpus-dashboard-zh.svg)

全部 14 块测试板卡均在 [`benchmarks/oss_corpus/corpus_manifest.yaml`](./benchmarks/oss_corpus/corpus_manifest.yaml) 锁定了上游仓库与 Git Commit SHA：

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

### 1. 运行适配层测试（无需 `router-cli` 二进制）

```bash
PY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
"$PY" -m unittest discover -s adapters/kicad-python -p 'test_m5_framework.py' -v
```

### 2. 安装或指定 `router-cli`

```bash
python3 scripts/install_router_cli.py --version latest
# 或指定本地二进制：
python3 scripts/install_router_cli.py --from-local /path/to/router-cli
```

也可以直接设置 `TRACEFORGE_BIN=/path/to/router-cli`，无需复制到 `bin/` 目录。

### 3. 跑通基准评测与 DRC 核对

```bash
# 下载指定开源 KiCad 板卡到 benchmarks/.oss_cache/
python3 benchmarks/oss_corpus/fetch_oss_corpus.py --board l3_4l_mcu_qfn

# 对比 router-cli verify-drc 与 kicad-cli pcb drc
"$PY" benchmarks/diff_drc_harness.py --boards l3_4l_mcu_qfn --out /tmp/diff_drc_report.json

# 运行 S1/S2 评分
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
│   ├── multi_run_eval.py      # 多随机种子扰动测试脚本
│   └── analyze_failure_pareto.py
├── docs/
│   ├── IR_V1_SPEC.md          # 完整 JSON IR v1.0 契约（BoardIr 与 RouteResultIr）
│   └── assets/                # 蜘蛛 Logo、Banner 与中英流程图 SVG
└── scripts/
    └── install_router_cli.py  # 跨平台 SHA-256 校验二进制安装器
```

## GPSX LAB 开源硬件工具链

| 项目 | 定位 | 解决什么问题 | 协议 |
| :--- | :--- | :--- | :---: |
| **[OhMyHardware](https://github.com/GPSX-LAB/ohmyhardware)** | 硬件前期方案对齐 | 改一次 `ProductSpec` JSON，同步更新 3D 外壳、工程草图、PCB 空间检查与屏幕预览，并导出单文件离线 HTML 规格书。 | `MIT` |
| **TraceForge** *（本仓库）* | KiCad 10 PCB 自动布线器 | 直接读写 KiCad 10 完成自动布线，不依赖 Java 或 DSN/SES 中转，安全暂存规则并用 `kicad-cli` DRC 逐项核对。 | `MIT` |
| **[Open PCB Routing Benchmarks](https://github.com/GPSX-LAB/open-pcb-routing-benchmarks)** | 14 板中立布线评测 | 用 14 块真实开源 KiCad 板（2/4/6 层）和 KiCad 10 官方 DRC 给各类布线器公平打分，含 `99 mm` 金丝雀防作弊检查与 `S1`/`S2` 任务。 | `MIT` |

## 开源协议

- 本仓库内的 Python 适配层、基准脚本、板卡清单与规范文档均基于 **[MIT License](./LICENSE)** 开源（Copyright (c) 2026 [GPSX LAB LLC](https://gpsx.io)）。
- 预编译的 `router-cli` / `traceforge` 二进制按其各自发布条款单独分发。
