# Changelog

All notable changes to this project will be documented in this file.

## [2026-12-08]

### Added
- **上线与下线主动推送**：飞书长连接成功建立后自动自检 `agy CLI` 状态并推送上线通知；通过 Windows 隐藏窗口消息（`WM_QUERYENDSESSION` / `WM_ENDSESSION`，兼容 `pythonw.exe`）与进程退出信号捕获关机、重启或手动停止，推送下线通知（支持 `config.json` 中可选 `notify_chat_id`，留空自动回退到最近交互会话）。
- **离线补推消息拦截**：记录服务启动时间 `started_at`，凡是电脑未开机/离线期间发出、上线后被飞书延迟补推的历史消息，不再传给 `agy CLI` 或修改多维表格，仅回复提示原因。
- **CLI 故障诊断与状态自检**：将 `agy` 登录失效、网络/代理异常、超时与飞书权限不足归类为中文可读提示；发送 `状态` / `ping` 时同步实测 `agy usage` 状态。
- **已推进记录防覆盖**：多维表格查重命中同公司同岗位且原记录「投递状态」已不是 `待打招呼` 时，保留原稿不自动覆盖。

### Fixed
- **Windows / Conda 开机自启 DLL 兼容**：在 `bot_service.py` 启动导入 `Pillow` 前自动补齐 Python 根目录及 `Library\bin`、`DLLs`、`Scripts` 至 `PATH`，避免未激活 Conda 环境下使用 `pythonw.exe` 后台自启时导入失败，并在异常时将完整堆栈写入 `bot.log`。

### Documentation
- 补充 Windows 注册表无黑窗开机自启方式与 Windows 11 自启错峰延迟（约 2–3 分钟）说明。
- 补充 FAQ：说明脱机重启后 `agy` 报 `Authentication required` 时的独立终端离线授权方法（`agy usage`）。
- 新增极简扁平风格系统架构图 `assets/architecture.svg` 并嵌入 `README.md`。

## [Initial Release] - 2026-12-08

### Added
- 基于 `lark-cli event consume` WebSocket 长连接的飞书常驻机器人服务 `bot_service.py`。
- 手机职位长图自动重叠切片、无头调用 `agy CLI` 生成定制打招呼语、单独回传纯正文、自动写入飞书多维表格与原图附件上传。
- 同公司同岗位自动查重覆盖更新（保留手动维护的投递状态）。
- 基于 `agy --resume` 与 `reply_to` 的有状态多轮对话与 5 类结构化意图分流（`update_greeting` / `update_status` / `set_note` / `clear_note` / `chat_only`）。
- 12 字段飞书多维表格 Schema（`bitable_fields.json`）、配置模板（`config.example.json`）及个人素材/规则/范例模板（`prompts/*.example.md`）。
