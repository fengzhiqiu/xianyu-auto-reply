"""Bark presentation only. Never infer a successful delivery from a substring."""
from __future__ import annotations

import asyncio
import re

from loguru import logger

from common.utils.notification_template import render_notification_template

PENDING = {"我已拍下，待付款", "买家已拍下，待付款"}
PAID = {"我已付款，等待你发货", "我已付款，等待您发货", "买家已付款，等待你发货", "买家已付款", "已付款，待发货"}
RECEIVED = {"买家确认收货，交易成功", "你已确认收货，交易成功", "买家已确认收货，交易成功", "我已确认收货，交易成功"}
REFUND = {"我发起了退款申请", "买家发起了退款申请", "买家申请退款", "我申请了退款"}
PLACEHOLDERS = PENDING | PAID | RECEIVED | REFUND | {
    "系统", "系统消息", "买家", "等待你发货", "等待您发货", "记得及时发货",
    "我已付款，请添加自提信息", "付款完成", "发来一条消息", "发来一条新消息", "闲鱼", "闲鱼用户",
}
DEFAULTS = dict(pending="off", paid="off", received="off", success="passive",
                chat="active", system="active", ai="active", refund="active", failure="active", account="active")


def clean(value):
    value = " ".join(str(value or "").split())
    return "" if value.lower() in {"unknown", "未知", "none", "null", "undefined", "0"} else value


def nickname(value, message=""):
    name = clean(value).strip("[]【】")
    if (not name or name in PLACEHOLDERS or name == clean(message).strip("[]【】")
            or name.isdigit() or "*" in name or re.match(r"^(?:买家已|我已|我发起了|等待你|系统提醒)", name)):
        return ""
    return name


def classify(kind, ctx):
    if kind == "delivery":
        result = clean(ctx.get("result"))
        if result == "发货成功" or re.fullmatch(r"多数量发货成功，共发送 [1-9]\d* 个卡券", result):
            return "success"
        return "failure"
    if kind == "account":
        return "account"
    message = clean(ctx.get("message"))
    for group, event in ((REFUND, "refund"), (PENDING, "pending"), (PAID, "paid"), (RECEIVED, "received")):
        if message.strip("[]【】") in group and (message.startswith(("[", "【")) or ctx.get("system")):
            return event
    if ctx.get("system") or (message.startswith("[") and message.endswith("]") and "退款" in message):
        return "system"
    return "ai" if ctx.get("ai_sent") else "chat"


async def lookup(ctx):
    """Use only local, account-scoped records. Never guess a refund amount from another order."""
    from sqlalchemy import select
    from common.db.session import async_session_maker
    from common.models.xy_account import XYAccount
    from common.models.xy_catalog_item import XYCatalogItem
    from common.models.xy_order import XYOrder
    from common.models.auto_reply_message_log import XYAutoReplyMessageLog as Log

    account, item, buyer, chat, order = (clean(ctx.get(k)) for k in
        ("account_id", "item_id", "buyer_id", "chat_id", "order_id"))
    if not account:
        return {}
    info = {}
    async with async_session_maker() as session:
        if order or (item and buyer):
            stmt = select(XYOrder.buyer_fish_nick, XYOrder.buyer_nick, XYOrder.item_snapshot,
                          XYOrder.item_id, XYOrder.buyer_id).where(XYOrder.account_id == account)
            if order:
                stmt = stmt.where(XYOrder.order_no == order)
            else:
                stmt = stmt.where(XYOrder.item_id == item, XYOrder.buyer_id == buyer)
            row = (await session.execute(stmt.order_by(XYOrder.id.desc()).limit(1))).first()
            if row and (not buyer or not row.buyer_id or buyer == row.buyer_id) and (not item or item == row.item_id):
                item = item or row.item_id
                info["nick"] = nickname(row.buyer_fish_nick) or nickname(row.buyer_nick)
                snap = row.item_snapshot if isinstance(row.item_snapshot, dict) else {}
                info["snapshot"] = clean(snap.get("title")) or clean(snap.get("item_title"))
        if item:
            info["item"] = item
            info["title"] = await session.scalar(select(XYCatalogItem.title).join(
                XYAccount, XYAccount.id == XYCatalogItem.account_pk).where(
                XYAccount.account_id == account, XYCatalogItem.item_id == item).limit(1))
        if buyer and chat and not info.get("nick") and not nickname(ctx.get("buyer_nick"), ctx.get("message")):
            rows = await session.execute(select(Log.sender_user_name, Log.source_message).where(
                Log.account_id == account, Log.sender_user_id == buyer, Log.chat_id == chat,
                Log.decision_reason != "system_message").order_by(Log.id.desc()).limit(12))
            for name, message in rows:
                if nickname(name, message):
                    info["history"] = nickname(name, message)
                    break
    return info


