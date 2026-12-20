"""离线比较用户提交的 Codex 与 CodeBuddy 账单。

用法::

    python3 -m cb_baton.compare_costs < bills.json

stdin 必须是一个非空 JSON 数组。每条记录必须且只能包含以下六个字段：
``pair_id``、``currency``、``direct_codex``、``delegated_codex``、
``codebuddy``、``same_acceptance``。三个金额都是同币种账单的非负十进制
字符串且必须全部显式提供；``same_acceptance`` 必须是布尔值 ``true``。
重复的 ``pair_id`` 和混币输入会被拒绝。

报告只包含聚合结果，不包含原始记录。金额和比例用十进制字符串输出；
``weighted_ratio`` 为 ``net_savings / total_direct_codex``，
``weighted_ratio_percent`` 为该比例乘以 100。直接侧基线为零时两者均为
``null``。输入来源被明确标记为用户提交的非自动账单；本模块只使用
stdin/stdout/stderr，不读写文件，也不访问网络。
"""

from __future__ import annotations

import json
import re
import sys
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, TextIO

SOURCE = "user_submitted_non_automated_billing"
SOURCE_LABEL = "用户提交的非自动账单"
AUTOMATED_BILLING = False

REQUIRED_FIELDS = frozenset(
    {
        "pair_id",
        "currency",
        "direct_codex",
        "delegated_codex",
        "codebuddy",
        "same_acceptance",
    }
)
AMOUNT_FIELDS = ("direct_codex", "delegated_codex", "codebuddy")

# 输入与精度上限用于把解析和 Decimal 运算限制在可预测的范围内。
MAX_INPUT_BYTES = 1_048_576
MAX_RECORDS = 1_000
MAX_PAIR_ID_CHARS = 128
MAX_CURRENCY_CHARS = 16
MAX_AMOUNT_CHARS = 64
SUM_PRECISION = 200
RATIO_PRECISION = 28

