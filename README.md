<div align="center">

# Feishu Job Agent

**飞书多模态求职智能体：支持「云端 24 小时常驻（`lark-oapi` + Gemini API）」与「本机常驻（`lark-cli` + `agy`）」双模式**

手机飞书发一张招聘职位长图，自动切片识图、按个人简历素材生成定制打招呼语、回传纯正文方便一键复制，并同步归档至飞书多维表格，支持有状态多轮改稿与投递状态管理。

<p>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/Feishu-lark--oapi%20%7C%20lark--cli-3370FF?logo=lark&logoColor=white" alt="Feishu SDK & CLI" />
  <img src="https://img.shields.io/badge/LLM-Gemini%20API%20%7C%20agy%20CLI-4285F4" alt="Gemini API & agy CLI" />
  <img src="https://img.shields.io/badge/Storage-SQLite%20WAL%20%7C%20Bitable-0F766E" alt="SQLite & Bitable" />
  <img src="https://img.shields.io/badge/Deploy-Linux%20systemd%20%7C%20Windows-555555" alt="Deploy" />
  <img src="https://img.shields.io/badge/License-MIT-green" alt="License MIT" />
</p>

<p>
  <a href="#-为什么做这个项目">痛点与场景</a> •
  <a href="#-双运行模式对比">双模式对比</a> •
  <a href="#-系统架构">系统架构</a> •
  <a href="#-核心特性">核心特性</a> •
  <a href="#-云端-24-小时部署推荐">云端部署</a> •
  <a href="#-本机零服务器部署">本机部署</a> •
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
      <td>自动加载个人简历素材、规范与风格范例</td>
    </tr>
    <tr>
      <td align="center"><b>多轮微调</b></td>
      <td>换手机没法继续改，容易和旧岗位串上下文</td>
      <td>手机直接打字或长按引用历史消息续接上下文改稿</td>
    </tr>
    <tr>
      <td align="center"><b>投递归档</b></td>
      <td>手动复制进 Excel，容易漏记、缺图或重复建行</td>
      <td>自动写入飞书多维表格 + 附原图 + 同岗位查重防覆盖</td>
    </tr>
    <tr>
      <td align="center"><b>状态跟踪</b></td>
      <td>电脑打开表格逐行翻找修改</td>
      <td>飞书直接回复「已投简历 / 约面了」自动更新状态</td>
    </tr>
  </tbody>
</table>

---

## 🔀 双运行模式对比

本项目提供两套独立实现，**既可单选其一，也可各自绑定一个飞书机器人共存，共用同一张飞书多维表格**（均有查重与已推进状态防覆盖保护）：

| 维度 | 模式一：云端 24h 常驻（`cloud/`，推荐） | 模式二：本机零服务器（`bot_service.py`） |
| --- | --- | --- |
| **依赖环境** | 纯 Python（零 Node.js、零外部 CLI） | Python + Node.js + `lark-cli` + `agy CLI` |
| **飞书接入** | 官方 Python SDK `lark-oapi` WebSocket 长连接 | `lark-cli event consume` WebSocket 长连接 |
| **推理引擎** | Google 官方 `google-genai`（v1beta，支持 503 自动降级与指令热切模型） | 本机无头调用 `agy -p --output-format json`（复用 Antigravity 订阅配额） |
| **多维表格授权** | 全程应用身份 `tenant_access_token`（表格添加「文档应用」协作者，**永不过期**） | 支持 `user`（OAuth）或 `bot`（文档应用协作者） |
| **状态持久化** | SQLite（WAL 模式：`bot.db`），含 JD 摘要与多轮历史 | `sessions.json` + `processed_ids.json` |
| **托管方式** | Linux `systemd` 开机自启、崩溃 5 秒自动拉起 | Windows 注册表 / 启动项无黑窗自启 |
| **适用场景** | 出门在外、电脑关机时随时手机秒发秒回 | 电脑常开、想直接复用已有 Antigravity 订阅额度 |

---

## 🏗 系统架构

