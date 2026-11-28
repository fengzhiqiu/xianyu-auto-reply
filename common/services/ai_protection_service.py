"""Atomic, Redis-backed AI-only admission, leases and conservative token budget."""
from __future__ import annotations
import asyncio,hashlib,unicodedata,uuid
from datetime import datetime,timedelta,timezone
from contextvars import ContextVar
from common.db.redis_client import get_redis_client
from common.schemas.ai_protection import protection_settings

CURRENT_AI_LEASE=ContextVar('current_ai_lease',default=None)

class AIProtectionBlocked(Exception):
    def __init__(self,reason):
        self.reason=reason
        super().__init__(reason)

ADMIT_LUA='''
local now=tonumber(ARGV[1]); local id=ARGV[2]
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now-3600)
redis.call('ZREMRANGEBYSCORE',KEYS[3],'-inf',now-60)
redis.call('ZREMRANGEBYSCORE',KEYS[5],'-inf',now)
redis.call('ZREMRANGEBYSCORE',KEYS[6],'-inf',now)
if redis.call('EXISTS',KEYS[7])==1 then return 'duplicate' end
if redis.call('ZCOUNT',KEYS[1],now-60,'+inf')>=tonumber(ARGV[3]) then return 'buyer_minute' end
if redis.call('ZCARD',KEYS[1])>=tonumber(ARGV[4]) then return 'buyer_hour' end
if tonumber(redis.call('GET',KEYS[2]) or '0')>=tonumber(ARGV[5]) then return 'buyer_day' end
if redis.call('ZCARD',KEYS[3])>=tonumber(ARGV[6]) then return 'account_minute' end
if tonumber(redis.call('GET',KEYS[4]) or '0')>=tonumber(ARGV[7]) then return 'account_day' end
if redis.call('ZCARD',KEYS[5])>=tonumber(ARGV[8]) then return 'account_concurrency' end
if redis.call('ZCARD',KEYS[6])>=tonumber(ARGV[9]) then return 'buyer_concurrency' end
redis.call('ZADD',KEYS[1],now,id); redis.call('EXPIRE',KEYS[1],3601)
redis.call('INCR',KEYS[2]); redis.call('EXPIRE',KEYS[2],tonumber(ARGV[10]))
redis.call('ZADD',KEYS[3],now,id); redis.call('EXPIRE',KEYS[3],61)
redis.call('INCR',KEYS[4]); redis.call('EXPIRE',KEYS[4],tonumber(ARGV[10]))
redis.call('ZADD',KEYS[5],now+tonumber(ARGV[12]),id); redis.call('EXPIRE',KEYS[5],tonumber(ARGV[12])+1)
redis.call('ZADD',KEYS[6],now+tonumber(ARGV[12]),id); redis.call('EXPIRE',KEYS[6],tonumber(ARGV[12])+1)
redis.call('SET',KEYS[7],id,'EX',tonumber(ARGV[11]))
return 'ok'
'''
RESERVE_LUA='''
local n=tonumber(ARGV[1]);local limit=tonumber(ARGV[2])
if tonumber(redis.call('GET',KEYS[1]) or '0')+n>limit then return 0 end
redis.call('INCRBY',KEYS[1],n);redis.call('EXPIRE',KEYS[1],tonumber(ARGV[3]));return 1
'''
SETTLE_LUA='''
if redis.call('EXISTS',KEYS[1])==0 then return 0 end
local n=math.max(0,tonumber(redis.call('GET',KEYS[1]))+tonumber(ARGV[1]))
redis.call('SET',KEYS[1],n,'KEEPTTL');return n
'''

def scope_keys(account,buyer,item,message,now):
    # Account hash tag keeps a store's keys in one Redis cluster slot.
    a=hashlib.sha256(str(account).encode()).hexdigest()[:24]
    b=hashlib.sha256(str(buyer).encode()).hexdigest()[:24]
    norm=''.join(unicodedata.normalize('NFKC',message).casefold().split())
    d=hashlib.sha256((str(item)+'\0'+norm).encode()).hexdigest()
    date=datetime.fromtimestamp(now,timezone(timedelta(hours=8))).strftime('%Y%m%d')
    p=f'ai_guard:{{{a}}}'
    return [f'{p}:buyer:{b}:hour',f'{p}:buyer:{b}:day:{date}',f'{p}:minute',f'{p}:day:{date}',f'{p}:active',f'{p}:buyer:{b}:active',f'{p}:dup:{b}:{d}'],f'{p}:tokens:{date}'

