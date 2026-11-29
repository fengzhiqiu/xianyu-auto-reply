"""No buyer sends, external model calls, or production DB writes."""
import unittest,contextvars
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,MagicMock,patch
from common.services.ai_protection_service import AIProtectionBlocked,CURRENT_AI_LEASE
from app.services.xianyu import auto_reply_ai as ai
from app.services.xianyu import auto_reply_service as service
from app.services.xianyu.ai_reply_engine import AIReplyEngine

class GuardIntegrationTests(unittest.IsolatedAsyncioTestCase):
 async def test_blocked_entrypoint_never_calls_model(self):
  engine=NS(is_ai_enabled=AsyncMock(return_value=True),get_ai_settings=AsyncMock(return_value={}),_get_api_provider_name=lambda s:'test',generate_reply=AsyncMock())
  h=service.AutoReplyService('guard-test',None);h._get_account=AsyncMock(return_value=NS(ai_reply_block_ordered_users=False))
  with patch.object(ai,'get_ai_reply_engine',return_value=engine),patch.object(ai,'admit_ai',new=AsyncMock(side_effect=AIProtectionBlocked('buyer_minute'))),patch.object(ai,'blocked_notice',new=AsyncMock(return_value=None)):
   self.assertEqual(await h.get_ai_reply(MagicMock(),'buyer','buyer','question',None,'chat'),'EMPTY_REPLY')
  engine.generate_reply.assert_not_awaited()
 async def test_blocked_does_not_fall_through_to_default(self):
  h=service.AutoReplyService('guard-test',None);h.get_keyword_reply=AsyncMock(return_value=None);h.get_ai_reply=AsyncMock(return_value='EMPTY_REPLY');h.get_default_reply=AsyncMock()
  cm=MagicMock();cm.__aenter__=AsyncMock(return_value=MagicMock());cm.__aexit__=AsyncMock(return_value=None)
  with patch.object(service,'async_session_maker',return_value=cm):
   self.assertIsNone(await h.get_reply('buyer','buyer','question','chat'))
  h.get_default_reply.assert_not_awaited()
 async def test_keyword_reply_bypasses_ai_guard(self):
  h=service.AutoReplyService('guard-test',None);h.get_keyword_reply=AsyncMock(return_value='关键词正常回复');h.get_ai_reply=AsyncMock()
  cm=MagicMock();cm.__aenter__=AsyncMock(return_value=MagicMock());cm.__aexit__=AsyncMock(return_value=None)
  with patch.object(service,'async_session_maker',return_value=cm):self.assertEqual(await h.get_reply('buyer','buyer','question','chat'),'关键词正常回复')
  h.get_ai_reply.assert_not_awaited()
 async def test_empty_length_result_does_not_double_tokens_or_retry(self):
  e=AIReplyEngine();response=NS(usage=NS(total_tokens=2048),choices=[NS(finish_reason='length',message=NS(content=''))]);e._create_openai_completion_with_fallbacks=AsyncMock(return_value=response)
  lease=NS(settle=AsyncMock());token=CURRENT_AI_LEASE.set(lease)
  cm=MagicMock();cm.__aenter__=AsyncMock(return_value=MagicMock());cm.__aexit__=AsyncMock(return_value=None)
  try:
   with patch('openai.AsyncOpenAI',return_value=cm) as client:
    await e._call_openai_api({'api_key':'test','base_url':'https://example.invalid/v1','model_name':'test'},[{'role':'user','content':'test'}],max_tokens=2048)
    self.assertEqual(client.call_args.kwargs['max_retries'],0)
   self.assertEqual(e._create_openai_completion_with_fallbacks.await_count,1);lease.settle.assert_awaited_once_with(2048)
  finally:CURRENT_AI_LEASE.reset(token)
 async def test_lease_released_on_generator_error(self):
  engine=NS(is_ai_enabled=AsyncMock(return_value=True),get_ai_settings=AsyncMock(return_value={}),_get_api_provider_name=lambda s:'test',generate_reply=AsyncMock(side_effect=RuntimeError('test')))
  h=service.AutoReplyService('guard-test',None);h._get_account=AsyncMock(return_value=NS(ai_reply_block_ordered_users=False));lease=NS(release=AsyncMock())
  with patch.object(ai,'get_ai_reply_engine',return_value=engine),patch.object(ai,'admit_ai',new=AsyncMock(return_value=lease)):
   await h.get_ai_reply(MagicMock(),'buyer','buyer','question',None,'chat')
  lease.release.assert_awaited_once();self.assertIsNone(CURRENT_AI_LEASE.get())
if __name__=='__main__':unittest.main()
