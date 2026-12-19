import { useEffect, useState, type FormEvent } from 'react'
import { X } from 'lucide-react'
import { getAfterSales, updateAfterSales, type AfterSalesSettings } from '@/api/accounts'
import { useUIStore } from '@/store/uiStore'

export default function AfterSalesModal({ id, close }: { id: string; close: () => void }) {
  const [data, setData] = useState<AfterSalesSettings>()
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const { addToast } = useUIStore()

  useEffect(() => {
    let active = true
    getAfterSales(id).then(value => {
      if (typeof value?.enabled !== 'boolean') throw new Error()
      if (active) setData(value)
    }).catch(() => {
      if (active) setError('读取失败，请关闭后重试。')
    })
    return () => { active = false }
  }, [id])

  async function save(event: FormEvent) {
    event.preventDefault()
    if (!data || saving || !data.message.trim()) return
    setSaving(true)
    try {
      const result = await updateAfterSales(id, { ...data, message: data.message.trim() })
      if (!result.success) throw new Error()
      addToast({ type: 'success', message: '售后超时回复设置已保存' })
      close()
    } catch {
      setError('未能保存，请检查设置并重试。')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="modal-overlay">
      <form role="dialog" aria-modal="true" aria-label="售后超时回复" onSubmit={save} className="modal-content max-w-lg">
        <div className="modal-header">
          <h2 className="modal-title">售后超时回复</h2>
          <button type="button" className="modal-close" aria-label="关闭" disabled={saving} onClick={close}><X className="w-4 h-4" /></button>
        </div>
        <div className="modal-body space-y-4 text-sm">
          <p>账号 {id}</p>
          {!data && !error && <p>正在读取设置…</p>}
          {data && <>
            <label className="flex items-center justify-between font-medium">
              启用售后超时回复
              <input type="checkbox" checked={data.enabled} onChange={e => setData({ ...data, enabled: e.target.checked })} />
            </label>
            <p className="rounded-lg bg-blue-50 dark:bg-blue-900/20 p-3 text-blue-700 dark:text-blue-300 leading-relaxed">
              适用于当前商品已付款、已发货、交易完成或退款中的买家。关键词规则优先，其他售后咨询跳过 AI 和默认回复。仅普通文字咨询开始计时。
            </p>
            <div className="grid grid-cols-2 gap-3">
              <label className="input-group"><span className="input-label">等待人工回复（分钟）</span>
                <input className="input-ios" type="number" required min={1} max={1440} value={data.wait_minutes || ''}
                  onChange={e => setData({ ...data, wait_minutes: Number(e.target.value) })} />
              </label>
              <label className="input-group"><span className="input-label">重复提醒间隔（小时）</span>
                <input className="input-ios" type="number" required min={1} max={720} value={data.cooldown_hours || ''}
                  onChange={e => setData({ ...data, cooldown_hours: Number(e.target.value) })} />
              </label>
            </div>
            <label className="block"><span className="input-label">发给买家的提示</span>
              <textarea className="input-ios w-full" rows={4} maxLength={500} required value={data.message}
                onChange={e => setData({ ...data, message: e.target.value })} />
            </label>
            <p className="text-xs text-slate-500 leading-relaxed">
              从首条咨询开始计时，追问不延长等待。人工回复会取消本次提示。间隔结束后仅在有新咨询时再次计时。关闭并保存会取消所有待发提示。
            </p>
          </>}
          {error && <p role="alert" className="text-red-500">{error}</p>}
        </div>
        <div className="modal-footer">
          <button type="button" className="btn-ios-secondary" onClick={close} disabled={saving}>取消</button>
          <button type="submit" className="btn-ios-primary" disabled={saving || !data?.message.trim()}>{saving ? '保存中…' : '保存'}</button>
        </div>
      </form>
    </div>
  )
}
