# ZEN 原生 Tile Scan 能力验证模块

> **状态声明**：本模块已完成模拟设备全场景自动化测试与 Qt 界面集成，并于 **2026-12-28 在现场 ZEN 3.14 LSM 共聚焦设备上完成阶段①能力检测与阶段②/③小区域 2 图块实机试扫验证**（详见第 5 节）。30×30 mm 大区域整片扫描与完整导航图拼接尚未实机验收。

## 1. 设计目标与范围边界

本阶段用于为未来 30×30 mm 导航地图功能验证蔡司 **ZEN 原生 Tile Scan** 接口与多图块数据流链路，避免工作站自行逐点调用数百次 `RunExperiment`。

- **入口位置**：`设备 → 硬件单步调试 → 「Tile Scan 验证…」`（独立三阶段对话框，不新增一级导航、不污染日常测量页、不纳入「一键测试」批量流程）。
- **本阶段不开发**：完整 30×30 mm 导航地图、自动拼接、特征匹配、点击定位、自动切物镜、Master Gain XML 修改、生产配方 Tile Scan 步骤。

## 2. 官方 API 兼容性矩阵

依据蔡司官方 OAD 仓库核对结果（严格区分 ZEN 与 ZEN core，以及不同版本包名）：

| 服务 / 方法 | ZEN 3.12 | ZEN 3.14 / 3.15 | 类型 / 副作用 | 本模块验证范围 | 单位 / 关键字段 |
|---|---|---|---|---|---|
| `TilesService` | `zen_api.lm.acquisition.v1beta.TilesService` | `zen_api.lm.acquisition.v1.TilesService` | 混合 | 自动识别 v1 / v1beta（依赖 gRPC 反射描述符） | — |
| `IsTilesExperiment` | 同上 | 同上 | Monitoring (`NO_SIDE_EFFECTS`) | 阶段①（仅已有 ID）/ 阶段② | `experiment_id` → `is_tiles_experiment` |
| `AddRectangleTileRegion` | 同上 | 同上 | Controlling | 阶段②实际实现（仅克隆实验） | `center_x/y`, `width`, `height`, `z`（全部 **m**） |
| `Clear` | 同上 | 同上 | Controlling | 阶段②实际实现（**仅克隆实验，禁止对原实验调用**） | `experiment_id` |
| `AddEllipseTileRegion` | 同上 | 同上 | Controlling | 阶段①仅能力识别与记录 | 长度均为 **m** |
| `AddPolygonTileRegion` | 同上 | 同上 | Controlling | 阶段①仅能力识别与记录 | `polygon_points`, `z`（**m**） |
| `AddPositions` | 同上 | 同上 | Controlling | 阶段①仅能力识别与记录 | `Position3d`（**m**） |
| `ExperimentService.Load` | `zen_api.acquisition.v1beta.ExperimentService` | 同上 | Controlling（可能变更硬件状态） | 阶段②（须人工确认 + Load 前后硬件审计） | `experiment_name` → `experiment_id` |
| `ExperimentService.Clone` | 同上 | 同上 | Controlling | 阶段②（强制校验返回非空且不等于原 ID） | `experiment_id` → `experiment_id` |
| `ExperimentService.Export` | 同上 | 同上 | Monitoring | 阶段②尽力获取 XML 元数据 | `experiment_id` → XML |
| `ExperimentService.RunExperiment` | 同上 | 同上 | Controlling | 阶段③唯一采集方式（禁止降级 `RunSnap`） | `experiment_id`, `output_name` |
| `ExperimentService.GetStatus` | 同上 | 同上 | Monitoring | 阶段③核验采集结束与图块计数 | `is_experiment_running`, `tiles_count`, `cumulated_tiles_count` |
| `ExperimentService.GetImageOutputPath` | 同上 | 同上 | Monitoring | 阶段③尽力查询 ZEN 输出目录（为后续 CZI 留证） | `image_output_path` |
| `ExperimentStreamingService.MonitorExperiment` | `zen_api.acquisition.v1beta.ExperimentStreamingService` | 同上 | Monitoring (Server Stream) | 阶段③逐图块流接收（先订阅后启动） | `frame_position.m`, `frame_stage_position`, `scaling`, `pixel_data` |

