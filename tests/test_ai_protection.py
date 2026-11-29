"""Use an isolated ai-guard-test UUID namespace in Redis, never production buyer keys."""
import asyncio,json,time,unittest,uuid
from unittest.mock import AsyncMock,patch
import redis.asyncio as redis
from common.core.config import get_settings
from common.schemas.ai_protection import protection_settings
from common.services import ai_protection_service as g

class ProtectionTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.redis=redis.from_url(get_settings().redis_url,decode_responses=True)
  self.account='ai-guard-test-'+uuid.uuid4().hex
  self.leases=[]
 async def asyncTearDown(self):
  for l in self.leases:await l.release()
  keys,_=g.scope_keys(self.account,'buyer','item','',time.time())
  prefix=keys[0].split(':buyer:')[0]
  matches=[k async for k in self.redis.scan_iter(match=prefix+':*')]
  if matches:await self.redis.delete(*matches)
  await self.redis.aclose()
 def cfg(self,**kw):
  return {'protection':protection_settings({'buyer_per_minute':100,'buyer_per_hour':1000,'buyer_per_day':1000,'account_per_minute':1000,'max_concurrency':32,'buyer_concurrency':8,**kw})}
 async def admit(self,msg='问题',buyer='buyer',item='item',now=None,**kw):
  l=await g.admit_ai(self.cfg(**kw),self.account,buyer,item,msg,client=self.redis,now=now)
  if l:self.leases.append(l)
  return l
 async def assert_blocked(self,reason,**kw):
  with self.assertRaises(g.AIProtectionBlocked) as e:await self.admit(**kw)
  self.assertEqual(e.exception.reason,reason)
 async def test_normal_consultation_and_release(self):
  l=await self.admit();await l.release();self.assertEqual(await self.redis.zcard(l.keys[4]),0)
 async def test_buyer_minute_cross_product(self):
  l=await self.admit(msg='一',item='A',buyer_per_minute=1);await l.release()
  await self.assert_blocked('buyer_minute',msg='二',item='B',buyer_per_minute=1)
 async def test_buyer_hour(self):
  l=await self.admit(msg='一',now=10000,buyer_per_hour=1);await l.release()
  await self.assert_blocked('buyer_hour',msg='二',now=10100,buyer_per_hour=1)
 async def test_buyer_day(self):
  l=await self.admit(msg='一',now=10000,buyer_per_day=1);await l.release()
  await self.assert_blocked('buyer_day',msg='二',now=14000,buyer_per_day=1)
 async def test_account_minute_across_buyers(self):
  l=await self.admit(msg='一',account_per_minute=1);await l.release()
  await self.assert_blocked('account_minute',msg='二',buyer='other',account_per_minute=1)
 async def test_account_day(self):
  l=await self.admit(msg='一',now=10000,account_per_day=1);await l.release()
  await self.assert_blocked('account_day',msg='二',buyer='other',now=14000,account_per_day=1)
 async def test_normalized_duplicate(self):
  l=await self.admit(msg='Ａ B');await l.release()
  await self.assert_blocked('duplicate',msg='ab')
 async def test_duplicate_does_not_increment_counters(self):
  l=await self.admit();await l.release();await self.assert_blocked('duplicate')
  self.assertEqual(int(await self.redis.get(l.keys[3])),1)
 async def test_global_and_buyer_concurrency(self):
  l=await self.admit(msg='一',max_concurrency=1)
  await self.assert_blocked('account_concurrency',msg='二',buyer='other',max_concurrency=1)
  await l.release()
  await self.admit(msg='三',buyer_concurrency=1)
  await self.assert_blocked('buyer_concurrency',msg='四',buyer_concurrency=1)
 async def test_atomic_concurrent_admission(self):
  async def one(n):
   try:
    l=await self.admit(msg=str(n),buyer_per_minute=6);await l.release();return True
   except g.AIProtectionBlocked:return False
  results=await asyncio.gather(*(one(n) for n in range(40)))
  self.assertEqual(sum(results),6)
 async def test_counts_survive_new_client(self):
  l=await self.admit(msg='一',buyer_per_minute=1);await l.release()
  other=redis.from_url(get_settings().redis_url,decode_responses=True)
  try:
   with self.assertRaises(g.AIProtectionBlocked):await g.admit_ai(self.cfg(buyer_per_minute=1),self.account,'buyer','another','二',client=other)
  finally:await other.aclose()
 async def test_long_message_rejected_before_storage(self):
  await self.assert_blocked('message_too_long',msg='长'*1501)
 async def test_total_prompt_limit(self):
  l=await self.admit(max_input_chars=2000)
  with self.assertRaises(g.AIProtectionBlocked) as e:await l.reserve_prompt([{'content':'x'*2001}])
  self.assertEqual(e.exception.reason,'input_too_long')
 async def test_token_budget_reservation_and_settlement(self):
  l=await self.admit(daily_token_budget=10000);await l.reserve_prompt([{'content':'问题'}]);reserved=l.reserved
  self.assertGreater(reserved,2048);await l.settle(150)
  self.assertEqual(int(await self.redis.get(l.token_key)),150)
  await l.settle(1);self.assertEqual(int(await self.redis.get(l.token_key)),150)
 async def test_atomic_budget_rejection(self):
  leases=[await self.admit(msg=str(n),buyer=str(n),daily_token_budget=10000)for n in range(8)]
  async def one(l):
   try:await l.reserve_prompt([{'content':'x'}]);return True
   except g.AIProtectionBlocked:return False
  results=await asyncio.gather(*(one(l)for l in leases))
  self.assertEqual(sum(results),3);self.assertLessEqual(int(await self.redis.get(leases[0].token_key)),10000)
 async def test_unknown_usage_keeps_reservation(self):
  l=await self.admit();await l.reserve_prompt([{'content':'x'}]);await l.settle(None);await l.release()
  self.assertEqual(int(await self.redis.get(l.token_key)),l.reserved)
 async def test_redis_unavailable_fails_closed(self):
  with patch.object(g,'_redis',new=AsyncMock(side_effect=g.AIProtectionBlocked('guard_unavailable'))):
   with self.assertRaises(g.AIProtectionBlocked):await g.admit_ai(self.cfg(),self.account,'buyer','item','问题')
 async def test_disabled_has_no_storage_dependency(self):
  with patch.object(g,'_redis',new=AsyncMock(side_effect=AssertionError)):
   self.assertIsNone(await g.admit_ai(self.cfg(enabled=False),self.account,'buyer','item','问题'))
 async def test_midnight_beijing_resets_daily_keys(self):
  from datetime import datetime,timezone
  a=datetime(2026,11,28,15,59,tzinfo=timezone.utc).timestamp();b=a+120
  l=await self.admit(msg='一',now=a,account_per_day=1);await l.release()
  l2=await self.admit(msg='二',now=b,account_per_day=1);self.assertNotEqual(l.keys[3],l2.keys[3])
 async def test_notice_throttled(self):
  import hashlib
  key='ai_guard_notice:'+hashlib.sha256(f'{self.account}:buyer'.encode()).hexdigest()
  try:
   with patch.object(g,'_redis',new=AsyncMock(return_value=self.redis)):
    self.assertIsNotNone(await g.blocked_notice(self.account,'buyer','buyer_minute'))
    self.assertIsNone(await g.blocked_notice(self.account,'buyer','buyer_minute'))
  finally:await self.redis.delete(key)
 def test_settings_reject_invalid_limits(self):
  for v in [0,-1,121]:
   with self.assertRaises(ValueError):protection_settings({'buyer_per_minute':v})

if __name__=='__main__':unittest.main()
