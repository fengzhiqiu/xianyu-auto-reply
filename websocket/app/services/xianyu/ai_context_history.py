"""合并 AI 历史与实际消息日志，区分生成内容、发送结果和店主回复。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from common.utils.time_utils import BEIJING_TZ

NOISY_SYSTEM_MESSAGES = frozenset({
    "AI正在帮你回复消息，不错过每笔订单", "发来一条消息", "发来一条新消息",
    "有蚂蚁森林能量可领", "查看商品详情", "温馨提醒：商品信息近期有过变更",
})


def local_time(value: Any, *, ai_time: bool = False) -> datetime | None:
    """把真实时间统一成北京时间；AI 历史的无时区时间按其现有 UTC 写入路径解释。"""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        if not ai_time:
            return value
        value = value.replace(tzinfo=UTC)
    return value.astimezone(BEIJING_TZ).replace(tzinfo=None)


def message_text(value: Any) -> str:
    """规范化日志或历史中的文本，空值返回空字符串。"""
    return str(value).strip() if value is not None else ""


def system_text(value: Any) -> str:
    """去除平台交易提示外层方括号，不做关键词包含推断。"""
    return message_text(value).strip("[] ")


def sent_successfully(record: Mapping[str, Any]) -> bool:
    """只有处理与发送结果都明确成功，才把自动回复视为已送达。"""
    return record.get("process_status") == "success" and record.get("send_status") == "success"


def is_delivery(record: Mapping[str, Any]) -> bool:
    """识别自动发货尝试；该标签本身不代表发货成功。"""
    return "auto_delivery" in (record.get("reply_strategy"), record.get("decision_reason"))


@dataclass
class _HistoryEntry:
    """内部历史条目；完整文本用于去重，展示时才截取长度。"""

    role: str
    text: str
    label: str
    time: datetime | None
    position: int
    origin: str
    removed: bool = False


def merge_chat_history(
    fallback: Sequence[Mapping[str, Any]], records: Sequence[Mapping[str, Any]],
    current_message: str, pinned_delivery: Mapping[str, Any] | None = None,
) -> str:
    """合并两类真实历史并消除重复；发送失败内容不作为店主回复，当前消息置于最后。"""
    entries: list[_HistoryEntry] = []
    for message in fallback:
        role, text = message.get("role"), message_text(message.get("content"))
        if role not in {"user", "assistant"} or not text:
            continue
        label = "user" if role == "user" else "assistant(历史AI生成，发送结果未核实)"
        entries.append(_HistoryEntry(
            role, text, label, local_time(message.get("created_at"), ai_time=True), len(entries), "ai",
        ))

    def add_log(role: str, text: str, label: str, record: Mapping[str, Any], *, discard=False) -> None:
        """匹配最近的一条同内容 AI 历史，避免重复或把失败回复留在回退历史中。"""
        timestamp = local_time(record.get("created_at"))
        matches = [entry for entry in entries if (
            entry.origin == "ai" and not entry.removed and entry.role == role and entry.text == text
            # MySQL DATETIME 可能丢失微秒；同一秒内不能因精度差异漏掉失败回复。
            and (entry.time is None or timestamp is None
                 or entry.time.replace(microsecond=0) <= timestamp.replace(microsecond=0))
        )]
        if matches:
            match = min(matches, key=lambda entry: (
                abs((entry.time - timestamp).total_seconds())
                if entry.time is not None and timestamp is not None else entry.position
            ))
            match.removed = True
            # AI 入库先于处理完成日志；保留原消息发生时间，避免把回复移到下一轮之后。
            timestamp = match.time or timestamp
        if not discard:
            entries.append(_HistoryEntry(role, text, label, timestamp, len(entries), "log"))

    combined_records = list(records)
    if pinned_delivery and all(row.get("id") != pinned_delivery.get("id") for row in records):
        combined_records.append(pinned_delivery)
    combined_records.sort(key=lambda row: (local_time(row.get("created_at")) or datetime.min, row.get("id") or 0))
    for record in combined_records:
        source, reply = message_text(record.get("source_message")), message_text(record.get("reply_text"))
        reason = record.get("decision_reason")
        if is_delivery(record):
            if reply:
                # 仅在交易摘要中体现发送结果，卡密和订单号不进入模型历史。
                add_log("assistant", reply, "", record, discard=True)
        elif reason == "self_message":
            if source:
                add_log("assistant", source, "assistant(店主本人回复)", record)
        elif reason in {"system_message", "auto_delivery_trigger"}:
            if source and system_text(source) not in NOISY_SYSTEM_MESSAGES:
                add_log("system", source, "system(平台提示)", record)
        else:
            if source:
                add_log("user", source, "user", record)
            if reply:
                add_log("assistant", reply, "assistant", record, discard=not sent_successfully(record))

    entries = [entry for entry in entries if not entry.removed]
    entries.sort(key=lambda entry: (entry.time or datetime.min, entry.position))
    current = message_text(current_message)
    # 当前消息由调用方单独附加，保留此前轮次的重复提问。
    if current:
        for index in range(len(entries) - 1, -1, -1):
            if entries[index].role == "user" and entries[index].text == current:
                entries.pop(index)
                break
    delivery_texts = {message_text(row.get("reply_text")) for row in combined_records if is_delivery(row)}
    return "\n".join(f"{entry.label}: {entry.text[:800]}" for entry in entries[-20:]
                     if entry.text not in delivery_texts)
