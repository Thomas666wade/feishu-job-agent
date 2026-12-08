#!/usr/bin/env python3
"""
Feishu Job Agent — 基于飞书长连接与无头 CLI Agent 的多模态求职助手。

核心能力：
  1. 手机飞书发招聘职位长图 -> 自动下载、超高长图按重叠窗口切片 -> 无头调用 agy CLI 生成打招呼语
  2. 单独回传纯招呼语正文（便于手机长按一键复制），并自动写入飞书多维表格与上传原始截图附件
  3. 按「公司 + 岗位」自动查重并原地覆盖更新（保留用户手动维护的投递状态）
  4. 所有纯文本消息及引用回复（reply_to）通过 agy --resume 续接对应岗位上下文，
     基于结构化 action 分流实现多轮改稿同步写表、一句话更新投递状态、显式留备注与岗位评估问答
"""

import atexit
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 兼容非 conda 激活环境下 pythonw.exe 直接开机自启时的 DLL 搜索路径
_py_dir = Path(sys.executable).resolve().parent
for _sub in ("", "Library\\bin", "DLLs", "Scripts"):
    _cand = _py_dir / _sub if _sub else _py_dir
    if _cand.exists():
        os.environ["PATH"] = str(_cand) + os.pathsep + os.environ.get("PATH", "")

try:
    from PIL import Image
except Exception:
    (Path(__file__).resolve().parent / "bot.log").open("a", encoding="utf-8").write(
        f"{datetime.now()} [ERROR] 启动导入 PIL 失败:\n{traceback.format_exc()}\n"
    )
    raise

REPO_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = REPO_ROOT / "config.json"
PROCESSED_PATH = REPO_ROOT / "processed_ids.json"
SESSIONS_PATH = REPO_ROOT / "sessions.json"
INBOX_DIR = REPO_ROOT / "inbox"
LOG_PATH = REPO_ROOT / "bot.log"

VALID_STATUSES = [
    "待打招呼",
    "已打招呼",
    "已投简历",
    "约面",
    "面试中",
    "Offer",
    "已挂/放弃",
]

_log_handlers: List[logging.Handler] = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
if sys.stdout is not None:
    _log_handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger("feishu-job-agent")


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            "未找到 config.json，请先复制 config.example.json 为 config.json 并填写飞书配置。"
        )
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def is_bitable_enabled(cfg: Dict[str, Any]) -> bool:
    bt = str(cfg.get("base_token") or "").strip()
    tid = str(cfg.get("table_id") or "").strip()
    return bool(bt and tid and not bt.startswith("YOUR_") and not tid.startswith("YOUR_"))


