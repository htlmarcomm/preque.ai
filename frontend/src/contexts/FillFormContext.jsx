import React, { createContext, useContext, useState, useRef, useMemo, useEffect } from 'react'
import { formsApi } from '../lib/api'

// Internal-reference fields are remembered in this browser only (localStorage),
// so they survive closing and reopening the site. They are never sent anywhere.
const INTERNAL_REF_KEY = 'preque.internalRef'
function loadInternalRef() {
  try { return JSON.parse(localStorage.getItem(INTERNAL_REF_KEY)) || {} } catch { return {} }
}

const FillFormContext = createContext()

// Fill Form progress is kept in this browser as you go, so a page refresh brings you back to the
// same step with the processed form, your typed answers and project picks. The uploaded file itself
// can't be kept by a browser: a refresh before processing keeps the other details but needs the file
// picked again. "Start over" and signing out clear it.
const PROGRESS_KEY = 'preque.fillForm.v1'
export function clearFillFormProgress() {
  try { localStorage.removeItem(PROGRESS_KEY) } catch { /* nothing stored */ }
}
function loadProgress() {
  try {
    const p = JSON.parse(localStorage.getItem(PROGRESS_KEY))
    if (!p || typeof p !== 'object') return {}
    // A refresh during processing: the file is gone, so go back to the upload step.
    if (!p.result && p.step > 0) p.step = 0
    return p
  } catch { return {} }
}

