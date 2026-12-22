import { useState } from 'react'
import { Check, X, Edit2 } from 'lucide-react'
import { companyApi } from '../lib/api'

// Financials tab editing: add a metric for a fiscal year, and edit a metric's value in place.
// Form filling reads these rows by metric name + fiscal year (backend/routers/forms.py
// _match_financial_record), so "Annual Turnover" for "FY25-26" answers turnover questions for 2025-26.

const COMMON_METRICS = [
  'Annual Turnover', 'Net Profit (after tax)', 'Net Worth', 'Total Assets', 'Total Liabilities',
  'Current Assets', 'Current Liabilities', 'Net Working Capital', 'Fixed Assets', 'Investments',
  'Share Capital', 'Reserves/Retained Earnings', 'Long Term Liabilities',
]
const UNITS = ['₹ Cr', '₹ Lakhs', '%', '']

export function AddFinancialMetricForm({ years, financials, onSaved, onCancel }) {
  const [form, setForm] = useState({
    fiscal_year: years[0] || '', metric_label: 'Annual Turnover', value: '', unit: '₹ Cr', category: 'Balance Sheet',
  })
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)
  const set = (k, v) => setForm(p => ({ ...p, [k]: v }))

  const duplicate = financials.some(f =>
    f.fiscal_year === form.fiscal_year.trim() &&
    (f.metric_label || '').trim().toLowerCase() === form.metric_label.trim().toLowerCase())

  const save = async () => {
    if (!form.fiscal_year.trim() || !form.metric_label.trim()) { setError('Fiscal year and metric are required.'); return }
    setSaving(true); setError(null)
    try {
      await companyApi.createFinancialRecord({ ...form, unit: form.unit || null })
      onSaved()
    } catch (e) {
      setError(e.response?.data?.detail || e.message)
    } finally { setSaving(false) }
  }

  return (
    <div className="card p-5 mb-6">
      <h3 className="font-semibold text-gray-900 mb-4 text-sm">Add financial metric</h3>
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-3">
        <div>
          <label className="block text-xs text-gray-500 mb-1">Fiscal year</label>
          <input className="input w-full text-sm" list="fin-years" placeholder="e.g. FY25-26"
            value={form.fiscal_year} onChange={e => set('fiscal_year', e.target.value)} />
          <datalist id="fin-years">{years.map(y => <option key={y} value={y} />)}</datalist>
        </div>
        <div>
          <label className="block text-xs text-gray-500 mb-1">Metric</label>
          <input className="input w-full text-sm" list="fin-metrics"
            value={form.metric_label} onChange={e => set('metric_label', e.target.value)} />
          <datalist id="fin-metrics">{COMMON_METRICS.map(m => <option key={m} value={m} />)}</datalist>
        </div>
        <div>
          <label className="block text-xs text-gray-500 mb-1">Value</label>
          <input className="input w-full text-sm" placeholder="e.g. 250.40" autoFocus
            value={form.value} onChange={e => set('value', e.target.value)}
            onKeyDown={e => e.key === 'Enter' && !duplicate && save()} />
        </div>
        <div>
          <label className="block text-xs text-gray-500 mb-1">Unit</label>
          <select className="input w-full text-sm" value={form.unit} onChange={e => set('unit', e.target.value)}>
            {UNITS.map(u => <option key={u} value={u}>{u || '(none)'}</option>)}
          </select>
        </div>
        <div>
          <label className="block text-xs text-gray-500 mb-1">Category</label>
          <input className="input w-full text-sm" value={form.category} onChange={e => set('category', e.target.value)} />
        </div>
      </div>
      {duplicate && (
        <p className="text-xs text-amber-600 mt-3">{form.metric_label} already exists for {form.fiscal_year}. Click its value in the table to edit it.</p>
      )}
      {error && <p className="text-xs text-red-600 mt-3">{error}</p>}
      <div className="flex gap-2 mt-4">
        <button onClick={save} disabled={saving || duplicate} className="btn-primary disabled:opacity-50"><Check size={14} />Save</button>
        <button onClick={onCancel} className="btn-secondary"><X size={14} />Cancel</button>
      </div>
    </div>
  )
}

export function FinancialValueCell({ record, onSaved }) {
  const [editing, setEditing] = useState(false)
  const [val, setVal] = useState('')
  const save = async () => {
    await companyApi.updateFinancialRecord(record.id, { value: val })
    setEditing(false)
    onSaved()
  }
  if (editing) {
    return (
      <div className="flex items-center gap-1">
        <input className="input w-40 text-sm" value={val} autoFocus onChange={e => setVal(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') save(); if (e.key === 'Escape') setEditing(false) }} />
        {record.unit && <span className="text-gray-500 text-xs">{record.unit}</span>}
        <button onClick={save} className="p-1 text-green-600 hover:bg-green-50 rounded"><Check size={14} /></button>
        <button onClick={() => setEditing(false)} className="p-1 text-gray-400 hover:bg-gray-100 rounded"><X size={14} /></button>
      </div>
    )
  }
  return (
    <button data-admin-edit onClick={() => { setVal(record.value || ''); setEditing(true) }}
      className="group/cell flex items-center gap-1 rounded px-1 -mx-1 py-0.5 hover:bg-gray-100">
      <span className="text-gray-900">{record.value || '-'}</span>
      {record.unit && <span className="ml-1 text-gray-500 text-xs">{record.unit}</span>}
      <Edit2 size={12} className="ml-1 text-gray-300 opacity-0 group-hover/cell:opacity-100" />
    </button>
  )
}
