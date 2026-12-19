"""真实 SQLite 事务、可控时钟和模拟 IM，不访问闲鱼、模型或生产数据库。"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services.xianyu import after_sales_worker as worker
from app.services.xianyu import auto_reply_service as service
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from common.services import after_sales as sales


class AfterSalesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.time = 1800000000000
        for target, value in [
            ("common.db.session.async_session_maker", self.sessions),
            (
                "app.services.xianyu.after_sales_worker.async_session_maker",
                self.sessions,
            ),
            (
                "app.services.xianyu.auto_reply_service.async_session_maker",
                self.sessions,
            ),
            ("common.services.after_sales.now_ms", lambda: self.time),
            ("app.services.xianyu.after_sales_worker.now_ms", lambda: self.time),
        ]:
            self.enterContext(patch(target, value))
        async with engine.begin() as conn:
            for table in (sales.Policy.__table__, sales.Timer.__table__):
                await conn.run_sync(table.create)
            for sql in (
                "CREATE TABLE xy_accounts(id INTEGER PRIMARY KEY, account_id TEXT, status TEXT)",
                "INSERT INTO xy_accounts VALUES (1,'a','active'), (2,'b','active')",
                (
                    "CREATE TABLE xy_orders(id INTEGER PRIMARY KEY, account_id TEXT, buyer_id TEXT, "
                    "item_id TEXT, chat_id TEXT, status TEXT, placed_at DATETIME, created_at DATETIME)"
                ),
                "INSERT INTO xy_orders VALUES (1,'a','u','i','c','shipped',NULL,NULL)",
            ):
                await conn.exec_driver_sql(sql)
        self.live = SimpleNamespace(
            cookie_id="a",
            ws=object(),
            myid="seller",
            send_msg=AsyncMock(return_value={"success": True}),
            wait_send_reject_reason=AsyncMock(return_value=None),
        )
        await self.configure(enabled=True)

    async def configure(self, **kwargs):
        async with self.sessions() as db:
            await sales.save_settings(db, 1, sales.Settings(**kwargs))

    async def ask(
        self,
        msg="链接失效了",
        account="a",
        chat="c",
        buyer="u",
        item="i",
        plain=True,
        stamp=None,
    ):
        async with self.sessions() as db:
            return await sales.enqueue(
                db, account, chat, buyer, item, msg, stamp or self.time, plain
            )

    async def execute(self, sql):
        async with self.sessions.begin() as db:
            await db.execute(text(sql))

    async def tick(self, seconds):
        self.time += seconds * 1000
        await worker.dispatch(self.live, self.live.ws)

    async def test_first_question_and_restart(self):
        self.assertEqual(await self.ask(), "after_sales_wait")
        await self.tick(60)
        self.assertEqual(await self.ask("能重发吗"), "after_sales_pending")
        await self.tick(239)
        self.live.send_msg.assert_not_called()
        self.live.ws = object()
        await self.tick(1)
        await self.tick(10)
        self.live.send_msg.assert_awaited_once_with(
            self.live.ws, "c", "u", sales.Settings().message
        )
        self.assertEqual(await self.ask(), "after_sales_cooldown")
        await self.tick(86400)
        self.live.send_msg.assert_awaited_once()
        self.assertEqual(await self.ask(), "after_sales_wait")

    async def test_cancel_and_replay(self):
        stamp = self.time
        await self.ask()
        await self.tick(2)
        await sales.cancel("a", "c@goofish")
        await self.tick(300)
        self.assertEqual(await self.ask(stamp=stamp), "after_sales_old")
        self.live.send_msg.assert_not_called()
        self.assertEqual(await self.ask(), "after_sales_wait")

    async def test_manual_before_enqueue(self):
        await sales.cancel("a", "c")
        self.assertEqual(await self.ask(), "after_sales_old")
        await self.tick(301)
        self.live.send_msg.assert_not_called()

    async def test_no_cross_account_or_chat(self):
        for args in (
            {"account": "b"},
            {"buyer": "other"},
            {"item": "other"},
            {"chat": "other"},
            {"item": ""},
        ):
            self.assertIsNone(await self.ask(**args))
        await self.ask()
        await sales.cancel("b", "c")
        await sales.cancel("a", "d")
        await self.tick(300)
        self.live.send_msg.assert_awaited_once()

    async def test_exclusions(self):
        for msg in (
            "好的，谢谢您！",
            "嗯嗯",
            "收到啦",
            "OK",
            "谢谢",
            "[我发起了退款申请]",
            " ",
        ):
            self.assertEqual(await self.ask(msg), "after_sales_ignored", msg)
        self.assertEqual(await self.ask(plain=False), "after_sales_ignored")
        await self.tick(300)
        self.live.send_msg.assert_not_called()

    async def test_order_status(self):
        for status in ("pending_payment", "closed", "cancelled", "refunded"):
            await self.execute(f"UPDATE xy_orders SET status='{status}'")
            self.assertIsNone(await self.ask())
        for status in ("paid", "pending_ship", "shipped", "completed", "refunding"):
            await self.execute(f"UPDATE xy_orders SET status='{status}'")
            self.assertEqual(await self.ask("谢谢"), "after_sales_ignored")
        await self.ask()
        await self.execute("UPDATE xy_orders SET status='refunded'")
        await self.tick(300)
        self.live.send_msg.assert_not_called()

    async def test_disable_clears_and_does_not_revive(self):
        await self.ask()
        await self.configure(enabled=False)
        self.assertIsNone(await self.ask())
        await self.tick(2)
        await self.configure(enabled=True)
        await self.tick(301)
        self.live.send_msg.assert_not_called()

    async def test_custom_and_failure_no_repeat(self):
        await self.configure(
            enabled=True, wait_minutes=1, message="  稍后回复  ", cooldown_hours=2
        )
        self.live.send_msg.return_value = {"success": False}
        await self.ask()
        await self.tick(60)
        await self.tick(60)
        self.live.send_msg.assert_awaited_once_with(self.live.ws, "c", "u", "稍后回复")

    async def test_routing(self):
        h = service.AutoReplyService("a", self.live)
        h.get_keyword_reply = AsyncMock(return_value=None)
        h.get_ai_reply = AsyncMock(return_value="售前")
        h.get_default_reply = AsyncMock()
        self.assertIsNone(
            await h.get_reply("buyer", "u", "打不开", "c", "i", plain=True)
        )
        h.get_ai_reply.assert_not_called()
        h.get_default_reply.assert_not_called()
        self.assertEqual(
            await h.get_reply("buyer", "u", "还有吗", "c", "other", plain=True), "售前"
        )
        h.get_keyword_reply.return_value = "指定关键词"
        self.assertEqual(
            await h.get_reply("buyer", "u", "关键词", "c", "i", plain=True),
            "指定关键词",
        )

    async def test_notification_and_manual_from_app(self):
        h = service.AutoReplyService("a", self.live)
        h._record_auto_reply_log = AsyncMock()
        h._check_chat_processed = AsyncMock(return_value=False)
        h.get_filter_keywords = AsyncMock(return_value=[])
        h.get_keyword_reply = AsyncMock(return_value=None)
        h._send_notification = AsyncMock()
        h._pause_ai_reply_after_manual_message = AsyncMock(return_value=True)
        msg = {
            "chat_id": "c",
            "send_user_id": "u",
            "item_id": "i",
            "send_message": "怎么打开",
            "is_plain_text": True,
        }
        with patch(
            "app.services.xianyu.auto_reply_chat.check_item_belongs_to_account",
            return_value=True,
        ):
            await h.handle_chat_message(msg, self.live.ws)
        h._send_notification.assert_awaited_once()
        self.assertEqual(
            h._record_auto_reply_log.await_args.args[0]["decision_reason"],
            "after_sales_wait",
        )
        await self.tick(60)
        await h.handle_chat_message(
            dict(msg, send_user_id="seller", send_message="我来处理"), self.live.ws
        )
        await self.tick(300)
        self.live.send_msg.assert_not_called()

    def test_defaults_and_validation(self):
        self.assertFalse(sales.Settings().enabled)
        for data in (
            {"message": "  "},
            {"wait_minutes": 0},
            {"cooldown_hours": -1},
            {"message": "a" * 501},
        ):
            with self.assertRaises(ValidationError):
                sales.Settings(**data)

    async def test_disconnect_and_duplicate_claim(self):
        await self.ask()
        self.time += 300000
        await worker.dispatch(self.live, object())
        self.live.send_msg.assert_not_called()
        async with self.sessions() as db:
            self.assertEqual(
                await worker.claim(db, "a", "c"), ("u", sales.Settings().message)
            )
        async with self.sessions() as db:
            self.assertIsNone(await worker.claim(db, "a", "c"))

    async def test_closed_account_and_stale_question(self):
        self.assertEqual(await self.ask(stamp=self.time - 60000), "after_sales_old")
        await self.ask()
        await self.execute("UPDATE xy_accounts SET status='disabled' WHERE id=1")
        await self.tick(301)
        self.live.send_msg.assert_not_called()

    async def test_disabled_keeps_original_ai_and_default(self):
        await self.configure(enabled=False)
        h = service.AutoReplyService("a", self.live)
        h.get_keyword_reply = AsyncMock(return_value=None)
        h.get_ai_reply = AsyncMock(return_value=None)
        h.get_default_reply = AsyncMock(return_value="原默认回复")
        self.assertEqual(
            await h.get_reply("buyer", "u", "打不开", "c", "i", plain=True),
            "原默认回复",
        )
        h.get_ai_reply.assert_awaited_once()
        await self.tick(301)
        self.live.send_msg.assert_not_called()

    async def test_followup_after_thanks_and_order_change(self):
        self.assertEqual(await self.ask("谢谢，但还是打不开"), "after_sales_wait")
        await self.execute(
            "INSERT INTO xy_orders VALUES (2,'a','u','i','c','pending_payment',NULL,NULL)"
        )
        await self.tick(301)
        self.live.send_msg.assert_not_called()

    async def test_receipt_rejected_no_repeated_messages(self):
        self.live.wait_send_reject_reason.return_value = "rejected"
        await self.ask()
        await self.tick(301)
        await self.tick(301)
        self.live.send_msg.assert_awaited_once()
