<div align="center">

# Feishu Job Agent

**基于飞书长连接（`lark-cli`）与无头 CLI Agent（`agy`）的个人多模态求职智能体**

手机飞书发一张招聘职位长图，电脑端自动切片识图、按个人简历素材生成定制打招呼语、回传纯正文方便一键复制，并同步归档至飞书多维表格，支持多轮对话改稿与投递状态管理。

<p>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/Feishu-lark--cli-3370FF?logo=lark&logoColor=white" alt="Feishu lark-cli" />
  <img src="https://img.shields.io/badge/Agent-agy%20CLI-4285F4" alt="agy CLI" />
  <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-555555" alt="Platform" />
  <img src="https://img.shields.io/badge/License-MIT-green" alt="License MIT" />
</p>

<p>
  <a href="#-为什么做这个项目">痛点与场景</a> •
  <a href="#-核心特性">核心特性</a> •
  <a href="#-系统架构">系统架构</a> •
  <a href="#-手机端交互示例">交互示例</a> •
  <a href="#-快速部署指南">快速部署</a> •
  <a href="#-配置参数说明">配置说明</a> •
  <a href="#-工程设计与踩坑记录">工程设计</a> •
  <a href="#-常见问题">FAQ</a>
</p>

</div>

---

## 🎯 为什么做这个项目

在移动端刷招聘软件（BOSS 直聘、脉脉等）时，经常遇到一个割裂的体验：**岗位只在手机端刷，但个人简历素材、历史投递记录和 AI 工作流都在电脑端**。

<table>
  <thead>
    <tr>
      <th width="110" align="center">环节</th>
      <th align="left">传统手动流程</th>
      <th align="left">使用 Feishu Job Agent</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td align="center"><b>职位输入</b></td>
      <td>手机截图 → 传到电脑 → 打开桌面端 AI 粘贴</td>
      <td>手机截长图直接发给飞书机器人</td>
    </tr>
    <tr>
      <td align="center"><b>生成招呼</b></td>
      <td>每次重复喂简历、贴范例、调字数风格</td>
      <td>自动加载本地简历素材、规范与风格范例</td>
    </tr>
    <tr>
      <td align="center"><b>多轮微调</b></td>
      <td>换手机没法继续改，容易和旧岗位串上下文</td>
      <td>手机直接打字或引用历史消息续接上下文改稿</td>
    </tr>
    <tr>
      <td align="center"><b>投递归档</b></td>
      <td>手动复制进 Excel，容易漏记、缺图或重复建行</td>
      <td>自动写入飞书多维表格 + 附原图 + 同岗位去重覆盖</td>
    </tr>
    <tr>
      <td align="center"><b>状态跟踪</b></td>
      <td>电脑打开表格逐行翻找修改</td>
      <td>飞书直接回复「已投简历 / 约面了」自动更新状态</td>
    </tr>
  </tbody>
</table>

---

## ✨ 核心特性

- **零公网服务器与内网穿透**：基于 `lark-cli event consume` 建立飞书 WebSocket 长连接，本机直接收发消息，断线自动重连。
- **超高长图防失真预处理**：自动检测手机长图高度，超过 `2400px` 时按 `160px` 重叠窗口切片供视觉模型依次读取；推理完毕自动清理临时切片，归档时保留完整原图上传。
- **控制面与推理面解耦**：外层 Python 确定性代码负责去重、切图、飞书回复与多维表格读写；内层无头调用 `agy -p --output-format json` 专注看图推理并禁止执行外部命令，避免无人值守时被审批弹窗阻塞。
- **有状态多轮交互与意图分流**：持久化维护 `飞书消息 ID（含引用 reply_to） ↔ agy conversation_id ↔ 多维表格 record_id` 三方映射，通过 `--resume` 续接上下文（无需重读图），并基于模型返回的 `action` 字段精确分流：

| 意图 `action` | 典型用户输入 | 系统执行动作 | 是否修改多维表格 |
| --- | --- | --- | :---: |
| `update_greeting` | “第一段改自然一点” / “缩到 200 字” / “改成编号详版” | 回传新版纯正文 + 同步更新原记录 | ✅ 更新招呼语 |
| `update_status` | “已投简历” / “已打招呼” / “约面了” / “已挂” | 校验合法状态并原地更新「投递状态」 | ✅ 更新状态 |
| `set_note` | “下个岗位帮我写编号详版” / “下个岗位强调 C++” | 暂存为下一张截图的前置要求 | ❌ |
| `clear_note` | “取消下个岗位的备注” / “清空备注” | 清空暂存的前置要求 | ❌ |
| `chat_only` | “这岗位我匹配吗？” / “该投哪份简历？” / “面试怎么准备？” | 基于岗位与素材自然回复 | ❌ |

