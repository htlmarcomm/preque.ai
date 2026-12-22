import axios from 'axios'

const TOKEN_KEY = 'preque_token'

// SECURITY: this used to send a static X-API-Key baked into the build at
// compile time (import.meta.env.VITE_API_KEY) -- meaning the "secret" was
// actually public, readable by anyone who opened devtools on the live site.
// Real per-user login (backend/routers/auth_router.py) replaces that: the
// token below is obtained at runtime via POST /api/auth/login and lives
// only in this browser's localStorage, never in the shipped JS.
export function getToken() {
  return localStorage.getItem(TOKEN_KEY)
}
export function setToken(token) {
  localStorage.setItem(TOKEN_KEY, token)
}
export function clearToken() {
  localStorage.removeItem(TOKEN_KEY)
}

// Local dev sets VITE_API_URL explicitly (frontend/.env) to point at the
// separate backend dev server on :8000. In production the built frontend is
// served by the backend itself from the same origin (see backend/main.py),
// so an unset VITE_API_URL falls back to '' -- a relative baseURL, meaning
// requests go to whatever origin the page was actually loaded from, with no
// URL to hardcode or get wrong at build time.
export const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL || '',
  timeout: 60000, // 60s default timeout
})

api.interceptors.request.use((config) => {
  const token = getToken()
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

// A 401 means the token is missing/expired/invalid -- clear it and send the
// user back to login rather than letting every page individually handle it.
api.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401 && window.location.pathname !== '/login') {
      clearToken()
      window.location.href = '/login'
    }
    // 403: a user (not an admin) tried to change master data. Say so once, here, for every page.
    if (err.response?.status === 403) {
      const d = err.response?.data?.detail
      alert(typeof d === 'string' ? d : 'Only an admin can do this.')
    }
    return Promise.reject(err)
  }
)

// A plain <a href> or <img>/<iframe src> can't carry the X-API-Key header, so
// any endpoint protected by the API key (all of /api/*) can't be linked to
// directly -- it has to be fetched through the authenticated `api` client and
// turned into a blob first. These two helpers are that path.

export const authApi = {
  login: (username, password) => api.post('/api/auth/login', { username, password }),
  me: () => api.get('/api/auth/me'),
}

// Users and roles (admin only)
export const usersApi = {
  list: () => api.get('/api/auth/users'),
  create: (data) => api.post('/api/auth/users', data),
  update: (id, data) => api.put(`/api/auth/users/${id}`, data),
  remove: (id) => api.delete(`/api/auth/users/${id}`),
}

// Fetches an authenticated GET endpoint and triggers a normal browser
// "Save As" for it.
export async function downloadFile(url, filename) {
  const res = await api.get(url, { responseType: 'blob' })
  const blobUrl = window.URL.createObjectURL(res.data)
  const a = document.createElement('a')
  a.href = blobUrl
  a.download = filename || ''
  document.body.appendChild(a)
  a.click()
  a.remove()
  window.URL.revokeObjectURL(blobUrl)
}

// Same as downloadFile, but for endpoints that need a POST body (e.g.
// exporting a specific set of selected record IDs) rather than a plain GET.
async function downloadFile2Post(url, body, filename) {
  const res = await api.post(url, body, { responseType: 'blob' })
  const blobUrl = window.URL.createObjectURL(res.data)
  const a = document.createElement('a')
  a.href = blobUrl
  a.download = filename || ''
  document.body.appendChild(a)
  a.click()
  a.remove()
  window.URL.revokeObjectURL(blobUrl)
}

// Fetches an authenticated GET endpoint as a blob object URL, for inline
// <img>/<iframe> previews. Caller owns the returned URL and must
// window.URL.revokeObjectURL(...) it once no longer displayed.
export async function fetchAsObjectURL(url) {
  const res = await api.get(url, { responseType: 'blob' })
  return window.URL.createObjectURL(res.data)
}

// Company Data
export const companyApi = {
  getFields: (category) => api.get('/api/company/fields', { params: category ? { category } : {} }),
  createField: (data) => api.post('/api/company/fields', data),
  updateField: (id, data) => api.put(`/api/company/fields/${id}`, data),
  deleteField: (id) => api.delete(`/api/company/fields/${id}`),
  getCategories: () => api.get('/api/company/categories'),
  seed: () => api.post('/api/company/seed'),
  importExcel: (file) => {
    const fd = new FormData(); fd.append('file', file)
    return api.post('/api/company/import-excel', fd)
  },
  importProjectsExcel: (file) => {
    const fd = new FormData(); fd.append('file', file)
    return api.post('/api/company/import-projects', fd)
  },
  bulkImportProjectReferences: (file) => {
    const fd = new FormData(); fd.append('file', file)
    return api.post('/api/company/project-references/bulk-import', fd)
  },
  getFinancialRecords: (category, year) => api.get('/api/company/financial-records', { params: { category, year } }),
  createFinancialRecord: (data) => api.post('/api/company/financial-records', data),
  updateFinancialRecord: (id, data) => api.put(`/api/company/financial-records/${id}`, data),
  deleteFinancialRecord: (id) => api.delete(`/api/company/financial-records/${id}`),
  getProjectReferences: (params) => api.get('/api/company/project-references', { params }),
  getProjectReferenceFilterOptions: () => api.get('/api/company/project-references/filter-options'),
  exportProjectReferences: (ids) => downloadFile2Post('/api/company/project-references/export', { ids }, 'client_references.xlsx'),
  searchCompanyData: (q, type, category, year) => api.get('/api/company/search', { params: { q, type, category, year } }),
}

