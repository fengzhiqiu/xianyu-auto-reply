import asyncio,importlib.util,json,sys,time,unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,patch
from sqlalchemy.dialects import mysql
from common.services import ai_context_service as c

class Result:
 def __init__(self,value): self.value=value
 def scalar_one(self):return self.value
 def scalars(self):return self
 def all(self):return self.value
class Session:
 def __init__(self,value):self.value=value;self.queries=[];self.commit=AsyncMock();self.rollback=AsyncMock()
 async def execute(self,q):self.queries.append(q);return Result(self.value)

class ContextTests(unittest.IsolatedAsyncioTestCase):
 def setUp(self):
  c._failures.clear();c._locks.clear()
  self.a=NS(id=1,account_id='seller',owner_id=7,cookie='private-cookie')
  self.i=NS(id=3,item_id='product',metadata_json={})
 def test_full_description_not_truncated(self):
  long='资料'*1000+'发出后不支持无理由退款'
  self.assertEqual(c.readable_description(json.dumps({'itemTextDTO':{'desc':long}})),long)
 def test_list_summary_is_not_description(self):
  self.assertEqual(c.readable_description({'title':'摘要','detail_params':{}}),'')
 async def test_cache_hit_no_platform_call(self):
  self.i.metadata_json={'ai_context':{'description':'完整说明','fetched_at':time.time()}}
  with patch.object(c,'mtop_call',new=AsyncMock()) as call:
   out=await c._product_context(Session({}),self.a,self.i)
   self.assertEqual(out['description'],'完整说明');call.assert_not_called()
 async def test_fetch_matching_item_and_atomic_cache_only(self):
  session=Session({});response={'success':True,'res':{'data':{'itemId':'product','itemTextDTO':{'desc':'完整正文'}}}}
  with patch.object(c,'mtop_call',new=AsyncMock(return_value=response)):
   out=await c._product_context(session,self.a,self.i)
  self.assertEqual(out['description'],'完整正文');self.assertFalse(out['stale'])
  sql=str(session.queries[-1].compile(dialect=mysql.dialect()))
  self.assertIn('json_set',sql);self.assertNotIn('xy_orders',sql);self.assertNotIn('ai_prompt',sql)
  session.commit.assert_awaited_once()
 async def test_wrong_item_rejected_without_write(self):
  session=Session({});response={'success':True,'res':{'data':{'itemId':'another','itemTextDTO':{'desc':'错误商品'}}}}
  with patch.object(c,'mtop_call',new=AsyncMock(return_value=response)):
   out=await c._product_context(session,self.a,self.i)
  self.assertEqual(out['description'],'');session.commit.assert_not_called();self.assertEqual(len(session.queries),1)
 async def test_refresh_failure_keeps_old_description(self):
  self.i.metadata_json={'ai_context':{'description':'旧正文','fetched_at':1}}
  with patch.object(c,'mtop_call',new=AsyncMock(side_effect=TimeoutError)):
   out=await c._product_context(Session({}),self.a,self.i)
  self.assertEqual(out['description'],'旧正文');self.assertTrue(out['stale'])
 async def test_order_scope_and_no_write(self):
  session=Session([]);out=await c.order_context(session,self.a,'buyer','product')
  q=session.queries[0].compile(dialect=mysql.dialect(),compile_kwargs={'literal_binds':True});sql=str(q)
  for part in ["owner_id = 7","account_id = 'seller'","buyer_id = 'buyer'","item_id = 'product'"]:self.assertIn(part,sql)
  self.assertEqual(out['match_status'],'not_found');session.commit.assert_not_called()
 async def test_missing_identity_not_unscoped_query(self):
  s=Session([]);out=await c.order_context(s,self.a,'buyer','')
  self.assertEqual(out['match_status'],'missing_identity');self.assertEqual(s.queries,[])
 def order(self,**kw):
  x=dict(order_no='order',status='pending_ship',quantity=1,spec_name=None,spec_value=None,card_only_delivered=True,delivery_content='SECRET_LINK',delivery_fail_reason='SECRET_ERROR',delivery_method='auto',updated_at=None,synced_at=None);x.update(kw);return NS(**x)
 def test_delivery_flags_do_not_claim_success_or_leak_content(self):
  r=c.order_summary(self.order());self.assertTrue(r['card_only_processed']);self.assertTrue(r['delivery_failure_recorded']);self.assertFalse(r['platform_shipped']);self.assertNotIn('SECRET',json.dumps(r))
 def test_platform_shipped_and_refund_states(self):
  self.assertTrue(c.order_summary(self.order(status='shipped'))['platform_shipped'])
  self.assertEqual(c.order_summary(self.order(status='refunded'))['status_label'],'已退款')
  self.assertIsNone(c.order_summary(self.order(status='refunded'))['platform_shipped'])
 async def test_multiple_orders_not_silently_single_order(self):
  r=await c.order_context(Session([self.order(order_no=str(n))for n in range(6)]),self.a,'buyer','product')
  self.assertTrue(r['has_more']);self.assertEqual(len(r['orders']),5)

class OrderGateTests(unittest.IsolatedAsyncioTestCase):
 async def test_gate_scoped_to_seller_buyer_and_item(self):
  from app.services.xianyu.auto_reply_ai import AutoReplyAiMixin
  gate=AutoReplyAiMixin();gate.cookie_id='seller'
  session=Session(True)
  with patch.object(Result,'scalar',lambda r:r.value,create=True):
   self.assertTrue(await gate._check_user_has_orders(session,'buyer','product'))
  sql=str(session.queries[0].compile(dialect=mysql.dialect(),compile_kwargs={'literal_binds':True}))
  for part in ["account_id = 'seller'","buyer_id = 'buyer'","item_id = 'product'"]:self.assertIn(part,sql)
 async def test_missing_item_does_not_block_all_purchases(self):
  from app.services.xianyu.auto_reply_ai import AutoReplyAiMixin
  gate=AutoReplyAiMixin();gate.cookie_id='seller';session=Session(True)
  self.assertFalse(await gate._check_user_has_orders(session,'buyer',None))
  self.assertFalse(await gate._check_user_has_orders(session,'buyer',''))
  self.assertEqual(session.queries,[])

if __name__=='__main__': unittest.main()