<p align="center">
  <img src="assets/architecture.svg" alt="Feishu Job Agent 双模式系统架构图" width="100%" />
</p>

---

## ✨ 核心特性

- **零公网域名与 Webhook**：云端版与本机版均走飞书 WebSocket 主动长连接，云服务器无需域名、HTTPS 证书或 ICP 备案，防火墙只需保留 SSH 端口。
- **超高长图防失真预处理**：自动检测手机长图高度，超过 `2400px` 时按 `160px` 重叠窗口切片供视觉模型依次读取；推理完毕自动清理临时切片，归档时保留完整原图上传。
- **控制面与推理面解耦**：外层 Python 确定性代码负责去重、切图、飞书回复与多维表格读写；内层模型专注看图推理并输出约定 JSON Schema，避免不可控副作用。
- **有状态多轮交互与意图分流**：持久化维护 `飞书消息 ID（含引用 reply_to / root_id） ↔ 会话 ID ↔ 多维表格 record_id` 三方映射，支持长按引用任意历史消息回溯对应岗位，并基于 `action` 字段精确分流：

| 意图 `action` | 典型用户输入 | 系统执行动作 | 是否修改多维表格 |
| --- | --- | --- | :---: |
| `update_greeting` | “第一段改自然一点” / “缩到 200 字” / “改成编号详版” | 回传新版纯正文 + 同步更新原记录 | ✅ 更新招呼语 |
| `update_status` | “已投简历” / “已打招呼” / “约面了” / “已挂” | 校验合法状态并原地更新「投递状态」 | ✅ 更新状态 |
| `set_note` | “下个岗位帮我写编号详版” / “下个岗位强调 C++” | 暂存为下一张截图的前置要求 | ❌ |
| `clear_note` | “取消下个岗位的备注” / “清空备注” | 清空暂存的前置要求 | ❌ |
| `chat_only` | “这岗位我匹配吗？” / “该投哪份简历？” / “面试怎么准备？” | 基于岗位 JD 摘要与素材自然回复 | ❌ |

- **幂等防重与已推进保护**：`message_id` 持久化去重；上线前离线积压消息自动拦截防误触；写表前按「公司 + 岗位」查重，原记录「投递状态」已不是 `待打招呼` 时保留原稿不覆盖；优先回传招呼语正文再写表格，实现故障隔离。
- **云端高可用增强**：云端版支持飞书内发 `模型 gemini-3.5-flash` 实时切换模型，内置 503/429 自动降级备用模型，以及上下线主动推送与健康自检。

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
- **问评估**：「这个岗位我的短板在哪？面试重点准备什么？」 → 结合 JD 与个人素材直接分析，不改动表格。
- **改状态**：「已投简历」 / 「约一面了」 → 自动更新多维表格对应记录的「投递状态」列。
- **留备注**：「下个岗位帮我写编号详版，且说明可实习 3 个月」 → 记住要求，发下一张图时自动生效。
- **切模型（云端版）**：发 `模型 gemini-3.5-flash` 或 `模型 gemini-4-hydrogen` → 热切换并实时自检。
- **查状态**：发 `ping` / `状态` / `表格` → 返回在线状态、当前模型与飞书多维表格直达链接。

---

## ☁️ 云端 24 小时部署（推荐）

适用于任意 **Ubuntu / Debian Linux 服务器**（如阿里云/腾讯云海外轻量应用服务器、AWS Lightsail 等；若调用 Google Gemini API，机房请选择**美国、新加坡或日本东京**，避开受限地区）。

