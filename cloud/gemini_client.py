#!/usr/bin/env python3
"""Google Gemini 官方 SDK (google-genai) 封装：多模态识图生成打招呼语 + 多轮意图分流。"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from google import genai
from google.genai import types
from PIL import Image

log = logging.getLogger("feishu-job-cloud")

VALID_STATUSES = [
    "待打招呼",
    "已打招呼",
    "已投简历",
    "约面",
    "面试中",
    "Offer",
    "已挂/放弃",
]


def parse_json_from_text(text: str) -> Dict[str, Any]:
    text = (text or "").strip()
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


class GeminiAgent:
    FALLBACK_MODELS = (
        "gemini-3.5-flash",
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
    )

    def __init__(self, api_key: str, model: str, prompts_dir: Path):
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(api_version="v1beta"),
        )
        self.model = model
        self.prompts_dir = prompts_dir

    def set_model(self, model: str) -> None:
        self.model = model.strip()

    def _read_first_existing(self, candidates: Tuple[str, ...]) -> str:
        for name in candidates:
            p = self.prompts_dir / name
            if p.exists():
                return p.read_text(encoding="utf-8").strip()
        return ""

    def _build_base_system_prompt(self) -> str:
        rules_text = self._read_first_existing(("rules.md", "SKILL.md", "rules.example.md"))
        profile_text = self._read_first_existing(("profile.md", "candidate-context.md", "profile.example.md"))
        examples_text = self._read_first_existing(("examples.md", "examples.example.md"))
        extra_resume = self._read_first_existing(("resume_materials.md",))

        parts = [
            "你是个人求职多模态智能体，负责严格基于候选人真实素材撰写招聘平台打招呼语、评估岗位匹配度、协助多轮改稿和回答求职问题。",
            "回复风格：使用中文，语气平淡、简洁直接，不夸张，严格遵守素材中的所有事实红线，不虚构未确认的经历或出勤承诺。",
        ]
        if rules_text:
            parts.append(f"【写作规范】\n{rules_text}")
        if profile_text:
            parts.append(f"【候选人简历素材与事实边界】\n{profile_text}")
        if extra_resume:
            parts.append(f"【扩展项目素材库（按需引用）】\n{extra_resume}")
        if examples_text:
            parts.append(f"【历史定稿风格范例（请严格对齐分段节奏、字数与口吻）】\n{examples_text}")
        return "\n\n".join(parts)

    def _generate_with_fallback(self, contents: Any, config: types.GenerateContentConfig):
        candidates = [self.model] + [m for m in self.FALLBACK_MODELS if m != self.model]
        last_err: Optional[Exception] = None
        for idx, m in enumerate(candidates):
            try:
                if idx > 0:
                    log.warning("主模型繁忙或不可用，自动降级尝试备用模型：%s", m)
                return self.client.models.generate_content(
                    model=m,
                    contents=contents,
                    config=config,
                )
            except Exception as e:
                last_err = e
                low = str(e).lower()
                if any(k in low for k in ("503", "unavailable", "high demand", "429", "resource_exhausted", "404")):
                    continue
                raise
        assert last_err is not None
        raise last_err

    def health_check(self) -> Tuple[bool, str]:
        try:
            resp = self.client.models.generate_content(
                model=self.model,
                contents="ping",
                config=types.GenerateContentConfig(max_output_tokens=8),
            )
            _ = resp.text
            return True, f"正常（{self.model}）"
        except Exception as e:
            return False, str(e).splitlines()[0][:180]

    def analyze_job_images(
        self,
        image_paths: List[Path],
        user_note: str = "",
    ) -> Dict[str, Any]:
        note_section = f"\n用户附带补充要求：{user_note}\n" if user_note else ""
        instruction = f"""请仔细阅读附带的职位截图（如为多张切片，请按顺序全部读完并拼接理解完整 JD）。{note_section}
要求：
1. 撰写可直接发送的打招呼语：
   - 除非用户附带要求明确指定其他格式，否则默认采用三段式、详略得当的写法（总字数约 300–360 字，段落之间必须用 \\n\\n 空行分隔）：
     * 第 1 段（约 50–65 字）：称呼 + 候选人基本身份 + 点出岗位核心方向与自身实践的契合点。
     * 第 2 段（约 200–250 字）：详写 2 个最贴合本岗位的核心项目（说明具体技术方案、实现细节或验证结果），再以“此外/另外”略带 1–2 个相关加分项。
     * 第 3 段（约 30–40 字）：简短表达对岗位方向的期待 + “方便的话可以发简历进一步沟通。”
   - 严格遵守候选人素材中的所有事实红线。
