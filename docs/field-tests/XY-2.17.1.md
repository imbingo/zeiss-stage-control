# V2.17.1 现场只读检查

在「设备 → 硬件单步调试 → 位置」选择「XY 载台只读诊断」，执行后选「复制最新」。保持有电动 XY 模式。诊断不初始化、不加载实验、不运动，也不清除恢复锁。

现场 V2.17.0 报告中，22 个服务包含 SimpleStageService、StageService 和 TilesService。GetPosition 成功，GetStageMotionState 调用成功但归一为 unknown，样例 MoveTo 在写入前被拦截。当前证据未确认固件、驱动或配置故障。服务注册不代表动作可用。

- checks 下查看各接口响应。位置按原始协议记录，直线轴单位 m，旋转轴 rad。连续三次位置相同不能证明空闲。
- GetStageMotionState 的 raw_state 为 0 时代表默认值（也可能字段未填），1 为 UNKNOWN，2 为 ERROR，3 为 IDLE，4 为 MOVING。其他值保留原始整数。
- GetStageState 为设备状态，NORMAL 不能替代 IDLE。若为 INITIALIZATION_NEEDED 或 INITIALIZING，请由设备负责人核对配置与初始化流程，不自动回零。
- motion_events 为短时被动监听，静止时可能没有通知。stream_status 为 DEADLINE_EXCEEDED 仅表示监听窗口截止，不能证明状态。
- 单步写入查看 command_stage、dispatch、rpc_trace 和 completion。调用异常后不得假定设备未执行。若状态不明确，停止后续动作并联系设备负责人。