// Documents
export const docsApi = {
  list: (type) => api.get('/api/documents/', { params: type ? { doc_type: type } : {} }),
  getTypes: () => api.get('/api/documents/types'),
  upload: (name, docType, file, sharepointLink, tags) => {
    const fd = new FormData()
    fd.append('name', name)
    fd.append('doc_type', docType)
    if (file) fd.append('file', file)
    fd.append('sharepoint_link', sharepointLink || '')
    fd.append('tags', tags || '')
    return api.post('/api/documents/upload', fd)
  },
  update: (id, data) => api.put(`/api/documents/${id}`, data),
  delete: (id) => api.delete(`/api/documents/${id}`),
  download: (id, filename) => downloadFile(`/api/documents/download/${id}`, filename),
  seed: () => api.post('/api/documents/seed'),
}

// Agent
export const agentApi = {
  processExcel: (clientName, file, contactScope = 'ALL') => {
    const fd = new FormData()
    fd.append('client_name', clientName)
    fd.append('contact_scope', contactScope)
    fd.append('file', file)
    return api.post('/api/agent/process-excel', fd, { timeout: 600000 }) // 10 min — multi-sheet GPT-4o vision
  },
  processImage: (clientName, file, contactScope = 'ALL') => {
    const fd = new FormData()
    fd.append('client_name', clientName)
    fd.append('contact_scope', contactScope)
    fd.append('file', file)
    return api.post('/api/agent/process-image', fd, { timeout: 600000 }) // 10 min — GPT-4o vision
  },
  saveLearnedAnswer: (fieldLabel, answer, formId, saveToDb) => {
    const fd = new FormData()
    fd.append('field_label', fieldLabel)
    fd.append('answer', answer)
    if (formId) fd.append('form_id', formId)
    fd.append('save_to_db', saveToDb ? 'true' : 'false')
    return api.post('/api/agent/save-learned-answer', fd)
  },
  // (Re)fill a form's documents workspace: sheet / section / sub-item folders + matching documents
  buildDocumentsFolder: (formId) => api.post(`/api/agent/forms/${formId}/build-documents-folder`, null, { timeout: 180000 }),
  processRfpQuestionnaire: (clientName, file) => {
    const fd = new FormData()
    fd.append('client_name', clientName)
    fd.append('file', file)
    return api.post('/api/agent/process-rfp-questionnaire', fd, { timeout: 120000 })
  },
  downloadRfpResult: (formId, filename) => downloadFile(`/api/agent/rfp-download/${formId}`, filename),
  selectRfpEvidence: (formId, selections) => api.post(`/api/agent/rfp-select-evidence/${formId}`, { selections }),
  previewRfp: (formId) => api.get(`/api/agent/rfp-preview/${formId}`),
}

// Forms
export const formsApi = {
  history: () => api.get('/api/forms/history'),
  get: (id) => api.get(`/api/forms/${id}`),
  editField: (id, key, value, label) => api.post(`/api/forms/${id}/edit-field`, { key, value, label }),
  sections: (id) => api.get(`/api/forms/${id}/sections`),
  setInternalRef: (id, ref) => api.post(`/api/forms/${id}/internal-ref`, ref),
  saveAnswers: (id, answers) => api.post(`/api/forms/${id}/answers`, { answers, learn: true }),
  addSectionDocuments: (id, section, files = [], fileIds = [], path = []) => {
    const fd = new FormData()
    fd.append('section', section)
    fd.append('path', JSON.stringify(path))
    fd.append('file_ids', fileIds.join(','))
    files.forEach(f => fd.append('files', f))
    return api.post(`/api/forms/${id}/sections/documents`, fd)
  },
  removeSectionDocument: (id, itemId) => api.delete(`/api/forms/${id}/sections/documents/${itemId}`),
  download: (id, filename) => downloadFile(`/api/forms/${id}/download`, filename),
  preview: (id) => api.get(`/api/forms/${id}/preview`),
  sheetView: (id) => api.get(`/api/forms/${id}/sheet-view`, { timeout: 120000 }),
  exportToGoogleSheets: (id, recipientEmail) => {
    const formData = new FormData()
    if (recipientEmail) formData.append('recipient_email', recipientEmail)
    return api.post(`/api/google/export-form/${id}`, formData)
  },
}

