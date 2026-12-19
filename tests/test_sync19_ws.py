"""Offline message history and duplicate delivery checks for the websocket process."""

import unittest
from types import SimpleNamespace
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.services.xianyu.ai_reply_context import build_enriched_context
from app.services.xianyu.auto_delivery_handler import AutoDeliveryHandler
from common.models.auto_reply_message_log import XYAutoReplyMessageLog as Log
from common.models.xy_order import XYOrder


class ContextRegression(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.session.close)

    async def history(self):
        return await build_enriched_context(
            self.session,
            owner_id=1,
            account_id="111",
            chat_id="c",
            buyer_id="222",
            item_id="i",
            current_message="进度",
            fallback_context=[
                dict(role="user", content="之前"),
                dict(role="assistant", content="发送失败"),
                dict(role="user", content="进度"),
            ],
        )

    async def test_savepoint_preserves_outer_session(self):
        from sqlalchemy import text

        history, _ = await self.history()
        self.assertIn("之前", history)
        self.assertNotIn("进度", history)
        self.assertEqual(await self.session.scalar(text("SELECT 1")), 1)

    async def test_refund_and_history_isolation(self):
        async with self.engine.begin() as conn:
            for model in (Log, XYOrder):
                await conn.run_sync(model.__table__.create)
        self.session.add(
            XYOrder(
                id=1,
                account_id="111",
                owner_id=1,
                buyer_id="222",
                item_id="i",
                chat_id="c",
                order_no="private-number",
                status="refunded",
            )
        )
        for i, extra in enumerate(
            [
                dict(
                    source_message="人工答复",
                    decision_reason="self_message",
                    sender_user_id="111",
                ),
                dict(source_message="其他店主", owner_id=2),
                dict(source_message="其他买家", sender_user_id="333"),
                dict(source_message="其他商品", item_id="j"),
                dict(source_message="其他账号", account_id="444"),
                dict(reply_text="发送失败", send_status="failed"),
                dict(
                    reply_text="卡密",
                    reply_strategy="auto_delivery",
                    order_no="private-number",
                ),
                dict(source_message="进度"),
            ],
            1,
        ):
            values = dict(
                id=i,
                owner_id=1,
                account_id="111",
                chat_id="c",
                sender_user_id="222",
                item_id="i",
                process_status="success",
                send_status="success",
            )
            self.session.add(Log(**(values | extra)))
        await self.session.commit()
        history, status = await self.history()
        self.assertIn("已退款", status)
        self.assertIn("人工答复", history)
        for private in ("其他", "卡密", "private-number", "发送失败", "进度"):
            self.assertNotIn(private, history)

    def test_delivery_cooldown_per_order(self):
        handler = AutoDeliveryHandler(
            SimpleNamespace(
                cookie_id="a",
                delivery_sent_orders={},
                last_delivery_time={},
                delivery_cooldown=60,
            )
        )
        self.assertTrue(handler.can_auto_delivery("1"))
        handler.mark_delivery_sent("1")
        self.assertFalse(handler.can_auto_delivery("1"))
        self.assertTrue(handler.can_auto_delivery("2"))

    async def test_real_prompt_keeps_refund_and_suppresses_card(self):
        from unittest.mock import AsyncMock, patch
        from sqlalchemy import event
        from app.services.xianyu import ai_reply_engine as module
        from common.models.ai_chat_message import AIChatMessage

        async with self.engine.begin() as conn:
            for model in (Log, XYOrder, AIChatMessage):
                await conn.run_sync(model.__table__.create)

        def assign_id(mapper, connection, target):
            target.id = 1

        event.listen(AIChatMessage, "before_insert", assign_id)
        self.addCleanup(event.remove, AIChatMessage, "before_insert", assign_id)
        self.session.add(
            Log(
                id=1,
                owner_id=1,
                account_id="111",
                chat_id="c",
                sender_user_id="222",
                item_id="i",
                reply_strategy="auto_delivery",
                reply_text="私密卡号",
                process_status="success",
                send_status="success",
            )
        )
        await self.session.commit()
        engine = module.AIReplyEngine()
        engine.is_ai_enabled = AsyncMock(return_value=True)
        engine.get_ai_settings = AsyncMock(
            return_value=dict(
                ai_enabled=True,
                api_key="offline",
                custom_prompts="[]",
                provider_type="openai",
            )
        )
        engine._call_openai_api = AsyncMock(return_value="已退款")
        engine._save_ai_message_with_retry = AsyncMock()
        item = dict(
            title="资料",
            order_context={
                "match_status": "matched",
                "orders": [{"status_label": "已退款"}],
            },
        )
        with patch.object(module.pause_manager, "is_chat_paused", return_value=False):
            reply = await engine.generate_reply(
                "我的订单怎么样",
                item,
                "c",
                "111",
                "222",
                "i",
                self.session,
                skip_wait=True,
                owner_id=1,
            )
        self.assertEqual(reply, "已退款")
        system, user = engine._call_openai_api.await_args.args[1]
        self.assertIn("必须明确", system["content"])
        self.assertIn("已退款", user["content"])
        self.assertNotIn("私密卡号", user["content"])
        self.assertEqual(user["content"].count("我的订单怎么样"), 1)