- **幂等防重与故障隔离**：`message_id` 持久化去重防止服务端重推；写多维表格前按「公司 + 岗位」查重并原地覆盖更新（保留手动改过的「投递状态」）；优先回传招呼语正文再写表格，即使归档偶发异常也不影响投递。

---

## 🏗 系统架构

```mermaid
flowchart LR
    classDef client fill:#eef4ff,stroke:#3370ff,stroke-width:1.5px,color:#1f2329
    classDef ctrl fill:#f5f7fa,stroke:#646a73,stroke-width:1.2px,color:#1f2329
    classDef agent fill:#f3efff,stroke:#7c4dff,stroke-width:1.5px,color:#1f2329
    classDef store fill:#edf9f0,stroke:#2ea121,stroke-width:1.5px,color:#1f2329

    subgraph Client["📱 手机飞书"]
        U["发职位长图 / 自然对话<br/>或长按引用历史消息"]:::client
    end

    subgraph Orchestrator["⚙️ 本地确定性编排层（bot_service.py）"]
        WS["WebSocket 长连接<br/>lark-cli event consume"]:::ctrl
        DEDUP["message_id 幂等去重<br/>& 过滤 bot 消息"]:::ctrl
        IMG["图片下载 + Pillow 重叠切片<br/>max 2400px / overlap 160px"]:::ctrl
        SESS[("sessions.json<br/>msg_id ↔ conv_id ↔ record_id")]:::ctrl
    end

    subgraph Reasoning["🧠 无头推理层（agy CLI）"]
        AGY_NEW["新建会话（读切片图）<br/>注入 rules / profile / examples"]:::agent
        AGY_CHAT["--resume 续接上下文<br/>输出结构化 action 分流"]:::agent
    end

    subgraph Output["📊 飞书回传与落库"]
        REPLY["单独回传纯招呼语正文<br/>或评估分析 / 状态确认"]:::store
        BITABLE["飞书多维表格（12 字段）<br/>按公司+岗位查重覆盖 + 传原图"]:::store
    end

    U -->|"im.message.receive_v1"| WS --> DEDUP
    DEDUP -->|"图片消息"| IMG --> AGY_NEW
    DEDUP -->|"文字 / 引用 reply_to"| SESS --> AGY_CHAT

    AGY_NEW -->|"纯正文 + 元数据 JSON"| REPLY
    AGY_NEW -->|"写入/更新 + 绑定 ID"| BITABLE
    AGY_NEW -.->|"记录 conv_id"| SESS

    AGY_CHAT -->|"update_greeting / chat_only"| REPLY
    AGY_CHAT -->|"update_greeting / update_status"| BITABLE
```

---

## 📱 手机端交互示例

### 1. 发图生成（开箱即用）
- **你**：发送一张 BOSS 直聘职位长图
- **机器人**：
  1. 秒回：`收到职位截图，正在识图并生成打招呼语...`
  2. 单独回传一条**纯打招呼语正文**（无多余前缀，手机端长按整条即可一键复制粘贴）
  3. 附发一条归档确认：`已归档至飞书多维表格：XX科技｜AI Agent 实习生` + 城市/薪资/出勤与注意事项提醒

### 2. 多轮微调与状态跟踪（直接打字或长按引用任意历史消息）
- **改风格**：「把第二段改精炼一点，多突出 Python 工程能力」 → 立刻回传新版正文并同步覆盖多维表格。
- **问评估**：「这个岗位我的短板在哪？面试重点准备什么？」 → 结合刚发过的 JD 截图与个人素材直接分析，不改动表格。
- **改状态**：「已投简历」 / 「约一面了」 → 自动更新多维表格对应记录的「投递状态」列。
- **留备注**：「下个岗位帮我写编号详版，且说明可实习 3 个月」 → 记住要求，发下一张图时自动生效。
- **查状态**：发 `状态` / `表格` → 返回在线状态、当前模型与飞书多维表格直达链接。

---

## 🚀 快速部署指南

### Step 1：准备环境

