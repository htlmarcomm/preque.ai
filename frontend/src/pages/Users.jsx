import { useEffect, useState } from 'react'
import { KeyRound, Loader2, Plus, Trash2, UserCog } from 'lucide-react'
import { usersApi } from '../lib/api'

// Admin only: who can sign in, and whether they are an admin (manages users and master data)
// or a user (fills PQs, uses master data but can't change it).
export default function Users() {
  const [users, setUsers] = useState([])
  const [loading, setLoading] = useState(true)
  const [form, setForm] = useState({ username: '', password: '', role: 'user' })
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const load = async () => {
    setLoading(true)
    try { setUsers((await usersApi.list()).data) } catch (e) { setError(e.response?.data?.detail || e.message) }
    setLoading(false)
  }
  useEffect(() => { load() }, [])

  const detail = (e) => e.response?.data?.detail || e.message

  const addUser = async (e) => {
    e.preventDefault()
    setError('')
    setSaving(true)
    try {
      await usersApi.create(form)
      setForm({ username: '', password: '', role: 'user' })
      await load()
    } catch (err) { setError(detail(err)) }
    setSaving(false)
  }

  const changeRole = async (u, role) => {
    setError('')
    try { await usersApi.update(u.id, { role }); await load() } catch (err) { setError(detail(err)) }
  }

  const resetPassword = async (u) => {
    const pw = prompt(`New password for ${u.username} (at least 8 characters):`)
    if (!pw) return
    setError('')
    try { await usersApi.update(u.id, { password: pw }); alert(`Password changed for ${u.username}.`) } catch (err) { setError(detail(err)) }
  }

  const removeUser = async (u) => {
    if (!confirm(`Remove ${u.username}? They will no longer be able to sign in. Their filled PQs stay.`)) return
    setError('')
    try { await usersApi.remove(u.id); await load() } catch (err) { setError(detail(err)) }
  }

  const fmt = (d) => (d ? new Date(d + (d.endsWith('Z') ? '' : 'Z')).toLocaleString() : 'Never')

  return (
    <div className="p-8 max-w-4xl mx-auto">
      <div className="flex items-center gap-2 mb-1">
        <UserCog size={22} className="text-gray-700" />
        <h1 className="text-2xl font-semibold text-gray-900">Users</h1>
      </div>
      <p className="text-sm text-gray-500 mb-6">
        <b>Admins</b> add users and change master data (Company Data, File Cabinet, Subcontractors, Unified Projects, Project History).
        <b> Users</b> fill and edit PQs and use the master data, but can't change it.
      </p>

      <form onSubmit={addUser} className="card p-4 mb-6 flex flex-wrap items-end gap-3">
        <div className="flex-1 min-w-[160px]">
          <label className="text-xs text-gray-500">Username</label>
          <input className="input w-full" value={form.username} onChange={e => setForm({ ...form, username: e.target.value })} required />
        </div>
        <div className="flex-1 min-w-[160px]">
          <label className="text-xs text-gray-500">Password (8+ characters)</label>
          <input className="input w-full" type="password" autoComplete="new-password" value={form.password}
            onChange={e => setForm({ ...form, password: e.target.value })} minLength={8} required />
        </div>
        <div>
          <label className="text-xs text-gray-500">Role</label>
          <select className="input" value={form.role} onChange={e => setForm({ ...form, role: e.target.value })}>
            <option value="user">User</option>
            <option value="admin">Admin</option>
          </select>
        </div>
        <button type="submit" className="btn-primary" disabled={saving}>
          {saving ? <Loader2 size={15} className="animate-spin" /> : <Plus size={15} />} Add user
        </button>
      </form>

      {error && <div className="mb-4 rounded-lg border border-red-200 bg-red-50 px-4 py-2 text-sm text-red-700">{error}</div>}

      {loading ? (
        <div className="text-sm text-gray-500 flex items-center gap-2"><Loader2 size={15} className="animate-spin" /> Loading…</div>
      ) : (
        <div className="card overflow-hidden">
          <table className="min-w-full text-sm">
            <thead className="bg-gray-50 text-gray-600 text-xs">
              <tr>
                <th className="text-left font-medium px-4 py-2">Username</th>
                <th className="text-left font-medium px-4 py-2">Role</th>
                <th className="text-left font-medium px-4 py-2">Last sign-in</th>
                <th className="px-4 py-2" />
              </tr>
            </thead>
            <tbody>
              {users.map(u => (
                <tr key={u.id} className="border-t border-gray-100">
                  <td className="px-4 py-2 font-medium text-gray-900">{u.username}</td>
                  <td className="px-4 py-2">
                    <select className="input py-1 text-sm" value={u.role} onChange={e => changeRole(u, e.target.value)}>
                      <option value="user">User</option>
                      <option value="admin">Admin</option>
                    </select>
                  </td>
                  <td className="px-4 py-2 text-gray-500">{fmt(u.last_login)}</td>
                  <td className="px-4 py-2 text-right whitespace-nowrap">
                    <button onClick={() => resetPassword(u)} className="text-gray-400 hover:text-gray-700 mr-3" title="Set a new password"><KeyRound size={16} /></button>
                    <button onClick={() => removeUser(u)} className="text-gray-400 hover:text-red-600" title="Remove user"><Trash2 size={16} /></button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