def compose(event, ctx, config, info):
    buyer = clean(ctx.get("buyer_id"))
    item = clean(info.get("item")) or clean(ctx.get("item_id"))
    nick = (info.get("nick") or nickname(ctx.get("buyer_nick"), ctx.get("message")) or
            info.get("history") or ("买家·" + buyer[-4:] if buyer else "买家"))
    aliases = config.get("item_aliases")
    alias = aliases.get(item) if item and isinstance(aliases, dict) else ""
    product = clean(alias) or clean(info.get("title")) or info.get("snapshot") or ("商品·" + item[-4:] if item else "")
    if len(product) > 32:
        product = product[:31] + "…"
    amount, qty = clean(ctx.get("amount")), clean(ctx.get("quantity"))
    price = " · " + amount if amount else ""
    goods = "📦 " + product if product else ""
    if goods and qty:
        goods += " × " + qty
    lines = [goods, "👤 " + nick]
    if event == "success":
        title = "✅ 自动发货成功" + price
    elif event == "failure":
        reason = clean(ctx.get("result")) or "未返回发货结果"
        title = ("🚨 自动发货失败" if "失败" in reason and "成功" not in reason else "⚠️ 发货需核实") + price
        lines.append(reason)
    elif event == "account":
        title = clean(ctx.get("title")) or "⚠️ 闲鱼账号提醒"
        lines = [ctx.get("detail"), ctx.get("verification_info")]
    elif event == "system":
        title = "闲鱼 · 交易动态"
        lines = [ctx.get("message"), goods]
        if info.get("nick") or info.get("history"):
            lines.append("👤 " + nick)
    elif event in {"chat", "ai"}:
        title = "💬 " + nick
        lines = [ctx.get("message"), goods]
    else:
        title = {"refund": "⚠️ 收到退款申请", "pending": "待付款", "paid": "已付款，待发货",
                 "received": "买家已确认收货"}[event] + price
        if event == "refund":
            lines.append("请前往闲鱼查看退款申请")
    remark = clean(ctx.get("account_remark"))
    if remark:
        lines.append(remark)
    elif event == "account" and clean(ctx.get("account_id")):
        lines.append("账号·" + clean(ctx["account_id"])[-4:])
    return title, "\n".join(x for x in lines if x), nick


_batches = {}
_tasks = set()


async def send_event(dispatch, notification, config, kind, ctx):
    event = classify(kind, ctx)
    if event == "success" and ctx.get("partial_send"):
        return False  # The handler already issued a partial failure alert.
    options = config.get("bark_events")
    mode = options.get(event) if isinstance(options, dict) else None
    if mode not in ("off", "active", "passive"):
        mode = DEFAULTS[event]
    if mode == "off":
        return False
    info = {}
    if kind != "account":
        try:
            info = await asyncio.wait_for(lookup(ctx), timeout=1.5)
        except Exception as exc:
            logger.warning("Bark 本地资料查询失败，使用消息信息：{}", type(exc).__name__)
    title, body, nick = compose(event, ctx, config, info)
    custom = config.get(kind + "_template")
    if custom:
        body = render_notification_template(config, kind, dict(ctx, buyer_nick=nick), body)
    payload = dict(config, title=title, _bark_mode=mode)
    ids = tuple(clean(ctx.get(k)) for k in ("account_id", "buyer_id", "chat_id", "item_id"))
    channel = notification.get("channel_id")
    if (event not in {"chat", "ai"} or custom or not channel or not all(ids)
            or config.get("merge_chat", True) is False):
        return await dispatch("bark", payload, body)

    # Fixed window, not a sliding debounce. Never hold up auto-reply or delivery.
    key = (asyncio.get_running_loop(), channel, *ids, mode, config.get("device_key"))
    if key in _batches:
        _batches[key].append(ctx.get("message", ""))
        return False
    messages = _batches[key] = [ctx.get("message", "")]

    async def flush():
        try:
            await asyncio.sleep(8)
        finally:
            _batches.pop(key, None)
        merged = dict(ctx, message="\n".join(messages))
        _, content, _ = compose(event, merged, config, dict(info, nick=nick))
        try:
            await dispatch("bark", payload, content)
        except Exception as exc:
            logger.warning("Bark 合并通知失败：{}", type(exc).__name__)

    task = asyncio.create_task(flush())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return False  # queued, not confirmed by Bark
