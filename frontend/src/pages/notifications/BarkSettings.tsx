const events = [
  ['pending', '拍下待付款', 'off'],
  ['paid', '已付款待发货', 'off'],
  ['received', '确认收货', 'off'],
  ['success', '发货成功', 'passive'],
  ['failure', '发货异常及库存不足', 'active'],
  ['refund', '退款申请', 'active'],
  ['chat', '买家消息', 'active'],
  ['ai', 'AI 已发送回复', 'active'],
  ['system', '其他系统动态', 'active'],
  ['account', '账号提醒', 'active'],
] as const

export function BarkSettings({ value, change }: { value: string; change: (json: string) => void }) {
  let config
  try {
    config = JSON.parse(value || '{}')
    if (!config || typeof config !== 'object' || Array.isArray(config)) return null
  } catch {
    return <p className="text-sm text-amber-600">请先修正上方 JSON，再设置 Bark 提醒。</p>
  }
  const modes = config.bark_events || {}
  const aliases = config.item_aliases || {}
  const update = (patch: Record<string, unknown>) => change(JSON.stringify({ ...config, ...patch }, null, 2))
  return (
    <fieldset className="space-y-3 border-t border-slate-200 pt-4 dark:border-slate-700">
      <legend className="input-label">Bark 提醒方式</legend>
      <p className="text-xs text-slate-500 dark:text-slate-400">仅对已订阅的通知类型生效。关闭待发货提醒前，请确认商品支持自动发货。自定义正文优先，使用自定义聊天模板时不合并。</p>
      <div className="grid gap-3 sm:grid-cols-2">
        {events.map(([key, label, initial]) => (
          <label key={key} className="flex items-center justify-between gap-2 text-sm">
            {label}
            <select className="rounded-lg border border-slate-300 bg-transparent px-2 py-1 dark:border-slate-600"
              value={modes[key] ?? initial}
              onChange={e => update({ bark_events: { ...modes, [key]: e.target.value } })}>
              <option value="active">提醒</option>
              <option value="passive">静默</option>
              <option value="off">关闭</option>
            </select>
          </label>
        ))}
      </div>
      <label className="flex items-center gap-2 text-sm">
        <input type="checkbox" checked={config.merge_chat !== false}
          onChange={e => update({ merge_chat: e.target.checked })} />
        合并同一买家、同一商品在 8 秒内的消息
      </label>
      <p className="text-sm font-medium">商品通知简称</p>
      {Object.entries(aliases).map(([id, name]) => (
        <div key={id} className="flex items-center gap-2 text-sm">
          <span>{id}</span>
          <input className="input-ios min-w-0" aria-label={id + ' 的简称'} maxLength={32} value={String(name)}
            onChange={e => update({ item_aliases: { ...aliases, [id]: e.target.value } })} />
          <button type="button" className="shrink-0 text-red-500" onClick={() => {
            const next = { ...aliases }
            delete next[id]
            update({ item_aliases: next })
          }}>移除</button>
        </div>
      ))}
      <button type="button" className="text-sm text-blue-500" onClick={() => {
        const id = window.prompt('输入闲鱼商品 ID')?.trim()
        if (!id) return
        if (!/^\d+$/.test(id)) return window.alert('商品 ID 应为纯数字')
        if (!(id in aliases)) update({ item_aliases: { ...aliases, [id]: '' } })
      }}>＋ 添加商品简称</button>
    </fieldset>
  )
}
