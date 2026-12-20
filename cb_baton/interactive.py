"""Strict opt-in structured question contract for interactive runs.

When a caller explicitly sends ``interactive=true``, the bridge appends a
small contract to the task prompt.  The model may then end a turn with a
single fenced ``baton-question`` JSON block when it genuinely needs user
input.  Only that exact opt-in path parses the block and pauses the run in
``needs_input``; ordinary runs never interpret model output as questions.

The parser is deliberately small and fail-closed: one block at most, bounded
JSON/text/option sizes, no extra fields, and answers can only be delivered by
``cb_answer`` for the current question.  Questions are never tool-approval
requests; permission requests still go through the normal native/hybrid
approval path.
"""

from __future__ import annotations

import json
import re
from typing import Any

QUESTION_FENCE = "baton-question"
MAX_OPTIONS = 12
MAX_QUESTION_TEXT_CHARS = 2000
MAX_OPTION_ID_CHARS = 120
MAX_OPTION_LABEL_CHARS = 200
MAX_ANSWER_CHARS = 4000
_QUESTION_BLOCK_RE = re.compile(
    r"```baton-question[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL
)
_OPEN_FENCE_RE = re.compile(r"```baton-question(?=[ \t\r\n]|$)")
_GENERIC_FENCE_RE = re.compile(
    r"```(?:json|question)[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL
)
_ALLOWED_KEYS = frozenset({"question", "options", "allow_free_text"})


class QuestionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _has_control(value: str, *, allow_newline: bool = False) -> bool:
    for ch in value:
        code = ord(ch)
        if code == 127:
            return True
        if code < 32 and not (allow_newline and ch in "\n\r\t"):
            return True
    return False


def build_contract(*, max_json_chars: int = 4000) -> str:
    """Return the exact contract text appended to interactive prompts."""
    return "\n".join(
        [
            "",
            "[CodeBuddy Baton 交互式问答约定]",
            "仅当完成任务确实需要用户提供信息或做选择时，才在本轮最终回复中输出一个且仅一个如下格式的 fenced JSON 块；不需要用户输入时不要输出此块：",
            "```baton-question",
            '{"question":"要询问用户的问题","options":[{"id":"a","label":"选项 A"}],"allow_free_text":true}',
            "```",
            f"限制：question 非空且不超过 {MAX_QUESTION_TEXT_CHARS} 字符；options 为 0..{MAX_OPTIONS} 项，每项有唯一非空 id 与 label（label 不超过 {MAX_OPTION_LABEL_CHARS} 字符）；allow_free_text 为布尔值；整个 JSON 不超过 {max_json_chars} 字符；不允许额外字段。",
            "此块只用于向用户提问，不得用于请求、代为批准或绕过任何工具/命令审批；工具和命令审批仍由本地原生确认单独处理。",
        ]
    )


def build_task_prompt(task: str, *, max_json_chars: int = 4000) -> str:
    """Append the explicit interactive contract to the user's task."""
    contract = build_contract(max_json_chars=max_json_chars)
    return task.rstrip() + "\n" + contract


def strip_prompt_contract(text: str, *, max_json_chars: int = 4000) -> str:
    """Remove echoed bridge contract text before parsing model output.

    A model (or an echo-style mock) may quote the appended instructions.  The
    contract contains a format example that must not be mistaken for a real
    question emitted by the model.
    """
    if not isinstance(text, str) or not text:
        return "" if not isinstance(text, str) else text
    contract = build_contract(max_json_chars=max_json_chars)
    return text.replace(contract, "")


