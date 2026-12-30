"""Bounded model responses and safe, local explanations for review failures."""

from __future__ import annotations

import json
import math
import re

from .models import unique_json_fields


# Only these local strings and a three-digit HTTP status may reach the user.
# In particular, never quote a provider message, JSON decoder error or response.
_CHECK_INTERFACE = "请核对服务地址和模型名，确认服务支持 Chat Completions 后重试。"
_CHECK_FORMAT = "请确认所选模型支持按要求输出 JSON，再重试。"
_CHECK_NETWORK = "请检查网络和模型服务是否可用，恢复后重试。"
_CHECK_LENGTH = "请确认模型的输出长度设置，或选用支持更长输出的模型重试。"
_MESSAGES = {
    "thinking_rejected": ("模型服务拒绝了思考参数。", "请在模型设置中核对服务地址、模型名称和思考模式后重试。"),
    "timeout": ("模型服务请求超时。", "请检查网络和服务负载，稍后重试。"),
    "connection": ("模型服务连接失败。", "请核对服务地址、网络和本机服务运行状态，再重试。"),
    "disconnected": ("模型服务连接失败，传输中断。", _CHECK_NETWORK),
    "incomplete_response": ("模型未完整返回响应，传输中截断。", _CHECK_NETWORK),
    "response_too_large": ("模型响应超过 1 MiB 接收上限。", "请选用能精简输出的模型重试。"),
    "empty_response": ("模型服务返回格式异常，响应为空。", _CHECK_INTERFACE),
    "response_json": ("模型服务返回格式异常，响应无法解析为 JSON。", _CHECK_INTERFACE),
    "response_invalid": ("模型服务返回格式异常。", _CHECK_INTERFACE),
    "missing_choices": ("模型服务返回格式异常，缺少回复。", _CHECK_INTERFACE),
    "missing_message": ("模型服务返回格式异常，缺少消息。", _CHECK_INTERFACE),
    "missing_content": ("模型未完整返回文本结果，正文缺失。", "请确认模型可直接返回文本，检查输出长度后重试。"),
    "content_type": ("模型未完整返回文本结果，正文类型异常。", _CHECK_INTERFACE),
    "empty_text": ("模型返回的正文为空白。", "请检查模型的文本输出和长度设置，再重试。"),
    "truncated": ("模型回复达到长度上限，内容被截断。", _CHECK_LENGTH),
    "incomplete": ("模型未完整返回文本结果。", "请确认模型支持完整的文本回复，稍后重试。"),
    "filtered": ("模型服务拦截了回复。", "请核对服务的内容处理要求，人工检查受影响的范围。"),
    "sensitive": ("模型响应含敏感信息，已丢弃。", "请核对服务的数据处理方式，确认安全后重试。"),
    "invalid_json": ("模型回复无法解析为有效 JSON。", _CHECK_FORMAT),
    "root_type": ("模型回复的 JSON 顶层结构异常。", "请确认模型可返回包含 findings 的 JSON 对象后重试。"),
    "receipt": ("逐项回执缺失或校验失败。", "查看未完成编号和批次，仅补查缺项。"),
    "input_capacity": ("本批超过模型输入安全容量。", "请拆分超长材料或使用可容纳完整背景的模型。"),
    "missing_findings": ("模型回复缺少 findings 意见列表。", _CHECK_FORMAT),
    "findings_type": ("模型回复中的 findings 字段类型异常。", "请确认模型能将 findings 作为数组返回，再重试。"),
    "too_many_findings": ("模型回复超过每批 30 条意见的上限。", "请换用能遵循每批条数要求的模型重试。"),
    "findings_limit": ("本批达到 30 条意见上限。", "本批可能还有未列出的疑点，请人工核对。"),
    "invalid_format": ("模型输出格式无效。", _CHECK_FORMAT),
    "configuration": ("模型配置未就绪。", "请在模型设置中重新选择并验证本轮模型。"),
    "materials": ("本批佐证未通过本机核对，已停止提交。", "请核对原稿和选定的佐证材料，再重试。"),
    "snapshot": ("原稿快照已变更，停止发送。", "请核对当前原稿并重新选稿。"),
    "image": ("受影响的页图未取得有效复核结果。", "请核对原页和图文审查设置，再重试。"),
    "page_receipt": ("页图复核缺少有效的逐页确认，或回执页码与送审范围不符。",
                     "对照页图转录与核查范围。需要再次发出页图时，另开一轮并确认发送范围。"),
    "access": ("模型服务访问受限。", "请核对模型的访问权限和账户状态，确认后重试。"),
    "limit": ("已达到审查请求上限，后续范围未送审。", "请核对剩余范围和本轮请求上限。"),
    "skipped": ("模型服务未就绪，本批暂停。", "请查看前面批次的失败详情，处理后重试。"),
    "no_text": ("未提取到可供语义审查的文本。", "请核对稿件的可读范围，扫描稿可使用图文审查。"),
    "unknown": ("未收到有效的模型回执。", "请查看失败详情，核对受影响的范围后重试。"),
}

