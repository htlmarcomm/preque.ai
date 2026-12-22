import { useEffect, useMemo, useRef, useState } from 'react'
import { Loader2, Minus, Plus, RefreshCw, Table2 } from 'lucide-react'
import { formsApi } from '../lib/api'

// The filled PQ, sheet by sheet, drawn like the workbook in Excel (its own column widths, row
// heights, merged boxes, borders, fonts, colours and alignment), shown beside the Review list.
// - green: filled by the app      - red: still to be filled by you      - blue: what you just typed
// `overlay` ({"Sheet!D5": value}) is drawn on top of the saved sheet, so typed answers and edits
// appear at once, before they are saved. `focusKey` ("Sheet!D5") jumps to that box.
const colName = (n) => {
  let s = ''
  while (n > 0) { const m = (n - 1) % 26; s = String.fromCharCode(65 + m) + s; n = Math.floor((n - 1) / 26) }
  return s
}
const H_ALIGN = { center: 'center', centerContinuous: 'center', right: 'right', left: 'left', justify: 'justify', distributed: 'justify', fill: 'left' }
const V_ALIGN = { top: 'top', center: 'middle', bottom: 'bottom', justify: 'middle', distributed: 'middle' }
const GRID = '1px solid #e2e8f0'
const FONT_FALLBACK = 'Calibri, Carlito, Arial, sans-serif'

