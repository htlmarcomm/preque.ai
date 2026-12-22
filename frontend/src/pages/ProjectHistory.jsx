import { useState, useEffect } from 'react'
import { Search, Trash2, Upload, Loader2, ChevronDown, ChevronRight, FileSpreadsheet, X } from 'lucide-react'
import { projectDataApi } from '../lib/api'

// Project History = the project Excels the app fills PQ project tables from (the project picker in
// Fill Form). Every sheet of an uploaded Excel is read; each row is one project.
export default function ProjectHistory() {
  const [files, setFiles] = useState([])
  const [loading, setLoading] = useState(true)
  const [importing, setImporting] = useState(null)        // name of the file being read
  const [replace, setReplace] = useState(false)   // default: only add, never remove anything
  const [results, setResults] = useState([])
  const [open, setOpen] = useState({})                    // source_file -> expanded
  const [view, setView] = useState(null)                  // { file, sheet }
  const [rows, setRows] = useState({ records: [], columns: [], total: 0 })
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)

  const load = async () => {
    setLoading(true)
    try { setFiles((await projectDataApi.getFiles()).data || []) } catch (e) { console.error(e) }
    setLoading(false)
  }
  useEffect(() => { load() }, [])

  const loadRows = async (v, p = 1, q = search) => {
    if (!v) return
    try {
      const r = await projectDataApi.getSheetRecords(v.file, v.sheet, { page: p, page_size: 50, search: q || undefined })
      setRows(r.data); setPage(p)
    } catch (e) { console.error(e) }
  }
  useEffect(() => { loadRows(view, 1, '') ; setSearch('') }, [view])

  const handleUpload = async (e) => {
    const picked = [...(e.target.files || [])]
    e.target.value = ''
    if (!picked.length) return
    const out = []
    for (const f of picked) {
      setImporting(f.name)
      try {
        const r = await projectDataApi.importExcel(f, replace)
        out.push({ name: f.name, ok: true, ...r.data })
      } catch (err) {
        out.push({ name: f.name, ok: false, error: err.response?.data?.detail || err.message })
      }
    }
    setImporting(null)
    setResults(out)
    await load()
  }

  const deleteFile = async (name) => {
    if (!confirm(`Remove all projects imported from "${name}"? The Excel itself on your computer is not affected.`)) return
    await projectDataApi.deleteFile(name)
    if (view?.file === name) setView(null)
    load()
  }

  const totalRows = files.reduce((n, f) => n + (f.total_rows || 0), 0)
  const cols = (rows.columns || []).slice(0, 12)

  return (
    <div className="p-8 max-w-6xl mx-auto">
      <div className="flex items-start justify-between mb-6 gap-4">
        <div>
          <h1 className="text-2xl font-semibold text-gray-900">Project History</h1>
          <p className="text-sm text-gray-500 mt-1">
            {totalRows.toLocaleString()} projects from {files.length} Excel files. These are the projects you pick from when a PQ asks for project lists.
          </p>
        </div>
        <div className="flex flex-col items-end gap-2">
          <label data-admin-only className={`btn-primary ${importing ? 'opacity-70 cursor-not-allowed' : 'cursor-pointer'}`}>
            {importing ? <Loader2 size={15} className="animate-spin" /> : <Upload size={15} />}
            {importing ? `Reading ${importing}…` : 'Upload project Excel'}
            <input type="file" className="hidden" accept=".xlsx,.xlsm" multiple onChange={handleUpload} disabled={!!importing} />
          </label>
          <label data-admin-only className="text-xs text-gray-600 flex items-center gap-2 cursor-pointer" title="If an Excel with the same file name was uploaded before, its old projects are removed first, so edited rows aren't doubled.">
            <input type="checkbox" checked={replace} onChange={e => setReplace(e.target.checked)} />
            Replace the earlier upload of the same file
          </label>
        </div>
      </div>

      {results.length > 0 && (
        <div className="mb-6 rounded-lg border border-gray-200 bg-white p-4 text-sm">
          <div className="flex justify-between items-center mb-2">
            <span className="font-medium text-gray-900">Upload result</span>
            <button onClick={() => setResults([])} className="text-gray-400 hover:text-gray-600"><X size={15} /></button>
          </div>
          {results.map(r => (
            <div key={r.name} className={r.ok ? 'text-gray-700' : 'text-red-600'}>
              <b>{r.name}</b>: {r.ok
                ? `${r.sheets_processed} sheets read, ${r.rows_ingested} projects added` +
                  (r.rows_replaced ? `, ${r.rows_replaced} from the earlier upload replaced` : '') +
                  (r.rows_skipped_duplicate ? `, ${r.rows_skipped_duplicate} already there (skipped)` : '')
                : r.error}
            </div>
          ))}
        </div>
      )}

      {loading ? (
        <div className="text-gray-500 text-sm flex items-center gap-2"><Loader2 size={15} className="animate-spin" /> Loading…</div>
      ) : files.length === 0 ? (
        <div className="text-gray-500 text-sm">No project Excels yet. Upload one to start.</div>
      ) : (
        <div className="space-y-3">
          {files.map(f => (
            <div key={f.source_file} className="rounded-lg border border-gray-200 bg-white">
              <div className="flex items-center gap-3 px-4 py-3">
                <button onClick={() => setOpen(o => ({ ...o, [f.source_file]: !o[f.source_file] }))} className="text-gray-500">
                  {open[f.source_file] ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                </button>
                <FileSpreadsheet size={18} className="text-green-600" />
                <div className="flex-1 min-w-0">
                  <div className="font-medium text-gray-900 truncate">{f.source_file}</div>
                  <div className="text-xs text-gray-500">{f.sheets.length} sheets · {f.total_rows} projects</div>
                </div>
                <button data-admin-only onClick={() => deleteFile(f.source_file)} className="text-gray-400 hover:text-red-600" title="Remove this file's projects">
                  <Trash2 size={16} />
                </button>
              </div>
              {open[f.source_file] && (
                <div className="border-t border-gray-100 px-4 py-2 flex flex-wrap gap-2">
                  {f.sheets.map(s => {
                    const active = view?.file === f.source_file && view?.sheet === s.source_sheet
                    return (
                      <button key={s.source_sheet} onClick={() => setView(active ? null : { file: f.source_file, sheet: s.source_sheet })}
                        className={`text-xs px-3 py-1.5 rounded-full border ${active ? 'bg-red-50 border-red-300 text-red-700' : 'border-gray-200 text-gray-700 hover:bg-gray-50'}`}>
                        {s.source_sheet} <span className="text-gray-400">({s.row_count})</span>
                      </button>
                    )
                  })}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {view && (
        <div className="mt-6 rounded-lg border border-gray-200 bg-white">
          <div className="flex items-center gap-3 px-4 py-3 border-b border-gray-100">
            <div className="flex-1 text-sm"><b>{view.sheet}</b> <span className="text-gray-500">· {view.file} · {rows.total} projects</span></div>
            <div className="relative w-64">
              <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
              <input className="input w-full pl-8 text-sm" placeholder="Search this sheet…" value={search}
                onChange={e => setSearch(e.target.value)} onKeyDown={e => e.key === 'Enter' && loadRows(view, 1, search)} />
            </div>
            <button onClick={() => setView(null)} className="text-gray-400 hover:text-gray-600"><X size={16} /></button>
          </div>
          <div className="overflow-x-auto">
            <table className="min-w-full text-xs">
              <thead className="bg-gray-50 text-gray-600">
                <tr>{cols.map(c => <th key={c.key} className="text-left font-medium px-3 py-2 whitespace-nowrap">{c.display_label}</th>)}</tr>
              </thead>
              <tbody>
                {rows.records.map(r => (
                  <tr key={r.id} className="border-t border-gray-100">
                    {cols.map(c => <td key={c.key} className="px-3 py-2 text-gray-700 max-w-xs truncate" title={r.data?.[c.key]}>{r.data?.[c.key]}</td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {rows.total > 50 && (
            <div className="flex justify-end gap-2 px-4 py-2 border-t border-gray-100 text-xs">
              <button className="btn-secondary" disabled={page <= 1} onClick={() => loadRows(view, page - 1)}>Previous</button>
              <span className="self-center text-gray-500">Page {page} of {Math.ceil(rows.total / 50)}</span>
              <button className="btn-secondary" disabled={page * 50 >= rows.total} onClick={() => loadRows(view, page + 1)}>Next</button>
            </div>
          )}
          {(rows.columns || []).length > 12 && <div className="px-4 py-2 text-xs text-gray-400">Showing the first 12 of {rows.columns.length} columns. All columns are used when filling PQs.</div>}
        </div>
      )}
    </div>
  )
}
