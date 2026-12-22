import { useState } from 'react'
import { Check, X, Edit2, Trash2 } from 'lucide-react'
import { companyApi } from '../lib/api'

// Company page "Contact Persons" section.
//
// Contact Person-1 is one of three people, picked per form on Fill Form by scope of work.
// MEP uses the original Contact Person 1 rows; HVAC and ALL have their own rows. Keys must match
// backend/services/contacts.py (sub_contact_key).
//
// Contact Person-2 is not stored: it is typed in on each form at the Review step. Any old saved
// Contact Person 2 rows are listed greyed out ("not used in forms") so they can be deleted.

const CATEGORY = 'Contact Persons'
const PARTS = [
  { part: 'name', label: 'Name' },
  { part: 'designation', label: 'Designation' },
  { part: 'mobile', label: 'Mobile' },
]
const PEOPLE = [
  { scope: 'MEP', title: 'MEP' },
  { scope: 'HVAC', title: 'HVAC' },
  { scope: 'ALL', title: 'Any / All' },
]

const keyFor = (scope, part) =>
  scope === 'MEP' ? `contact_person_1_${part}` : `contact_person_1_${scope.toLowerCase()}_${part}`

export const isContactPerson1Key = (key) => /^contact_person_1_/.test(key || '')
export const isContactPerson2Key = (key) => /^contact_person_2_/.test(key || '')

function EditableCell({ field, fieldKey, label, onSaved }) {
  const [editing, setEditing] = useState(false)
  const [val, setVal] = useState('')
  const [busy, setBusy] = useState(false)

  const start = () => { setVal(field?.value || ''); setEditing(true) }
  const save = async () => {
    setBusy(true)
    try {
      if (field) await companyApi.updateField(field.id, { value: val })
      else await companyApi.createField({ category: CATEGORY, field_key: fieldKey, field_label: label, value: val })
      setEditing(false)
      onSaved()
    } finally { setBusy(false) }
  }

  if (editing) {
    return (
      <div className="flex items-center gap-1">
        <input className="input w-full text-sm" value={val} autoFocus
          onChange={e => setVal(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') save(); if (e.key === 'Escape') setEditing(false) }} />
        <button onClick={save} disabled={busy} className="p-1 text-green-600 hover:bg-green-50 rounded"><Check size={14} /></button>
        <button onClick={() => setEditing(false)} className="p-1 text-gray-400 hover:bg-gray-100 rounded"><X size={14} /></button>
      </div>
    )
  }
  return (
    <button data-admin-edit onClick={start} className="group/cell w-full text-left flex items-center gap-2 rounded px-1 -mx-1 py-0.5 hover:bg-gray-100">
      <span className={field?.value ? 'text-gray-900' : 'text-gray-300 italic'}>{field?.value || 'Not set'}</span>
      <Edit2 size={12} className="text-gray-300 opacity-0 group-hover/cell:opacity-100 flex-shrink-0" />
    </button>
  )
}

export default function ContactPersonsCard({ fields, onChanged, onDelete }) {
  const byKey = Object.fromEntries(fields.map(f => [f.field_key, f]))
  const oldContact2 = fields.filter(f => isContactPerson2Key(f.field_key))

  return (
    <div className="card overflow-hidden">
      <div className="px-4 py-3 bg-gray-50 border-b border-gray-100">
        <h3 className="text-xs font-semibold text-gray-500 uppercase tracking-wider">{CATEGORY}</h3>
      </div>

      {/* Contact Person-1 */}
      <div className="px-4 pt-4 pb-2">
        <p className="text-sm font-semibold text-gray-900">Contact Person-1</p>
        <p className="text-xs text-gray-500 mt-0.5">Chosen per form on Fill Form by scope of work. Click a value to edit it.</p>
      </div>
      <table className="w-full text-sm">
        <colgroup><col className="w-32" /><col /><col /><col /></colgroup>
        <thead className="text-xs text-gray-500 border-b border-gray-100">
          <tr>
            <th className="px-4 py-2 text-left font-medium">Scope</th>
            {PARTS.map(p => <th key={p.part} className="px-4 py-2 text-left font-medium">{p.label}</th>)}
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-50">
          {PEOPLE.map(person => (
            <tr key={person.scope} className="hover:bg-gray-50">
              <td className="px-4 py-3">
                <span className="px-2 py-0.5 rounded bg-brand-50 text-brand-700 text-xs font-medium">{person.title}</span>
              </td>
              {PARTS.map(p => {
                const k = keyFor(person.scope, p.part)
                const label = person.scope === 'MEP'
                  ? `Contact Person 1 – ${p.label}`
                  : `Contact Person-1 (${person.scope}) ${p.label}`
                return (
                  <td key={p.part} className="px-4 py-3">
                    <EditableCell field={byKey[k]} fieldKey={k} label={label} onSaved={onChanged} />
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>

      {/* Contact Person-2 */}
      <div className="px-4 pt-5 pb-4 border-t border-gray-100 mt-2">
        <p className="text-sm font-semibold text-gray-900">Contact Person-2</p>
        <p className="text-xs text-gray-500 mt-0.5">
          Not saved here. Forms leave Contact Person-2 blank so you type it in at the Review step.
        </p>
        {oldContact2.length > 0 && (
          <div className="mt-3 rounded-lg border border-dashed border-gray-200 p-3">
            <p className="text-xs text-gray-400 mb-2">Saved earlier, not used in forms:</p>
            <div className="space-y-1">
              {oldContact2.map(f => (
                <div key={f.id} className="flex items-center gap-3 text-sm text-gray-400">
                  <span className="w-56 truncate">{f.field_label}</span>
                  <span className="flex-1 truncate">{f.value || '—'}</span>
                  <button data-admin-only onClick={() => onDelete(f.id)} title="Delete this saved value"
                    className="p-1 text-gray-300 hover:text-red-600 hover:bg-red-50 rounded"><Trash2 size={13} /></button>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