确保本机已安装：
- **Python 3.10+**
- **Node.js**（用于运行 `@larksuite/cli`）
- **[`lark-cli`](https://github.com/larksuite/cli)**（飞书官方 CLI）
- **[Antigravity CLI (`agy`)](https://antigravity.google/docs/cli/reference.md)**（首次使用前在终端运行一次 `agy` 完成登录缓存）

克隆仓库并安装 Python 依赖：

```bash
git clone https://github.com/Thomas666wade/feishu-job-agent.git
cd feishu-job-agent
pip install -r requirements.txt
```

### Step 2：初始化飞书自建机器人与授权

```bash
# 1. 创建独立的飞书自建应用与 profile（不会覆盖你原有的 lark-cli 配置）
lark-cli config init --new --name job-greeting --brand feishu

# 2. 授权飞书多维表格（base）与云空间上传附件（drive）权限
lark-cli auth login --profile job-greeting --domain base --domain drive
```

### Step 3：一键创建 12 字段飞书多维表格

仓库已内置 [bitable_fields.json](bitable_fields.json)，直接运行一行命令即可建表：

```bash
lark-cli base +base-create \
  --profile job-greeting \
  --as user \
  --name "实习打招呼归档" \
  --table-name "打招呼归档" \
  --fields @bitable_fields.json
```

从返回的 JSON 中记下 `base.base_token`、`table.id` 和 `base.url`。

<details>
<summary>查看多维表格 12 个字段结构</summary>

| 字段名 | 类型 | 说明 |
| --- | --- | --- |
| 岗位 | 文本 | 主列，岗位名称 |
| 公司 | 文本 | 公司名称（与岗位共同作为查重键） |
| 日期 | 文本 | 归档/更新日期（`YYYY-MM-DD`） |
| 城市 | 文本 | 工作城市/区域 |
| 薪资 | 文本 | 薪资范围 |
| 出勤要求 | 文本 | 每周出勤天数与实习时长 |
| 招聘者 | 文本 | 招聘者称呼与职位 |
| 投递状态 | 单选 | `待打招呼`（默认）/ `已打招呼` / `已投简历` / `约面` / `面试中` / `Offer` / `已挂/放弃` |
| 最终版打招呼语 | 文本 | 最新定稿打招呼语正文 |
| 职位截图 | 附件 | 原始未裁剪职位长图 |
| 来源 | 单选 | `飞书机器人` / `手动导入` |
| 备注 | 文本 | 风险提示与简历投递建议 |

</details>

### Step 4：准备个人配置与简历素材

**macOS / Linux：**
```bash
cp config.example.json config.json
cp prompts/profile.example.md prompts/profile.md
cp prompts/rules.example.md prompts/rules.md
cp prompts/examples.example.md prompts/examples.md
```

**Windows (PowerShell)：**
```powershell
Copy-Item config.example.json config.json
Copy-Item prompts/profile.example.md prompts/profile.md
Copy-Item prompts/rules.example.md prompts/rules.md
Copy-Item prompts/examples.example.md prompts/examples.md
```

编辑以下文件（均已被 `.gitignore` 忽略，不会误提交）：
1. `config.json`：填入 Step 3 得到的 `base_token`、`table_id`、`base_url`。
2. `prompts/profile.md`：填写真实学历、项目经历与事实红线。
3. `prompts/rules.md` & `prompts/examples.md`：按个人偏好调整字数、分段风格和范例。

> [!TIP]
> **长期挂机防 Token 过期**：在飞书多维表格右上角「分享」中把你创建的机器人加为「可编辑」协作者，然后将 `config.json` 中的 `"bitable_as"` 改为 `"bot"`，即可永久脱离用户 OAuth Token 过期限制。
> 若暂不想配置多维表格，保持 `base_token` / `table_id` 为空或默认占位符即可仅使用发图生成与多轮对话功能。

### Step 5：启动服务

```bash
python bot_service.py
```

看到日志输出 `[source] feishu-websocket: connected` 后，在手机飞书搜索该机器人即可开始使用。

#### Windows 无黑窗开机自启（推荐）

按 `Win + R` 输入 `shell:startup` 打开启动目录，新建快捷方式：
- **目标**：`D:\你的Python路径\pythonw.exe "D:\你的仓库路径\bot_service.py"`
- **起始位置**：`D:\你的仓库路径`

代码已内置 `CREATE_NO_WINDOW` 标志，后台挂机全程无命令行黑窗闪现。

---

## ⚙ 配置参数说明

[config.example.json](config.example.json) 全字段说明：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `profile` | `"job-greeting"` | `lark-cli` 的命名 profile，用于与本机其他飞书应用隔离 |
| `base_token` | `"YOUR_BITABLE_BASE_TOKEN"` | 目标飞书多维表格 Token（未配置或以 `YOUR_` 开头时自动跳过归档） |
| `table_id` | `"YOUR_BITABLE_TABLE_ID"` | 目标数据表 ID（`tbl...`） |
| `base_url` | `""` | 多维表格直达链接（发 `状态` / `表格` 时返回） |
| `bitable_as` | `"user"` | 写多维表格身份：`user`（用户授权）或 `bot`（需将机器人加为表格协作者） |
| `agy_bin` | `""` | `agy` 可执行文件路径，留空自动从 `PATH` 与默认安装目录查找 |
| `agy_model` | `"gemini-4-neon-medium"` | 指定模型（可用 `agy models` 查看；追求速度/省额度可改 `low` 档位） |
| `rules_path` | `"prompts/rules.md"` | 写作规范文件路径 |
| `profile_path` | `"prompts/profile.md"` | 候选人简历素材与事实红线路径 |
| `examples_path` | `"prompts/examples.md"` | 风格范例文件路径 |
| `slice_max_height` | `2400` | 长图自动切片的单张最大高度（像素） |
| `slice_overlap` | `160` | 相邻切片重叠高度（像素），防止文字被切在边缘导致漏读 |
| `agy_timeout_seconds` | `240` | 单次 `agy` 调用超时时间（秒） |
| `pending_note_ttl_seconds` | `600` | 前置备注有效时间（秒） |

---

## 🛠 工程设计与踩坑记录

1. **绕过 Windows `.cmd` 批处理导致多段换行截断**
   - Windows 下 npm 全局安装的 `lark-cli.cmd` 是批处理包装器，`cmd.exe` 解析命令行参数时遇到多段文本中的真实换行符 `\n\n` 或特殊字符会直接截断。
   - 解决：在 Windows 下自动定位并直接通过 `subprocess` 拉起 `node + @larksuite/cli/scripts/run.js`，绕开 `cmd.exe`，实现多段正文、括号与 URL 原样无损透传。
2. **多维表格写入避免命令行引号转义**
   - 写入/更新多维表格记录时将 JSON 落盘为临时文件并通过 `--json @tmp.json` 传递，发送完毕后在 `finally` 中自动删除。
3. **长连接子进程保活与自动重连**
   - `lark-cli event consume` 在检测到 `stdin` EOF 时会优雅退出；服务显式保持 `stdin=subprocess.PIPE` 打开，并在连接异常断开后每 5 秒自动重连。
4. **控制面与推理面解耦**
   - Prompt 明确禁止 `agy` 调用外部脚本或命令行，使其只读本地图片/素材并输出约定 JSON Schema，把全部飞书 IO、去重、附件上传与异常容错收口在 Python 确定性代码里。

---

## ❓ 常见问题

- **Q：使用 `agy` CLI 会额外收费吗？**
  - 不会单独按 API 扣费，直接共用你当前 Antigravity 账号的配额（可用 `agy usage` 查看剩余配额；高频使用时可将 `agy_model` 切至 `low` 档位提速省额度）。
- **Q：手机发完图后没有收到回复怎么办？**
  - 先发一句 `状态` 测试连通性，并查看仓库根目录的 `bot.log` 定位具体报错；确认电脑未休眠且 `bot_service.py` 正在运行。
- **Q：如何避免把个人简历和真实 Token 误推到 GitHub？**
  - `.gitignore` 已默认忽略 `config.json`、`prompts/*.md`（仅保留 `*.example.md`）、`inbox/`、`sessions.json`、`processed_ids.json` 与 `bot.log`。提交前可随时运行 `git status` 复核。

---

## 📂 目录结构

```text
feishu-job-agent/
├── bot_service.py               # 常驻监听、长图切片、无头推理调度与多维表格同步主程序
├── bitable_fields.json          # 飞书多维表格 12 字段一键建表 Schema
├── config.example.json          # 配置文件模板
├── requirements.txt             # Python 依赖（Pillow）
├── prompts/
│   ├── profile.example.md       # 候选人简历素材与事实边界模板
│   ├── rules.example.md         # 打招呼语写作规范模板
│   └── examples.example.md      # 风格范例模板
├── .gitignore                   # 忽略个人配置、隐私素材、截图缓存与运行日志
├── README.md                    # 项目文档
└── LICENSE                      # MIT License
```

---

## 📄 License

本项目基于 [MIT License](LICENSE) 开源。
