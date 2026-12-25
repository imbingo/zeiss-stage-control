# 蔡司 ZEN API 电动 XY 载台无法运动——独立技术调查与解决方案报告

- **调查对象**：`imbingo/zeiss-stage-control` 分支 `feat/stage-init-check`（提交 [`bec674f2d6ba4697807eed697c49b4ad1a295589`](https://github.com/imbingo/zeiss-stage-control/commit/bec674f2d6ba4697807eed697c49b4ad1a295589)，V2.17.4，PR #17～#20）
- **官方核验基线**：`zeiss-microscopy/OAD` 中四套完整 proto（`2025.10.1` / `2026.5.1` [ZEN 3.14] / `2026.7.1` [ZEN core 3.14] / `2026.11.1` [ZEN 3.15]）、全部官方 Python 示例与官方 `zen_api_utils` 工具库
- **核验声明**：本次调查仅作只读源码与官方协议分析，**未修改仓库代码、未连接真实设备、未发送运动指令**；所有“官方已证实”与“推测/待现场核验”均明确区分。

---

## 先行回答：你最关心的三个核心问题

### 1. 我们是不是混用了两套本来就不应该混用的载台 API？

**是的，这是本次问题最直接的架构性误用（有充分官方依据）。**

- 通过对 `zeiss-microscopy/OAD` 历史与现行 proto 逐行比对发现：
  - `zen_api.hardware.v1.SimpleStageService`（ZEN 3.14 `2026.5.1` 引入）与旧版光学显微镜专用服务 `zen_api.lm.hardware.v2.StageService`（`2025.10.1`）在 **全部 7 个 RPC 方法、请求/响应字段和单位（米 / %）上 100% 完全一致**——它是蔡司将 LM（Light Microscopy）二维 XY 载台服务平移到 `hardware.v1` 命名空间后的正统延续。
  - `zen_api.hardware.v1.StageService` 是面向多轴（X/Y/Z/R/T/M，含旋转/倾斜弧度轴）的统一抽象接口，引入了 `GetStageState`、`GetStageMotionState`、`InitializeStage` 和事件流。
- **官方用法**：蔡司官方所有 LM 光学显微镜示例（[`zenapi_stage_LM.py`](https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/python_examples/hardware/zenapi_stage_LM.py)、[`zenapi_stage_LM_improved.py`](https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/python_examples/hardware/zenapi_stage_LM_improved.py)）以及官方封装库 [`zen_api_utils/stage.py`](https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/stage.py) **全程只调用 `SimpleStageService`**，从未混合调用 `StageService` 的状态接口作为前置门禁。
- **当前项目做法**：[`GatewayDevice`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/gateway.py)（`bec674f`）用 `SimpleStageService` 读写位置和下发 `MoveTo`，却把 `StageService.GetStageState == 3 (NORMAL)` **且** `StageService.GetStageMotionState == 3 (IDLE)` 绑定为全系统几乎所有操作（包括 XY、Z、Load、AF、Snap、RunExperiment、连接就绪）的强前置拦截条件。

### 2. 运动状态 `0` 有没有可能只是服务端根本没有填充这个字段？

**高度可能，且在 proto3 语义下当前代码无法区分“未填充”与“显式返回 0”（有协议依据 + 待现场 10 秒实测最终定锤）。**

- **已排除 proto 版本漂移**：实测 `diff -ru` 对比官方 `proto_2026.5.1`（ZEN 3.14）、`proto_2026.7.1`（ZEN core 3.14）与 `proto_2026.11.1`（ZEN 3.15），三者的 `zen_api/hardware/v1/*.proto` **逐字节完全一致**（字段号、枚举值零差异）。因此 `state=0` **不是**项目使用 `2026.11.1` 客户端与 ZEN 3.14 服务端不匹配导致的。
- **proto3 线缆特性**：`StageServiceGetStageMotionStateResponse` 仅含单个 proto3 枚举字段 `StageMotionState state = 1;`（无 `optional` 修饰）。在 proto3 中，服务端只要**未赋值**该字段（例如 LM 载台驱动未向统一 `StageService` 桥接运动状态，返回空响应对象）或显式赋默认枚举值 `0`，线缆序列化结果均为 **0 字节空载荷 `b""`**；而客户端 `as_dict()` 启用了 `always_print_fields_with_no_presence=True`（`zen_hardware/controls.py:8`），会把它打印成 `"state": "STAGE_MOTION_STATE_UNSPECIFIED"`。
- **最终确认方法**：仅靠静态读取 `0` 无法区分“未实现运动状态反馈”与“仅在初始化前/静止时返回 0”。**在 ZEN 原生界面拖动 XY 的同时连续轮询 `GetStageMotionState`（并监听事件流）**：若运动期间仍恒为 `0`，则可 100% 证实该 LSM 机型/Gateway 根本未实现该字段反馈。

### 3. 蔡司官方 Python 示例中，到底有没有在 `MoveTo` 前强制检查 `StageState` 和 `StageMotionState`？

**完全没有——0 次调用（已全仓库检索证实）。**

- 对 `zeiss-microscopy/OAD` 整个仓库执行代码检索：
  - `GetStageMotionState` / `get_stage_motion_state`：**0 次**出现在任何 Python 示例或 `zen_api_utils` 中。
  - `GetStageState` / `get_stage_state`（指 `hardware.v1.StageService`）：**0 次**出现在任何 Python 示例或 `zen_api_utils` 中。
  - `InitializeStage` / `initialize_stage`：**0 次**出现在任何 Python 示例或 `zen_api_utils` 中。
- 无论是 LM 官方推荐示例 `zenapi_stage_LM_improved.py`（调用 `SimpleStageService.MoveTo`），还是统一多轴示例 `zenapi_stage_unified.py`（调用 `StageService.MoveTo`），**均未在 `MoveTo` 前查询 `StageState` 或 `StageMotionState`**。
- 蔡司官方 [`zen_api_utils/_motion.py`](https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/_motion.py) 与 [`zen_api_utils/stage.py:216-253`](https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/stage.py) 的运动到位验证方式是 **`verified_move`**：发送一次 `SimpleStageService.MoveTo`（同步等待 RPC 返回）→ 可选 `settle_s` 稳定等待 → 调用 `SimpleStageService.GetPosition` 计算欧氏距离 `hypot(dx, dy) <= tolerance_m`（且严禁自动重发未确认的运动）。
- 官方只读预检 [`zen_api_utils/preflight.py`](https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/preflight.py) 也只检查 `ExperimentService.GetStatus()` 是否忙碌，并未调用 `StageService.GetStageMotionState`。

---

## 一、核心结论

### 1.1 当前无法运动的直接原因（100% 确定）

现场真实执行日志已证实：工作站在发送任何 `MoveTo` RPC **之前**，就被客户端自身的前置门禁拦截（`rpc_trace` 中没有任何 `MoveTo` 调用记录）。因此，**目前没有任何证据表明蔡司 Gateway 拒绝执行 `SimpleStageService.MoveTo`**。

### 1.2 根因假设可信度排序

| 排序 | 根因假设 | 可信度 | 依据属性 | 关键证据 |
|---:|---|---|---|---|
| **1** | **客户端过度约束 + 混用两套载台服务**：将 `SimpleStageService.MoveTo` 强绑定到 `StageService.GetStageState == 3` 且 `GetStageMotionState == 3`，而官方 LM 路径既不混用也不依赖这两项 | **极高（已证实）** | **官方代码 + 项目源码实证** | OAD 全仓库 0 次在 `MoveTo` 前调用这两个方法；`SimpleStageService` 是 `lm.hardware.v2.StageService` 的直系继任者；`zen_hardware/gateway.py:209-245` 强行将其设为全局阻断门禁 |
| **2** | **LM 载台后端对 `hardware.v1.StageService` 状态适配不完整**：该 LSM 载台在 ZEN/MTB 中已完成校准，但映射到通用 `StageService` 时未上报运动状态（proto3 默认 `0`），且状态映射落到 `5 (INITIALIZATION_NEEDED)` | **高（强合理推测，待现场 10 秒实测验证）** | **现场数据 + 官方 proto 佐证** | ZEN 显示 `The stage is already calibrated` 且按钮置灰，坐标可正常随移动更新；同时 `StageState=5` 官方注释明确写明 *"The stage will respond to motion commands"*；`GetSpeed` 返回 `FAILED_PRECONDITION` 也印证了该 Gateway 仅实现了部分载台接口 |
| **3** | **安全状态检查过度耦合至非 XY 操作**：将 XY 门禁扩散到 `connect`、`verify_ready`、所有 `may_move=True` 单步（Z 移动、加载实验、AF、Snap、RunExperiment）及 `completion.py` | **极高（已证实）** | **项目源码实证** | `library.py:222-226`、`completion.py:44-51`、`workflow.py:146,160,187` 导致一旦 XY 状态非 `IDLE`，连 Z 轴移动和实验加载也被误杀 |
| **4** | **V2.17.4 盲目引入 `InitializeStage` 作为解锁路径存在高风险与死锁隐患**：在未验证 `SimpleStageService.MoveTo` 是否直接可用、且 `GetStageMotionState` 可能永远为 `0` 的情况下，触发全轴初始化既有撞镜风险，又可能在完成后仍因 `motion==0` 判定失败并留存 `stage_init_pending.json` 死锁 | **极高（已证实代码逻辑风险）** | **官方 proto 注释 + `stage_init.py` 源码** | `stage_service.proto:185-186` 明确提示全轴运动；`stage_init.py:111` 强要求初始化后 `(stage, motion) == (3, 3)` |
| **5** | **客户端 `2026.11.1` proto 与现场 ZEN 3.14 (`2026.5.1`) 协议不兼容导致枚举解析错位** | **已排除（0%）** | **官方 proto diff 实证** | `diff -ru` 证实 `2026.5.1`、`2026.7.1`、`2026.11.1` 的 `zen_api/hardware/v1/*` 100% 相同 |

### 1.3 关于 Section 十其余关键问题的独立调查结论

#### 问题二：为什么 ZEN 显示 “The stage is already calibrated”，API 却返回 `STAGE_STATE_INITIALIZATION_NEEDED (5)`？

- **官方概念区分**：
  - 在蔡司 LM 专用服务 `zen_api.lm.hardware.v1.MicroscopeService`（见官方示例 `zenapi_mic_initialization.py:54-95`，该服务在现场 22 个服务列表中**未注册**，在 `2026.5.1` proto 中也不存在）中，官方将显微镜级 **Initialization**（`is_initialized`，整机/控制器上电初始化）与载台/调焦级 **Calibration**（`is_calibrated`，寻找限位/零点建立绝对坐标系，对应 ZEN UI 的 `Calibrate` 按钮，也即工程上的 Homing / Referencing）区分开来。
  - 具备**绝对编码器**或已完成寻零校准的 LM 电动载台，在 ZEN 界面中会提示 `The stage is already calibrated` 且禁用 `Calibrate` 按钮（防止重复回零破坏标定）。
  - 而在跨产线通用接口 `zen_api.hardware.v1.StageService` 中（设计兼容 EM/多轴载台），仅提供单一 `StageState` 枚举。现场观测到“ZEN 已校准 + 两套位置接口数值完全一致且随运动实时变化 + `StageState=5` + `StageMotionState=0`”，最合理的解释是：**ZEN 3.14 Gateway 的 `hardware.v1.StageService` 适配层未能正确读取该型号 LM/MTB 载台的校准标志或未完整桥接其状态机**；另一种次要可能是某内部状态标志未置位导致返回 `5`。
  - **重要边界**：由于蔡司未公开 ZEN 3.14 Gateway 内部源码，究竟是“适配层缺陷”还是“某个独立于 ZEN Calibration 的内部初始化标志”，目前标为 **未知（需通过最小现场实验验证 `SimpleStageService.MoveTo` 是否直接生效且坐标准确）**。但可以确定的是：`StageState = 5` 的官方定义 **明确允许响应运动命令**（*"The stage will respond to motion commands..."*）。

#### 问题五：是否存在其他官方控制路径？

经检索 `zeiss-microscopy/OAD` 全仓库，蔡司公开的 ZEN 控制路径共有四类：

| 控制路径 | 官方位置 | 优点 | 局限与对本项目的适用性 |
|---|---|---|---|
| **1. ZEN API gRPC（当前路径，`SimpleStageService`）** | `ZEN-API/` | 官方主推外部控制接口；支持 XY/Z/AF/Z-stack/Experiment/Tiles/流式采图；已有完整工作站集成 | **最适合本项目**。只需修正 `SimpleStageService` 用法与过度门禁，无需推翻架构 |
| **2. ZEN 内部 OAD Macro / IronPython** | `Scripts/`、`Scripts_IronPython2/` | 运行在 ZEN 进程内部，直接访问内部对象模型 | 官方 README 明确说明是“内部脚本”，不适合独立外部桌面软件实时交互与复杂 UI/计算 |
| **3. ZEN TCP/IP PythonScript 接口** | `Interfaces/TCP-IP_interface/`、`zen_api_utils/zen_tcpip.py` | 外部可通过 socket 向 ZEN 发送脚本命令 | 官方标注 *"purely experimental"*，无强类型协议、无流式图像回传，仅宜作应急旁路而非主架构 |
| **4. COM 接口** | `Interfaces/COM_interface/` | 历史遗留 Windows COM 自动化 | 主要面向旧版 ZEN（ZEN black/旧版蓝），在 ZEN 3.14 已被 ZEN API 取代，不推荐 |

> 补充：ZEN API 内还有 `TilesService`（实验级区域扫描）和实验位置列表，可作为导航图/批量采集的原生能力，但不能替代交互式单点 XY 移动、示教与局部坐标系。

#### 问题六：为什么 `GetSpeed` 返回 `FAILED_PRECONDITION`，而 `GetAcceleration` 正常？

- **官方已明确记录此现象（并非硬件损坏，大概率也与初始化状态无关）**！
- 官方 [`zen_api_utils/stage.py:347-349, 380-384`](https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/stage.py) 与 `zenapi_utils_stage_motion.py:31` 明确注释并处理了该行为：
  > *"CD7 gateways may support acceleration but reject speed."*
  > `if error.status != Status.FAILED_PRECONDITION or 'not supported' not in str(error).lower(): raise`
- 许多蔡司 LM/MTB 载台驱动允许读取/设置百分比加速度（因此 `GetAcceleration` 返回 `100.0, 100.0`），但**不支持百分比速度接口**，因此 Gateway 直接返回 `FAILED_PRECONDITION`（通常在 `error.details()` 中带有 `"not supported"` 说明）。
- **为何我们没看到服务端原文**：因为 `zen_hardware/rpc_diagnostics.py:27, 76` 仅在 `status == INVALID_ARGUMENT` 时保留 `error.details()`，把 `FAILED_PRECONDITION` 的服务端说明静默丢弃了！

#### 问题十一（产品需求）：局部相对坐标系能解决什么、不能解决什么？

若现场验证后发现绝对坐标本身稳定可重复（仅 `StageState=5` 为误报），则绝对坐标和局部相对坐标均可正常使用；若确实存在“绝对零点漂移/重启后偏移”限制，局部相对坐标系（以当前位置或样品 Mark 点为原点 `(0, 0)`）的边界如下：

- **能解决**：
  - 同一装夹会话内的多点相对路径扫描（如 7×7 网格多面测高、多点测角、相对步进微调）。
  - 消除不同机台/不同重启会话之间的绝对原点偏置（只要载台编码器分辨率与重复定位精度正常）。
  - 基于 Mark 点重新建立工件坐标系后的重复定位。
- **不能解决**：
  - **硬件行程硬限位/物镜防撞边界**：软限位安全包络仍必须基于载台真实物理坐标系（绝对坐标）或现场确认的安全矩形范围。
  - **跨断电/重启免重示教**：若载台开机无绝对编码器基准，重启后必须重新寻找工件原点（Mark/示教）。
  - **ZEN 原生 `TilesService` 坐标转换**：`AddRectangleTileRegion` 接收的是 ZEN 载台绝对坐标（米），工作站需将局部坐标加上当前会话原点偏移换算后再下发，且须核对回传的 `frame_stage_position` 与 `SimpleStageService.GetPosition` 是否同一坐标系。
  - **编码器丢步/漂移**：若物理编码器本身计数错误，局部相对偏移同样会失准（可通过最小现场实测的往返归位误差验证）。

---

## 二、官方 API 契约分析

| API | 官方定义（`2026.5.1` / `2026.11.1`） | 实际设备表现（现场实测） | 当前项目用法（`bec674f`） | 是否合理 |
|---|---|---|---|---|
| `SimpleStageService.GetPosition` | 无副作用；返回当前 XY 坐标（单位：米 `double x, y`）。LM 官方示例主读接口 | `OK`；返回 `(0.125791346, 0.134371713)` m 等，随现场移动实时更新，3 次连续读回一致 | `gateway.py:169-175` 作为主 XY 读取接口 | **合理** |
| `SimpleStageService.MoveTo` | 请求 `DoubleValue x, y`（米，缺省轴不变）；返回 `bool position_changed`。官方 `zen_api_utils/stage.py` 直接调用并用 `GetPosition` 校验到位，**无前置状态检查** | **从未实际调用**（被前置检查拦截） | `gateway.py:247-259` 封装正确，但在 `library.py:222-226`、`interlock.py:111`、`acquisition.py:89` 等处被 `StageService` 状态强拦截 | **底层封装合理，前置拦截不合理** |
| `SimpleStageService.Stop` | 停止移动中的载台（请求/响应均为空） | 未实测 | **当前项目未接入**（`library.py` 仅有 `stop_z` 和 `stop_experiment`，缺少 `stop_xy`） | **缺失，建议补齐** |
| `SimpleStageService.GetSpeed` | 无副作用；返回 XY 速度（%） | `FAILED_PRECONDITION`（服务端详情被客户端丢弃） | `xy_diagnostics.py:58` 只读诊断；`rpc_diagnostics.py:76` 丢弃了 `FAILED_PRECONDITION` 详情 | **诊断调用合理，但丢弃详情不合理**（官方已知部分机型不支持速度而支持加速度） |
| `SimpleStageService.GetAcceleration` | 无副作用；返回 XY 加速度（%） | `OK`；返回 `{x: 100.0, y: 100.0}` | `xy_diagnostics.py:59` 只读诊断 | **合理** |
| `StageService.GetAvailableStageAxis` | 无副作用；返回可用轴列表（`X=1, Y=2, Z=3, R=4, T=5, M=6`） | `OK`；返回 `["AXIS_IDENTIFIER_X", "AXIS_IDENTIFIER_Y"]` | `xy_diagnostics.py:52`、`stage_init.py:46-52` | **诊断合理** |
| `StageService.GetStagePosition` | 无副作用；返回所有可用轴的 `StageAxis(axis, position)`（米/弧度） | `OK`；XY 值与 `SimpleStageService.GetPosition` **完全一致** | 仅用于 `xy_diagnostics.py:53` | **合理** |
| `StageService.MoveTo` | 请求 `repeated StageAxis`（米/弧度）；返回 `bool task_success`。官方 `zenapi_stage_unified.py` 直接调用，无前置检查 | 未实测 | 未用于运动（`gateway.py:149-150` 明确注释不混用为替代） | **不自动静默回退是合理的** |
| `StageService.GetStageState` | 返回 `StageState`：`0=UNSPECIFIED, 1=UNKNOWN, 2=ERROR, 3=NORMAL, 4=INITIALIZING, 5=INITIALIZATION_NEEDED`。官方明确标注 `5` 为 *"The stage will respond to motion commands, but positions may be reported erroneously, and the stage should be initialized before further use."* 官方示例 0 次调用 | `OK`；返回 `5 (STAGE_STATE_INITIALIZATION_NEEDED)`，而 ZEN 原生界面显示已校准 | `gateway.py:219-237` 强制 `raw_state != 3` 即拦截，将 `5` 映射为 `Motion.UNKNOWN` 阻断全系统 | **不合理**（过度解读且无视官方文档“仍会响应运动”及 LM 适配现实） |
| `StageService.GetStageMotionState` | 返回 `StageMotionState`：`0=UNSPECIFIED, 1=UNKNOWN, 2=ERROR, 3=IDLE, 4=MOVING`。proto3 标量默认 `0` 无 presence。官方示例 0 次调用 | `OK`；多次静态读取均为 `0 (STAGE_MOTION_STATE_UNSPECIFIED)`（原生运动期间表现未知） | `gateway.py:177-194, 238-240` 强制 `state == 3 (IDLE)`，将 `0` 映射为 `Motion.UNKNOWN` 阻断全系统 | **不合理**（在未证实机型支持该反馈前，不能作为硬性前置门禁） |
| `StageService.RegisterOnStageMotionStateChanged` | 服务端流式推送运动状态变化 | 静态监听 1 s 后 `DEADLINE_EXCEEDED`（期间无运动，不能得出不支持结论） | `xy_diagnostics.py:62-79` 仅短时静态诊断 | **合理，但需补充“运动期间监听”** |
| `StageService.InitializeStage` | 启动全轴初始化例程，*“This may take a while and the stage is moving in this time”*；返回 `bool task_success`。官方示例 0 次调用 | 未实测 | `stage_init.py:80-117` V2.17.4 新增独立初始化按钮，且要求初始化后 `(stage, motion) == (3, 3)` | **风险过高且逻辑存在死锁**（见第三节审查） |
| `FocusService` (v2) | LM Z 轴独立控制服务（米），无 XY 依赖 | 早期版本曾成功执行 Z `MoveTo`；可读 Z | 被 `library.py:222-226` 与 `completion.py:44-51` 强行耦合 XY 状态检查 | **不合理（严重越界耦合）** |

> **官方同步/异步语义说明**：
> - `SimpleStageService.MoveTo` 与 `StageService.MoveTo` 在 proto 中均为 **Unary RPC**，无独立任务 ID 或异步轮询接口；官方 `zen_api_utils/stage.py:217-253` 与 `zenapi_stage_unified.py:82-95` 在 `await move_to(...)` 返回后立即读取 `GetPosition` 校验误差（`verified_move`），表明其设计为**调用完成或到达超时后返回**，但客户端仍须通过读回坐标确认物理到位（不可仅凭 `position_changed` 或 `task_success` 判定到位，因为目标等于当前位置时 `position_changed` 可为 `False`，且极端情况下存在通信/机械误差）。
> - **相对运动接口**：`SimpleStageService` 与 `StageService` **均无原生相对运动 RPC**（`MoveBy` / `MoveRelative` 不存在），所有相对运动均须“读当前绝对位置 → 计算目标绝对坐标 → 调用绝对 `MoveTo`”。

---

## 三、当前代码审查（基于提交 `bec674f`）

以下均核对自 `git show bec674f2d6ba4697807eed697c49b4ad1a295589:<path>` 的真实源码与行号。

### 1. [`zen_hardware/gateway.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/gateway.py)
- **`connect_transport()`（L111-113）**：同时创建 `SimpleStageServiceStub` (`self._xy`) 与 `StageServiceStub` (`self._stage`)。
- **`read_motion_feedback()`（L177-194）** 与 **`read_stage_state()`（L196-207）**：强制调用 `StageService.GetStageMotionState` 与 `StageService.GetStageState`。`read_motion_feedback()` 将 `STAGE_MOTION_STATE_UNSPECIFIED (0)` 映射为 `Motion.UNKNOWN`。
- **`motion_state()`（L209-241）—— 核心阻塞源头**：
  - L219 先调 `read_stage_state()`，L223 再调 `read_motion_feedback()`。
  - L230-237：只要 `StageState != 3`（如现场的 `5`），直接返回 `Motion.UNKNOWN`（甚至忽略了运动反馈本身）。
  - L238-241：只要 `StageMotionState != 3`（如现场的 `0`），返回 `Motion.UNKNOWN`。
- **`require_xy_ready()`（L243-245）**：调用 `motion_state() is not Motion.IDLE` 即抛 `ValueError`，直接阻断写入。
- **`move_xy()`（L247-259）**：本身正确调用 `SimpleStageService.MoveTo`（米，使用 `DoubleValue`）并记录 `position_changed`，但缺少 `stop_xy()` 封装。

### 2. [`zen_hardware/library.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/library.py)
- **`OPERATIONS`（L47-70）**：将 `move_z`（L47）、`load_experiment`（L59）、`af`（L64）、`snap`（L68）、`run_experiment`（L69）均标记为 `may_move=True`（但 `xy_required=False`）。
- **`HardwareTestSession.execute()`（L222-226）—— 误杀非 XY 操作的直接根源**：
  ```python
  elif (operation.may_move and not operation.is_stop and getattr(device, 'xy_enabled', True)
          and hasattr(device, 'require_xy_ready')):
      report['command_stage']='写入前状态核验'
      device._timeout=min(3, timeout)
      device.require_xy_ready()
  ```
  此处**没有检查 `operation.xy_required`**，导致只要 `xy_enabled=True`，连 `move_z`、`load_experiment`、`af`、`snap`、`run_experiment` 全部在发送前被 `require_xy_ready()` 拦截！
- **L254-259**：`STAGE_INIT` 写入 `stage_init_pending.json` 标记文件；若 `initialize()` 抛异常（例如因 `motion==0` 未通过验证），`marker.unlink()` 不执行，导致后续初始化永久锁定，直到 `verify_ready()`（而 `verify_ready()` 本身也要求 `motion_state() is Motion.IDLE`，形成**彻底死锁**！）。
- **缺少 `stop_xy` 操作**：`OPERATIONS` 中仅有 `stop_z`（L48）和 `stop_experiment`（L70），无 `SimpleStageService.Stop`。

### 3. [`zen_hardware/completion.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/completion.py)
- **`verify_completion()`（L44-54）**：只要 `device.xy_enabled` 为 `True`，**无论当前操作是 `move_z`、`load_experiment`、`af`、`snap` 还是 `move_xy`**，都会调用 `device.motion_state()` 并要求返回 `Motion.IDLE`（L46-47 `if state not in (Motion.IDLE, Motion.MOVING): raise ValueError(...)`）。
- **后果**：即使移除 `library.py:222` 对非 XY 操作的前置拦截，`move_z` 成功执行后依然会在 `completion.py:45-47` 失败，触发 `recovery_required=True`（恢复锁）！
- **L78-95**：其实 `completion.py` 已经具备了很完善的**纯读回稳态核验**（目标偏差 `xy_deviation` ≤ 1 µm + 连续 3 次坐标读回变化 ≤ 1 µm 且 Z 变化 ≤ 0.5 µm + 实验空闲标志），只因 L45 强绑了 `StageService.GetStageMotionState == IDLE` 才完全失效。

### 4. [`zen_hardware/controls.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/controls.py)
- **`as_dict()`（L7-8）**：设置 `always_print_fields_with_no_presence=True`，导致 proto3 空消息中的默认 `0` 值被渲染为 `"STAGE_MOTION_STATE_UNSPECIFIED"`，掩盖了线缆层是否为空包这一关键诊断信息。
- **`call_hardware_operation()`（L37-45）**：`move_xy` 调用 `self.move_xy(...)`；缺少 `stop_xy` 分支。

### 5. [`zen_hardware/xy_diagnostics.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/xy_diagnostics.py)
- **`enum_details()`（L10-14）**：只记录 `raw_state` 和 `enum_name`，**未记录** `reply.SerializeToString()` 字节长度/十六进制、`reply.ListFields()`、`reply.UnknownFields()`。
- **`diagnose()`（L50-80）**：
  - 所有探针均为纯只读，设计规范。
  - L65-78 仅在静止状态下监听 `RegisterOnStageMotionStateChanged` 1 秒，未区分“静态无事件”与“运动期间无事件”。
  - L47 错误记录依赖 `diagnostic_from_error(exc)`，受 `rpc_diagnostics.py:76` 限制丢失了 `GetSpeed` 的 `FAILED_PRECONDITION` 服务端原文。

### 6. [`zen_hardware/rpc_diagnostics.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/rpc_diagnostics.py)（关键补充文件）
- **`GatewayCallError.__init__()`（L27-28）与 `_rpc_failure()`（L76）**：
  ```python
  detail = error.details() if status == grpc.StatusCode.INVALID_ARGUMENT else None
  ```
  **明确缺陷**：把 `FAILED_PRECONDITION`、`INTERNAL`、`ABORTED`、`UNIMPLEMENTED`、`PERMISSION_DENIED` 的服务端 `error.details()` 全部丢弃，导致现场诊断 `GetSpeed → FAILED_PRECONDITION` 时看不到蔡司服务端返回的具体原因（如 `"not supported"`）。

### 7. [`zen_hardware/stage_init.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/stage_init.py)（V2.17.4 重点审查）
- **`check_before()`（L39-77）**：
  - 防护考虑细致（要求轴集合精确为 `[1, 2]`、实验空闲、连续 3 次 Z/XY 稳定、`stage == 5`、`motion in (0, 3)`）。
  - **核心逻辑矛盾**：L72 允许 `motion == 0` 作为前置条件进入初始化，但 L111 却硬性要求初始化结束后 `(after['stage'], after['motion']) == (3, 3)`！
- **`initialize()`（L80-117）**：
  - **高风险点 1（盲目触发物理全轴回零）**：ZEN 原生软件已明确提示 `The stage is already calibrated`，在尚未证实 `SimpleStageService.MoveTo` 是否需要 `InitializeStage` 之前，向已校准的共聚焦 LSM 载台发送 `InitializeStage` 可能导致全行程运动、撞击物镜/样品夹具或改变坐标系原点。
  - **高风险点 2（必定死锁隐患）**：如果该机型的 `GetStageMotionState` 根本未实现（始终返回 `0`），即使 `InitializeStage` 执行成功并使 `StageState` 变成 `3`，L111 依然会因 `after['motion'] == 0 != 3` 报错退出，使 `library.py:258` 的 `marker.unlink()` 跳过，并且 `verify_ready()` 也因 `motion == 0` 失败——**用户将无法通过任何常规界面解除 `stage_init_pending.json` 锁**！
  - **风险点 3（超时期间不可中断）**：`InitializeStage` 是阻塞式同步 RPC（L91-93），期间若操作员点停止，只能停止等待，不能发送硬件急停或 `StageService.Stop`。

### 8. [`zen_hardware/relative_xy.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/relative_xy.py)
- **`require_idle()`（L18-20）**、`XYPlan.preview()`（L45）、`XYPlan.check()`（L61）：每次预览和执行前都调用 `device.motion_state() is not Motion.IDLE`，因此在现场 `5/0` 状态下相对运动预览必定直接标记 `blocked`，无法实际执行。
- 其余逻辑（起点 1 µm 漂移复核、30 秒有效期、零位移拦截、设备实例一致性检查）设计良好，应予保留。

### 9. [`zen_hardware/interlock.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/interlock.py)
- **`guard()`（L104-116）**：L111 要求 `self.device.motion_state() is not Motion.IDLE`；而被 `move_z()`（L126）、`_settings()`/`load_experiment()`（L181, 185）、`autofocus()`（L207, 212）全部调用。
- **`move_z()`（L138）**：轮询 Z 到位期间每次循环都查 `self.device.motion_state() is not Motion.IDLE`。
- **`move_xy()`（L160-178）**：依赖 `positioning.wait_for_arrival()`（`zen_hardware/positioning.py:42-45`），而 `wait_for_arrival()` 同样强依赖 `device.motion_state() is Motion.IDLE`，一旦返回 `UNKNOWN` 立即抛 `MoveFailed("XY 运动状态无法确认")`。

### 10. [`zen_qt/pages/stage_monitor.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_qt/pages/stage_monitor.py)
- **只读监控（L49-107）**：每 500 ms 采样一次 XY 坐标、原始 `stage` 和原始 `motion`，并写入会话日志。**这一监控功能本身很有价值**（非常适合配合现场在 ZEN 原生界面拖动 XY 观察 `stage`/`motion` 是否变化），但缺少 wire 字节长度/原始字段显示。
- **`ask_init()`（L109-142）**：把 `InitializeStage` 按钮直接放在监控面板下，虽然有弹窗确认和型号输入，但结合 `stage_init.py` 的死锁与撞镜风险，在未明确该机型是否真的需要 `InitializeStage` 前，不应引导现场人员盲目点击。

### 11. [`zen_workflow.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_workflow.py) & [`zen_records.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_records.py)
- **`zen_workflow.py`**：
  - `connect()`（L146, 160-161）：连接后若 `motion_state() is not Motion.IDLE`，直接把整个工作站状态置为 `"设备状态待确认"`，**阻断所有需要 `"就绪"` 状态的业务入口**（包括单点 Z 扫描、配方运行、`start_sequence` L521、`start_program` L559）。
  - `verify_ready()`（L187）：同样因 `motion_state() is not Motion.IDLE` 永远失败。
  - `teach()`（L307）：连**只读示教当前 XY 坐标**也被 `motion_state() is not Motion.IDLE` 阻止！
  - 此外 `zen_program.py:51`、`zen_acquisition.py:57,68,89,108`、`zen_marks.py:149`、`zen_qt/pages/run_program.py:1305`、`zen_hardware/tiles_gateway.py:593`、`zen_hardware/tiles_capture.py:358` 均通过 `motion_state() is not Motion.IDLE` 或 `require_xy_ready()` 联动拦截。
- **`zen_records.py`**：
  - L143-174 `pending_recovery()` 与 L185-236 `confirm_recovery()` 负责持久化异常恢复锁与四项人工签名核验，逻辑清晰且不直接调用 `StageService`；但需注意：**在 `library.py` / `completion.py` 将非 XY 操作误触发 `recovery_required=True` 时，会制造大量“误报恢复锁”**。

---

## 四、可行解决方案对比

| 维度 | 方案 A：先调用 `StageService.InitializeStage` 再按现行门禁运动 | 方案 B：遵循官方 `SimpleStageService` 运动与 `verified_move` 闭环流程 | 方案 C：基于实测结果的“分层状态适配 + 双模式到位核验”策略 | 方案 D：切换至其他蔡司控制路径（OAD Macro / TCP-IP / COM） |
|---|---|---|---|---|
| **官方依据** | 弱（官方示例 0 次调用；ZEN UI 已显示校准完成） | **最强**（官方全部 LM 示例 + `zen_api_utils/stage.py` + `_motion.py` 标准范式） | **强**（以方案 B 为基石，兼容支持与不支持 `StageService` 状态的机台） | 弱（TCP/IP 为实验性；Macro 仅限 ZEN 内部；COM 已过时） |
| **解决现场 `5/0` 能力** | **高风险且可能无效**：若 `GetStageMotionState` 恒为 `0`，初始化后依然被拦并触发 `stage_init_pending.json` 死锁 | **直接有效**（前提：现场 1 次小位移实测证实 `SimpleStageService.MoveTo` 响应正常） | **全面有效**：既允许实测通过的 `SimpleStageService` 稳定工作，又在真正报 `ERROR(2)` / `INITIALIZING(4)` / `MOVING(4)` 时严格拦截 | 绕过 gRPC 协议但引入全新协议栈与稳定性问题 |
| **硬件安全风险** | **高**：无条件全轴回零，不自动抬 Z，有撞物镜/夹具风险且破坏样品对位 | **低**（单步/自动均走既有安全 Z、软限位、人工确认与不自动重试原则） | **最低**：保留 `StageState == ERROR(2)/INITIALIZING(4)` 与 `StageMotionState == ERROR(2)/MOVING(4)` 硬阻断，仅对 `UNSPECIFIED(0)` 与已实测核验的 `5` 降级为位置稳态核验 | 中（脱离现有 gRPC 安全互锁与日志审计体系） |
| **解除 Z / Load / AF 误杀** | 不能（若仍失败，Z 仍被锁死） | 可同步解耦 | **彻底解耦**（非 XY 操作不再受 XY 状态门禁阻断） | 需重写整个控制层 |
| **改动成本与回归风险** | 已有代码但存在死锁 bug | 小～中，集中在 `zen_hardware/` | **小且精准**，不破坏现有 AF、Z-stack、配方、安全 Z、恢复锁 | 极大（近乎推倒重来） |

### 独立技术判断：**强烈推荐“方案 B + 方案 C”融合方案，明确反对将方案 A 作为前置必选步骤**

理由如下：
1. **方案 B（官方 `SimpleStageService` 闭环）是正确的主干**：蔡司官方 LM 控制体系本就是 `SimpleStageService.GetPosition` + `SimpleStageService.MoveTo` + 位置读回稳态验证（`verified_move`），而非跨服务强绑定 `StageService.GetStageMotionState == 3`。
2. **方案 C（经过实测验证的设备分层适配）补足工业级安全边界**：
   - **硬故障绝不放行**：当 `StageService` 明确报告 `STAGE_STATE_ERROR (2)`、`STAGE_STATE_INITIALIZING (4)`、`STAGE_MOTION_STATE_ERROR (2)` 或 `STAGE_MOTION_STATE_MOVING (4)` 时，必须继续严格拦截！
   - **未提供状态 (`0`) 不等同于硬件故障**：当 `StageMotionState == 0 (UNSPECIFIED)` 且经实测确认该机型不提供该反馈时，改用**多点连续位置读回稳态核验**（如 3 次采样间距 ≥ 100 ms、XY 漂移 ≤ 1 µm + 目标误差 ≤ 容差 + `settle_s` 后复核）配合 `ExperimentService.GetStatus` 空闲检查来确认静止与到位，而非永久锁死。
   - **对 `StageState == 5` 采取“显式警告 + 人工/单步验证放行”而非静默忽略或盲目初始化**：界面清晰提示 *"ZEN API 报告 STAGE_STATE_INITIALIZATION_NEEDED (5)，绝对坐标基准需现场核对；但 ZEN 原生已校准时通常可响应运动"*，禁止在未经现场小步实测验证前直接跑大范围自动路径。
3. **非 XY 操作必须与 XY 状态彻底解耦**：Z 轴移动、实验加载、单点 AF、单点 Z-stack 等在物理上不发起 XY 运动的单步调试操作，不应被 XY 的 `StageState=5` 或 `StageMotionState=0` 阻断。

---

## 五、最小现场验证计划（一次上机拿到全部关键证据）

> **核心原则**：先 100% 只读取证 → 仅在安全前提完全满足后做 1 次极小相对位移（+50 µm）与返程（-50 µm）实测；**严禁以绝对坐标 `(0, 0)` 作为测试目标**；**严禁在任何调用超时或结果不明时自动换用另一个写入接口重试**；**全程不执行 `InitializeStage`**。

### 阶段 1：纯只读取证（0 运动指令，约 3 分钟）

| 步骤 | 操作 | 采集证据 | 判定意义 |
|---|---|---|---|
| **1.1** | 查看 ZEN `Help → About` 及 `ZenApiGateway` 托盘/可执行文件版本号 | 精确记录 ZEN 完整 build 号与 Gateway 版本 | 明确后端确切版本 |
| **1.2** | 在 ZEN 原生软件静止状态下，用 gRPC Reflection 查询 `zen_api.hardware.v1.StageService` 的 `FileDescriptorProto`，并抓一次 `GetStageMotionState`、`GetStageState`、`GetSpeed` 的原始响应（含 `SerializeToString()` 字节长度、十六进制、`ListFields()` 和 `error.details()`） | ① `GetStageMotionState` 是否为 0 字节 `b""`；② `GetSpeed` 完整 `FAILED_PRECONDITION` 原文；③ 服务端 proto 描述符是否与 `2026.5.1` 一致 | 证实 `0` 是否为空载荷；证实 `GetSpeed` 是否为 `"not supported"` |
| **1.3** | 开启工作站 **XY 只读监控**（500 ms 采样，同时另开终端或扩展诊断监听 `RegisterOnStageMotionStateChanged`），**在 ZEN 原生界面手动缓慢移动 XY 载台 1～2 mm**，观察 10 秒 | 记录运动期间与停止后：① `xy_um` 变化轨迹；② `GetStageMotionState` 是否曾变为 `4 (MOVING)` 或 `3 (IDLE)`；③ `GetStageState` 是否始终为 `5`；④ 事件流是否收到任何事件 | **最关键一击**：若原生运动期间 `motion` 仍恒为 `0` 且无事件，即可 100% 证实该机型/Gateway 未实现 `StageMotionState` 反馈 |

### 阶段 2：最小安全运动验证（仅当阶段 1 确认坐标读数随原生移动精准变化后执行）

- **前置条件（必须逐项现场核对）**：
  1. 切换至低倍物镜（如 5X）且将 Z 轴手动退至远离样品的安全高位置（大工作距离、无干涉）。
  2. 确认当前 XY 位于行程中部安全区（例如当前约 `X=125791 µm, Y=134372 µm`），四周至少 ±5 mm 无任何机械限位或夹具干涉。
  3. 记录测试前 ZEN 界面显示的 `X0, Y0` 与 API 读回的 `X0, Y0`（核对二者差值应 ≤ 1 µm）。
  4. 确认无任何实验正在运行（`ExperimentService.GetStatus` 为空闲），急停开关触手可及。
  5. **不使用 `(0, 0)`**，目标坐标严格由 `X0 + 50 µm, Y0`（仅 0.05 mm 微小单轴步进）实时计算。

- **执行步骤（由独立最小诊断脚本或开启“实验性直通开关”后的单步按钮发送，每次人工确认）**：
  1. **测试 2.1（X 正向 +50 µm）**：调用一次 `SimpleStageService.MoveTo(x=(X0+50e-6), y=Y0)`，超时 15 s。
     - 记录：RPC 返回耗时、状态码、`error.details()`、`position_changed` 布尔值；返回后连续 5 次（间隔 100 ms）读 `SimpleStageService.GetPosition` 和 `StageService.GetStagePosition`，并与 ZEN 原生界面坐标对比。
  2. **测试 2.2（X 返程回 `X0`）**：仅当 2.1 成功到位（误差 ≤ 2 µm 且 ZEN 界面同步移动 +50 µm）后，再调用一次 `SimpleStageService.MoveTo(x=X0, y=Y0)`。
     - 验证返程重复定位误差（核对 `StageState=5` 下是否存在“位置汇报错误”）。
  3. **测试 2.3（Y 正向 +50 µm 及返程，可选）**：仅当 2.1/2.2 全部通过后，以同样方式验证 Y 轴 `Y0 + 50 µm → Y0`。
  4. **测试 2.4（`SimpleStageService.Stop` 连通性验证，静止态）**：在静止状态下调用一次 `SimpleStageService.Stop()`，记录返回状态码（确认不是 `UNIMPLEMENTED`，以便作为软件停止能力）。

- **终止条件与失败后处理**：
  - **立即终止**：出现以下任一情况立即停止后续步骤——① RPC 返回 `PERMISSION_DENIED` / `FAILED_PRECONDITION` / `INTERNAL` / `DEADLINE_EXCEEDED`；② 移动方向与预期相反或位移量明显偏离 50 µm（如单位偏差 1000 倍，虽已确认 proto 为米，但首测仍须人工目视+界面核对）；③ ZEN 界面位置与 API 读回不一致；④ 出现任何异常声响或未预期 Z 运动。
  - **禁止行为**：若 `SimpleStageService.MoveTo` 超时或返回未知错误，**绝对禁止自动换用 `StageService.MoveTo` 重试**！必须先肉眼确认硬件完全静止、核对 ZEN 界面实际位置、保存完整原始 RPC 日志，人工复盘后再决定下一步。
  - **仅当 2.1 明确被 Gateway 拒绝（例如返回 `FAILED_PRECONDITION: stage not initialized` 且物理完全未动）**，才考虑对照阶段 1.2 的服务端原文，评估是否在工程师指导下于 ZEN 端或安全空载状态下处理初始化。

---

## 六、最小代码修改方案（待现场验证后实施）

本方案聚焦最小改动、零破坏现有 AF / Z-stack / 测角 / 配方 / 安全 Z / 恢复锁机制。

### 6.1 保留 vs. 修正的限制边界

| 类别 | 具体项 | 处理策略 |
|---|---|---|
| **必须保留（安全红线）** | ① 运动前人工安全确认；② `MotionInterlock` 安全转场 Z（`move_z(safe_z_m)` 后再 `move_xy`）；③ 光学物镜/倍率一致性校验；④ Z 轴范围软限位；⑤ 失败/超时后不自动重试写入；⑥ `Recovery Lock` 异常恢复锁；⑦ `StageState in (2 ERROR, 4 INITIALIZING)` 与 `StageMotionState in (2 ERROR, 4 MOVING)` 的硬阻断；⑧ `Relative XY` 起点 1 µm 漂移与 30 s 过期复核 | **100% 保留，不得削弱** |
| **解除未经官方证实的过度限制** | ① 将 `StageService.GetStageMotionState == 3 (IDLE)` 作为所有机型唯一静止判据；② 将 `StageService.GetStageState == 5` 一刀切拦截所有 XY 运动；③ `library.py:222`、`completion.py:45`、`workflow.py:146,187,307` 将 XY 状态耦合到 Z 移动、实验加载、AF、Snap、连接就绪与只读示教 | **按“显式能力策略 + 位置稳态核验”分层修正** |

### 6.2 具体需要修改的文件与改动点

1. **[`zen_hardware/rpc_diagnostics.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/rpc_diagnostics.py)**（优先，纯诊断增强，零风险）
   - 在 `_rpc_failure()`（L76）与 `GatewayCallError.__init__()`（L27）中，扩展保留安全截断后的服务端 `error.details()`：对 `FAILED_PRECONDITION`、`UNIMPLEMENTED`、`INTERNAL`、`ABORTED`、`NOT_FOUND`、`INVALID_ARGUMENT` 均记录 `server_detail`（截断 ≤ 300 字符、过滤凭据/token 字段），彻底解决现场 `GetSpeed → FAILED_PRECONDITION` 看不到原因的问题。

2. **[`zen_hardware/xy_diagnostics.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/xy_diagnostics.py)**（优先，纯只读取证增强）
   - `enum_details(reply)` 增加记录：`wire_bytes_len = len(reply.SerializeToString())`、`wire_hex`（截断）、`populated_fields = [f.name for f, _ in reply.ListFields()]`、`unknown_field_count = len(reply.UnknownFields())`。
   - 新增只读 reflection 检查项：查询 `zen_api.hardware.v1.StageService` 描述符中 `StageState` 与 `StageMotionState` 的服务端枚举定义，排除任何未知版本差异。

3. **[`zen_hardware/gateway.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/gateway.py)**（核心状态分层改造）
   - **分离“硬故障状态”与“位置稳态反馈”**：
     - 保留 `read_stage_state()` 与 `read_motion_feedback()` 的原始返回与日志记录。
     - 新增 `stop_xy()` 封装 `SimpleStageService.Stop`。
     - 引入显式、可审计的载台反馈策略（例如 `xy_motion_feedback_mode`: `"strict_stage_service"` vs `"position_stability"`，默认保守或根据只读诊断/实测显式配置，**绝不静默伪造 `STAGE_MOTION_STATE_IDLE`**）：
       - 任何模式下：`StageState == 2 (ERROR)` / `4 (INITIALIZING)` 或 `StageMotionState == 2 (ERROR)` / `4 (MOVING)` 一律硬阻断（返回 `Motion.ERROR` / `Motion.MOVING`）。
       - 当 `StageMotionState == 0 (UNSPECIFIED)` 且启用位置稳态核验模式时：通过连续只读采样 `SimpleStageService.GetPosition()`（如 3 次采样、间隔 100 ms、XY 漂移 ≤ 1 µm）确认当前未在运动；并在状态详情中诚实标注 `"motion_feedback=UNSPECIFIED，已通过位置稳态确认"`（不伪造 `IDLE` 枚举）。
       - 当 `StageState == 5 (INITIALIZATION_NEEDED)` 时：若尚未完成本会话/本机台的小步验证或人工坐标基准确认，仍提示告警并允许先在硬件单步调试中执行最小测试；确认后在日志中显式记录 `stage_state_raw=5, coordinate_reference_attested=True`。

4. **[`zen_hardware/library.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/library.py) 与 [`zen_hardware/completion.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/completion.py)**（解除非 XY 操作误杀）
   - **`library.py:222-226`**：仅当 `operation.xy_required` 为 `True`（如 `move_xy`）时才要求 XY 就绪；`move_z`、`load_experiment`、`af`、`snap`、`run_experiment` 仅核验 Z 读回有限性与实验空闲状态（`ExperimentService.GetStatus`），不再因 XY `5/0` 被拦截。
   - **`library.py` `OPERATIONS`**：补充 `stop_xy`（`SimpleStageService.Stop`，`is_stop=True`）。
   - **`completion.py:44-54`**：
     - 仅当 `operation in ("move_xy", "readiness")` 或确实需要核验 XY 时才强校验 XY 状态；对 `move_z` / `af` / `snap` / `load_experiment` 等非 XY 单步，仅校验 Z 到位/稳定及可选的 XY 未发生漂移（纯 `read_xy` 对比前后差值 ≤ 1 µm，不要求 `StageMotionState == 3`）。
     - 对 `move_xy` 到位核验：结合官方 `verified_move` 范式，采用 `SimpleStageService.MoveTo` 返回 → 检查 `StageMotionState` 非 `MOVING`/`ERROR` → 连续 3 次 `SimpleStageService.GetPosition` 读回均满足“目标距离 ≤ 容差 且 相邻采样位移 ≤ 1 µm” → 可选 `settle_s` 后复核一次，作为可靠的运动结束判据。

5. **[`zen_hardware/positioning.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/positioning.py)、[`zen_hardware/interlock.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/interlock.py)、[`zen_workflow.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_workflow.py)**
   - **`positioning.py:42-55`（`wait_for_arrival`）**：在 `position_stability` 模式下，当 `StageMotionState` 为 `0 (UNSPECIFIED)` 时，不再直接抛 `MoveFailed("XY 运动状态无法确认")`，而是要求连续 3 次 `check_xy()` 均在容差内且帧间位移 ≤ 1 µm（若期间出现 `MOVING` 则重置计数，若出现 `ERROR` 则立即失败）。
   - **`interlock.py:111, 138`**：`guard()` 与 `move_z()` 使用分层后的 `device.is_xy_settled()` / `motion_state()`，确保 `StageState=2/4` 或 `StageMotionState=2/4` 依然立停，而经过核验的 `position_stability` 模式不会阻断 Z 转场与实验加载。
   - **`zen_workflow.py:146, 160, 187, 307`**：
     - `connect()` 在 XY 坐标可读且无硬故障时，不因 `5/0` 将整个工作站锁死在 `"设备状态待确认"`（改为 `"就绪（XY 状态待核验）"` 或分层提示，允许 Z 操作、只读诊断与受控单步 XY 测试）。
     - `teach()` 允许在坐标连续稳定时读取当前 XY。

6. **[`zen_hardware/stage_init.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_hardware/stage_init.py) & [`zen_qt/pages/stage_monitor.py`](https://github.com/imbingo/zeiss-stage-control/blob/bec674f2d6ba4697807eed697c49b4ad1a295589/zen_qt/pages/stage_monitor.py)**（消除死锁与误操作风险）
   - 修复 `stage_init.py:111` 潜在死锁：若初始化后 `after['stage'] == 3` 但该机型 `after['motion'] == 0`，应明确报告 `"载台状态已变为 NORMAL(3)，但运动反馈仍为 UNSPECIFIED(0)"`，并在位置稳态确认后释放 `stage_init_pending.json`，而不是永久锁死。
   - 在 UI 上收紧入口提示：明确标注“若 ZEN 界面已显示 `The stage is already calibrated`，请先验证 `SimpleStageService.MoveTo` 小步测试，切勿盲目执行全轴初始化”。

### 6.3 多版本 ZEN 兼容与防回归策略
- **ZEN 版本兼容**：
  - `ZEN 3.12`：继续通过 `gateway.py:159-166` 对 `UNIMPLEMENTED` 的 `SimpleStageService` 显式回退至字段完全等价的 `zen_api.lm.hardware.v2.StageService`。
  - `ZEN 3.14 (2026.5.1)` / `ZEN core 3.14 (2026.7.1)` / `ZEN 3.15 (2026.11.1)`：`hardware.v1` proto 100% 兼容，主路统一使用 `SimpleStageService`；通过只读探针识别各机型是否实际填充 `StageService` 的状态枚举，不按版本号硬编码假设。
- **不破坏现有功能的保障**：
  - 所有改动仅作用于 `zen_hardware/` 硬件适配层与少量连接/预检门禁，**不改动** AF、Z-stack、高斯拟合、MIP/融合图、测角、多面测高、配方数据结构与 SOMA/Surface 导出逻辑。
  - 保留全部现有 `SimulatedDevice` 安全测试（特别是模拟 `ERROR(2)`、`INITIALIZING(4)`、`MOVING(4)`、超时与 Recovery Lock 的阻断测试），并新增模拟真实 LSM 现场 `StageState=5 / StageMotionState=0` 的回归测试套件。

---

## 参考官方资料索引

1. `zeiss-microscopy/OAD` ZEN API 主文档与版本对照表：https://github.com/zeiss-microscopy/OAD/tree/master/ZEN-API
2. ZEN 3.14 (`2026.5.1`) `SimpleStageService` proto：https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/protofiles/proto_2026.5.1/zen_api/hardware/v1/simple_stage_service.proto
3. ZEN 3.14 (`2026.5.1`) `StageService` / `StageState` / `StageMotionState` proto：https://github.com/zeiss-microscopy/OAD/tree/master/ZEN-API/protofiles/proto_2026.5.1/zen_api/hardware/v1
4. 官方 LM 载台控制示例（`zenapi_stage_LM_improved.py`）：https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/python_examples/hardware/zenapi_stage_LM_improved.py
5. 官方统一多轴载台示例（`zenapi_stage_unified.py`）：https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/python_examples/hardware/zenapi_stage_unified.py
6. 官方 `zen_api_utils/stage.py`（含 `move_to_stageXY_position_simple` 与 `GetSpeed` `FAILED_PRECONDITION` 说明）：https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/stage.py
7. 官方 `zen_api_utils/_motion.py`（`verified_move`）：https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/_motion.py
8. 官方 `zen_api_utils/preflight.py`：https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/zen_api_utils/src/zen_api_utils/preflight.py
9. 官方显微镜初始化示例（`zenapi_mic_initialization.py`）：https://github.com/zeiss-microscopy/OAD/blob/master/ZEN-API/python_examples/hardware/zenapi_mic_initialization.py