_HTTP_MESSAGES = {
    400: ("模型服务拒绝了请求参数", _CHECK_INTERFACE),
    401: ("模型鉴权失败", "请在模型设置中核对服务地址和 API 密钥，确认凭据有效后重试。"),
    402: ("模型服务提示余额或计费额度不足", "请核对服务账户的余额、额度和计费状态，恢复后重试。"),
    403: ("模型鉴权失败，服务拒绝访问", "请核对账户的模型访问权限和服务访问限制，再重试。"),
    404: ("未找到模型接口或所选模型", _CHECK_INTERFACE),
    405: ("模型接口拒绝了请求方式", _CHECK_INTERFACE),
    408: ("模型服务请求超时", _CHECK_NETWORK),
    413: ("模型服务拒绝了过大的请求", "请核对服务的输入长度限制，选用支持更长输入的模型重试。"),
    422: ("模型服务无法处理请求参数", _CHECK_INTERFACE),
    429: ("模型服务限制了请求频率或用量", "请稍后重试。如持续出现，请核对请求频率、并发和用量限制。"),
}

# Older saved tasks have a localized reason, sometimes prefixed by several
# summary sentences and a batch number. Recognize only our own fixed phrases.
_LEGACY = {
    "模型输出格式无效": "invalid_format",
    "模型结果结构异常": "invalid_format",
    "模型响应过长": "response_too_large",
    "达到长度上限": "truncated",
    "达到意见数上限": "findings_limit",
    "模型未完整返回": "incomplete",
    "模型服务未返回有效响应": "response_invalid",
    "模型鉴权失败": "access",
    "模型身份或额度异常": "access",
    "模型服务请求超时": "timeout",
    "模型访问超时": "timeout",
    "模型服务连接超时": "timeout",
    "核对超时": "timeout",
    "图文请求超时": "timeout",
    "图文服务连接失败": "connection",
    "模型身份变更": "configuration",
    "模型配置未就绪": "configuration",
    "本次模型配置已失效": "configuration",
    "本次材料超出报告及已选佐证范围": "materials",
    "本批佐证": "materials",
    "请求上限已达到": "limit",
    "已达到语义审查批次上限": "limit",
    "服务未就绪，本分组暂停": "skipped",
    "后续批次暂停": "skipped",
    "部分页图未取得有效的结构化回执": "image",
    "当前配置未验证 PDF 图文审查能力": "image",
    "PDF 页图格式或大小无效": "image",
}


def _resolve_code(value: str) -> str:
    if not isinstance(value, str):
        return "unknown"
    if value in _MESSAGES:
        return value
    if re.fullmatch(r"[3-5][0-9]{2}", value):
        return "http_" + value
    match = re.search(r"HTTP[ _]([3-5][0-9]{2})(?![0-9])", value, re.I)
    if match:
        return "http_" + match[1]
    for code, (title, _) in _MESSAGES.items():
        if title in value or value.endswith(title[:-1]):
            return code
    return next((code for phrase, code in _LEGACY.items() if phrase in value), "unknown")


def _message(code: str) -> tuple[str, str]:
    if code in _MESSAGES:
        return _MESSAGES[code]
    status = int(code[5:])
    if status >= 500:
        title, advice = "模型服务暂时异常", "请稍后重试。如持续出现，请核对服务运行状态。"
    elif 300 <= status < 400:
        title, advice = "模型服务要求重定向，已停止请求", "请在模型设置中填写最终服务地址后重试。"
    else:
        title, advice = _HTTP_MESSAGES.get(status, ("模型服务拒绝了请求", _CHECK_INTERFACE))
    return f"{title}（HTTP {status}）。", advice


def diagnostic(code_or_reason: str) -> dict[str, str]:
    """Return fresh, display-safe details for an individual review failure."""
    code = _resolve_code(code_or_reason)
    title, advice = _message(code)
    if code not in {"limit", "findings_limit", "skipped", "no_text", "image"}:
        advice = "本批未取得有效的 AI 复核结果。" + advice
    return {"code": code, "title": title, "advice": advice}


def connection_error(code: str) -> str:
    """A settings request never includes a manuscript or a review batch."""
    title, advice = _message(_resolve_code(code))
    return title + advice + "稿件尚未发送。"


class ReviewFormatError(ValueError):
    """A typed failure with a safe printable message and no offending text."""

    def __init__(self, code: str, *, kind: str = ""):
        self.code = _resolve_code(code)
        self.kind = kind if self.code == "invalid_json" and isinstance(kind,str) and kind in _JSON_CAUSES else ""
        self.detail = _JSON_CAUSES.get(self.kind, "")
        super().__init__(_message(self.code)[0])


