#!/usr/bin/env python3
"""
飞书多模态求职智能体（云端 24 小时常驻版）：
  - 飞书官方 SDK (lark-oapi) WebSocket 长连接监听，无需公网域名与 Webhook
  - Google Gemini 官方 SDK (google-genai) 多模态识图 + 多轮对话 + 自动降级重试
  - SQLite (WAL) 持久化去重、多轮会话与引用消息映射
  - 支持长图重叠切片、三段式打招呼生成、单独回传纯正文、多维表格查重与防覆盖、
    一句话改状态/改稿/自由问答、上线前离线消息拦截、上下线主动通知、动态切模型
"""

import atexit
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from PIL import Image
import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

from feishu_client import FeishuClient
from gemini_client import GeminiAgent, VALID_STATUSES
from storage import BotStorage

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).resolve()
PROMPTS_DIR = Path(os.getenv("PROMPTS_DIR", str(BASE_DIR.parent / "prompts"))).resolve()
INBOX_DIR = DATA_DIR / "inbox"
DB_PATH = DATA_DIR / "bot.db"
LOG_PATH = DATA_DIR / "bot.log"

DATA_DIR.mkdir(parents=True, exist_ok=True)
INBOX_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("feishu-job-cloud")


def _require_env(name: str) -> str:
    val = (os.getenv(name) or "").strip()
    if not val:
        raise RuntimeError(f"缺少必填环境变量：{name}（请检查 .env）")
    return val


def slice_long_image(img_path: Path, max_height: int = 2400, overlap: int = 160) -> List[Path]:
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


