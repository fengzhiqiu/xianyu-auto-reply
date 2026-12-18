import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from common.utils import bark_events as bark
from common.utils.notification_http import send_bark_notification


class BarkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = dict(account_id="123", buyer_id="1000259", chat_id="456", item_id="1102210465285",
                        buyer_nick="打酱油的泥巴匠", message="能不能重新分享一下")
        self.dispatch = AsyncMock(return_value=True)
        self.lookup = patch.object(bark, "lookup", AsyncMock(return_value={"title": "商品全名"}))
        self.lookup.start()
        self.addCleanup(self.lookup.stop)

    async def send(self, kind="chat", config=None, channel=None, **updates):
        return await bark.send_event(self.dispatch, {"channel_id": channel}, config or {}, kind,
                                     dict(self.ctx, **updates))

    async def test_success(self):
        config = {"item_aliases": {"1102210465285": "测试简称"}, "group": "xianyu"}
        for result in ("发货成功", "多数量发货成功，共发送 2 个卡券"):
            await self.send("delivery", config, result=result, amount="¥1.00", quantity="1")
            _, data, body = self.dispatch.call_args.args
            self.assertEqual(data["title"], "✅ 自动发货成功 · ¥1.00")
            self.assertEqual(data["_bark_mode"], "passive")
            self.assertEqual(body, "📦 测试简称 × 1\n👤 打酱油的泥巴匠")
            self.assertNotIn("title", config)

    async def test_failure(self):
        for result in ("发货成功再发卡券开关已开启，确认发货失败", "部分发货消息发送失败",
                       "卡券库存不足", "卡券发送成功（平台订单保持待发货）", "待人工核实"):
            await self.send("delivery", result=result)
            _, data, body = self.dispatch.call_args.args
            self.assertEqual(data["_bark_mode"], "active")
            self.assertIn(result, body)
        await self.send("delivery", result="发货成功", partial_send=True)
        self.assertEqual(self.dispatch.await_count, 5)

    async def test_skip_and_override(self):
        for msg in ("[我已拍下，待付款]", "[我已付款，等待你发货]", "[买家已确认收货，交易成功]"):
            await self.send(message=msg)
        self.dispatch.assert_not_awaited()
        await self.send(message="[我已拍下，待付款]", config={"bark_events": {"pending": "active"}})
        self.assertEqual(self.dispatch.call_args.args[1]["title"], "待付款")
        await self.send(message="我已拍下，待付款，能改价吗？")
        self.assertIn("改价", self.dispatch.call_args.args[2])

    async def test_refund(self):
        await self.send(message="[我发起了退款申请]", buyer_nick="我发起了退款申请", channel=1, ai_sent=True)
        _, data, body = self.dispatch.call_args.args
        self.assertEqual(data["title"], "⚠️ 收到退款申请")
        self.assertIn("买家·0259", body)
        self.assertNotIn("我发起", body)
        self.assertNotIn("¥", body)

    async def test_fallback(self):
        bark.lookup.side_effect = TimeoutError
        await self.send(buyer_nick="买家已拍下，待付款")
        self.assertEqual(self.dispatch.call_args.args[1]["title"], "💬 买家·0259")
        self.assertIn("商品·5285", self.dispatch.call_args.args[2])

    async def test_template_and_ai(self):
        await self.send(config={"chat_template": "{{buyer_nick}}：{{message}}", "bark_events": {"ai": "passive"}},
                        ai_sent=True, channel=1)
        _, data, body = self.dispatch.call_args.args
        self.assertEqual(body, "打酱油的泥巴匠：能不能重新分享一下")
        self.assertEqual(data["_bark_mode"], "passive")

    async def test_merge(self):
        gate = asyncio.Event()
        with patch.object(bark.asyncio, "sleep", lambda seconds: gate.wait()):
            await self.send(channel=1, message="除了百度，其他两个都失效了")
            await self.send(channel=1)
            await self.send(channel=1, account_id="other")
            await self.send(channel=2)
            self.dispatch.assert_not_awaited()
            gate.set()
            await asyncio.gather(*bark._tasks)
        self.assertEqual(self.dispatch.await_count, 3)
        self.assertEqual(sum("失效了\n能不能" in call.args[2] for call in self.dispatch.await_args_list), 1)

    async def test_http(self):
        with patch("common.utils.notification_http.aiohttp.ClientSession") as factory:
            session = factory.return_value.__aenter__.return_value
            session.post = MagicMock()
            response = session.post.return_value.__aenter__.return_value
            response.status = 200
            response.text.return_value = '{"code":200}'
            for mode in ("passive", "active"):
                self.assertTrue(await send_bark_notification(dict(device_key="fake", group="xianyu",
                                                                  _bark_mode=mode, sound="bell"), "内容"))
                data = session.post.call_args.kwargs["json"]
                self.assertEqual(data["group"], "xianyu")
                if mode == "passive":
                    self.assertNotIn("sound", data)
                    self.assertEqual(data["level"], "passive")
                    self.assertEqual(data["isArchive"], "1")
                else:
                    self.assertEqual(data["sound"], "bell")

    async def test_account_and_system(self):
        await self.send("account", title="⚠️ 账号已自动禁用", detail="登录失效")
        self.assertEqual(self.dispatch.call_args.args[1]["title"], "⚠️ 账号已自动禁用")
        self.assertIn("登录失效", self.dispatch.call_args.args[2])
        await self.send(message="[退款成功，钱款已原路退返]", system=True, channel=1)
        self.assertEqual(self.dispatch.call_args.args[1]["title"], "闲鱼 · 交易动态")
        await self.send(message="[买家确认收货，交易成功]", system=True)
        self.assertEqual(self.dispatch.await_count, 2)
