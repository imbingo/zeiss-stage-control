# LSM 测量工作站 · Agent 工作约定

本文件是仓库级入口。普通开发按用户本次任务执行。只有用户明确启动双 Agent 协作时，才启用下述流程。读到本文或 PR 标签不会自动启动后台任务，也不授予写入权限。

## 快速启动

1. 选定一个开发 PR，明确需求、验收标准和交付物。没有 PR 时，先请开发方按指定基线建分支和 PR。旧分支可能没有本文件，可从存放本文的文档提交读取，并在启动时明确开发 PR。
2. 分别发送 [Antigravity 启动提示词](docs/collaboration/Antigravity启动提示词.md) 和 [Codex 启动提示词](docs/collaboration/Codex启动提示词.md)。默认先启动评审方，再启动开发方。
3. 双方执行 [AI 协作开发协议](docs/collaboration/AI协作开发协议.md)。评审按 [代码审查规范](docs/collaboration/代码审查规范.md)，试用交付按 [版本发布规范](docs/collaboration/版本发布规范.md)。仅 Codex 修改开发分支。评审最多三轮，争议交用户决定。

## 本项目边界

- 开始前核对仓库、PR 编号、base、head、完整 SHA 和本地未提交修改。项目常有串联 PR，不能假设 main 含有最新功能。切换任务时保护用户的本地工作。
- 默认只用本地模拟、只读源码和离线测试。不得以协作授权连接现场 Gateway、下发运动、初始化、切换物镜、加载实验或采集。现场验证由获授权的现场人员负责。
- 区分 ZEN 与 ZEN core、公开协议、服务注册、实际 RPC 回执、物理到位及测量有效性。明确坐标和角度单位。状态未知不能记为空闲，结果不明不得自动重发或切换写接口重试。软件停止不等于硬件急停。
- 设备与数据改动要覆盖无 XY、异常恢复、取消、重复点击及结果来源。保留模拟标识，不以离线通过代替实机验收。不在评论中粘贴令牌、证书、含敏感数据的原始日志或现场图像。
- 试用包、合并、打标签、正式发布分别授权。协作默认不合并、不推 main、不发布 Release。具体权限以用户本轮授权为准。

跨项目复用时，复制通用协议与模板，替换本页的设备限制、构建入口、验收指标和领域风险。不要把 LSM 的权限或实机结论带到其他项目。

## 双 Agent 协作 · v1.0.0

用户明确启动后，按[本地协议](docs/ai-dev-workflow/AI协作开发协议.md)执行。保留本项目的专业约束与验收标准。先发[评审方模板](docs/ai-dev-workflow/Antigravity启动提示词.md)，再发[开发方模板](docs/ai-dev-workflow/Codex启动提示词.md)。本仓库为 `imbingo/zeiss-stage-control`。

[中心固定版本](https://github.com/imbingo/tool-software-design-skill/tree/d87bc8b3c7579c4d9bf27ad3493c627a6e929e83) · [离线目录](docs/ai-dev-workflow/README.md)。本地副本可独立使用，不依赖外部仓库。升级需单独提交 PR。默认不启动后台任务，不授权其他仓库，不自动合并或发布。
原 docs/collaboration 保留 PR #20 的历史案例和项目交付细节。新协作的消息格式与轮次以本地 v1.0.0 协议为准。
