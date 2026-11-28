"""Read-only platform context for AI; never dispatch deliveries or mutate orders."""
from __future__ import annotations
import asyncio
import json
import time
from datetime import datetime, timezone
from sqlalchemy import select, update, func
from common.db.session import async_session_maker
from common.models.xy_catalog_item import XYCatalogItem
from common.models.xy_order import XYOrder
from common.services.xianyu_mtop import mtop_call

TTL_SECONDS = 6 * 3600
_locks = {}
_failures = {}

def readable_description(value):
    if isinstance(value, str):
        value = value.strip()
        if not value: return ''
        if value.startswith(('{', '[')):
            try: value = json.loads(value)
            except ValueError: return ''
        else: return value
    if not isinstance(value, dict): return ''
    for key in ('description', 'desc', 'item_description', 'itemDesc', 'content'):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip() and not candidate.lstrip().startswith(('{','[')):
            return candidate.strip()
    for key in ('itemTextDTO', 'itemDO', 'data'):
        found = readable_description(value.get(key))
        if found: return found
    return ''

async def product_context(session, account, item, *, force=False):
    # Isolate cache commits/failures from the caller and delivery transactions.
    async with async_session_maker() as cache_session:
        return await _product_context(cache_session, account, item, force=force)

async def _product_context(session, account, item, *, force=False):
    """Cache only AI metadata, atomically preserving all delivery/card configuration."""
    metadata = item.metadata_json or {}
    cached = metadata.get('ai_context') or {}
    description = readable_description(cached.get('description'))
    stamp = float(cached.get('fetched_at') or 0)
    key = (account.id, item.item_id)
    if description and not force and time.time()-stamp < TTL_SECONDS:
        return {'description':description,'source':'seller_editdetail','fetched_at':stamp,'stale':False}
    fallback = description or readable_description(metadata.get('description')) or readable_description(metadata.get('detail'))
    if not force and time.time()-_failures.get(key,0)<300:
        return {'description':fallback,'source':'cache' if fallback else 'unavailable','fetched_at':stamp,'stale':True}
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        # Another conversation may have refreshed this same item while waiting.
        current = (await session.execute(select(XYCatalogItem.metadata_json).where(XYCatalogItem.id==item.id))).scalar_one() or {}
        fresh = current.get('ai_context') or {}
        if not force and fresh.get('description') and time.time()-float(fresh.get('fetched_at') or 0)<TTL_SECONDS:
            return {'description':fresh['description'],'source':'seller_editdetail','fetched_at':fresh['fetched_at'],'stale':False}
        try:
            response = await asyncio.wait_for(mtop_call(
                account_id=account.account_id,cookies_str=account.cookie,owner_id=account.owner_id,
                api='mtop.idle.pc.backend.idleitem.editdetail',version='1.0',data={'itemId':item.item_id},
                origin='https://seller.goofish.com',referer='https://seller.goofish.com/?site=COMMONPRO',
                extra_params={'idle_site_biz_code':'COMMONPRO','spm_cnt':'a21107h.42826273.0.0'},
                extra_headers={'idle_site_biz_code':'COMMONPRO','idle_user_group_member_id':''}),timeout=15)
            detail = ((response.get('res') or {}).get('data') or {})
            if not response.get('success') or str(detail.get('itemId'))!=str(item.item_id):
                raise ValueError('detail unavailable or item mismatch')
            desc = readable_description(detail.get('itemTextDTO'))
            if not desc: raise ValueError('empty description')
            now = time.time()
            await session.execute(update(XYCatalogItem).where(XYCatalogItem.id==item.id).values(
                metadata_json=func.json_set(func.coalesce(XYCatalogItem.metadata_json,func.json_object()),
                    '$.ai_context',func.json_object('description',desc,'fetched_at',now,'source','seller_editdetail'))
            ).execution_options(synchronize_session=False))
            await session.commit()
            _failures.pop(key,None)
            return {'description':desc,'source':'seller_editdetail','fetched_at':now,'stale':False}
        except Exception:
            # No cookie, API response, or delivery content enters the model/log here.
            await session.rollback()
            _failures[key]=time.time()
            return {'description':fallback,'source':'cache' if fallback else 'unavailable','fetched_at':stamp,'stale':True}

STATUS_LABELS = {'pending_payment':'待付款','pending_ship':'待发货','pending':'待发货','paid':'已付款待发货',
 'shipped':'已发货','completed':'交易完成','cancelled':'已取消','closed':'已关闭','refunding':'退款处理中','refunded':'已退款'}

def order_summary(order):
    status = str(order.status or '')
    return {'order_no':order.order_no,'status':status,'status_label':STATUS_LABELS.get(status,status or '未知'),
        'quantity':order.quantity,'spec_name':order.spec_name,'spec_value':order.spec_value,
        'platform_shipped':True if status in ('shipped','completed') else (False if status in ('pending_payment','pending_ship','pending','paid','待发货') else None),
        'card_only_processed':bool(order.card_only_delivered),
        'delivery_record_present':bool(order.delivery_content),
        'delivery_failure_recorded':bool(order.delivery_fail_reason),
        'delivery_method':order.delivery_method,
        'updated_at':order.updated_at.isoformat() if order.updated_at else None,
        'synced_at':order.synced_at.isoformat() if order.synced_at else None}

async def order_context(session, account, buyer_id, item_id):
    base={'source':'local_order_database','checked_at':datetime.now(timezone.utc).isoformat(),
      'scope':'当前卖家账号+当前买家+当前商品','orders':[],
      'interpretation':'本地订单记录，不是实时平台查询。未匹配不代表未下单；平台已发货不证明资料下载或链接有效；仅发卡处理标记和存在发货内容不证明发送成功；失败标记优先。多订单须确认具体订单。禁止复述订单号、虚构退款/补发/改价动作。'}
    if not buyer_id or not item_id:
        return dict(base,match_status='missing_identity')
    rows=(await session.execute(select(XYOrder).where(XYOrder.owner_id==account.owner_id,
        XYOrder.account_id==account.account_id,XYOrder.buyer_id==buyer_id,XYOrder.item_id==item_id)
        .order_by(XYOrder.created_at.desc(),XYOrder.id.desc()).limit(6))).scalars().all()
    base.update(match_status='matched' if rows else 'not_found',orders=[order_summary(o)for o in rows[:5]],has_more=len(rows)>5)
    return base
