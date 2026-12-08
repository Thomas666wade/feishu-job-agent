# Feishu Job Agent

基于 **飞书开放平台长连接（`lark-cli`）** 与 **无头 CLI Agent（`agy`）** 的个人多模态求职智能体。

解决手机端刷招聘软件（如 BOSS 直聘）截图后，无法随时在电脑端生成定制打招呼语、反复微调并沉淀投递记录的痛点：手机飞书发一张职位长图，电脑端自动识图切片、结合个人简历素材生成打招呼语，单独回传纯正文方便手机一键复制，并同步归档至飞书多维表格。

---

## 核心特性

- **零公网服务器**：通过 `lark-cli event consume` 走飞书 WebSocket 长连接监听消息，本机运行即可，无需公网域名或内网穿透。
- **长图防失真预处理**：针对手机招聘长图纵横比过大易被视觉模型压缩模糊的问题，自动检测高度超过 `2400px` 的图片并按 `160px` 重叠切片供模型依次读取；推理后自动清理临时切片，归档保留完整原图。
- **控制面与推理面解耦**：外层 Python 常驻服务负责事件去重、图片下载切片、飞书回复与多维表格读写；内层以无头模式调用 `agy -p --output-format json` 专注看图与生成并禁止外部副作用，避免审批弹窗阻塞无人值守运行。
- **有状态多轮对话与意图分流**：持久化维护 `飞书消息 ID（含引用 reply_to） ↔ agy conversation_id ↔ 多维表格 record_id` 映射。发完图后直接打字或长按引用任意历史消息即可续接上下文（无需重新读图）：
  - **多轮改稿**：直接说“把第一段改自然一点”“缩到 200 字以内” → 回传新版纯正文并同步覆盖更新多维表格；
  - **一句话改投递状态**：回复“已投简历”“约面了”“已挂” → 自动更新多维表格「投递状态」列；
  - **岗位评估与自由对话**：直接问“这岗位我匹配吗？短板在哪？”“面试重点准备什么？” → 正常回复，不动多维表格；
  - **显式前置备注**：主动说“下个岗位帮我写编号详版” → 记录并在下一张截图时生效。
- **幂等防重复**：`message_id` 持久化去重防止飞书重复推送；写入多维表格前按「公司 + 岗位」自动查重并原地覆盖更新（保留用户手动修改过的「投递状态」）。

---

## 工作流架构

```text
手机飞书发职位长图 / 文字 / 引用回复
  │
  ▼ (WebSocket 长连接)
lark-cli event consume im.message.receive_v1 (--as bot)
  │  stdout NDJSON 事件流
  ▼
bot_service.py（本地 Python 常驻服务）
  ├── 1. 过滤 bot 消息 + message_id 持久化去重
  ├── 2. [图片消息] 下载原图 -> Pillow 超高长图重叠切片 -> 新建 agy 会话生成 JSON
  │        ├── 优先回传纯打招呼语正文（方便手机一键长按复制）
  │        └── 按「公司 + 岗位」查重写入/更新飞书多维表格 + 上传原始长图附件
  └── 3. [文字 / 引用回复] 按 reply_to 或最近会话查找 conversation_id -> agy --resume 续接
           ├── update_greeting -> 回传新版招呼语 + 同步更新多维表格
           ├── update_status   -> 更新多维表格「投递状态」
           ├── set_note / clear_note -> 记录/清空下个岗位前置要求
           └── chat_only       -> 岗位匹配度评估 / 面试建议 / 自由对话（不动表格）
```

---

## 快速开始

### 1. 前置依赖

- Python 3.10+
- Node.js（用于运行 `@larksuite/cli`）
- 安装 [`lark-cli`](https://github.com/larksuite/cli) 与 [Antigravity CLI (`agy`)](https://antigravity.google/docs/cli/reference.md)

安装 Python 依赖：

```bash
pip install -r requirements.txt
```

### 2. 初始化飞书自建机器人与授权

```bash
# 创建新的飞书自建应用并绑定独立 profile（不覆盖原有配置）
lark-cli config init --new --name job-greeting --brand feishu

# 授权飞书多维表格（base）与云空间附件上传（drive）权限
lark-cli auth login --profile job-greeting --domain base --domain drive
```

### 3. 一键创建 12 字段飞书多维表格

```bash
lark-cli base +base-create \
  --profile job-greeting \
  --as user \
  --name "实习打招呼归档" \
  --table-name "打招呼归档" \
  --fields @bitable_fields.json
```

记下命令返回的 `base_token`、`table.id` 和 `url`。

### 4. 配置个人素材与 `config.json`

1. 复制配置文件并填入上一步拿到的多维表格信息：
   ```bash
   cp config.example.json config.json
   ```
2. 复制并填写个人简历素材、写作规范与风格范例（`prompts/*.md` 已被 `.gitignore` 忽略，不会被提交）：
   ```bash
   cp prompts/profile.example.md prompts/profile.md
   cp prompts/rules.example.md prompts/rules.md
   cp prompts/examples.example.md prompts/examples.md
   ```
3. 首次使用前在终端运行一次 `agy` 完成账号登录缓存。
4. （可选）如果希望长期挂机免去用户 OAuth Token 过期，可在飞书多维表格右上角「分享」中将机器人加为「可编辑」协作者，并把 `config.json` 中的 `"bitable_as"` 改为 `"bot"`；若暂不启用多维表格，保留 `base_token` / `table_id` 为空或默认占位符即可仅使用对话与生成功能。

### 5. 启动服务

```bash
python bot_service.py
```

看到日志输出 `[source] feishu-websocket: connected` 后，在手机飞书搜索你创建的机器人，发一句 `状态` 或直接发一张职位长图即可开始使用。

#### Windows 无黑窗开机自启（可选）

在 Windows 启动目录（`Win + R` 输入 `shell:startup`）创建一个快捷方式：
- **目标**：`pythonw.exe` 的完整路径 + `"你的仓库路径\bot_service.py"`
- **起始位置**：你的仓库目录

服务已内置 `CREATE_NO_WINDOW` 标志，后台运行时不会弹出命令行黑窗。

---

## 仓库结构

```text
feishu-job-agent/
├── bot_service.py          # 常驻监听、长图切片、无头推理调度与多维表格同步主程序
├── bitable_fields.json     # 飞书多维表格 12 字段一键建表 Schema
├── config.example.json     # 配置文件模板
├── requirements.txt        # Python 依赖（Pillow）
├── prompts/
│   ├── profile.example.md  # 候选人简历素材与事实边界模板
│   ├── rules.example.md    # 打招呼语写作规范模板
│   └── examples.example.md # 风格范例模板
├── .gitignore              # 忽略真实配置、个人素材、截图缓存与运行日志
└── LICENSE                 # MIT License
```

---

## 关键工程排坑记录

- **绕过 Windows `.cmd` 批处理换行截断**：Windows 下通过 `lark-cli.cmd` 传含 `\n\n` 多段换行的 `--text` 参数会被 `cmd.exe` 截断；代码在 Windows 上自动定位并直接拉起 `node + @larksuite/cli/scripts/run.js`，确保多段正文和特殊符号原样无损透传。
- **保持长连接不因 stdin EOF 退出**：`lark-cli event consume` 在检测到 `stdin` 关闭时会优雅退出，服务保持 `stdin=PIPE` 开启并在断线后每 5 秒自动重连。
- **优先回传正文，故障隔离**：即使多维表格写入偶发网络或 token 异常，手机端依然能第一时间拿到打招呼语去投递。

---

## License

[MIT](LICENSE)