// Project Files ("File Cabinet")
export const projectFilesApi = {
  list: (params) => api.get('/api/project-files/', { params }),
  getCategories: () => api.get('/api/project-files/categories'),
  delete: (id) => api.delete(`/api/project-files/${id}`),
  update: (id, data) => api.put(`/api/project-files/${id}`, data),
  preview: (id) => api.get(`/api/project-files/${id}/preview`),
  viewUrl: (id) => fetchAsObjectURL(`/api/project-files/${id}/view`),
  download: (id, filename) => downloadFile(`/api/project-files/${id}/download`, filename),
  upload: (formData) => api.post('/api/project-files/upload', formData),
  addSharepoint: (formData) => api.post('/api/project-files/add-sharepoint', formData),
  attachFile: (id, file) => {
    const fd = new FormData(); fd.append('file', file)
    return api.post(`/api/project-files/${id}/attach-file`, fd)
  },
  downloadAll: (params) => {
    const qs = new URLSearchParams(Object.fromEntries(Object.entries(params || {}).filter(([, v]) => v))).toString()
    return downloadFile(`/api/project-files/download-all${qs ? `?${qs}` : ''}`, 'file_cabinet.zip')
  },
}

// Workspace (client SharePoint export packages)
export const workspaceApi = {
  list: () => api.get('/api/workspace/'),
  create: (data) => api.post('/api/workspace/', data),
  update: (id, data) => api.put(`/api/workspace/${id}`, data),
  delete: (id) => api.delete(`/api/workspace/${id}`),
  filesStatus: (id) => api.get(`/api/workspace/${id}/files-status`),
  downloadZip: (id, name) => downloadFile(`/api/workspace/${id}/download-zip`, `${(name || 'Workspace').replace(/[\\/:*?"<>|]+/g, ' ').trim()}.zip`),
  export: (id) => api.post(`/api/workspace/${id}/export`),
  import: (data) => api.post('/api/workspace/import', data),
}

// Search
export const searchApi = {
  search: (q, topK, sourceType) => api.get('/api/search', 
    { params: { q, top_k: topK, source_type: sourceType } }),
  ask: (question, topK, sourceType) => api.post('/api/search/ask', 
    { question, top_k: topK, source_type: sourceType }),
}

export const subcontractorsApi = {
  getAll: (search) => api.get('/api/subcontractors/', { params: search ? { search } : {} }),
  create: (data) => api.post('/api/subcontractors/', data),
  update: (id, data) => api.put(`/api/subcontractors/${id}`, data),
  delete: (id) => api.delete(`/api/subcontractors/${id}`),
  importCsv: (file) => {
    const fd = new FormData()
    fd.append('file', file)
    return api.post('/api/subcontractors/import-csv', fd)
  }
}

export const projectDataApi = {
  importExcel: (file, replace = false) => {
    const fd = new FormData()
    fd.append('file', file)
    return api.post('/api/project-data/import', fd, { params: { replace }, timeout: 300000 })
  },
  deleteFile: (sourceFile) => api.delete(`/api/project-data/files/${encodeURIComponent(sourceFile)}`),
  getFiles: () => api.get('/api/project-data/files'),
  // The sheet to open first for a PQ project table (its industry's sheet; ongoing ones first)
  suggestSheet: (params) => api.get('/api/project-data/suggest-sheet', { params }),
  getSheetRecords: (sourceFile, sourceSheet, params) =>
    api.get(`/api/project-data/files/${encodeURIComponent(sourceFile)}/sheets/${encodeURIComponent(sourceSheet)}/records`, { params }),
  getSheetFilters: (sourceFile, sourceSheet) =>
    api.get(`/api/project-data/files/${encodeURIComponent(sourceFile)}/sheets/${encodeURIComponent(sourceSheet)}/filters`),
  getSummary: () => api.get('/api/project-data/summary'),
  deleteRecord: (id) => api.delete(`/api/project-data/records/${id}`),
}

export const projectPickerApi = {
  getReferences: (params) => api.get('/api/project-picker/references', { params }),
  getDetails: (params) => api.get('/api/project-picker/details', { params }),
  fillProjectTable: (formId, sheetName, tableType, selectedIds, subheading, source) =>
    api.post(`/api/agent/forms/${formId}/fill-project-table`, {
      sheet_name: sheetName, table_type: tableType, selected_ids: selectedIds, subheading, source
    }),
}

export const unifiedProjectsApi = {
  list: (params) => api.get('/api/unified-projects/', { params }),
  filterOptions: () => api.get('/api/unified-projects/filter-options'),
  stats: () => api.get('/api/unified-projects/stats'),
  select: (ids, selected) => api.post('/api/unified-projects/select', { ids, selected }),
  clearSelection: () => api.post('/api/unified-projects/clear-selection'),
  rebuild: () => api.post('/api/unified-projects/rebuild', null, { timeout: 180000 }),
  export: (ids) => downloadFile2Post('/api/unified-projects/export', { ids }, 'unified_projects.xlsx'),
}

export const projectHistoryApi = {
  getAll: () => api.get('/api/projects/'),
  create: (data) => api.post('/api/projects/', data),
  update: (id, data) => api.put(`/api/projects/${id}`, data),
  delete: (id) => api.delete(`/api/projects/${id}`),
  importCsv: (file) => {
    const fd = new FormData()
    fd.append('file', file)
    return api.post('/api/projects/import-csv', fd)
  }
}
