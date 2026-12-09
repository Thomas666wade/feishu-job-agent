#!/usr/bin/env python3
"""飞书官方 SDK (lark-oapi) 客户端封装：收发消息、下载图片、读写多维表格与上传附件。"""

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import lark_oapi as lark
from lark_oapi.api.bitable.v1 import (
    AppTableRecord,
    CreateAppTableRecordRequest,
    ListAppTableRecordRequest,
    UpdateAppTableRecordRequest,
)
from lark_oapi.api.drive.v1 import UploadAllMediaRequest, UploadAllMediaRequestBody
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

log = logging.getLogger("feishu-job-cloud")


def _norm_key(s: Any) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def _extract_field_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    return str(val).strip()


class FeishuClient:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        base_token: str = "",
        table_id: str = "",
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_token = base_token
        self.table_id = table_id
        self.client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    @property
    def bitable_enabled(self) -> bool:
        return bool(
            self.base_token
            and self.table_id
            and not self.base_token.startswith("YOUR_")
            and not self.table_id.startswith("YOUR_")
        )

    def send_text(self, chat_id: str, text: str) -> str:
        if not chat_id or not text:
            return ""
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.create(req)
        if not resp.success():
            log.error("发送消息失败 (%s): code=%s msg=%s", chat_id, resp.code, resp.msg)
            return ""
        return str(resp.data.message_id) if resp.data and resp.data.message_id else ""

    def reply_text(self, message_id: str, text: str) -> str:
        if not message_id or not text:
            return ""
        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.reply(req)
        if not resp.success():
            log.error("回复消息失败 (%s): code=%s msg=%s", message_id, resp.code, resp.msg)
            return ""
        return str(resp.data.message_id) if resp.data and resp.data.message_id else ""

    def download_image(self, message_id: str, image_key: str, out_dir: Path, idx: int = 1) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        req = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(image_key)
            .type("image")
            .build()
        )
        resp = self.client.im.v1.message_resource.get(req)
        if not resp.success():
            raise RuntimeError(f"下载飞书图片失败: code={resp.code} msg={resp.msg}")

        file_name = getattr(resp, "file_name", None) or ""
        ext = Path(file_name).suffix.lower() if file_name else ""
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            ext = ".png"
        out_path = out_dir / f"{message_id}_{idx}{ext}"
        with out_path.open("wb") as f:
            f.write(resp.file.read())
        return out_path

    def find_existing_record(self, company: str, role: str) -> Tuple[str, str]:
        if not self.bitable_enabled or not company or not role or company == "未知公司" or role == "未知岗位":
            return "", ""
        target = (_norm_key(company), _norm_key(role))
        page_token: Optional[str] = None
        for _ in range(5):
            builder = (
                ListAppTableRecordRequest.builder()
                .app_token(self.base_token)
                .table_id(self.table_id)
                .page_size(100)
            )
            if page_token:
                builder = builder.page_token(page_token)
            resp = self.client.bitable.v1.app_table_record.list(builder.build())
            if not resp.success():
                log.warning("查重读取多维表格失败: code=%s msg=%s", resp.code, resp.msg)
                return "", ""
            data = resp.data
            items = (data.items or []) if data else []
            for item in items:
                fields = item.fields or {}
                c = _extract_field_text(fields.get("公司"))
                r = _extract_field_text(fields.get("岗位"))
                if (_norm_key(c), _norm_key(r)) == target:
                    status = _extract_field_text(fields.get("投递状态"))
                    return str(item.record_id or ""), status
            if not data or not data.has_more or not data.page_token:
                break
            page_token = data.page_token
        return "", ""

    def upload_bitable_image(self, img_path: Path) -> str:
        size = img_path.stat().st_size
        with img_path.open("rb") as f:
            req = (
                UploadAllMediaRequest.builder()
                .request_body(
                    UploadAllMediaRequestBody.builder()
                    .file_name(img_path.name)
                    .parent_type("bitable_image")
                    .parent_node(self.base_token)
                    .size(size)
                    .file(f)
                    .build()
                )
                .build()
            )
            resp = self.client.drive.v1.media.upload_all(req)
        if not resp.success():
            raise RuntimeError(f"上传附件失败: code={resp.code} msg={resp.msg}")
        return str(resp.data.file_token) if resp.data and resp.data.file_token else ""

    def patch_bitable_record(self, record_id: str, fields_patch: Dict[str, Any]) -> None:
        if not self.bitable_enabled or not record_id:
            return
        req = (
            UpdateAppTableRecordRequest.builder()
            .app_token(self.base_token)
            .table_id(self.table_id)
            .record_id(record_id)
            .request_body(AppTableRecord.builder().fields(fields_patch).build())
            .build()
        )
        resp = self.client.bitable.v1.app_table_record.update(req)
        if not resp.success():
            raise RuntimeError(f"更新多维表格失败: code={resp.code} msg={resp.msg}")

    def archive_to_bitable(
        self,
        info: Dict[str, Any],
        orig_images: List[Path],
    ) -> Tuple[str, str, str]:
        """写入或更新多维表格，返回 (record_id, mode, existing_status)。"""
        if not self.bitable_enabled:
            return "", "disabled", ""

        today = datetime.now().strftime("%Y-%m-%d")
        company = str(info.get("company") or "未知公司")
        role = str(info.get("role") or "未知岗位")

        existing_id, existing_status = self.find_existing_record(company, role)
        if existing_id and existing_status and existing_status != "待打招呼":
            log.info("多维表格原记录已推进（record_id=%s, 状态=%s），跳过覆盖", existing_id, existing_status)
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

        if existing_id:
            self.patch_bitable_record(existing_id, payload)
            log.info("多维表格原记录已覆盖更新：record_id=%s", existing_id)
            return existing_id, "updated", existing_status

        payload["投递状态"] = "待打招呼"
        attachments: List[Dict[str, str]] = []
        for img in orig_images:
            try:
                token = self.upload_bitable_image(img)
                if token:
                    attachments.append({"file_token": token})
            except Exception as e:
                log.warning("上传职位截图附件失败（继续写记录）: %s", e)
        if attachments:
            payload["职位截图"] = attachments

        req = (
            CreateAppTableRecordRequest.builder()
            .app_token(self.base_token)
            .table_id(self.table_id)
            .request_body(AppTableRecord.builder().fields(payload).build())
            .build()
        )
        resp = self.client.bitable.v1.app_table_record.create(req)
        if not resp.success():
            raise RuntimeError(f"写入多维表格失败: code={resp.code} msg={resp.msg}")

        record_id = (
            str(resp.data.record.record_id)
            if resp.data and resp.data.record and resp.data.record.record_id
            else ""
        )
        log.info("多维表格记录已创建：record_id=%s", record_id)
        return record_id, "created", ""