async def _redis():
    try:return await asyncio.wait_for(get_redis_client(),3)
    except Exception as exc:raise AIProtectionBlocked('guard_unavailable') from exc

class AILease:
    def __init__(self,client,keys,token_key,cfg,lease_id):
        self.client=client;self.keys=keys;self.token_key=token_key;self.cfg=cfg;self.id=lease_id
        self.reserved=0;self.settled=False;self.released=False;self.attempted=False
    async def reserve_prompt(self,messages):
        chars=sum(len(str(m.get('content',''))) for m in messages)
        if chars>self.cfg['max_input_chars']:raise AIProtectionBlocked('input_too_long')
        # UTF-8 bytes + framing allowance is conservative; reconcile provider usage if available.
        self.reserved=sum(len(str(m.get('content','')).encode('utf-8')) for m in messages)+1024+self.cfg['max_output_tokens']
        try:
            ok=await asyncio.wait_for(self.client.eval(RESERVE_LUA,1,self.token_key,self.reserved,self.cfg['daily_token_budget'],172800),3)
        except Exception as exc:raise AIProtectionBlocked('guard_unavailable') from exc
        if not ok:self.reserved=0;raise AIProtectionBlocked('token_budget')
    async def settle(self,total_tokens):
        if self.settled or not self.reserved:return
        if not isinstance(total_tokens,int) or total_tokens<0:return
        try:
            await asyncio.wait_for(self.client.eval(SETTLE_LUA,1,self.token_key,total_tokens-self.reserved),3)
            self.settled=True
        except Exception:pass # Keep reservation on uncertainty; never reset/open budget.
    async def release(self):
        if self.released:return
        self.released=True
        try:
            await asyncio.wait_for(self.client.eval("redis.call('ZREM',KEYS[1],ARGV[1]);redis.call('ZREM',KEYS[2],ARGV[1]);return 1",2,self.keys[4],self.keys[5],self.id),3)
        except Exception:pass # Lease TTL recovers after process crash/Redis outage.

async def admit_ai(settings,account,buyer,item,message,*,client=None,now=None):
    cfg=protection_settings(settings.get('protection'))
    if not cfg['enabled']:return None
    if not buyer:raise AIProtectionBlocked('missing_buyer')
    if len(message)>cfg['max_message_chars']:raise AIProtectionBlocked('message_too_long')
    client=client or await _redis()
    try:
        if now is None:
            t=await asyncio.wait_for(client.time(),3);now=t[0]+t[1]/1000000
        keys,token_key=scope_keys(account,buyer,item,message,now);lease_id=uuid.uuid4().hex
        result=await asyncio.wait_for(client.eval(ADMIT_LUA,len(keys),*keys,now,lease_id,cfg['buyer_per_minute'],cfg['buyer_per_hour'],cfg['buyer_per_day'],cfg['account_per_minute'],cfg['account_per_day'],cfg['max_concurrency'],cfg['buyer_concurrency'],172800,cfg['duplicate_seconds'],cfg['request_timeout_seconds'] * cfg['max_concurrency'] + 90),3)
    except Exception as exc:raise AIProtectionBlocked('guard_unavailable') from exc
    if isinstance(result,bytes):result=result.decode()
    if result!='ok':raise AIProtectionBlocked(str(result))
    return AILease(client,keys,token_key,cfg,lease_id)

async def blocked_notice(account,buyer,reason):
    if reason in ('duplicate','guard_unavailable','missing_buyer'):return None
    try:
        client=await _redis();p=hashlib.sha256(f'{account}:{buyer}'.encode()).hexdigest()
        if not await asyncio.wait_for(client.set(f'ai_guard_notice:{p}','1',nx=True,ex=300),3):return None
    except Exception:return None
    if reason in ('message_too_long','input_too_long'):return '消息较长，请把问题简短说明，或拆成几个小问题。'
    return '当前咨询较多，请稍后再试，您的消息可以继续留在这里。'