### Step 1：准备服务器与代码

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip git
git clone https://github.com/Thomas666wade/feishu-job-agent.git
cd feishu-job-agent
```

准备个人素材文件（已被 `.gitignore` 忽略，不会被提交）：
```bash
cp prompts/profile.example.md prompts/profile.md
cp prompts/rules.example.md prompts/rules.md
cp prompts/examples.example.md prompts/examples.md
# 按需编辑 prompts/profile.md、rules.md、examples.md
```

### Step 2：创建飞书自建应用与多维表格授权

1. 打开 [飞书开放平台](https://open.feishu.cn/app) 创建企业自建应用，开启 **「机器人」** 能力，记录 **App ID** 与 **App Secret**。
2. 在 **「权限管理 → 应用身份权限」** 中开通：
   - `im:message`、`im:message.p2p_msg:readonly`、`im:resource`
   - 如需同步多维表格与上传原图，额外开通：`bitable:app`、`drive:drive`
3. 在 **「版本管理与发布」** 发布第一个版本。
4. 如需归档多维表格：按 [bitable_fields.json](bitable_fields.json) 建好 12 字段表后，点击多维表格右上角 **`···`（更多）→「添加文档应用」**，将你的机器人添加为 **可编辑** 协作者。

### Step 3：配置 `.env` 并一键启动 `systemd`

```bash
cd cloud
cp .env.example .env
nano .env
```

必填项：
- `FEISHU_APP_ID` / `FEISHU_APP_SECRET`：飞书应用凭据
- `GEMINI_API_KEY`：在 [Google AI Studio](https://aistudio.google.com/) 创建的 API Key（免费层即可跑通）
- `FEISHU_BASE_TOKEN` / `FEISHU_TABLE_ID` / `FEISHU_BASE_URL`（可选，留空或保持 `YOUR_` 开头则自动跳过写表）

执行一键安装与托管脚本：
```bash
bash setup_server.sh
```

看到 `Active: active (running)` 后，回到飞书开放平台 **「事件与回调」**：
1. 订阅方式选择 **「使用长连接接收事件」** 并保存；
2. 添加事件 **`im.message.receive_v1`**；
3. 前往 **「版本管理与发布」** 发布新版本即可在飞书搜索机器人发 `ping` 使用。

常用运维命令：
```bash
sudo journalctl -u feishu-job-bot -f      # 查看实时日志
sudo systemctl restart feishu-job-bot     # 修改 .env 或素材后重启
```

---

## 💻 本机零服务器部署

如果你不想租云服务器，且本机已登录 [Antigravity CLI (`agy`)](https://antigravity.google/docs/cli/reference.md)，可直接在本机运行 `bot_service.py`。

### Step 1：准备环境

确保本机已安装 Python 3.10+、Node.js、[`lark-cli`](https://github.com/larksuite/cli) 与 `agy` CLI（首次需在独立终端跑一次 `agy usage` 完成离线 OAuth 授权）：

```bash
git clone https://github.com/Thomas666wade/feishu-job-agent.git
cd feishu-job-agent
pip install -r requirements.txt
```

### Step 2：初始化飞书机器人与一键建表

```bash
# 1. 创建独立命名 profile（使用 --name 追加，不覆盖本机已有配置）
lark-cli config init --new --name job-greeting --brand feishu

# 2. 授权飞书多维表格（base）与云空间上传附件（drive）权限
lark-cli auth login --profile job-greeting --domain base --domain drive

# 3. 一键创建 12 字段飞书多维表格
lark-cli base +base-create \
  --profile job-greeting \
  --as user \
  --name "实习打招呼归档" \
  --table-name "打招呼归档" \
  --fields @bitable_fields.json
```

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

### Step 3：配置素材并启动

```bash
cp config.example.json config.json
cp prompts/profile.example.md prompts/profile.md
cp prompts/rules.example.md prompts/rules.md
cp prompts/examples.example.md prompts/examples.md
python bot_service.py
```

#### Windows 无黑窗开机自启（可选）

```powershell
Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" `
  -Name "FeishuJobAgent" `
  -Value '"D:\你的Python路径\pythonw.exe" "D:\你的仓库路径\bot_service.py"'
```

> [!NOTE]
> Windows 11 会对注册表自启项做错峰延迟，重启进桌面后约需 **2–3 分钟** 自动上线。

---

## 🛠 工程设计与踩坑记录