_AMOUNT_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_CURRENCY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,15}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class CostComparisonError(ValueError):
    """输入校验失败；消息只描述规则，不包含用户数据。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _JSONRejected(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _validate_pair_id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_PAIR_ID_CHARS
        or value != value.strip()
        or _CONTROL_RE.search(value) is not None
    ):
        raise CostComparisonError(
            "invalid_pair_id",
            "pair_id 必须是长度受限的非空字符串，且无首尾空白或控制字符",
        )
    return value


def _validate_currency(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > MAX_CURRENCY_CHARS
        or _CURRENCY_RE.fullmatch(value) is None
    ):
        raise CostComparisonError(
            "invalid_currency",
            "currency 必须是长度受限的字母数字币种代码",
        )
    return value.upper()


def _parse_amount(value: Any, field: str) -> Decimal:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_AMOUNT_CHARS
        or _AMOUNT_RE.fullmatch(value) is None
    ):
        raise CostComparisonError(
            "invalid_amount",
            f"{field} 必须是非负十进制金额字符串",
        )
    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError):
        raise CostComparisonError(
            "invalid_amount",
            f"{field} 必须是非负十进制金额字符串",
        ) from None
    if not amount.is_finite() or amount < 0:
        raise CostComparisonError(
            "invalid_amount",
            f"{field} 必须是非负十进制金额字符串",
        )
    return amount


def _format_amount(value: Decimal) -> str:
    if value == 0:
        value = abs(value)
    return format(value, "f")


def _format_ratio_part(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def compare_costs(records: Any) -> dict[str, Any]:
    """校验已解析的 JSON 数组并返回聚合报告。"""

    if not isinstance(records, list):
        raise CostComparisonError("invalid_root", "输入必须是 JSON 数组")
    if not records:
        raise CostComparisonError("empty_input", "至少需要一条账单记录")
    if len(records) > MAX_RECORDS:
        raise CostComparisonError("too_many_records", "账单记录数量超过限制")

    seen_pair_ids: set[str] = set()
    expected_currency: str | None = None

    with localcontext() as context:
        context.prec = SUM_PRECISION
        direct_total = Decimal(0)
        delegated_total = Decimal(0)
        codebuddy_total = Decimal(0)

        for record in records:
            if not isinstance(record, dict):
                raise CostComparisonError("invalid_record", "每条记录必须是 JSON 对象")
            if set(record.keys()) != REQUIRED_FIELDS:
                raise CostComparisonError(
                    "invalid_fields",
                    "每条记录必须且只能包含 pair_id、currency、direct_codex、"
                    "delegated_codex、codebuddy、same_acceptance 六个字段",
                )

            pair_id = _validate_pair_id(record["pair_id"])
            if pair_id in seen_pair_ids:
                raise CostComparisonError("duplicate_pair_id", "存在重复的 pair_id")
            seen_pair_ids.add(pair_id)

            currency = _validate_currency(record["currency"])
            if expected_currency is None:
                expected_currency = currency
            elif currency != expected_currency:
                raise CostComparisonError(
                    "mixed_currency",
                    "存在不同币种，拒绝混币汇总",
                )

            if record["same_acceptance"] is not True:
                raise CostComparisonError(
                    "acceptance_not_confirmed",
                    "same_acceptance 必须为布尔值 true",
                )

            direct_total += _parse_amount(record["direct_codex"], "direct_codex")
            delegated_total += _parse_amount(
                record["delegated_codex"], "delegated_codex"
            )
            codebuddy_total += _parse_amount(record["codebuddy"], "codebuddy")

        net_savings = direct_total - delegated_total - codebuddy_total

    weighted_ratio: str | None
    weighted_ratio_percent: str | None
    if direct_total == 0:
        weighted_ratio = None
        weighted_ratio_percent = None
    else:
        with localcontext() as context:
            context.prec = RATIO_PRECISION
            ratio = net_savings / direct_total
            percent = ratio * Decimal(100)
        weighted_ratio = _format_ratio_part(ratio)
        weighted_ratio_percent = _format_ratio_part(percent)

    assert expected_currency is not None
    return {
        "source": SOURCE,
        "source_label": SOURCE_LABEL,
        "automated_billing": AUTOMATED_BILLING,
        "currency": expected_currency,
        "pair_count": len(seen_pair_ids),
        "total_direct_codex": _format_amount(direct_total),
        "total_delegated_codex": _format_amount(delegated_total),
        "total_codebuddy": _format_amount(codebuddy_total),
        "net_savings": _format_amount(net_savings),
        "weighted_ratio": weighted_ratio,
        "weighted_ratio_percent": weighted_ratio_percent,
    }


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _JSONRejected("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> Any:
    raise _JSONRejected("invalid_json")


def _decode_input(raw: str | bytes) -> str:
    if isinstance(raw, bytes):
        if len(raw) > MAX_INPUT_BYTES:
            raise CostComparisonError("input_too_large", "输入超过大小限制")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise CostComparisonError(
                "invalid_encoding",
                "输入必须是有效的 UTF-8 文本",
            ) from None
    if isinstance(raw, str):
        if len(raw) > MAX_INPUT_BYTES:
            raise CostComparisonError("input_too_large", "输入超过大小限制")
        try:
            byte_length = len(raw.encode("utf-8"))
        except UnicodeEncodeError:
            raise CostComparisonError(
                "invalid_encoding",
                "输入必须是有效的 UTF-8 文本",
            ) from None
        if byte_length > MAX_INPUT_BYTES:
            raise CostComparisonError("input_too_large", "输入超过大小限制")
        return raw
    raise CostComparisonError("invalid_input", "输入必须是 UTF-8 文本或字节")


def compare_json(raw: str | bytes) -> dict[str, Any]:
    """在限制内解析 JSON 文本并返回聚合报告。"""

    text = _decode_input(raw)
    if not text.strip():
        raise CostComparisonError("empty_input", "输入为空")
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except _JSONRejected as exc:
        if exc.code == "duplicate_json_key":
            raise CostComparisonError(
                "duplicate_json_key",
                "JSON 对象包含重复字段",
            ) from None
        raise CostComparisonError(
            "invalid_json",
            "输入不是有效的 JSON",
        ) from None
    except (json.JSONDecodeError, ValueError, RecursionError, TypeError):
        raise CostComparisonError("invalid_json", "输入不是有效的 JSON") from None
    return compare_costs(parsed)


def _read_bounded(stream: Any) -> str | bytes:
    source = getattr(stream, "buffer", stream)
    try:
        data = source.read(MAX_INPUT_BYTES + 1)
    except Exception:
        raise CostComparisonError("input_read_failed", "无法读取标准输入") from None
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        if len(raw) > MAX_INPUT_BYTES:
            raise CostComparisonError("input_too_large", "输入超过大小限制")
        return raw
    if isinstance(data, str):
        if len(data) > MAX_INPUT_BYTES:
            raise CostComparisonError("input_too_large", "输入超过大小限制")
        return data
    raise CostComparisonError("invalid_input", "标准输入必须是 UTF-8 文本")


def _emit(stream: TextIO, payload: dict[str, Any]) -> None:
    line = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    stream.write(line + "\n")
    stream.flush()


def main(
    stdin: Any = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """读取 stdin，向 stdout 输出报告，或向 stderr 输出安全错误。"""

    input_stream = sys.stdin if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    error_stream = sys.stderr if stderr is None else stderr

    try:
        report = compare_json(_read_bounded(input_stream))
    except CostComparisonError as exc:
        try:
            _emit(error_stream, {"error": {"code": exc.code, "message": exc.message}})
        except Exception:
            pass
        return 2
    except Exception:
        try:
            _emit(
                error_stream,
                {
                    "error": {
                        "code": "internal_error",
                        "message": "内部错误，未输出输入数据",
                    }
                },
            )
        except Exception:
            pass
        return 1

    try:
        _emit(output_stream, report)
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