export default function SheetPreview({ formId, overlay = {}, focusKey = null, refreshKey = 0 }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [active, setActive] = useState(0)
  const [zoom, setZoom] = useState(0.8)
  const scroller = useRef(null)

  const load = async () => {
    if (!formId) return
    setLoading(true)
    setError('')
    try {
      const r = await formsApi.sheetView(formId)
      setData(r.data)
    } catch (e) {
      setError(e.response?.data?.detail || e.message)
    }
    setLoading(false)
  }
  useEffect(() => { load() }, [formId, refreshKey])   // eslint-disable-line react-hooks/exhaustive-deps

  const sheets = data?.sheets || []
  const sheet = sheets[active]

  // Jump to the box being answered / edited
  useEffect(() => {
    if (!focusKey || !sheets.length) return
    const i = focusKey.lastIndexOf('!')
    const sn = focusKey.slice(0, i)
    const idx = sheets.findIndex(s => s.name === sn)
    if (idx >= 0 && idx !== active) setActive(idx)
    const t = setTimeout(() => {
      const el = scroller.current?.querySelector(`[data-cell="${CSS.escape(focusKey.slice(i + 1))}"]`)
      el?.scrollIntoView({ block: 'center', inline: 'center', behavior: 'smooth' })
    }, 60)
    return () => clearTimeout(t)
  }, [focusKey, sheets.length])   // eslint-disable-line react-hooks/exhaustive-deps

  const grid = useMemo(() => {
    if (!sheet) return null
    const byPos = {}
    sheet.cells.forEach(([r, c, v, s, n]) => { byPos[`${r},${c}`] = { v, s: sheet.styles[s] || {}, n } })
    const hiddenRow = (r) => sheet.heights[r] === 0
    const span = {}, covered = new Set(), moved = {}
    sheet.merges.forEach(([r1, c1, r2, c2]) => {
      // rows that are hidden don't count; if the box's first row is hidden it starts lower
      let first = r1
      while (first <= r2 && hiddenRow(first)) first++
      let rs = 0
      for (let r = r1; r <= r2; r++) if (!hiddenRow(r)) rs++
      if (!rs) return
      let hpx = 0
      for (let r = r1; r <= r2; r++) if (!hiddenRow(r)) hpx += sheet.heights[r] ?? sheet.default_height
      span[`${first},${c1}`] = { rs, cs: c2 - c1 + 1, hpx, fixed: true }
      if (first !== r1) moved[`${first},${c1}`] = `${r1},${c1}`
      for (let r = r1; r <= r2; r++) for (let c = c1; c <= c2; c++) if (r !== first || c !== c1) covered.add(`${r},${c}`)
    })
    return { byPos, span, covered, moved, filled: new Set(sheet.filled), manual: new Set(sheet.manual), fixed: new Set(sheet.fixed) }
  }, [sheet])

  // Overlay values for this sheet: {"D5": "typed value"}
  const sheetOverlay = useMemo(() => {
    const out = {}
    if (!sheet) return out
    const prefix = `${sheet.name}!`
    Object.entries(overlay || {}).forEach(([k, v]) => {
      if (k.startsWith(prefix) && v !== undefined && v !== null) out[k.slice(prefix.length)] = String(v)
    })
    return out
  }, [overlay, sheet])

  const focusCell = focusKey && sheet && focusKey.startsWith(`${sheet.name}!`) ? focusKey.slice(sheet.name.length + 1) : null
  const counts = sheet ? {
    filled: sheet.filled.length,
    todo: sheet.manual.filter(c => !(sheetOverlay[c] || '').trim()).length,
  } : { filled: 0, todo: 0 }

  const px = (pt) => Math.max(6, pt * 4 / 3 * zoom)

  const renderCell = (r, c) => {
    const pos = `${r},${c}`
    if (grid.covered.has(pos)) return null
    const coord = `${colName(c)}${r}`
    const sp = grid.span[pos]
    const src = grid.byPos[grid.moved[pos] || pos]
    const st = src?.s || {}
    const w = sheet.widths[c - 1]
    const hiddenCol = w === 0
    const anchorCoord = grid.moved[pos] ? (() => { const [rr, cc] = grid.moved[pos].split(','); return `${colName(+cc)}${rr}` })() : coord
    const typed = sheetOverlay[anchorCoord]
    const base = src?.v ?? ''
    const text = typed !== undefined && typed.trim() !== '' ? typed : base
    const isTyped = typed !== undefined && typed.trim() !== '' && typed !== base
    const isFilled = grid.filled.has(anchorCoord) && !!text
    const isTodo = grid.manual.has(anchorCoord) && !text.trim()
    const isFocus = focusCell === anchorCoord
    const wraps = !!st.w || isTyped || isFilled

    const style = {
      padding: hiddenCol ? 0 : `0 ${2 * zoom}px`,
      fontFamily: st.fn ? `"${st.fn}", ${FONT_FALLBACK}` : FONT_FALLBACK,
      fontSize: px(st.sz || 11),
      fontWeight: st.b ? 700 : 400,
      fontStyle: st.i ? 'italic' : 'normal',
      textDecoration: st.u ? 'underline' : 'none',
      color: st.fc ? `#${st.fc}` : '#000',
      background: st.bg ? `#${st.bg}` : 'transparent',
      textAlign: H_ALIGN[st.ha] || (src?.n ? 'right' : 'left'),
      verticalAlign: V_ALIGN[st.va] || 'bottom',
      borderLeft: hiddenCol ? 'none' : (st.bl || (sheet.gridlines ? GRID : 'none')),
      borderRight: hiddenCol ? 'none' : (st.br || (sheet.gridlines ? GRID : 'none')),
      borderTop: st.bt || (sheet.gridlines ? GRID : 'none'),
      borderBottom: st.bb || (sheet.gridlines ? GRID : 'none'),
      overflow: 'hidden',
      lineHeight: 1.15,
    }
    if (st.ind) style.paddingLeft = (2 + st.ind * 9) * zoom
    if (isTyped) { style.background = '#eff6ff'; style.color = '#1e3a8a' }
    else if (isFilled) { style.background = '#ecfdf5'; style.color = '#14532d' }
    if (isTodo) { style.background = '#fef2f2'; style.boxShadow = 'inset 0 0 0 2px #ef4444' }
    if (isFocus) style.boxShadow = 'inset 0 0 0 2px #2563eb'

    // Text: wraps only in a "wrap text" cell (and in answers); otherwise it stays on one line and,
    // outside merged boxes, runs on over the empty cells to its right, like Excel.
    const rot = st.rot || 0
    const inner = { whiteSpace: wraps ? 'pre-wrap' : 'pre', wordBreak: wraps ? 'break-word' : 'normal' }
    if (sp?.fixed || grid.fixed.has(r)) inner.maxHeight = (sp ? sp.hpx : (sheet.heights[r] ?? sheet.default_height)) * zoom
    if (sp?.fixed || grid.fixed.has(r)) inner.overflow = 'hidden'
    if (rot === 255) { inner.writingMode = 'vertical-rl'; inner.textOrientation = 'upright'; inner.margin = '0 auto' }
    else if (rot > 0 && rot <= 90) { inner.writingMode = 'vertical-rl'; inner.transform = 'rotate(180deg)'; inner.margin = '0 auto' }
    else if (rot > 90 && rot <= 180) { inner.writingMode = 'vertical-rl'; inner.margin = '0 auto' }
    // Runs on to the right only while the next cell is empty (Excel cuts it off at a filled cell)
    const nextHasText = () => {
      const nx = grid.byPos[`${r},${c + 1}`]
      const nxCoord = `${colName(c + 1)}${r}`
      return !!(nx?.v || (sheetOverlay[nxCoord] || '').trim()) || !!grid.span[`${r},${c + 1}`]
    }
    if (!wraps && !sp && !rot && text && !nextHasText()) { style.overflow = 'visible'; style.maxWidth = 0; inner.overflow = 'visible' }

    return (
      <td key={c} data-cell={anchorCoord} rowSpan={sp?.rs} colSpan={sp?.cs} style={style}
        title={isTodo ? `${anchorCoord}: to be filled by you` : text ? `${anchorCoord}: ${text}` : anchorCoord}>
        {hiddenCol ? null : <div style={inner}>{text}</div>}
      </td>
    )
  }

  return (
    <div className="card flex flex-col overflow-hidden h-full">
      <div className="flex items-center gap-2 px-3 py-2 border-b border-gray-100">
        <Table2 size={15} className="text-green-700" />
        <span className="text-sm font-medium text-gray-900">Excel preview</span>
        {sheet && <span className="text-xs text-gray-400">· {counts.filled} filled · <span className={counts.todo ? 'text-red-600' : ''}>{counts.todo} to fill</span></span>}
        <div className="ml-auto flex items-center gap-1">
          <button onClick={() => setZoom(z => Math.max(0.5, +(z - 0.1).toFixed(1)))} className="p-1 text-gray-500 hover:bg-gray-100 rounded" title="Zoom out"><Minus size={14} /></button>
          <span className="text-xs text-gray-500 w-9 text-center">{Math.round(zoom * 100)}%</span>
          <button onClick={() => setZoom(z => Math.min(1.5, +(z + 0.1).toFixed(1)))} className="p-1 text-gray-500 hover:bg-gray-100 rounded" title="Zoom in"><Plus size={14} /></button>
          <button onClick={load} className="p-1 text-gray-500 hover:bg-gray-100 rounded ml-1" title="Reload from the saved form"><RefreshCw size={14} className={loading ? 'animate-spin' : ''} /></button>
        </div>
      </div>

      <div className="flex items-center gap-3 px-3 py-1.5 border-b border-gray-100 text-[11px] text-gray-500">
        <span className="flex items-center gap-1"><span className="w-3 h-3 rounded-sm bg-green-100 border border-green-400" /> Filled</span>
        <span className="flex items-center gap-1"><span className="w-3 h-3 rounded-sm bg-red-100 border-2 border-red-500" /> To fill</span>
        <span className="flex items-center gap-1"><span className="w-3 h-3 rounded-sm bg-blue-100 border border-blue-400" /> Your input</span>
      </div>

      <div ref={scroller} className="flex-1 overflow-auto bg-white">
        {loading && !data && <div className="p-6 text-sm text-gray-500 flex items-center gap-2"><Loader2 size={15} className="animate-spin" /> Loading the sheet…</div>}
        {error && <div className="p-4 text-sm text-red-600">{error}</div>}
        {sheet && grid && (
          <table style={{ borderCollapse: 'collapse', tableLayout: 'fixed', width: 'max-content', background: '#fff' }}>
            <colgroup>
              <col style={{ width: 30 }} />
              {sheet.widths.map((w, i) => <col key={i} style={{ width: w * zoom }} />)}
            </colgroup>
            <thead>
              <tr>
                <th className="sticky top-0 left-0 z-30 bg-gray-100" style={{ border: '1px solid #cbd5e1', height: 18 }} />
                {sheet.widths.map((w, i) => (
                  <th key={i} className="sticky top-0 z-20 bg-gray-100 font-normal text-gray-500 overflow-hidden"
                    style={{ fontSize: 10, height: 18, padding: 0, border: w ? '1px solid #cbd5e1' : 'none' }}>{w ? colName(i + 1) : ''}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {Array.from({ length: sheet.rows }, (_, ri) => {
                const r = ri + 1
                const h = sheet.heights[r]
                if (h === 0) return null
                return (
                  <tr key={r} style={{ height: (h ?? sheet.default_height) * zoom }}>
                    <td className="sticky left-0 z-10 bg-gray-100 text-center text-gray-500" style={{ fontSize: 10, padding: 0, border: '1px solid #cbd5e1' }}>{r}</td>
                    {sheet.widths.map((_, ci) => renderCell(r, ci + 1))}
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>

      {sheets.length > 1 && (
        <div className="flex gap-1 px-2 py-1.5 border-t border-gray-100 overflow-x-auto bg-gray-50">
          {sheets.map((s, i) => {
            const todo = s.manual.filter(c => !(String(overlay[`${s.name}!${c}`] || '')).trim()).length
            return (
              <button key={s.name} onClick={() => setActive(i)}
                className={`text-xs px-3 py-1 rounded whitespace-nowrap ${i === active ? 'bg-white shadow-sm border border-gray-200 font-medium text-gray-900' : 'text-gray-600 hover:bg-white'}`}>
                {s.name}{todo ? <span className="ml-1 text-red-600">({todo})</span> : null}
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}