def normalize_question(data: Any, *, max_json_chars: int = 4000) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise QuestionError("invalid_question", "问题 JSON 必须是对象")
    normalized_input = dict(data)
    if "type" in normalized_input:
        type_value = normalized_input.pop("type")
        if type_value not in ("question", "baton-question", "baton_question"):
            raise QuestionError("invalid_question", "不支持的问题类型字段")
    data = normalized_input
    keys = set(data.keys())
    if not keys.issubset(_ALLOWED_KEYS) or "question" not in keys:
        raise QuestionError(
            "invalid_question",
            "问题 JSON 只能包含 question/options/allow_free_text 字段",
        )
    question_raw = data.get("question")
    if not isinstance(question_raw, str):
        raise QuestionError("invalid_question", "question 必须是字符串")
    question = question_raw.strip()
    if not question:
        raise QuestionError("invalid_question", "question 不能为空")
    if len(question) > MAX_QUESTION_TEXT_CHARS:
        raise QuestionError(
            "question_too_large",
            f"question 超过 {MAX_QUESTION_TEXT_CHARS} 字符上限",
        )
    if _has_control(question, allow_newline=True):
        raise QuestionError("invalid_question", "question 不能含控制字符")

    allow_free_text = data.get("allow_free_text", True)
    if not isinstance(allow_free_text, bool):
        raise QuestionError("invalid_question", "allow_free_text 必须是布尔值")

    raw_options = data.get("options", [])
    if not isinstance(raw_options, list):
        raise QuestionError("invalid_question", "options 必须是数组")
    if len(raw_options) > MAX_OPTIONS:
        raise QuestionError(
            "question_too_large", f"options 不能超过 {MAX_OPTIONS} 项"
        )
    options: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_options):
        if isinstance(item, str):
            option_id = str(index + 1)
            label = item.strip()
        elif isinstance(item, dict):
            if not set(item.keys()).issubset({"id", "label"}):
                raise QuestionError("invalid_question", "选项只能包含 id/label")
            raw_id = item.get("id")
            raw_label = item.get("label")
            if not isinstance(raw_id, str) or not isinstance(raw_label, str):
                raise QuestionError("invalid_question", "选项 id/label 必须是字符串")
            option_id = raw_id.strip()
            label = raw_label.strip()
        else:
            raise QuestionError("invalid_question", "选项必须是字符串或 id/label 对象")
        if not option_id or len(option_id) > MAX_OPTION_ID_CHARS:
            raise QuestionError("invalid_question", "选项 id 为空或过长")
        if not label or len(label) > MAX_OPTION_LABEL_CHARS:
            raise QuestionError("invalid_question", "选项 label 为空或过长")
        if _has_control(option_id) or _has_control(label):
            raise QuestionError("invalid_question", "选项不能含控制字符")
        if option_id in seen_ids:
            raise QuestionError("invalid_question", "选项 id 必须唯一")
        seen_ids.add(option_id)
        options.append({"id": option_id, "label": label})
    if not options and not allow_free_text:
        raise QuestionError("invalid_question", "没有选项时不能禁止文字回答")
    encoded = json.dumps(
        {"question": question, "options": options, "allow_free_text": allow_free_text},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(encoded) > max_json_chars:
        raise QuestionError(
            "question_too_large", f"问题 JSON 超过 {max_json_chars} 字符上限"
        )
    return {
        "question": question,
        "options": options,
        "allow_free_text": allow_free_text,
    }


def parse_question_block(
    text: str, *, max_json_chars: int = 4000
) -> tuple[dict[str, Any] | None, str]:
    """Return ``(normalized_question_or_None, text_without_block)``."""
    if not isinstance(text, str) or not text:
        return None, "" if not isinstance(text, str) else text
    opens = list(_OPEN_FENCE_RE.finditer(text))
    matches = list(_QUESTION_BLOCK_RE.finditer(text))
    if not opens:
        # Also accept a single bare/JSON-fenced question object when the
        # caller explicitly opted in; anything that is not question-shaped is
        # left as ordinary text.
        generic = list(_GENERIC_FENCE_RE.finditer(text))
        if generic:
            if len(generic) != 1:
                return None, text
            raw_candidate = generic[0].group(1).strip()
            try:
                data_candidate = json.loads(raw_candidate)
            except (ValueError, TypeError):
                return None, text
            if not isinstance(data_candidate, dict) or "question" not in data_candidate:
                return None, text
            if len(raw_candidate) > max_json_chars:
                raise QuestionError(
                    "question_too_large",
                    f"问题 JSON 超过 {max_json_chars} 字符上限",
                )
            normalized = normalize_question(
                data_candidate, max_json_chars=max_json_chars
            )
            cleaned = (
                text[: generic[0].start()] + text[generic[0].end() :]
            ).strip()
            return normalized, cleaned
        stripped = text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                bare = json.loads(stripped)
            except (ValueError, TypeError):
                return None, text
            if isinstance(bare, dict) and "question" in bare:
                if len(stripped) > max_json_chars:
                    raise QuestionError(
                        "question_too_large",
                        f"问题 JSON 超过 {max_json_chars} 字符上限",
                    )
                return (
                    normalize_question(bare, max_json_chars=max_json_chars),
                    "",
                )
        return None, text
    if len(opens) != len(matches) or len(matches) != 1:
        raise QuestionError(
            "invalid_question", "只允许输出一个完整闭合的 baton-question JSON 块"
        )
    match = matches[0]
    raw = match.group(1).strip()
    if len(raw) > max_json_chars:
        raise QuestionError(
            "question_too_large", f"问题 JSON 超过 {max_json_chars} 字符上限"
        )
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise QuestionError("invalid_question", f"问题 JSON 无法解析: {exc.__class__.__name__}")
    normalized = normalize_question(data, max_json_chars=max_json_chars)
    cleaned = (text[: match.start()] + text[match.end() :]).strip()
    return normalized, cleaned


def _option_match(question: dict[str, Any], raw: Any) -> dict[str, str] | None:
    options = question.get("options", [])
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        if 1 <= raw <= len(options):
            return options[raw - 1]
        return None
    if not isinstance(raw, str):
        return None
    needle = raw.strip()
    if not needle:
        return None
    for option in options:
        if needle == option["id"]:
            return option
    for option in options:
        if needle == option["label"]:
            return option
    if needle.isdigit():
        index = int(needle)
        if 1 <= index <= len(options):
            return options[index - 1]
    return None


def resolve_answer(
    question: dict[str, Any],
    *,
    answer: Any = None,
    option: Any = None,
    text: Any = None,
) -> dict[str, Any]:
    """Validate an answer against the current question only."""
    if option is not None and text is not None:
        raise QuestionError("invalid_params", "option 与 text 不能同时提供")
    if answer is not None and (option is not None or text is not None):
        raise QuestionError("invalid_params", "answer 不能与 option/text 同时提供")
    if option is not None:
        matched = _option_match(question, option)
        if matched is None:
            raise QuestionError("invalid_answer", "回答不匹配当前问题的任何选项")
        return {
            "kind": "option",
            "option_id": matched["id"],
            "option_label": matched["label"],
            "display": f"{matched['label']} (id={matched['id']})",
        }
    if text is not None:
        value = text
        if not isinstance(value, str):
            raise QuestionError("invalid_params", "text 必须是字符串")
        if not question.get("allow_free_text", False):
            raise QuestionError("free_text_not_allowed", "当前问题不允许文字回答")
    elif answer is not None:
        if not isinstance(answer, str):
            raise QuestionError("invalid_params", "answer 必须是字符串")
        matched = _option_match(question, answer)
        if matched is not None:
            return {
                "kind": "option",
                "option_id": matched["id"],
                "option_label": matched["label"],
                "display": f"{matched['label']} (id={matched['id']})",
            }
        if not question.get("allow_free_text", False):
            raise QuestionError("invalid_answer", "当前问题只接受给定选项")
        value = answer
    else:
        raise QuestionError("invalid_params", "需要提供 answer、option 或 text")
    trimmed = value.strip()
    if not trimmed:
        raise QuestionError("invalid_answer", "回答不能为空")
    if len(trimmed) > MAX_ANSWER_CHARS:
        raise QuestionError(
            "answer_too_large", f"回答超过 {MAX_ANSWER_CHARS} 字符上限"
        )
    if _has_control(trimmed, allow_newline=True):
        raise QuestionError("invalid_answer", "回答不能含控制字符")
    return {"kind": "text", "text": trimmed, "display": trimmed}


def build_answer_prompt(question: dict[str, Any], resolved: dict[str, Any]) -> str:
    return "\n".join(
        [
            "[CodeBuddy Baton 交互式问答回答]",
            f"问题ID: {question.get('id')}",
            f"问题: {question.get('question')}",
            f"用户回答: {resolved.get('display')}",
            "请基于同一会话的上下文继续完成任务，不要重复已经完成的工作。只有仍确实需要用户输入时，才继续按原 baton-question 约定输出唯一受限 JSON 问题；不要借问答请求或代替任何工具/命令审批。",
        ]
    )