2. 最终只输出一个合法 JSON 对象，字段如下：
{{
  "company": "公司名称（截图可见，未知则填未知公司）",
  "role": "岗位名称",
  "city": "工作城市/区域（未知可空）",
  "salary": "薪资范围（未知可空）",
  "attendance": "出勤天数/实习时长要求（未知可空）",
  "recruiter": "招聘者称呼/职位（未知可空）",
  "jd_summary": "150–300 字的岗位核心职责与任职要求摘要（供后续多轮追问复用）",
  "greeting": "可直接复制发送给招聘者的最终版打招呼语正文（纯文本，不要加引号或前缀）",
  "note": "一句话补充提醒（如到岗时间风险、建议附哪份简历，无则空字符串）"
}}"""

        contents: List[Any] = [instruction]
        opened_imgs: List[Image.Image] = []
        try:
            for p in image_paths:
                im = Image.open(p)
                opened_imgs.append(im)
                contents.append(im)

            log.info("调用 Gemini 识图（model=%s, images=%d）...", self.model, len(image_paths))
            resp = self._generate_with_fallback(
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=self._build_base_system_prompt(),
                    response_mime_type="application/json",
                    temperature=0.4,
                ),
            )
            return parse_json_from_text(resp.text or "")
        finally:
            for im in opened_imgs:
                try:
                    im.close()
                except Exception:
                    pass

    def chat_with_context(
        self,
        user_text: str,
        session: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        status_list = "、".join(VALID_STATUSES)
        if session and (session.get("company") or session.get("role")):
            ctx_lines = [
                f"当前延续的岗位上下文：{session.get('company', '')}｜{session.get('role', '')}",
            ]
            if session.get("jd_summary"):
                ctx_lines.append(f"【岗位 JD 摘要】\n{session['jd_summary']}")
            if session.get("last_greeting"):
                ctx_lines.append(f"【当前最新一版打招呼语】\n{session['last_greeting']}")
            ctx_hint = "\n\n".join(ctx_lines)
        else:
            ctx_hint = "当前没有正在讨论的岗位截图。请作为个人求职助手正常回复。"

        history_lines: List[str] = []
        if session and session.get("history"):
            for turn in session["history"][-16:]:
                role_label = "用户" if turn.get("role") == "user" else "助手"
                history_lines.append(f"{role_label}：{turn.get('text', '')}")
        history_block = (
            "【最近多轮对话记录】\n" + "\n".join(history_lines) + "\n\n"
            if history_lines
            else ""
        )

        prompt = f"""{ctx_hint}

{history_block}用户刚才在飞书发来消息：
「{user_text}」

请判断用户意图，并严格只输出一个合法 JSON 对象，字段如下：
{{
  "action": "update_greeting | update_status | set_note | clear_note | chat_only",
  "greeting": "当 action=update_greeting 时必填：修改后的完整打招呼语正文（保留 \\n\\n 段落分隔，严格遵守事实红线）；否则为空字符串",
  "status": "当 action=update_status 时必填，且必须严格为以下之一：{status_list}；否则为空字符串",
  "next_note": "当 action=set_note 时必填：用户明确指定给下一个新岗位的备注内容；否则为空字符串",
  "reply": "给用户的简洁中文回复（风格平淡、简洁直接。当 action=update_greeting 时可简短说明改了哪里或留空；当 action=chat_only 时这里放完整回答）"
}}

意图判定准则：
- 用户要求修改、润色、缩短、加长、调整口吻/重点、重写刚才或引用岗位的招呼语 -> update_greeting
- 用户明确表示已投递、已打招呼、约面、面试中、拿 Offer、已挂/放弃等 -> update_status
- 用户明确主动说“下个岗位要xxx / 备注xxx / 下一张图按xxx写” -> set_note
- 用户明确说取消/清空下个岗位的备注 -> clear_note
- 其余所有情况（问你是谁、问岗位匹配度/短板、问投哪份简历、面试准备建议、日常问答等）-> chat_only"""

        log.info("调用 Gemini 对话（model=%s, session=%s）...", self.model, (session or {}).get("session_id", "none"))
        resp = self._generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=self._build_base_system_prompt(),
                response_mime_type="application/json",
                temperature=0.4,
            ),
        )
        raw = (resp.text or "").strip()
        try:
            parsed = parse_json_from_text(raw)
            if not parsed.get("action"):
                parsed["action"] = "chat_only"
                parsed["reply"] = raw
            return parsed
        except Exception:
            return {"action": "chat_only", "reply": raw}
