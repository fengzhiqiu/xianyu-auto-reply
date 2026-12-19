"""只在已建立的闲鱼连接上处理到期任务，不为每条消息创建 sleep 任务。"""

import asyncio

from loguru import logger
from sqlalchemy import select

from common.db.session import async_session_maker
from common.models.xy_account import XYAccount
from common.services.after_sales import Policy, Timer, active_policy, eligible, now_ms


async def claim(db, account_id, chat):
    # 与人工取消、关闭开关串行。发送前提交，避免重连或多实例重复发送。
    policy = await active_policy(db, account_id)
    if not policy:
        return None
    row = await db.get(Timer, (policy.account_pk, chat), with_for_update=True)
    now = now_ms()
    if not row or not row.due or row.due > now:
        return None
    row.due = None
    result = None
    cooling = (
        row.last_attempt and now < row.last_attempt + policy.cooldown_hours * 3600000
    )
    if not cooling and await eligible(db, account_id, row.buyer, row.item, chat):
        row.last_attempt = now
        result = row.buyer, policy.message
    await db.commit()
    return result


async def dispatch(instance, ws):
    async with async_session_maker() as db:
        chats = (
            await db.scalars(
                select(Timer.chat)
                .join(Policy, Timer.account_pk == Policy.account_pk)
                .join(XYAccount, XYAccount.id == Policy.account_pk)
                .where(
                    XYAccount.account_id == instance.cookie_id,
                    Policy.enabled.is_(True),
                    Timer.due <= now_ms(),
                )
                .order_by(Timer.due)
                .limit(20)
            )
        ).all()
    for chat in chats:
        if instance.ws is not ws or getattr(ws, "closed", False):
            return
        async with async_session_maker() as db:
            payload = await claim(db, instance.cookie_id, chat)
        if not payload:
            continue
        buyer, message = payload
        # 非幂等发送：断线或回执不明时不重试，防止同一买家连续收到提示。
        sent = await instance.send_msg(ws, chat, buyer, message)
        if not sent or not sent.get("success"):
            logger.warning("【{}】售后超时提示发送失败", instance.cookie_id)
            continue
        reason = await instance.wait_send_reject_reason(
            sent.get("send_future"), sent.get("mid"), timeout=5
        )
        if reason:
            logger.warning("【{}】售后超时提示被平台拦截", instance.cookie_id)
        else:
            logger.info("【{}】售后超时提示已提交", instance.cookie_id)


async def run(instance, ws):
    while instance.ws is ws:
        # 连接恢复时先让同步消息（尤其是人工回复）进入正常处理流程。
        await asyncio.sleep(10)
        try:
            if instance.ws is ws:
                await dispatch(instance, ws)
        except Exception:  # noqa: BLE001  单次任务异常不能终止整个连接的计时循环
            logger.exception("售后计时检查失败，下一轮继续")