### 关键官方限制（摘自 `zenapi_tileregion.py`）
1. **模板必须预先包含 Tile Region**：`# experiment needs to have a tileRegion already`。
2. **模式限制**：`# remarks only works in "TileMode" but in "CarrierMode" right now`（仅支持 TileMode，不适用于 CarrierMode）。
3. **无官方反射时**：反射不可用显示为「未知」，绝不直接武断认定不支持。

## 3. 代码结构

- [`zen_hardware/tiles_gateway.py`](../../zen_hardware/tiles_gateway.py)：阶段①只读能力检测 `probe_tile_scan_capabilities()`、阶段②克隆与矩形区域配置 `prepare_tile_experiment()`、严格 `µm ↔ m` 单位转换、v1/v1beta 反射动态调用。
- [`zen_hardware/tiles_capture.py`](../../zen_hardware/tiles_capture.py)：阶段③ `MonitorExperiment + RunExperiment` 多图块流接收 `run_tile_scan_trial()`、图块完整性分析、原始位深无损 TIFF 落盘、性能耗时统计及独立模拟器 `SimulatedTileDevice`。
- [`zen_qt/pages/tile_verify.py`](../../zen_qt/pages/tile_verify.py)：三阶段独立触发 Qt 验证对话框 `TileVerifyDialog`。
- [`zen_qt/pages/hardware.py`](../../zen_qt/pages/hardware.py)：在 `设备 → 硬件单步调试` 顶栏新增「Tile Scan 验证…」入口。
- [`test_zen_tile_scan.py`](../../test_zen_tile_scan.py)：覆盖全部 28 项协议、异常、安全及 Qt 交互场景的自动化测试。

## 4. 试扫输出目录结构

每次阶段③执行在指定输出目录下创建独立时间戳文件夹（绝不覆盖历史文件）：

```text
TileScan_Test_YYYYMMDD_HHMMSS/
├── report.json               # 完整结构化报告（结论、预期/实收图块、耗时、30x30mm 估算、异常列表）
├── tiles.csv                 # 逐图块索引、实际 XYZ (µm)、尺寸、位深、标定、到达时间与状态
├── rpc_log.txt               # 本次所有 RPC 调用与状态码轨迹
├── experiment_metadata.json  # 原/克隆实验 ID、请求区域 (m/µm)、Load 前后硬件状态、ZEN 输出路径与 XML 摘录
├── M000.tif                  # 原始位深无损 TIFF（不作不可逆归一化；重复 m 索引自动命名为 M000_dup1.tif）
├── M001.tif
├── M002.tif
└── M003.tif
```

## 5. 实机验证进展与坐标系基线

- **2026-12-28 实机验证记录（ZEN 3.14 LSM 共聚焦，V2.18.0）**：
  - 阶段①确认注册 `zen_api.lm.acquisition.v1.TilesService`（`IsTilesExperiment` / `AddRectangleTileRegion` / `Clear` / `AddEllipseTileRegion` / `AddPolygonTileRegion` / `AddPositions` 均可见），以及 `ExperimentService` 与 `ExperimentStreamingService`。
  - 阶段②/③小区域试扫实测成功通过 `MonitorExperiment` 实时逐图块回传完整 8-bit 灰度图（`576×448`、`scale_x_um = scale_y_um = 4.4368 µm/px`、`M000`/`M001` 附带精确物理 XYZ 坐标与 10% 重叠，$\Delta Y = 1788.92\;\mu\text{m}$，单图块约 `1.52 s`），无需依赖离线 CZI 解析即可支持后续导航图拼接。
- **载台方向与拼接坐标系基线**：详见 [`docs/hardware/XY载台方向与坐标系规范.md`](../hardware/XY载台方向与坐标系规范.md)（轴组向右移 `X` 增大 ⇒ 测物料左边；轴组向下移 `Y` 增大 ⇒ 测物料上面；默认拼接与点击换算符号均为 `-1`）。
- **待继续验证项**：
  1. 单帧图像内部是否受 ZEN 扫描旋转/镜像影响（可通过相邻重叠图块 `M000.tif` / `M001.tif` 互相关核验）。
  2. 30×30 mm（~221 视野）整片扫描的实际耗时、内存占用与 ZEN 内部运动安全边界。