_JSON_CAUSES = {
    "unfinished":"模型回复的 JSON 在结束前中断或缺少闭合符号，未采用不完整回执。",
    "trailing":"模型回复包含多个 JSON 值或额外文字，未采用混合回执。",
    "escape":"模型回复的 JSON 字符串转义或换行无效。",
    "fields":"模型回复的 JSON 含重复字段，无法确定应采用的值。",
    "number":"模型回复的 JSON 含无效数值。",
    "unicode":"模型回复的 JSON 含无效的 Unicode 字符。",
    "depth":"模型回复的 JSON 嵌套过深。",
    "syntax":"模型回复的 JSON 语法有误，请核对引号、冒号和分隔符。",
}


def _fields(pairs):
    try:
        return unique_json_fields(pairs)
    except ValueError:
        raise ReviewFormatError("invalid_json",kind="fields") from None


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ReviewFormatError("invalid_json",kind="number")
    return number


def strict_document(text: str):
    """One complete model payload. Report only a predefined cause, never decoded data."""
    try:
        data = json.loads(text,object_pairs_hook=_fields,parse_constant=_finite,parse_float=_finite)
        # The platform recursion budget varies. Our schemas use fewer than
        # ten nested containers; never pass pathological trees downstream.
        stack = [(data, 1)]
        while stack:
            current,depth = stack.pop()
            if depth > 64:
                raise ReviewFormatError("invalid_json",kind="depth")
            children = current.values() if isinstance(current,dict) else current if isinstance(current,list) else ()
            stack.extend((item, depth+1) for item in children if isinstance(item,(dict,list)))
        if "\\u" in text or re.search("[\ud800-\udfff]",text):
            # Avoid passing unpaired escaped surrogates into local JSON caches.
            json.dumps(data,ensure_ascii=False).encode("utf-8")
        return data
    except ReviewFormatError:
        raise
    except json.JSONDecodeError as exc:
        if exc.msg=="Extra data":
            kind = "trailing"
        elif exc.pos>=len(text.rstrip()) or exc.msg.startswith("Unterminated string"):
            kind = "unfinished"
        elif "escape" in exc.msg or "control character" in exc.msg:
            kind = "escape"
        else:
            kind = "syntax"
    except RecursionError:
        kind = "depth"
    except UnicodeError:
        kind = "unicode"
    except (TypeError,ValueError,OverflowError):
        kind = "syntax"
    raise ReviewFormatError("invalid_json",kind=kind)


def _reject_constant(_value):
    raise ValueError()


def read_model_reply(response, size_limit: int, *, catalog: bool = False) -> dict | None:
    """Read exactly one bounded Chat Completions response or optional catalog."""
    length = getattr(response, "length", None)
    if isinstance(length, int) and length > size_limit:
        raise ReviewFormatError("response_too_large")
    raw = response.read(size_limit + 1)
    if len(raw) > size_limit:
        raise ReviewFormatError("response_too_large")
    if isinstance(length, int) and length != len(raw):
        raise ReviewFormatError("incomplete_response")
    if not raw.strip():
        if catalog:
            return None
        raise ReviewFormatError("empty_response")
    try:
        reply = json.loads(raw, object_pairs_hook=unique_json_fields, parse_constant=_reject_constant)
    except (json.JSONDecodeError, UnicodeDecodeError):
        if catalog:
            return None
        raise ReviewFormatError("response_json") from None
    except (ValueError, RecursionError, TypeError):
        raise ReviewFormatError("response_json") from None
    if not isinstance(reply, dict):
        if catalog:
            return None
        raise ReviewFormatError("response_invalid")
    return reply


def first_choice(reply: dict) -> dict:
    choices = reply.get("choices")
    if choices is None or choices == []:
        raise ReviewFormatError("missing_choices")
    if not isinstance(choices, list) or not isinstance(choices[0], dict):
        raise ReviewFormatError("response_invalid")
    return choices[0]


def unwrap_review_text(text: str) -> str:
    """Allow a BOM and one outer JSON/plain code fence. Never search prose for JSON."""
    if text is None:
        raise ReviewFormatError("missing_content")
    if not isinstance(text, str):
        raise ReviewFormatError("content_type")
    text = text.strip().removeprefix("\ufeff").strip()
    if text.startswith(("```", "~~~")) and text.endswith(text[:3]):
        text = text[3:-3].strip()
        if text[:4].lower() == "json":
            text = text[4:].strip()
        text = text.removeprefix("\ufeff").strip()
    if not text:
        raise ReviewFormatError("empty_text")
    return text


def parse_findings(text: str, *, full: bool = False) -> list:
    return parse_review(text, full=full)["findings"]


def parse_review(text: str, *, full: bool = False) -> dict:
    """Check the envelope only. Candidate evidence is verified separately."""
    text = unwrap_review_text(text)
    data = strict_document(text)
    if not isinstance(data, dict):
        raise ReviewFormatError("root_type")
    if "findings" not in data:
        raise ReviewFormatError("missing_findings")
    rows = data["findings"]
    if not isinstance(rows, list):
        raise ReviewFormatError("findings_type")
    # The service response is already byte-bounded in read_model_reply.
    # Preserve the original response contract on legacy checkpoint replay.
    if not full and len(rows) > 30:
        raise ReviewFormatError("too_many_findings")
    return data
