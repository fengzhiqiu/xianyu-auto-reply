"""离线回放真实回复流程，不访问模型、卖家数据库或买家会话。"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.xianyu import auto_reply_ai, auto_reply_service
from app.services.xianyu.ai_reply_engine import AIReplyEngine
from app.services.xianyu.ai_reply_policy import SILENCE_MARKER, should_wait_for_human


class ReplyPolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_uncertain_replies(self):
        for text in [
            "不知道哦", "亲，这个我也不是很清楚", "暂时无法确认发货", "说不准呢",
            "我不太确定，建议咨询人工", "我帮您问问", "应该可以用的", "可能是链接失效了",
            "抱歉，没有足够的信息", "不 清 楚", "I don't know.", "   ", "我也说不清。",
            "暂时没把握。", "请稍等，我再核实一下。",
            "```\n[[wait_for_human]]\n```", "好的。WAIT_FOR_HUMAN", "EMPTY_REPLY",
        ]:
            with self.subTest(text=text):
                self.assertTrue(should_wait_for_human(text))

    def test_clear_answers(self):
        for text in [
            "不支持苹果手机。", "这个是电子版，不发实物。", "已退款。", "退款处理中。",
            "发货记录显示已发货。", "1.9 元，拍下自动发。", "没有资料包，只有视频。",
            "如果您不清楚怎么打开，请先看目录。", "无法确认收货时可以联系平台客服。",
            "在的，您好。", "这款课件共106个，支持离线使用。",
        ]:
            with self.subTest(text=text):
                self.assertFalse(should_wait_for_human(text))

    async def replay(self, output, provider="openai"):
        engine = AIReplyEngine()
        engine.is_ai_enabled = AsyncMock(return_value=True)
        engine.detect_intent = MagicMock(return_value="tech")
        engine.get_ai_settings = AsyncMock(return_value={
            "ai_enabled": True, "api_key": "test", "provider_type": provider,
            "custom_prompts": {"tech": "所有问题都要回答"},
        })
        model = AsyncMock(return_value=output)
        for method in ("openai", "gemini", "anthropic", "dashscope"):
            setattr(engine, f"_call_{method}_api", model)
        engine._save_ai_message_with_retry = AsyncMock()
        handler = auto_reply_service.AutoReplyService("demo", None)
        handler._get_account = AsyncMock(return_value=SimpleNamespace(
            owner_id=1, ai_reply_block_ordered_users=False,
        ))
        handler.get_keyword_reply = AsyncMock(return_value=None)
        handler.get_default_reply = AsyncMock(return_value="默认回复")
        trace = {"process_status": "processing"}
        handler._reply_trace_var.set(trace)
        session = MagicMock()
        result = MagicMock()
        result.all.return_value = []
        result.scalar.return_value = 0
        session.execute = AsyncMock(return_value=result)
        session.commit = AsyncMock()
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        with (
            patch.object(auto_reply_service, "async_session_maker", return_value=cm),
            patch.object(auto_reply_ai, "get_ai_reply_engine", return_value=engine),
            patch.object(auto_reply_ai, "admit_ai", AsyncMock(return_value=None)),
            patch.object(auto_reply_ai, "order_context", AsyncMock(return_value={})),
            patch("common.services.after_sales.enqueue", AsyncMock(return_value=None)),
            patch("app.services.xianyu.ai_reply_context.build_enriched_context",
                  AsyncMock(return_value=("", ""))),
        ):
            reply = await handler.get_reply("buyer", "buyer", "能离线使用吗", "chat")
        handler.get_default_reply.assert_not_awaited()
        session.add.assert_called_once()
        self.assertEqual(session.add.call_args.args[0].role, "user")
        model.assert_awaited_once()
        messages = model.await_args.args[1]
        self.assertIn("所有问题都要回答", messages[0]["content"])
        self.assertIn(SILENCE_MARKER, messages[0]["content"])
        return reply, trace, engine

    async def test_no_send_no_fallback_no_assistant_history(self):
        for provider, text in [
            ("openai", SILENCE_MARKER), ("gemini", "不好意思，我不清楚。"),
            ("anthropic", "我也不知道哦"), ("dashscope_app", SILENCE_MARKER),
        ]:
            with self.subTest(provider=provider):
                reply, trace, engine = await self.replay(text, provider)
                self.assertIsNone(reply)
                self.assertEqual(trace["decision_reason"], "ai_uncertain")
                self.assertEqual(trace["process_status"], "skipped")
                self.assertNotIn("reply_text", trace)
                engine._save_ai_message_with_retry.assert_not_awaited()

    async def test_known_answer_is_saved_and_returned(self):
        reply, trace, engine = await self.replay("支持离线使用。")
        self.assertEqual(reply, "支持离线使用。")
        self.assertEqual(trace["reply_text"], reply)
        engine._save_ai_message_with_retry.assert_awaited_once()
