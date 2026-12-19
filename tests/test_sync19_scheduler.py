"""Run with scheduler on PYTHONPATH, without starting the scheduler."""

import unittest
from datetime import timedelta
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.services.scheduler.delivery_timeout_task import DeliveryTimeoutTask
from app.services.scheduler.rate_task import RateTask
from common.models.auto_reply_message_log import XYAutoReplyMessageLog as Log
from common.models.xy_order import XYOrder
from common.utils.time_utils import get_beijing_now_naive


class SchedulerRegression(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            for model in (Log, XYOrder):
                await conn.run_sync(model.__table__.create)

    async def test_historical_orders_never_back_rated(self):
        now = get_beijing_now_naive()
        async with self.sessions() as session:
            for i, (placed, state, rated, account) in enumerate(
                [
                    (now, "completed", False, "a"),
                    (now, "shipped", False, "a"),
                    (now - timedelta(days=1), "completed", False, "a"),
                    (None, "completed", False, "a"),
                    (now, "completed", True, "a"),
                    (now, "refunded", False, "a"),
                    (now, "completed", False, "b"),
                ],
                1,
            ):
                session.add(
                    XYOrder(
                        id=i,
                        owner_id=1,
                        order_no=str(i),
                        account_id=account,
                        placed_at=placed,
                        status=state,
                        is_rated=rated,
                    )
                )
            await session.commit()
            orders = await RateTask()._get_pending_rate_orders(session, "a")
            self.assertEqual({order.id for order in orders}, {1, 2})

    async def test_batch_timeout_respects_late_ack_and_replay(self):
        task = DeliveryTimeoutTask()
        task.BATCH_SIZE = 1
        async with self.sessions() as session:
            for i in range(1, 8):
                session.add(
                    Log(
                        id=i,
                        account_id="a",
                        chat_id="c",
                        sender_user_id="b",
                        created_at=get_beijing_now_naive()
                        - timedelta(minutes=1 if i == 5 else 10),
                        reply_strategy="ai" if i == 4 else "auto_delivery",
                        send_status={6: "success", 7: "failed"}.get(i, "unknown"),
                    )
                )
            await session.commit()
            execute = session.execute

            async def late_ack(stmt, *args, **kwargs):
                if stmt.is_update:
                    await execute(
                        update(Log).where(Log.id == 1).values(send_status="success")
                    )
                return await execute(stmt, *args, **kwargs)

            session.execute = late_ack
            self.assertEqual(await task._mark_unknown_as_timeout(session), 2)
            self.assertEqual(await task._mark_unknown_as_timeout(session), 0)
            self.assertEqual(
                list(await session.scalars(select(Log.send_status).order_by(Log.id))),
                [
                    "success",
                    "timeout",
                    "timeout",
                    "unknown",
                    "unknown",
                    "success",
                    "failed",
                ],
            )