def parse_create_time(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        val = float(str(raw).strip())
        if val > 1e11:
            val /= 1000.0
        return val
    except Exception:
        return None


def extract_images_and_text(msg_type: str, raw_content: str) -> Tuple[List[str], str]:
    image_keys: List[str] = []
    texts: List[str] = []

    try:
        obj = json.loads(raw_content or "{}")
    except Exception:
        obj = {}

    if isinstance(obj, dict):
        if obj.get("image_key"):
            image_keys.append(str(obj["image_key"]))
        if obj.get("text"):
            texts.append(str(obj["text"]).strip())

        if msg_type == "post":
            post_body = obj
            if "content" not in post_body:
                for lang_val in post_body.values():
                    if isinstance(lang_val, dict) and "content" in lang_val:
                        post_body = lang_val
                        break
            if post_body.get("title"):
                texts.append(str(post_body["title"]).strip())
            for line in post_body.get("content") or []:
                if not isinstance(line, list):
                    continue
                for elem in line:
                    if not isinstance(elem, dict):
                        continue
                    tag = elem.get("tag")
                    if tag == "img" and elem.get("image_key"):
                        k = str(elem["image_key"])
                        if k not in image_keys:
                            image_keys.append(k)
                    elif tag in ("text", "a") and elem.get("text"):
                        texts.append(str(elem["text"]).strip())

    for k in re.findall(r"img_[A-Za-z0-9_-]+", raw_content or ""):
        if k not in image_keys:
            image_keys.append(k)

    extra_text = " ".join(t for t in texts if t).strip()
    return image_keys, extra_text


def diagnose_error(err: Exception) -> str:
    text = str(err or "")
    low = text.lower()
    if "api_key_invalid" in low or "api key not valid" in low or "401" in low:
        return "Gemini API Key 无效，请检查服务器 .env 中的 GEMINI_API_KEY。"
    if "429" in low or "resource_exhausted" in low or "quota" in low or "rate limit" in low:
        return "Gemini API 触发频率或配额限制，请稍等 1 分钟后重试，或发送「模型 gemini-3.5-flash」切换模型。"
    if "503" in low or "high demand" in low or "unavailable" in low:
        return "Gemini 服务端临时高负载，请稍后重试或发送「模型 gemini-3.5-flash」切换模型。"
    if "location is not supported" in low:
        return "当前服务器 IP 地区不被 Gemini API 支持，请检查节点地域（避开受限地区）。"
    if "permission" in low or "99991672" in low or "forbidden" in low:
        return "飞书多维表格权限不足，请确认已开通应用身份 bitable:app / drive:drive 权限并将机器人添加为表格「文档应用」可编辑协作者。"
    if "timeout" in low or "timed out" in low:
        return "模型或飞书接口响应超时，请稍后重试。"
    short = text.splitlines()[0][:180] if text else type(err).__name__
    return f"云端服务处理异常：{short}"


class CloudBotService:
    def __init__(self):
        self.app_id = _require_env("FEISHU_APP_ID")
        self.app_secret = _require_env("FEISHU_APP_SECRET")
        self.base_token = (os.getenv("FEISHU_BASE_TOKEN") or "").strip()
        self.table_id = (os.getenv("FEISHU_TABLE_ID") or "").strip()
        self.base_url = (os.getenv("FEISHU_BASE_URL") or "").strip()
        self.notify_chat_id = (os.getenv("FEISHU_NOTIFY_CHAT_ID") or "").strip()
        self.gemini_api_key = _require_env("GEMINI_API_KEY")
        self.gemini_model = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash").strip()

        self.slice_max_height = int(os.getenv("SLICE_MAX_HEIGHT", "2400"))
        self.slice_overlap = int(os.getenv("SLICE_OVERLAP", "160"))
        self.pending_note_ttl = int(os.getenv("PENDING_NOTE_TTL_SECONDS", "600"))
        self.max_history_turns = int(os.getenv("MAX_HISTORY_TURNS", "12"))

        self.storage = BotStorage(DB_PATH, max_history_turns=self.max_history_turns)
        self.feishu = FeishuClient(
            app_id=self.app_id,
            app_secret=self.app_secret,
            base_token=self.base_token,
            table_id=self.table_id,
        )
        self.gemini = GeminiAgent(
            api_key=self.gemini_api_key,
            model=self.gemini_model,
            prompts_dir=PROMPTS_DIR,
        )

        self.started_at = time.time()
        self._notify_lock = threading.Lock()
        self._offline_notified = False

    def _get_notify_chat_id(self) -> str:
        return self.notify_chat_id or self.storage.get_any_chat_id()

    def notify_online(self) -> None:
        chat_id = self._get_notify_chat_id()
        if not chat_id:
            return

        def _worker():
            time.sleep(2)
            now_str = datetime.now().strftime("%H:%M")
            ok, msg = self.gemini.health_check()
            if ok:
                text = (
                    f"云端求职助手已上线（{now_str}），24 小时在线，可直接发职位截图。\n"
                    f"监听状态：正常｜Gemini：{msg}"
                )
            else:
                text = f"云端求职助手已启动（{now_str}），但 Gemini 接口自检异常：\n{msg}"
            self.feishu.send_text(chat_id, text)
            log.info("已发送云端上线通知至 %s", chat_id)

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
        self.feishu.send_text(
            chat_id,
            f"云端求职助手已下线（{reason}，{now_str}）。",
        )
        log.info("已发送下线通知至 %s（原因：%s）", chat_id, reason)

    def _handle_chat_message(
        self,
        mid: str,
        chat_id: str,
        text: str,
        reply_to: str,
        root_id: str,
    ) -> None:
        stripped = text.strip()
        lower = stripped.lower()

        if lower in ("ping", "状态", "help", "帮助", "表格"):
            ok, status_msg = self.gemini.health_check()
            table_line = f"\n多维表格：{self.base_url}" if self.base_url else ""
            self.feishu.reply_text(
                mid,
                (
                    f"云端服务在线｜Gemini：{status_msg if ok else '异常 - ' + status_msg}\n"
                    "• 直接发招聘职位长图：自动生成打招呼语并归档\n"
                    "• 直接发文字或长按引用某条消息：改招呼语、改投递状态、问匹配度/面试准备\n"
                    "• 发送「模型 gemini-3.5-flash」或「模型 gemini-4-hydrogen」可随时切换模型\n"
                    "• 如需给下一张图留要求，直接说“下个岗位要xxx”即可"
                    f"{table_line}"
                ),
            )
            return

        if lower.startswith("模型") or lower.startswith("/model"):
            m_match = re.match(r"^(?:模型|/model)\s*([A-Za-z0-9._-]+)$", stripped, flags=re.IGNORECASE)
            if m_match:
                new_model = m_match.group(1).strip()
                self.gemini.set_model(new_model)
                ok, msg = self.gemini.health_check()
                if ok:
                    self.feishu.reply_text(mid, f"已切换模型为：{new_model}（自检通过）")
                else:
                    self.feishu.reply_text(mid, f"已切换模型为：{new_model}，但自检异常：{msg}")
                return

        if lower in ("清空备注", "删除备注", "删除上个备注", "取消备注", "清除备注"):
            self.storage.clear_pending_note(chat_id)
            self.feishu.reply_text(mid, "已清空下个岗位的前置备注。")
            return

        sess = self.storage.resolve_session(chat_id, reply_to=reply_to, root_id=root_id)
        try:
            result = self.gemini.chat_with_context(stripped, sess)
            action = str(result.get("action") or "chat_only")
            reply_txt = str(result.get("reply") or "").strip()
            session_id = (sess or {}).get("session_id") or f"chat_{uuid.uuid4().hex[:12]}"
            sent_ids: List[str] = [mid]

            if action == "update_greeting":
                new_greeting = str(result.get("greeting") or "").strip() or reply_txt
                if new_greeting:
                    sent_ids.append(self.feishu.reply_text(mid, new_greeting))

                record_id = (sess or {}).get("record_id", "")
                if self.feishu.bitable_enabled and record_id and new_greeting:
                    try:
                        self.feishu.patch_bitable_record(record_id, {"最终版打招呼语": new_greeting})
                        note_msg = f"已同步更新多维表格：{sess.get('company', '')}｜{sess.get('role', '')}"
                        if reply_txt and reply_txt != new_greeting:
                            note_msg = f"{reply_txt}\n{note_msg}"
                        sent_ids.append(self.feishu.reply_text(mid, note_msg))
                    except Exception as e:
                        log.exception("同步更新多维表格失败: %s", e)
                        sent_ids.append(self.feishu.reply_text(mid, f"新版已生成，但多维表格更新失败：{diagnose_error(e)}"))
                elif reply_txt and reply_txt != new_greeting:
                    sent_ids.append(self.feishu.reply_text(mid, reply_txt))

                self.storage.upsert_session(
                    session_id=session_id,
                    chat_id=chat_id,
                    msg_ids=sent_ids,
                    last_greeting=new_greeting,
                    append_turns=[
                        {"role": "user", "text": stripped},
                        {"role": "assistant", "text": new_greeting},
                    ],
                )

            elif action == "update_status":
                new_status = str(result.get("status") or "").strip()
                record_id = (sess or {}).get("record_id", "")
                if self.feishu.bitable_enabled and record_id and new_status in VALID_STATUSES:
                    self.feishu.patch_bitable_record(record_id, {"投递状态": new_status})
                    confirm = reply_txt or f"已将「{sess.get('company', '')}｜{sess.get('role', '')}」的投递状态更新为：{new_status}"
                    sent_ids.append(self.feishu.reply_text(mid, confirm))
                else:
                    msg = reply_txt or "未找到可更新的岗位记录（或未启用多维表格），请长按引用对应岗位的消息再试。"
                    sent_ids.append(self.feishu.reply_text(mid, msg))
                self.storage.bind_messages(session_id, sent_ids)

            elif action == "set_note":
                next_note = str(result.get("next_note") or stripped).strip()
                self.storage.set_pending_note(chat_id, next_note)
                confirm = reply_txt or f"好的，已记住下个岗位的要求：「{next_note}」，发截图时会一并生效。"
                sent_ids.append(self.feishu.reply_text(mid, confirm))
                self.storage.bind_messages(session_id, sent_ids)

            elif action == "clear_note":
                self.storage.clear_pending_note(chat_id)
                confirm = reply_txt or "已清空下个岗位的前置备注。"
                sent_ids.append(self.feishu.reply_text(mid, confirm))
                self.storage.bind_messages(session_id, sent_ids)

            else:
                answer = reply_txt or "已收到，如需修改招呼语或评估岗位可以直接告诉我。"
                sent_ids.append(self.feishu.reply_text(mid, answer))
                self.storage.upsert_session(
                    session_id=session_id,
                    chat_id=chat_id,
                    msg_ids=sent_ids,
                    append_turns=[
                        {"role": "user", "text": stripped},
                        {"role": "assistant", "text": answer},
                    ],
                )
        except Exception as err:
            log.exception("处理对话消息 %s 失败: %s", mid, err)
            self.feishu.reply_text(mid, diagnose_error(err))

    def _process_message(self, data: P2ImMessageReceiveV1) -> None:
        event = data.event
        if not event or not event.message:
            return
        if event.sender and getattr(event.sender, "sender_type", "") != "user":
            return

        msg = event.message
        mid = str(msg.message_id or "")
        chat_id = str(msg.chat_id or "")
        msg_type = str(msg.message_type or "")
        raw_content = str(msg.content or "")
        reply_to = str(getattr(msg, "parent_id", "") or "")
        root_id = str(getattr(msg, "root_id", "") or "")

        if not mid or self.storage.seen_message(mid):
            return
        self.storage.mark_message(mid)

        create_ts = parse_create_time(getattr(msg, "create_time", None))
        if create_ts is not None and create_ts < (self.started_at - 5):
            sent_str = datetime.fromtimestamp(create_ts).strftime("%m-%d %H:%M")
            log.warning("拦截服务上线前积压消息 %s（发于 %s）", mid, sent_str)
            self.feishu.reply_text(
                mid,
                f"这条消息发于 {sent_str}（早于本次服务上线时间），未自动调用模型或改动多维表格。如需处理请重新发送。",
            )
            return

        image_keys, extra_text = extract_images_and_text(msg_type, raw_content)
        log.info(
            "收到消息 %s (type=%s, images=%d, reply_to=%s, text=%s)",
            mid,
            msg_type,
            len(image_keys),
            reply_to,
            extra_text[:40],
        )

        if not image_keys:
            if extra_text:
                self._handle_chat_message(mid, chat_id, extra_text, reply_to, root_id)
            return

        orig_images: List[Path] = []
        slice_images: List[Path] = []
        try:
            for idx, key in enumerate(image_keys, 1):
                p = self.feishu.download_image(mid, key, INBOX_DIR, idx=idx)
                orig_images.append(p)

            note_parts = []
            prev_note = self.storage.pop_pending_note(chat_id, ttl_seconds=self.pending_note_ttl)
            if prev_note:
                note_parts.append(prev_note)
            if extra_text:
                note_parts.append(extra_text)
            combined_note = "；".join(note_parts)

            sent_ids: List[str] = [mid]
            sent_ids.append(self.feishu.reply_text(mid, "收到职位截图，正在识图并生成打招呼语..."))

            for p in orig_images:
                slice_images.extend(
                    slice_long_image(
                        p,
                        max_height=self.slice_max_height,
                        overlap=self.slice_overlap,
                    )
                )

            info = self.gemini.analyze_job_images(slice_images, combined_note)
            greeting = str(info.get("greeting") or "").strip()
            if not greeting:
                raise RuntimeError("模型返回的 greeting 为空")

            sent_ids.append(self.feishu.reply_text(mid, greeting))

            record_id = ""
            if self.feishu.bitable_enabled:
                try:
                    record_id, mode, existing_status = self.feishu.archive_to_bitable(info, orig_images)
                    if mode == "protected":
                        action_label = f"多维表格原记录状态为「{existing_status}」，已保留原稿未覆盖"
                    elif mode == "updated":
                        action_label = "已更新飞书多维表格原记录"
                    else:
                        action_label = "已归档至飞书多维表格"
                    summary_lines = [f"{action_label}：{info.get('company', '')}｜{info.get('role', '')}"]
                    meta = " / ".join(x for x in [info.get("city"), info.get("salary"), info.get("attendance")] if x)
                    if meta:
                        summary_lines.append(meta)
                    if info.get("note"):
                        summary_lines.append(f"提示：{info['note']}")
                    sent_ids.append(self.feishu.reply_text(mid, "\n".join(summary_lines)))
                except Exception as arch_err:
                    log.exception("多维表格归档失败: %s", arch_err)
                    sent_ids.append(
                        self.feishu.reply_text(mid, f"招呼语已生成，但多维表格归档失败：{diagnose_error(arch_err)}")
                    )

            session_id = f"job_{uuid.uuid4().hex[:12]}"
            self.storage.upsert_session(
                session_id=session_id,
                chat_id=chat_id,
                msg_ids=sent_ids,
                record_id=record_id,
                company=str(info.get("company") or ""),
                role=str(info.get("role") or ""),
                last_greeting=greeting,
                jd_summary=str(info.get("jd_summary") or ""),
                append_turns=[
                    {"role": "user", "text": f"[职位截图] {info.get('company', '')}｜{info.get('role', '')} {combined_note}".strip()},
                    {"role": "assistant", "text": greeting},
                ],
            )
        except Exception as err:
            log.exception("处理图片消息 %s 失败: %s", mid, err)
            self.feishu.reply_text(mid, diagnose_error(err))
        finally:
            for sp in slice_images:
                if sp not in orig_images:
                    sp.unlink(missing_ok=True)
            for op in orig_images:
                op.unlink(missing_ok=True)

    def on_message_receive(self, data: P2ImMessageReceiveV1) -> None:
        threading.Thread(target=self._process_message, args=(data,), daemon=True).start()

    def run(self) -> None:
        def _handle_sig(signum, _frame):
            log.info("收到退出信号 %s，准备停止云端服务...", signum)
            self.notify_offline_once("服务停止")
            sys.exit(0)

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                signal.signal(sig, _handle_sig)
        atexit.register(lambda: self.notify_offline_once("服务退出"))

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.on_message_receive)
            .register_p2_im_message_message_read_v1(lambda _data: None)
            .build()
        )
        ws_client = lark.ws.Client(
            app_id=self.app_id,
            app_secret=self.app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )
        log.info("启动云端飞书求职智能体（model=%s, prompts=%s）", self.gemini_model, PROMPTS_DIR)
        self.notify_online()
        ws_client.start()


if __name__ == "__main__":
    CloudBotService().run()