def resolve_path(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else (REPO_ROOT / p).resolve()


def find_agy_bin(cfg: Dict[str, Any]) -> str:
    configured = str(cfg.get("agy_bin") or "").strip()
    if configured:
        return configured
    found = shutil.which("agy")
    if found:
        return found
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
        if local_app.exists():
            return str(local_app)
    return "agy"


def find_lark_cli() -> List[str]:
    """Windows 下优先直接调用 node + run.js，绕开 .cmd 批处理对换行符和特殊字符的截断。"""
    if os.name == "nt":
        npm_dir = Path(os.environ.get("APPDATA", "")) / "npm"
        run_js = npm_dir / "node_modules" / "@larksuite" / "cli" / "scripts" / "run.js"
        node_bin = shutil.which("node") or (
            str(npm_dir / "node.exe") if (npm_dir / "node.exe").exists() else ""
        )
        if node_bin and run_js.exists():
            return [node_bin, str(run_js)]
        for name in ("lark-cli.exe", "lark-cli.cmd", "lark-cli"):
            found = shutil.which(name)
            if found:
                return [found]
        fallback = npm_dir / "lark-cli.cmd"
        if fallback.exists():
            return [str(fallback)]
    else:
        found = shutil.which("lark-cli")
        if found:
            return [found]
    return ["lark-cli"]


class DedupStore:
    def __init__(self, path: Path, max_keep: int = 500):
        self.path = path
        self.max_keep = max_keep
        self._lock = threading.Lock()
        self._ids: List[str] = []
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._ids = [str(x) for x in data]
            except Exception:
                self._ids = []

    def seen(self, mid: str) -> bool:
        with self._lock:
            return mid in self._ids

    def mark(self, mid: str) -> None:
        with self._lock:
            if mid not in self._ids:
                self._ids.append(mid)
                if len(self._ids) > self.max_keep:
                    self._ids = self._ids[-self.max_keep :]
                self.path.write_text(
                    json.dumps(self._ids, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )


class SessionStore:
    """持久化飞书消息 ID <-> agy conversation_id <-> 多维表格 record_id 的映射。"""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.data: Dict[str, Any] = {
            "sessions": {},
            "msg_map": {},
            "chat_latest": {},
        }
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data["sessions"] = loaded.get("sessions", {})
                    self.data["msg_map"] = loaded.get("msg_map", {})
                    self.data["chat_latest"] = loaded.get("chat_latest", {})
            except Exception:
                pass

    def _save_locked(self) -> None:
        if len(self.data["msg_map"]) > 1000:
            keys = list(self.data["msg_map"].keys())[-800:]
            self.data["msg_map"] = {k: self.data["msg_map"][k] for k in keys}
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def upsert_session(
        self,
        conv_id: str,
        chat_id: str,
        msg_ids: List[str],
        record_id: Optional[str] = None,
        company: Optional[str] = None,
        role: Optional[str] = None,
        last_greeting: Optional[str] = None,
    ) -> None:
        if not conv_id:
            return
        with self._lock:
            sess = self.data["sessions"].get(conv_id, {"conversation_id": conv_id})
            if record_id is not None:
                sess["record_id"] = record_id
            if company is not None:
                sess["company"] = company
            if role is not None:
                sess["role"] = role
            if last_greeting is not None:
                sess["last_greeting"] = last_greeting
            sess["updated_at"] = time.time()
            self.data["sessions"][conv_id] = sess
            if chat_id:
                self.data["chat_latest"][chat_id] = conv_id
            for mid in msg_ids:
                if mid:
                    self.data["msg_map"][mid] = conv_id
            self._save_locked()

    def bind_messages(self, conv_id: str, msg_ids: List[str]) -> None:
        if not conv_id:
            return
        with self._lock:
            for mid in msg_ids:
                if mid:
                    self.data["msg_map"][mid] = conv_id
            self._save_locked()

    def resolve_session(
        self, chat_id: str, reply_to: str = "", root_id: str = ""
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            for ref in (reply_to, root_id):
                if ref and ref in self.data["msg_map"]:
                    cid = self.data["msg_map"][ref]
                    if cid in self.data["sessions"]:
                        return dict(self.data["sessions"][cid])
            latest_cid = self.data["chat_latest"].get(chat_id, "")
            if latest_cid and latest_cid in self.data["sessions"]:
                return dict(self.data["sessions"][latest_cid])
            return None


def parse_event_create_time(event: Dict[str, Any]) -> Optional[float]:
    """解析飞书事件的 create_time（毫秒时间戳字符串），返回秒级 Unix 时间戳。"""
    raw = event.get("create_time")
    if raw is None or raw == "":
        return None
    try:
        val = float(str(raw).strip())
        if val > 1e11:
            val /= 1000.0
        return val
    except Exception:
        return None


def diagnose_error(err: Exception) -> str:
    """将底层异常归类为飞书可读的明确故障提示，避免输出原始 OAuth 链接或堆栈。"""
    text = str(err or "")
    low = text.lower()
    if "authentication required" in low or "authentication timed out" in low or "authentication failed" in low:
        return "agy CLI 登录态已失效，未执行生成与写表。请在电脑独立终端运行 `agy usage` 完成一次授权后重试。"
    if "no such host" in low or "connection refused" in low or "network" in low or "dns" in low or "eof" in low:
        return "本机网络或代理异常，无法连接飞书/模型服务，未执行后续操作。请检查电脑网络与代理状态。"
    if "timed out" in low or isinstance(err, subprocess.TimeoutExpired):
        return "本机 CLI 响应超时，未执行后续写表操作。请稍后重试或检查电脑网络/代理。"
    if "missing_scope" in low or "permission" in low or "forbidden" in low:
        return "飞书权限不足或授权已过期，请在电脑重新运行 `lark-cli auth login --profile <profile> --domain base --domain drive`。"
    if "filenotfounderror" in low or "winerror 2" in low or "未找到 agy" in text:
        return "未找到本机 CLI 可执行文件，未执行操作。请检查 `config.json` 中的 `agy_bin` 与 `lark-cli` 安装状态。"
    short = text.splitlines()[0][:180] if text else type(err).__name__
    return f"本机服务处理异常，未写入表格：{short}"


def check_agy_health(cfg: Dict[str, Any], live_probe: bool = False) -> Tuple[bool, str]:
    """检查 agy CLI 是否存在；live_probe=True 时额外调用 agy usage 验证登录态与网络。"""
    agy_bin = find_agy_bin(cfg)
    if not agy_bin or (not Path(agy_bin).exists() and not shutil.which(agy_bin)):
        return False, "未找到 agy CLI 可执行文件，请检查 config.json 中的 agy_bin 配置或 PATH。"
    if not live_probe:
        return True, "ok"
    try:
        res = run_cmd([agy_bin, "usage"], cwd=REPO_ROOT, timeout=15)
        out = (res.stdout + "\n" + res.stderr).strip()
        if res.returncode == 0 and ("limit" in out.lower() or "quota" in out.lower()):
            return True, "正常"
        return False, diagnose_error(RuntimeError(out or f"退出码 {res.returncode}"))
    except Exception as e:
        return False, diagnose_error(e)


def run_cmd(
    args: List[str],
    cwd: Path,
    timeout: int = 120,
    env_extra: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    if env_extra:
        env.update(env_extra)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=creationflags,
    )


def extract_images_and_text(event: Dict[str, Any]) -> Tuple[List[str], str]:
    raw_content = str(event.get("content") or "")
    image_keys: List[str] = []
    extra_text = ""

    try:
        obj = json.loads(raw_content)
        if isinstance(obj, dict):
            if obj.get("image_key"):
                image_keys.append(str(obj["image_key"]))
            if obj.get("text"):
                extra_text = str(obj["text"]).strip()
    except Exception:
        pass

    for key in re.findall(r"img_[A-Za-z0-9_-]+", raw_content):
        if key not in image_keys:
            image_keys.append(key)

    if not extra_text and raw_content:
        cleaned = re.sub(r"<[^>]+>", " ", raw_content)
        cleaned = re.sub(
            r"\[(?:Image|File|Audio|Video|Media)\s*:[^\]]*\]",
            " ",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"img_[A-Za-z0-9_-]+", " ", cleaned)
        cleaned = re.sub(r'\{[^}]*"image_key"[^}]*\}', " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned and not cleaned.startswith("{"):
            extra_text = cleaned

    return image_keys, extra_text


def slice_long_image(
    img_path: Path, max_height: int = 2400, overlap: int = 160
) -> List[Path]:
    with Image.open(img_path) as im:
        w, h = im.size
        if h <= max_height:
            return [img_path]

        parts: List[Path] = []
        top = 0
        idx = 1
        while top < h:
            bottom = min(h, top + max_height)
            crop = im.crop((0, top, w, bottom))
            part_path = img_path.with_name(f"{img_path.stem}_part{idx}.png")
            crop.save(part_path, format="PNG")
            parts.append(part_path)
            if bottom >= h:
                break
            top = bottom - overlap
            idx += 1
        log.info("长图已切分：%s (%dx%d) -> %d 张切片", img_path.name, w, h, len(parts))
        return parts


def parse_json_from_text(text: str) -> Dict[str, Any]:
    text = text.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text)
    if m:
        return json.loads(m.group(1))

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(text[start : end + 1])

    raise ValueError(f"无法从模型输出解析 JSON：{text[:300]}")


def load_prompt_file(cfg: Dict[str, Any], key: str, default_rel: str) -> str:
    p = resolve_path(str(cfg.get(key) or default_rel))
    if not p.exists():
        raise FileNotFoundError(
            f"未找到提示词/素材文件：{p}（请从 prompts/*.example.md 复制并填写个人内容）"
        )
    return p.read_text(encoding="utf-8")


def run_agy_raw(
    cfg: Dict[str, Any],
    prompt: str,
    resume_conv_id: str = "",
) -> Tuple[str, str]:
    agy_bin = find_agy_bin(cfg)
    agy_model = str(cfg.get("agy_model") or "").strip()
    timeout = int(cfg.get("agy_timeout_seconds", 240))

    cmd = [agy_bin, "-p", prompt, "--output-format", "json"]
    if agy_model:
        cmd.extend(["--model", agy_model])
    if resume_conv_id:
        cmd.extend(["--resume", resume_conv_id])

    log.info(
        "调用 agy CLI（model=%s, resume=%s）...",
        agy_model or "default",
        resume_conv_id or "new",
    )
    res = run_cmd(cmd, cwd=REPO_ROOT, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(
            f"agy 退出码 {res.returncode}: {res.stderr.strip() or res.stdout.strip()}"
        )

    raw_out = res.stdout.strip()
    conv_id = resume_conv_id
    model_text = raw_out
    try:
        outer = json.loads(raw_out)
        if isinstance(outer, dict):
            if outer.get("conversation_id"):
                conv_id = str(outer["conversation_id"])
            for key in ("response", "result", "text", "output", "content"):
                val = outer.get(key)
                if isinstance(val, str) and val.strip():
                    model_text = val
                    break
    except Exception:
        pass
    return conv_id, model_text


def call_agy_for_image(
    cfg: Dict[str, Any],
    image_paths: List[Path],
    user_note: str,
) -> Tuple[str, Dict[str, Any]]:
    rules_text = load_prompt_file(cfg, "rules_path", "prompts/rules.md")
    profile_text = load_prompt_file(cfg, "profile_path", "prompts/profile.md")
    examples_text = load_prompt_file(cfg, "examples_path", "prompts/examples.md")

    img_list_str = "\n".join(f"- {p.as_posix()}" for p in image_paths)
    note_section = f"\n用户附带补充要求：{user_note}\n" if user_note else ""

    prompt = f"""你是求职打招呼助手，请严格按下方规范与候选人素材，为候选人生成可直接发送给招聘者的打招呼语。

【写作规范】
{rules_text}

【候选人素材与事实边界】
{profile_text}

【风格与长度范例】
{examples_text}

【本次任务】
1. 读取下方职位截图文件（如为多张切片，请按顺序全部读完并拼接理解完整 JD）：
{img_list_str}
{note_section}
2. 撰写可直接发送的打招呼语，段落之间用 \\n\\n 空行分隔，严格遵守事实红线，不虚构未确认的出勤承诺与经历。
3. **禁止调用任何脚本或命令行工具**（所有飞书回复与多维表格写入由外层服务统一完成）。
4. 最终只输出一个合法的 JSON 对象，不要附加任何解释文字，字段如下：
{{
  "company": "公司名称（截图可见，未知则填未知公司）",
  "role": "岗位名称",
  "city": "工作城市/区域（未知可空）",
  "salary": "薪资范围（未知可空）",
  "attendance": "出勤天数/实习时长要求（未知可空）",
  "recruiter": "招聘者称呼/职位（未知可空）",
  "greeting": "可直接复制发送给招聘者的最终版打招呼语正文（纯文本，不要加引号或前缀）",
  "note": "一句话补充提醒（如到岗时间风险、建议附哪份简历，无则空字符串）"
}}
"""
    conv_id, model_text = run_agy_raw(cfg, prompt, resume_conv_id="")
    return conv_id, parse_json_from_text(model_text)


def call_agy_for_chat(
    cfg: Dict[str, Any],
    user_text: str,
    sess: Optional[Dict[str, Any]],
) -> Tuple[str, Dict[str, Any]]:
    resume_id = sess.get("conversation_id", "") if sess else ""
    status_list = "、".join(VALID_STATUSES)
    profile_rel = str(cfg.get("profile_path") or "prompts/profile.md")

    if resume_id:
        ctx_hint = (
            f"当前延续的岗位上下文：{sess.get('company', '')}｜{sess.get('role', '')}。"
            if sess and (sess.get("company") or sess.get("role"))
            else "当前延续先前的对话上下文。"
        )
    else:
        ctx_hint = (
            f"当前没有正在讨论的岗位截图。你是候选人的飞书求职智能体，基于本地素材（{profile_rel}）"
            "协助撰写打招呼语、评估岗位匹配度、管理投递状态和回答求职问题。"
        )

    prompt = f"""{ctx_hint}

用户刚才在飞书发来消息：
「{user_text}」

请判断用户意图并严格遵守以下规则：
1. **禁止调用任何脚本或命令行工具**（所有飞书回复与多维表格更新由外层服务完成）。
2. 如需核对候选人项目素材，可读取 `{profile_rel}`。
3. 严格输出一个合法的 JSON 对象，不要附加额外解释文字，字段如下：
{{
  "action": "update_greeting | update_status | set_note | clear_note | chat_only",
  "greeting": "当 action=update_greeting 时必填：修改后的完整打招呼语正文（保留 \\n\\n 段落分隔，严格遵守事实红线）；否则为空字符串",
  "status": "当 action=update_status 时必填，且必须严格为以下之一：{status_list}；否则为空字符串",
  "next_note": "当 action=set_note 时必填：用户明确指定给下一个新岗位的备注内容；否则为空字符串",
  "reply": "给用户的简洁中文回复（当 action=update_greeting 时可简短说明改了哪里或留空；当 action=chat_only 时这里放完整回答）"
}}

意图判定准则：
- 用户要求修改、润色、缩短、加长、调整口吻/重点、重写刚才或引用岗位的招呼语 -> `update_greeting`。
- 用户明确表示已投递、已打招呼、约面、面试中、拿 Offer、已挂/放弃等 -> `update_status`。
- 用户明确主动说“下个岗位要xxx / 备注xxx / 下一张图按xxx写” -> `set_note`。
- 用户明确说取消/清空下个岗位的备注 -> `clear_note`。
- 其余所有情况（问你是谁、问岗位匹配度/短板、问投哪份简历、面试准备建议、日常问答等）-> `chat_only`。
"""
    conv_id, model_text = run_agy_raw(cfg, prompt, resume_conv_id=resume_id)
    try:
        parsed = parse_json_from_text(model_text)
        if not parsed.get("action"):
            parsed["action"] = "chat_only"
            parsed["reply"] = model_text.strip()
        return conv_id, parsed
    except Exception:
        return conv_id, {"action": "chat_only", "reply": model_text.strip()}


def reply_message(
    lark_cli: List[str], cfg: Dict[str, Any], message_id: str, text: str
) -> str:
    res = run_cmd(
        lark_cli
        + [
            "im",
            "+messages-reply",
            "--profile",
            cfg["profile"],
            "--as",
            "bot",
            "--message-id",
            message_id,
            "--text",
            text,
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        timeout=30,
    )
    if res.returncode != 0:
        log.error("回复消息失败 (%s): %s %s", message_id, res.stdout, res.stderr)
        return ""
    m = re.search(r"\bom_[A-Za-z0-9_-]+\b", res.stdout)
    return m.group(0) if m else ""


def send_chat_message(
    lark_cli: List[str],
    cfg: Dict[str, Any],
    chat_id: str,
    text: str,
    timeout: int = 15,
) -> str:
    """主动向指定会话发送文本消息（用于上线/下线通知）。"""
    if not chat_id:
        return ""
    try:
        res = run_cmd(
            lark_cli
            + [
                "im",
                "+messages-send",
                "--profile",
                cfg["profile"],
                "--as",
                "bot",
                "--chat-id",
                chat_id,
                "--text",
                text,
                "--format",
                "json",
            ],
            cwd=REPO_ROOT,
            timeout=timeout,
        )
        if res.returncode != 0:
            log.error("主动发消息失败 (%s): %s %s", chat_id, res.stdout, res.stderr)
            return ""
        m = re.search(r"\bom_[A-Za-z0-9_-]+\b", res.stdout)
        return m.group(0) if m else ""
    except Exception as e:
        log.error("主动发消息异常 (%s): %s", chat_id, e)
        return ""


def download_image(
    lark_cli: List[str],
    cfg: Dict[str, Any],
    message_id: str,
    file_key: str,
    idx: int,
) -> Path:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    rel_out = f"./inbox/{message_id}_{idx}"
    res = run_cmd(
        lark_cli
        + [
            "im",
            "+messages-resources-download",
            "--profile",
            cfg["profile"],
            "--as",
            "bot",
            "--message-id",
            message_id,
            "--file-key",
            file_key,
            "--type",
            "image",
            "--output",
            rel_out,
        ],
        cwd=REPO_ROOT,
        timeout=60,
    )
    if res.returncode != 0:
        raise RuntimeError(f"下载图片失败: {res.stdout} {res.stderr}")

    try:
        data = json.loads(res.stdout)
        for container in (data, data.get("data") if isinstance(data, dict) else None):
            if isinstance(container, dict):
                for k in ("file_path", "path", "output"):
                    if container.get(k):
                        p = Path(container[k])
                        if not p.is_absolute():
                            p = REPO_ROOT / p
                        if p.exists():
                            return p
    except Exception:
        pass

    matches = sorted(INBOX_DIR.glob(f"{message_id}_{idx}*"))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"未找到已下载的图片文件: {rel_out}")


def _norm_key(s: Any) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def find_existing_record(
    lark_cli: List[str],
    cfg: Dict[str, Any],
    company: str,
    role: str,
) -> Tuple[str, str]:
    if not company or not role or company == "未知公司" or role == "未知岗位":
        return "", ""
    res = run_cmd(
        lark_cli
        + [
            "base",
            "+record-list",
            "--profile",
            cfg["profile"],
            "--as",
            cfg.get("bitable_as", "user"),
            "--base-token",
            cfg["base_token"],
            "--table-id",
            cfg["table_id"],
            "--format",
            "json",
            "--limit",
            "200",
        ],
        cwd=REPO_ROOT,
        timeout=30,
    )
    if res.returncode != 0:
        log.warning("查重读取多维表格失败（将走新建）: %s", res.stderr.strip())
        return "", ""
    try:
        body = json.loads(res.stdout).get("data", {})
        fields = body.get("fields", [])
        rows = body.get("data", [])
        rids = body.get("record_id_list", [])
        if "公司" not in fields or "岗位" not in fields:
            return "", ""
        idx_c = fields.index("公司")
        idx_r = fields.index("岗位")
        idx_s = fields.index("投递状态") if "投递状态" in fields else -1
        target = (_norm_key(company), _norm_key(role))
        for rid, row in zip(rids, rows):
            if idx_c < len(row) and idx_r < len(row):
                if (_norm_key(row[idx_c]), _norm_key(row[idx_r])) == target:
                    status = str(row[idx_s] or "").strip() if (idx_s >= 0 and idx_s < len(row)) else ""
                    return str(rid), status
    except Exception as e:
        log.warning("查重解析失败（将走新建）: %s", e)
    return "", ""


def patch_bitable_record(
    lark_cli: List[str],
    cfg: Dict[str, Any],
    record_id: str,
    fields_patch: Dict[str, Any],
) -> None:
    tmp_file = REPO_ROOT / f"_tmp_patch_{int(time.time() * 1000)}.json"
    try:
        tmp_file.write_text(json.dumps(fields_patch, ensure_ascii=False), encoding="utf-8")
        res = run_cmd(
            lark_cli
            + [
                "base",
                "+record-upsert",
                "--profile",
                cfg["profile"],
                "--as",
                cfg.get("bitable_as", "user"),
                "--base-token",
                cfg["base_token"],
                "--table-id",
                cfg["table_id"],
                "--record-id",
                record_id,
                "--json",
                f"@{tmp_file.name}",
            ],
            cwd=REPO_ROOT,
            timeout=60,
        )
    finally:
        tmp_file.unlink(missing_ok=True)
    if res.returncode != 0:
        raise RuntimeError(f"更新多维表格失败: {res.stdout} {res.stderr}")


def archive_to_bitable(
    lark_cli: List[str],
    cfg: Dict[str, Any],
    info: Dict[str, Any],
    orig_images: List[Path],
) -> Tuple[str, str, str]:
    """写入或更新飞书多维表格，返回 (record_id, mode, existing_status)。mode 为 created / updated / protected。"""
    today = datetime.now().strftime("%Y-%m-%d")
    company = str(info.get("company") or "未知公司")
    role = str(info.get("role") or "未知岗位")
    existing_id, existing_status = find_existing_record(lark_cli, cfg, company, role)
    if existing_id and existing_status and existing_status != "待打招呼":
        log.info(
            "多维表格原记录已推进（record_id=%s, 状态=%s），跳过自动覆盖",
            existing_id,
            existing_status,
        )
        return existing_id, "protected", existing_status

    payload: Dict[str, Any] = {
        "岗位": role,
        "公司": company,
        "日期": today,
        "城市": str(info.get("city") or ""),
        "薪资": str(info.get("salary") or ""),
        "出勤要求": str(info.get("attendance") or ""),
        "招聘者": str(info.get("recruiter") or ""),
        "最终版打招呼语": str(info.get("greeting") or ""),
        "来源": "飞书机器人",
        "备注": str(info.get("note") or ""),
    }
    if not existing_id:
        payload["投递状态"] = "待打招呼"

    tmp_file = REPO_ROOT / f"_tmp_record_{int(time.time() * 1000)}.json"
    try:
        tmp_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        upsert_cmd = lark_cli + [
            "base",
            "+record-upsert",
            "--profile",
            cfg["profile"],
            "--as",
            cfg.get("bitable_as", "user"),
            "--base-token",
            cfg["base_token"],
            "--table-id",
            cfg["table_id"],
            "--json",
            f"@{tmp_file.name}",
        ]
        if existing_id:
            upsert_cmd.extend(["--record-id", existing_id])
        res = run_cmd(upsert_cmd, cwd=REPO_ROOT, timeout=60)
    finally:
        tmp_file.unlink(missing_ok=True)

    if res.returncode != 0:
        raise RuntimeError(f"写入多维表格失败: {res.stdout} {res.stderr}")

    data = json.loads(res.stdout)
    record_id = existing_id or (
        data.get("data", {}).get("record", {}).get("id")
        or data.get("data", {}).get("record", {}).get("record_id")
        or data.get("data", {}).get("record", {}).get("_record_id")
        or data.get("data", {}).get("record_id")
        or data.get("record", {}).get("id")
        or ""
    )
    if not record_id:
        m = re.search(r"\brec[A-Za-z0-9]{10,}\b", res.stdout)
        if m:
            record_id = m.group(0)

    if existing_id:
        log.info("多维表格原记录已覆盖更新：record_id=%s", record_id)
        return record_id, "updated", existing_status

    log.info("多维表格记录已创建：record_id=%s", record_id)

    if record_id and orig_images:
        upload_args = lark_cli + [
            "base",
            "+record-upload-attachment",
            "--profile",
            cfg["profile"],
            "--as",
            cfg.get("bitable_as", "user"),
            "--base-token",
            cfg["base_token"],
            "--table-id",
            cfg["table_id"],
            "--record-id",
            record_id,
            "--field-id",
            "职位截图",
        ]
        for img in orig_images:
            rel_img = "./" + img.relative_to(REPO_ROOT).as_posix()
            upload_args.extend(["--file", rel_img])
        up_res = run_cmd(upload_args, cwd=REPO_ROOT, timeout=120)
        if up_res.returncode != 0:
            log.warning(
                "附件上传失败（记录已写入 %s）: %s %s",
                record_id,
                up_res.stdout,
                up_res.stderr,
            )
        else:
            log.info("职位截图附件已上传至记录 %s", record_id)

    return record_id, "created", ""


class BotRunner:
    def __init__(self):
        self.cfg = load_config()
        self.lark_cli = find_lark_cli()
        self.dedup = DedupStore(PROCESSED_PATH)
        self.sessions = SessionStore(SESSIONS_PATH)
        self.pending_notes: Dict[str, Tuple[float, str]] = {}
        self.started_at: float = time.time()
        self._notify_lock = threading.Lock()
        self._online_notified = False
        self._offline_notified = False
        self._stop_requested = False
        self._current_proc: Optional[subprocess.Popen] = None
        self._win_wndproc_ref = None

    def _get_notify_chat_id(self) -> str:
        cid = str(self.cfg.get("notify_chat_id") or "").strip()
        if cid:
            return cid
        chat_latest = self.sessions.data.get("chat_latest", {})
        if isinstance(chat_latest, dict) and chat_latest:
            return str(next(iter(chat_latest.keys())))
        return ""

    def notify_online_once(self) -> None:
        with self._notify_lock:
            if self._online_notified:
                return
            self._online_notified = True
        chat_id = self._get_notify_chat_id()
        if not chat_id:
            return

        def _worker():
            now_str = datetime.now().strftime("%H:%M")
            agy_ok, agy_msg = check_agy_health(self.cfg, live_probe=True)
            model = self.cfg.get("agy_model") or "default"
            if agy_ok:
                msg = (
                    f"求职助手已上线（{now_str}），可以直接发职位截图了。\n"
                    f"监听状态：正常｜agy CLI：正常（{model}）"
                )
            else:
                msg = (
                    f"求职助手已启动（{now_str}），但 agy CLI 检测到异常：\n"
                    f"{agy_msg}"
                )
            send_chat_message(self.lark_cli, self.cfg, chat_id, msg, timeout=15)
            log.info("已发送上线通知至 %s", chat_id)

        threading.Thread(target=_worker, daemon=True).start()

    def notify_offline_once(self, reason: str = "服务停止") -> None:
        with self._notify_lock:
            if self._offline_notified:
                return
            self._offline_notified = True
        chat_id = self._get_notify_chat_id()
        if not chat_id:
            return
        now_str = datetime.now().strftime("%H:%M")
        msg = f"求职助手监听已下线（{reason}，{now_str}）。离线期间发送的消息，下次开机上线后不会自动传给 CLI 处理。"
        send_chat_message(self.lark_cli, self.cfg, chat_id, msg, timeout=6)
        log.info("已发送下线通知至 %s（原因：%s）", chat_id, reason)

    def _start_windows_shutdown_watcher(self) -> None:
        """在 Windows 下创建隐藏消息窗口，捕获关机/重启/注销事件（兼容 pythonw.exe 无控制台模式）。"""
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            WM_QUERYENDSESSION = 0x0011
            WM_ENDSESSION = 0x0016

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32

            WNDPROC = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            )
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                ]

            def _wndproc(hwnd, msg, wparam, lparam):
                if msg == WM_QUERYENDSESSION:
                    log.info("捕获 Windows 关机/注销事件 (WM_QUERYENDSESSION)")
                    self._stop_requested = True
                    self.notify_offline_once("电脑关机/重启")
                    return 1
                if msg == WM_ENDSESSION and wparam:
                    log.info("捕获 Windows 结束会话事件 (WM_ENDSESSION)")
                    self._stop_requested = True
                    self.notify_offline_once("电脑关机/重启")
                    if self._current_proc and self._current_proc.poll() is None:
                        try:
                            self._current_proc.terminate()
                        except Exception:
                            pass
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._win_wndproc_ref = WNDPROC(_wndproc)

            def _loop():
                hinst = kernel32.GetModuleHandleW(None)
                cls_name = f"FeishuJobAgentShutdownWatcher_{os.getpid()}"
                wc = WNDCLASSW()
                wc.lpfnWndProc = self._win_wndproc_ref
                wc.hInstance = hinst
                wc.lpszClassName = cls_name
                if not user32.RegisterClassW(ctypes.byref(wc)):
                    return
                hwnd = user32.CreateWindowExW(
                    0, cls_name, cls_name, 0, 0, 0, 0, 0, 0, 0, hinst, None
                )
                if not hwnd:
                    return
                m = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(m), 0, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(m))
                    user32.DispatchMessageW(ctypes.byref(m))

            threading.Thread(target=_loop, daemon=True).start()
        except Exception as e:
            log.warning("初始化 Windows 关机监听失败（不影响主服务）: %s", e)

    def _register_shutdown_hooks(self) -> None:
        def _handle_signal(signum, _frame):
            log.info("收到终止信号 %s，准备下线...", signum)
            self._stop_requested = True
            self.notify_offline_once("服务停止")
            if self._current_proc and self._current_proc.poll() is None:
                try:
                    self._current_proc.terminate()
                except Exception:
                    pass
            raise KeyboardInterrupt()

        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_signal)
                except Exception:
                    pass

        atexit.register(lambda: self.notify_offline_once("服务退出"))
        self._start_windows_shutdown_watcher()

    def handle_chat_message(
        self, event: Dict[str, Any], mid: str, chat_id: str, text: str
    ) -> None:
        lower = text.strip().lower()
        if lower in ("ping", "状态", "help", "帮助", "表格"):
            agy_ok, agy_msg = check_agy_health(self.cfg, live_probe=True)
            agy_status = f"正常（模型：{self.cfg.get('agy_model') or 'default'}）" if agy_ok else f"异常：{agy_msg}"
            reply_message(
                self.lark_cli,
                self.cfg,
                mid,
                (
                    f"服务在线｜agy CLI：{agy_status}\n"
                    "• 直接发招聘职位长图：自动生成打招呼语并归档\n"
                    "• 直接发文字或引用某条消息：可改招呼语、评估岗位匹配度、改投递状态或自由问答\n"
                    "• 如需给下一张图留要求，直接说“下个岗位要xxx”即可\n"
                    f"多维表格：{self.cfg.get('base_url', '（未配置）')}"
                ),
            )
            return

        if lower in ("清空备注", "删除备注", "删除上个备注", "取消备注", "清除备注"):
            self.pending_notes.pop(chat_id, None)
            reply_message(self.lark_cli, self.cfg, mid, "已清空下个岗位的前置备注。")
            return

        reply_to = str(event.get("reply_to") or "")
        root_id = str(event.get("root_id") or "")
        sess = self.sessions.resolve_session(chat_id, reply_to=reply_to, root_id=root_id)

        try:
            conv_id, result = call_agy_for_chat(self.cfg, text, sess)
            action = str(result.get("action") or "chat_only")
            reply_txt = str(result.get("reply") or "").strip()
            sent_ids: List[str] = [mid]

            if action == "update_greeting":
                new_greeting = str(result.get("greeting") or "").strip() or reply_txt
                if new_greeting:
                    sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, new_greeting))

                record_id = sess.get("record_id", "") if sess else ""
                if is_bitable_enabled(self.cfg) and record_id and new_greeting:
                    try:
                        patch_bitable_record(
                            self.lark_cli,
                            self.cfg,
                            record_id,
                            {"最终版打招呼语": new_greeting},
                        )
                        note_msg = f"已同步更新多维表格：{sess.get('company', '')}｜{sess.get('role', '')}"
                        if reply_txt and reply_txt != new_greeting:
                            note_msg = f"{reply_txt}\n{note_msg}"
                        sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, note_msg))
                    except Exception as e:
                        log.exception("同步更新多维表格失败: %s", e)
                        sent_ids.append(
                            reply_message(
                                self.lark_cli, self.cfg, mid, f"新版已生成，但多维表格更新失败：{e}"
                            )
                        )
                elif reply_txt and reply_txt != new_greeting:
                    sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, reply_txt))

                self.sessions.upsert_session(
                    conv_id=conv_id,
                    chat_id=chat_id,
                    msg_ids=sent_ids,
                    last_greeting=new_greeting,
                )

            elif action == "update_status":
                new_status = str(result.get("status") or "").strip()
                record_id = sess.get("record_id", "") if sess else ""
                if is_bitable_enabled(self.cfg) and record_id and new_status in VALID_STATUSES:
                    patch_bitable_record(
                        self.lark_cli,
                        self.cfg,
                        record_id,
                        {"投递状态": new_status},
                    )
                    confirm = (
                        reply_txt
                        or f"已将「{sess.get('company', '')}｜{sess.get('role', '')}」的投递状态更新为：{new_status}"
                    )
                    sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, confirm))
                else:
                    msg = reply_txt or "未找到可更新的岗位记录，请长按引用对应岗位的消息再试。"
                    sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, msg))
                self.sessions.bind_messages(conv_id, sent_ids)

            elif action == "set_note":
                next_note = str(result.get("next_note") or text).strip()
                self.pending_notes[chat_id] = (time.time(), next_note)
                confirm = reply_txt or f"好的，已记住下个岗位的要求：「{next_note}」，发截图时会一并生效。"
                sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, confirm))
                self.sessions.bind_messages(conv_id, sent_ids)

            elif action == "clear_note":
                self.pending_notes.pop(chat_id, None)
                confirm = reply_txt or "已清空下个岗位的前置备注。"
                sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, confirm))
                self.sessions.bind_messages(conv_id, sent_ids)

            else:
                answer = reply_txt or "已收到，如需修改招呼语或评估岗位可以直接告诉我。"
                sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, answer))
                self.sessions.upsert_session(
                    conv_id=conv_id,
                    chat_id=chat_id,
                    msg_ids=sent_ids,
                )

        except Exception as err:
            log.exception("处理对话消息 %s 失败: %s", mid, err)
            reply_message(self.lark_cli, self.cfg, mid, diagnose_error(err))

    def handle_event(self, event: Dict[str, Any]) -> None:
        if event.get("sender_type") != "user":
            return

        mid = str(event.get("message_id") or event.get("id") or "")
        chat_id = str(event.get("chat_id") or "")
        if not mid or self.dedup.seen(mid):
            return
        self.dedup.mark(mid)

        # 电脑未开机/服务上线前发出的消息：飞书补推回来时不传给 agy CLI，只提示原因
        create_ts = parse_event_create_time(event)
        if create_ts is not None and create_ts < (self.started_at - 5):
            sent_str = datetime.fromtimestamp(create_ts).strftime("%m-%d %H:%M")
            log.warning("拦截开机上线前补推消息 %s（发于 %s，早于服务启动时间）", mid, sent_str)
            reply_message(
                self.lark_cli,
                self.cfg,
                mid,
                f"这条消息发于 {sent_str}（当时电脑未开机或服务未运行），未传给 CLI 处理，也未改动多维表格。如需处理请重新发送。",
            )
            return

        image_keys, extra_text = extract_images_and_text(event)
        log.info(
            "收到消息 %s (type=%s, images=%d, reply_to=%s, text=%s)",
            mid,
            event.get("message_type"),
            len(image_keys),
            event.get("reply_to") or "",
            extra_text[:40],
        )

        if not image_keys:
            if extra_text:
                self.handle_chat_message(event, mid, chat_id, extra_text)
            return

        agy_ok, agy_err = check_agy_health(self.cfg, live_probe=False)
        if not agy_ok:
            log.error("agy CLI 前置检查失败: %s", agy_err)
            reply_message(self.lark_cli, self.cfg, mid, f"本机 CLI 异常，未执行处理：{agy_err}")
            return

        note_parts = []
        if chat_id in self.pending_notes:
            ts, prev_note = self.pending_notes.pop(chat_id)
            if time.time() - ts <= int(self.cfg.get("pending_note_ttl_seconds", 600)):
                note_parts.append(prev_note)
        if extra_text:
            note_parts.append(extra_text)
        combined_note = "；".join(note_parts)

        sent_ids: List[str] = [mid]
        sent_ids.append(
            reply_message(self.lark_cli, self.cfg, mid, "收到职位截图，正在识图并生成打招呼语...")
        )

        orig_images: List[Path] = []
        slice_images: List[Path] = []
        try:
            for idx, key in enumerate(image_keys, 1):
                p = download_image(self.lark_cli, self.cfg, mid, key, idx)
                orig_images.append(p)
                slices = slice_long_image(
                    p,
                    max_height=int(self.cfg.get("slice_max_height", 2400)),
                    overlap=int(self.cfg.get("slice_overlap", 160)),
                )
                slice_images.extend(slices)

            conv_id, info = call_agy_for_image(self.cfg, slice_images, combined_note)
            greeting = str(info.get("greeting") or "").strip()
            if not greeting:
                raise RuntimeError("模型返回的 greeting 为空")

            sent_ids.append(reply_message(self.lark_cli, self.cfg, mid, greeting))

            record_id = ""
            if is_bitable_enabled(self.cfg):
                try:
                    record_id, mode, existing_status = archive_to_bitable(
                        self.lark_cli, self.cfg, info, orig_images
                    )
                    if mode == "protected":
                        action_label = f"多维表格原记录状态为「{existing_status}」，已保留原稿未覆盖"
                    elif mode == "updated":
                        action_label = "已更新飞书多维表格原记录"
                    else:
                        action_label = "已归档至飞书多维表格"
                    summary_lines = [
                        f"{action_label}：{info.get('company', '')}｜{info.get('role', '')}",
                    ]
                    meta = " / ".join(
                        x
                        for x in [
                            info.get("city"),
                            info.get("salary"),
                            info.get("attendance"),
                        ]
                        if x
                    )
                    if meta:
                        summary_lines.append(meta)
                    if info.get("note"):
                        summary_lines.append(f"提示：{info['note']}")
                    sent_ids.append(
                        reply_message(self.lark_cli, self.cfg, mid, "\n".join(summary_lines))
                    )
                except Exception as arch_err:
                    log.exception("多维表格归档失败: %s", arch_err)
                    sent_ids.append(
                        reply_message(
                            self.lark_cli,
                            self.cfg,
                            mid,
                            f"招呼语已生成，但飞书多维表格归档失败：{diagnose_error(arch_err)}",
                        )
                    )

            self.sessions.upsert_session(
                conv_id=conv_id,
                chat_id=chat_id,
                msg_ids=sent_ids,
                record_id=record_id,
                company=str(info.get("company") or ""),
                role=str(info.get("role") or ""),
                last_greeting=greeting,
            )

        except Exception as err:
            log.exception("处理消息 %s 失败: %s", mid, err)
            reply_message(self.lark_cli, self.cfg, mid, diagnose_error(err))
        finally:
            for sp in slice_images:
                if sp not in orig_images:
                    sp.unlink(missing_ok=True)

    def run_forever(self) -> None:
        self._register_shutdown_hooks()
        log.info(
            "启动飞书求职智能体服务（profile=%s, lark-cli=%s）",
            self.cfg["profile"],
            " ".join(self.lark_cli),
        )
        while not self._stop_requested:
            cmd = self.lark_cli + [
                "event",
                "consume",
                "im.message.receive_v1",
                "--profile",
                self.cfg["profile"],
                "--as",
                "bot",
            ]
            env = os.environ.copy()
            env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
            env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            proc = subprocess.Popen(
                cmd,
                cwd=str(REPO_ROOT),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creationflags,
            )
            self._current_proc = proc

            def _drain_stderr(stream):
                for line in stream:
                    line = line.strip()
                    if line:
                        log.info("[lark-event] %s", line)
                        if "feishu-websocket: connected" in line:
                            self.notify_online_once()

            t_err = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
            t_err.start()

            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        event = json.loads(raw_line)
                    except json.JSONDecodeError:
                        log.warning("非 JSON 事件行: %s", raw_line[:200])
                        continue
                    threading.Thread(
                        target=self.handle_event, args=(event,), daemon=True
                    ).start()
            except KeyboardInterrupt:
                log.info("收到退出信号，停止服务...")
                self._stop_requested = True
                self.notify_offline_once("手动停止服务")
                proc.terminate()
                break
            finally:
                if proc.poll() is None:
                    proc.terminate()
                if proc.stdin:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

            if self._stop_requested:
                break
            log.warning("事件流已断开，5 秒后自动重连...")
            time.sleep(5)


if __name__ == "__main__":
    BotRunner().run_forever()