export function FillFormProvider({ children }) {
  const saved = useRef(loadProgress()).current
  const [step, setStep] = useState(saved.step || 0)
  const [mode, setMode] = useState(saved.mode ?? null)
  const [clientName, setClientName] = useState(saved.clientName || '')
  // Internal-reference fields: UI only. Never sent to the backend, never
  // written into the filled preque, exports or history.
  const [bdIncharge, setBdIncharge] = useState(() => loadInternalRef().bdIncharge || '')
  const [industrySector, setIndustrySector] = useState(() => loadInternalRef().industrySector || '')
  const [refClientName, setRefClientName] = useState(() => loadInternalRef().refClientName || '')
  useEffect(() => {
    try {
      localStorage.setItem(INTERNAL_REF_KEY, JSON.stringify({ bdIncharge, industrySector, refClientName }))
    } catch { /* storage unavailable: fields just won't persist */ }
  }, [bdIncharge, industrySector, refClientName])
  // Which Contact Person-1 the form gets: MEP (Sachin), HVAC (Vishal) or ALL (Jasraj)
  const [contactScope, setContactScope] = useState(saved.contactScope || 'ALL')
  const [file, setFile] = useState(null)
  const [dragOver, setDragOver] = useState(false)
  const [loading, setLoading] = useState(false)
  const [result, setResult] = useState(saved.result || null)
  const [humanAnswers, setHumanAnswers] = useState(saved.humanAnswers || {})
  const [savingField, setSavingField] = useState(null)
  const [savedFields, setSavedFields] = useState(() => new Set(saved.savedFields || []))
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState(null)
  
  // Picker state
  const [pendingTables, setPendingTables] = useState(saved.pendingTables || [])
  const [activePendingIndex, setActivePendingIndex] = useState(saved.activePendingIndex ?? null)
  const [pickerCandidates, setPickerCandidates] = useState([])
  const [pickerSelectedIds, setPickerSelectedIds] = useState(() => new Set(saved.pickerSelectedIds || []))

  // Keep the progress (a short moment after each change, so typing stays smooth)
  useEffect(() => {
    const t = setTimeout(() => {
      const snap = {
        step, mode, clientName, contactScope, result, humanAnswers,
        savedFields: [...savedFields], pendingTables, activePendingIndex,
        pickerSelectedIds: [...pickerSelectedIds],
      }
      try {
        localStorage.setItem(PROGRESS_KEY, JSON.stringify(snap))
      } catch {
        // Too big for the browser's storage: keep everything but the filled values, which are
        // fetched again from the server after a refresh.
        try {
          const small = { ...snap, result: result ? { ...result, filled_data: undefined, refetch: true } : null }
          localStorage.setItem(PROGRESS_KEY, JSON.stringify(small))
        } catch { /* storage unavailable */ }
      }
    }, 400)
    return () => clearTimeout(t)
  }, [step, mode, clientName, contactScope, result, humanAnswers, savedFields, pendingTables, activePendingIndex, pickerSelectedIds])

  // After a refresh: bring the saved form up to date from the server (values filled since, or
  // ones that didn't fit in the browser's storage)
  useEffect(() => {
    if (!saved.result?.form_id) return
    formsApi.get(saved.result.form_id)
      .then(r => setResult(prev => prev ? { ...prev, filled_data: r.data.filled_data, refetch: undefined } : prev))
      .catch(e => {
        if (e.response?.status === 404) {        // the form was deleted meanwhile: start fresh
          clearFillFormProgress()
          setResult(null); setStep(0)
        }
      })
  }, [])   // eslint-disable-line react-hooks/exhaustive-deps
  const [pickerSearch, setPickerSearch] = useState('')
  const [pickerLoading, setPickerLoading] = useState(false)
  const [pickerSubmitting, setPickerSubmitting] = useState(false)
  
  // PR variables for project_reference table types
  const [refRegionFilter, setRefRegionFilter] = useState('')
  const [refStatusFilter, setRefStatusFilter] = useState('')
  
  // PD variables for project_details table types
  const [pdFiles, setPdFiles] = useState([])
  const [pdActiveFile, setPdActiveFile] = useState(null)
  const [pdActiveSheet, setPdActiveSheet] = useState(null)
  const [pdRecords, setPdRecords] = useState(null)
  const [pdRecordsTotal, setPdRecordsTotal] = useState(0)
  const [pdPage, setPdPage] = useState(1)
  const [pdSearch, setPdSearch] = useState('')
  const [pdFilters, setPdFilters] = useState([])
  const [pdActiveFilterValues, setPdActiveFilterValues] = useState({})
  const [pdLoadingRecords, setPdLoadingRecords] = useState(false)
  
  // Preview state
  const [preview, setPreview] = useState(null)
  const [previewLoading, setPreviewLoading] = useState(false)
  const [activeSheet, setActiveSheet] = useState(null)
  const [previewSearch, setPreviewSearch] = useState('')
  const [copiedCell, setCopiedCell] = useState(null)
  
  // Export state
  const [exporting, setExporting] = useState(false)
  const [googleSheetLink, setGoogleSheetLink] = useState(null)
  
  const reset = () => {
    clearFillFormProgress()
    setStep(0); setMode(null); setClientName(''); setContactScope('ALL'); setFile(null)
    setResult(null); setHumanAnswers({}); setSavedFields(new Set()); setError(null)
    setPreview(null); setPreviewLoading(false); setActiveSheet(null)
    setExporting(false); setGoogleSheetLink(null)
    setPendingTables([]); setActivePendingIndex(null); setPickerCandidates([]); setPickerSelectedIds(new Set()); setPickerSearch('')
    setRefRegionFilter(''); setRefStatusFilter('');
    setPdFiles([]); setPdActiveFile(null); setPdActiveSheet(null); setPdRecords(null); setPdRecordsTotal(0); setPdPage(1); setPdSearch(''); setPdFilters([]); setPdActiveFilterValues({});
  }

  // Memoized: this provider holds ~50 pieces of state, so rebuilding a plain
  // object here on every render would make every consumer re-render on any
  // single keystroke anywhere in the Fill Form flow (e.g. typing in the
  // preview search box would re-render the whole picker table). The setters
  // returned by useState are referentially stable, so only the *value* slots
  // that actually changed need to be in the dependency array.
  const value = useMemo(() => ({
    step, setStep,
    mode, setMode,
    clientName, setClientName,
    bdIncharge, setBdIncharge,
    industrySector, setIndustrySector,
    refClientName, setRefClientName,
    contactScope, setContactScope,
    file, setFile,
    dragOver, setDragOver,
    loading, setLoading,
    result, setResult,
    humanAnswers, setHumanAnswers,
    savingField, setSavingField,
    savedFields, setSavedFields,
    copied, setCopied,
    error, setError,
    pendingTables, setPendingTables,
    activePendingIndex, setActivePendingIndex,
    pickerCandidates, setPickerCandidates,
    pickerSelectedIds, setPickerSelectedIds,
    pickerSearch, setPickerSearch,
    pickerLoading, setPickerLoading,
    pickerSubmitting, setPickerSubmitting,
    refRegionFilter, setRefRegionFilter,
    refStatusFilter, setRefStatusFilter,
    pdFiles, setPdFiles,
    pdActiveFile, setPdActiveFile,
    pdActiveSheet, setPdActiveSheet,
    pdRecords, setPdRecords,
    pdRecordsTotal, setPdRecordsTotal,
    pdPage, setPdPage,
    pdSearch, setPdSearch,
    pdFilters, setPdFilters,
    pdActiveFilterValues, setPdActiveFilterValues,
    pdLoadingRecords, setPdLoadingRecords,
    preview, setPreview,
    previewLoading, setPreviewLoading,
    activeSheet, setActiveSheet,
    previewSearch, setPreviewSearch,
    copiedCell, setCopiedCell,
    exporting, setExporting,
    googleSheetLink, setGoogleSheetLink,
    reset
  }), [
    step, mode, clientName, bdIncharge, industrySector, refClientName, contactScope, file, dragOver, loading, result, humanAnswers,
    savingField, savedFields, copied, error, pendingTables, activePendingIndex,
    pickerCandidates, pickerSelectedIds, pickerSearch, pickerLoading, pickerSubmitting,
    refRegionFilter, refStatusFilter, pdFiles, pdActiveFile, pdActiveSheet,
    pdRecords, pdRecordsTotal, pdPage, pdSearch, pdFilters, pdActiveFilterValues,
    pdLoadingRecords, preview, previewLoading, activeSheet, previewSearch,
    copiedCell, exporting, googleSheetLink
  ])

  return (
    <FillFormContext.Provider value={value}>
      {children}
    </FillFormContext.Provider>
  )
}

export function useFillForm() {
  const context = useContext(FillFormContext)
  if (!context) {
    throw new Error('useFillForm must be used within a FillFormProvider')
  }
  return context
}
