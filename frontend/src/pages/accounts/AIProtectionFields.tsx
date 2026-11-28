export interface AIProtectionConfig {
  enabled: boolean
  buyer_per_minute: number
  buyer_per_hour: number
  buyer_per_day: number
  account_per_minute: number
  account_per_day: number
  daily_token_budget: number
  max_concurrency: number
  buyer_concurrency: number
  duplicate_seconds: number
  max_message_chars: number
  max_history_chars: number
  max_input_chars: number
  max_output_tokens: number
  request_timeout_seconds: number
}
export const DEFAULT_AI_PROTECTION: AIProtectionConfig = {
  enabled: true, buyer_per_minute: 6, buyer_per_hour: 40, buyer_per_day: 100,
  account_per_minute: 30, account_per_day: 600, daily_token_budget: 1000000,
  max_concurrency: 4, buyer_concurrency: 2, duplicate_seconds: 90,
  max_message_chars: 1500, max_history_chars: 6000, max_input_chars: 16000,
  max_output_tokens: 2048, request_timeout_seconds: 90,
}
const fields: [Exclude<keyof AIProtectionConfig, 'enabled'>, string, number, number][] = [
  ['buyer_per_minute', '每位买家每分钟次数', 1, 120],
  ['buyer_per_hour', '每位买家每小时次数', 1, 2000],
  ['buyer_per_day', '每位买家每天次数', 1, 10000],
  ['account_per_minute', '店铺每分钟次数', 1, 1000],
  ['account_per_day', '店铺每天次数', 1, 100000],
  ['daily_token_budget', '店铺每日 Token 额度', 10000, 100000000],
  ['max_concurrency', '店铺同时处理数', 1, 32],
  ['buyer_concurrency', '每位买家同时处理数', 1, 8],
  ['duplicate_seconds', '重复消息间隔（秒）', 1, 3600],
  ['max_message_chars', '单条买家消息字数上限', 100, 10000],
  ['max_history_chars', '历史消息总字数上限', 0, 30000],
  ['max_input_chars', '单次全部输入字数上限', 2000, 60000],
  ['max_output_tokens', '单次生成 Token 上限', 128, 8192],
  ['request_timeout_seconds', '单次等待上限（秒）', 10, 120],
]
export function AIProtectionFields({ value, onChange }: { value: AIProtectionConfig; onChange: (v: AIProtectionConfig) => void }) {
  return <section className="border-t border-slate-200 dark:border-slate-700 pt-4">
    <h3 className="text-sm font-medium text-slate-700 dark:text-slate-300 mb-3">AI 防刷与额度</h3>
    <label className="flex items-center gap-2 text-sm mb-3">
      <input type="checkbox" checked={value.enabled} onChange={e => onChange({ ...value, enabled: e.target.checked })} />
      启用 AI 防刷保护
    </label>
    <p className="text-xs text-slate-500 mb-3">仅限制 AI 回复，不影响自动发货、订单处理和人工回复。买家次数跨商品累计；每天额度按北京时间零点重新计算。超限提示每位买家最多每5分钟一次。</p>
    <div className="grid grid-cols-2 gap-3">
      {fields.map(([key, label, min, max]) => <div className="input-group" key={key}>
        <label htmlFor={`ai-guard-${key}`} className="input-label text-xs">{label}</label>
        <input id={`ai-guard-${key}`} type="number" className="input-ios" min={min} max={max} step={1}
          disabled={!value.enabled} value={value[key]}
          onChange={e => onChange({ ...value, [key]: Number(e.target.value) })} />
      </div>)}
    </div>
    <p className="text-xs text-slate-500 mt-3">Token 额度会先保守预留，模型返回用量后按实际用量结算；无法确认用量时保留预留额，因此可能提前触发保护，不等同于账单金额。限流存储不可用时只暂停 AI。修改后保存即可生效，不清空已用额度。</p>
  </section>
}
