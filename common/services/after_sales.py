"""售后托管设置和持久化计时。时间均为 Unix 毫秒，不依赖容器时区。"""

import re
import time

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    BigInteger,
    Boolean,
    Index,
    Integer,
    String,
    Text,
    func,
    select,
    update,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from common.db.base_class import Base
from common.models.xy_account import XYAccount
from common.models.xy_order import XYOrder


class Settings(BaseModel):
    model_config = ConfigDict(
        from_attributes=True, str_strip_whitespace=True, extra="forbid"
    )
    enabled: bool = False
    wait_minutes: int = Field(5, ge=1, le=1440, strict=True)
    cooldown_hours: int = Field(24, ge=1, le=720, strict=True)
    message: str = Field(
        "您好呀～消息已经收到啦，我现在暂时不在线，看到消息后会尽快回复您，您可以先把遇到的问题发给我，感谢您的理解与耐心等待 😊",
        min_length=1,
        max_length=500,
    )


class Policy(Base):
    __tablename__ = "xy_after_sales_settings"
    # 按账号主键隔离。删除后重新添加同名账号不会继承旧任务。
    account_pk: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean)
    wait_minutes: Mapped[int] = mapped_column(Integer)
    cooldown_hours: Mapped[int] = mapped_column(Integer)
    message: Mapped[str] = mapped_column(Text)
    enabled_at: Mapped[int] = mapped_column(BigInteger)


class Timer(Base):
    __tablename__ = "xy_after_sales_timers"
    __table_args__ = (Index("idx_after_sales_due", "account_pk", "due"),)
    account_pk: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat: Mapped[str] = mapped_column(String(100), primary_key=True)
    buyer: Mapped[str] = mapped_column(String(64), default="")
    item: Mapped[str] = mapped_column(String(64), default="")
    due: Mapped[int | None] = mapped_column(BigInteger)
    last_event: Mapped[int] = mapped_column(BigInteger, default=0)
    last_attempt: Mapped[int] = mapped_column(BigInteger, default=0)


def now_ms():
    return time.time_ns() // 1_000_000


async def save_settings(db, pk, settings):
    # 与排队、取消、领取按同一顺序加锁，防止并发创建或关闭后遗留任务。
    await db.scalar(select(XYAccount.id).where(XYAccount.id == pk).with_for_update())
    policy = await db.get(Policy, pk, with_for_update=True, populate_existing=True)
    if not policy:
        policy = Policy(account_pk=pk, enabled_at=0)
        db.add(policy)
    if settings.enabled and not policy.enabled:
        policy.enabled_at = now_ms()
    for key, value in settings.model_dump().items():
        setattr(policy, key, value)
    if not settings.enabled:
        await db.execute(update(Timer).where(Timer.account_pk == pk).values(due=None))
    await db.commit()


async def active_policy(db, account_id, *, lock=True):
    stmt = (
        select(Policy)
        .join(XYAccount, XYAccount.id == Policy.account_pk)
        .where(
            XYAccount.account_id == account_id,
            Policy.enabled.is_(True),
            XYAccount.status.notin_(("inactive", "disabled", "suspended", "deleted")),
        )
    )
    return await db.scalar(
        stmt.with_for_update().execution_options(populate_existing=True)
        if lock
        else stmt
    )


async def eligible(db, account_id, buyer, item, chat):
    order = (
        await db.execute(
            select(XYOrder.status, XYOrder.chat_id)
            .where(
                XYOrder.account_id == account_id,
                XYOrder.buyer_id == buyer,
                XYOrder.item_id == item,
            )
            .order_by(
                func.coalesce(XYOrder.placed_at, XYOrder.created_at).desc(),
                XYOrder.id.desc(),
            )
            .limit(1)
        )
    ).first()
    return bool(
        order
        and (not order.chat_id or order.chat_id.split("@")[0] == chat)
        and order.status
        in {
            "pending_ship",
            "pending",
            "paid",
            "shipped",
            "completed",
            "refunding",
            "待发货",
            "已付款",
            "已发货",
            "交易成功",
            "交易完成",
            "退款中",
        }
    )


_CLOSING = re.compile(
    r"(?:好[的哒嘞滴啊哦呢呀啦]?|行|嗯|哦|收到[了啦]?|明白了?|知道了|解决了|可以了|"
    r"谢谢[你您啦哦哈呀]?|多谢|感谢[您你]?|辛苦了|不用了|再见|拜拜|ok+|👌|🙏)+",
    re.IGNORECASE,
)


def needs_acknowledgement(text: str) -> bool:
    # 结束语只做整句匹配，“谢谢，但还是打不开”仍然需要处理。
    value = re.sub(r"[\s,，。!！.~～、]+", "", text)
    if not value or re.fullmatch(r"[\[【].*[\]】]", value):
        return False
    return len(value) > 40 or not _CLOSING.fullmatch(value)


async def enqueue(db, account_id, chat, buyer, item, text, event_ms, plain):
    """None 走原回复流程。售后即使处于冷却期也不回落到 AI 或默认回复。"""
    if not all((account_id, chat, buyer, item)):
        return None
    # 不为售前消息持锁，避免在调用模型期间阻塞人工取消。
    policy = await active_policy(db, account_id, lock=False)
    if not policy or not await eligible(db, account_id, buyer, item, chat):
        return None
    if not plain or not needs_acknowledgement(text):
        return "after_sales_ignored"
    policy = await active_policy(db, account_id)
    if not policy:
        return None
    now = now_ms()
    event_ms = min(event_ms or now, now)
    if event_ms < policy.enabled_at:
        return "after_sales_old"
    row = await db.get(Timer, (policy.account_pk, chat), with_for_update=True)
    if not row:
        row = Timer(
            account_pk=policy.account_pk, chat=chat, last_attempt=0, last_event=0
        )
        db.add(row)
    if event_ms <= row.last_event:
        return "after_sales_old"
    row.last_event = event_ms
    if row.due is not None:
        reason = "after_sales_pending"
    elif (
        row.last_attempt
        and event_ms < row.last_attempt + policy.cooldown_hours * 3600000
    ):
        reason = "after_sales_cooldown"
    else:
        row.buyer, row.item = buyer, item
        row.due = event_ms + policy.wait_minutes * 60000
        reason = "after_sales_wait"
    await db.commit()
    return reason


async def cancel(account_id, chat, event_ms=None):
    """卖家先于买家任务入库时也保留时间戳，防止乱序消息重新排队。"""
    if not chat:
        return
    from common.db.session import async_session_maker

    try:
        async with async_session_maker() as db:
            policy = await active_policy(db, account_id)
            if not policy:
                return
            chat = chat.split("@")[0]
            event_ms = min(event_ms or now_ms(), now_ms())
            row = await db.get(Timer, (policy.account_pk, chat), with_for_update=True)
            if not row:
                db.add(
                    Timer(account_pk=policy.account_pk, chat=chat, last_event=event_ms)
                )
            elif event_ms >= row.last_event:
                row.due = None
                row.last_event = event_ms
            await db.commit()
    except (SQLAlchemyError, TimeoutError):
        logger.exception("售后计时取消失败，保留原消息处理流程")