1. **云端版彻底去 CLI 化与权限模型**：
   - 使用官方 `lark-oapi` 替代 `lark-cli` 子进程，彻底移除 Node.js 依赖；通过应用身份 `tenant_access_token` 配合多维表格「文档应用」协作者授权，消除用户 OAuth Token 过期问题。
2. **Gemini API 接口版本与高负载兜底**：
   - 显式指定 `google-genai` 使用 `v1beta` 端点避免新模型 404；内置 `503 UNAVAILABLE` / `429` 自动降级备用模型机制，并支持在飞书内发 `模型 xxx` 热切换。
3. **绕过 Windows `.cmd` 批处理导致换行截断（本机版）**：
   - 在 Windows 下直接通过 `subprocess` 拉起 `node + @larksuite/cli/scripts/run.js`，绕开 `cmd.exe` 对多段文本 `\n\n` 的截断。
4. **双端共用表格防冲突**：
   - 严禁两个服务共用同一个飞书 App ID（WebSocket 集群模式会随机分流消息）；推荐为云端与本机分别建独立机器人，共用同一张多维表格，借助「公司+岗位」查重与非 `待打招呼` 状态防覆盖保障数据一致。

---

## ❓ 常见问题

- **Q：云端部署在多维表格里加协作者搜不到机器人？**
  - 不能点右上角蓝色「分享 → 邀请协作者」（那里只能加人/群）。请点表格最右上角 **`···`（更多）→「添加文档应用」** 搜索已发布的应用名，并授予「可编辑」权限。
- **Q：云端调 Gemini API 报 `User location is not supported`？**
  - Google Gemini API 屏蔽部分地区 IP（包括中国大陆与中国香港）。请将服务器地域选在 **美国（如硅谷）、新加坡或日本（东京）**。
- **Q：本机版重启没开 Antigravity 客户端时报 `Authentication required`？**
  - 在系统独立 PowerShell / 终端（不要在 IDE 内置终端）运行一次 `agy usage` 完成浏览器 OAuth 授权缓存即可长期脱机运行。
- **Q：如何避免把个人简历和真实密钥误推到 GitHub？**
  - `.gitignore` 已默认忽略 `config.json`、`cloud/.env`、`cloud/data/`、`prompts/*.md`（仅保留 `*.example.md`）、`inbox/`、`*.db` 与 `bot.log`。

---

## 📂 目录结构

```text
feishu-job-agent/
├── assets/
│   └── architecture.svg         # 双模式系统架构矢量图
├── cloud/                       # ☁️ 云端 24h 纯 Python 常驻版（推荐）
│   ├── bot_cloud.py             # lark-oapi 长连接监听、长图切片与主流程编排
│   ├── feishu_client.py         # 飞书官方 SDK 封装（消息、图片下载、多维表格与附件）
│   ├── gemini_client.py         # google-genai 多模态识图、多轮对话与自动降级
│   ├── storage.py               # SQLite (WAL) 去重、会话上下文与消息映射持久化
│   ├── requirements.txt         # 云端版 Python 依赖
│   ├── .env.example             # 环境变量配置模板
│   ├── feishu-job-bot.service   # Linux systemd 常驻服务模板
│   └── setup_server.sh          # Ubuntu / Debian 一键部署脚本
├── bot_service.py               # 💻 本机零服务器常驻版（lark-cli + agy CLI）
├── bitable_fields.json          # 飞书多维表格 12 字段一键建表 Schema
├── config.example.json          # 本机版配置文件模板
├── requirements.txt             # 本机版 Python 依赖（Pillow）
├── prompts/
│   ├── profile.example.md       # 候选人简历素材与事实边界模板（云端/本机共用）
│   ├── rules.example.md         # 打招呼语写作规范模板
│   └── examples.example.md      # 风格范例模板
├── .gitignore                   # 忽略个人配置、密钥、隐私素材、数据库与日志
├── CHANGELOG.md                 # 版本变更日志
├── LICENSE                      # MIT License
└── README.md
```

---

## 📄 License

本项目基于 [MIT License](LICENSE) 开源。
