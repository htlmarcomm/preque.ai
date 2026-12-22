import { useState, useEffect } from 'react'
import { Folder, File, Plus, X, UploadCloud, ChevronRight, Archive, Send, Edit, Clock, HardDrive, CheckCircle2, Trash2, FolderPlus, Download, Wand2 } from 'lucide-react'
import { workspaceApi, projectFilesApi, agentApi } from '../lib/api'

export default function Workspace() {
  const [packages, setPackages] = useState([])
  const [files, setFiles] = useState([])
  const [fileSearch, setFileSearch] = useState('')
  const [fileCategory, setFileCategory] = useState('')
  
  const [activePackage, setActivePackage] = useState(null)
  
  const uniqueCategories = Array.from(new Set(files.map(f => f.category))).filter(Boolean)
  const filteredFiles = files.filter(f => {
    const matchesSearch = f.name.toLowerCase().includes(fileSearch.toLowerCase())
    const matchesCategory = fileCategory ? f.category === fileCategory : true
    return matchesSearch && matchesCategory
  })
  
  // Modals
  const [showExportModal, setShowExportModal] = useState(false)
  const [exportTarget, setExportTarget] = useState('')
  const [showImportModal, setShowImportModal] = useState(false)
  const [importData, setImportData] = useState({ name: '', client: '', target_sharepoint_url: '' })
  const [isImporting, setIsImporting] = useState(false)

  useEffect(() => {
    fetchPackages()
    fetchFiles()
  }, [])

  const fetchPackages = async () => {
    const res = await workspaceApi.list()
    setPackages(res.data)
    // ?pkg=<id> opens that package straight away (used by the "documents folder" link in Fill Form)
    const wanted = new URLSearchParams(window.location.search).get('pkg')
    if (wanted && !activePackage) {
      const match = res.data.find(p => String(p.id) === wanted)
      if (match) setActivePackage(match)
    }
  }

  const fetchFiles = async () => {
    const res = await projectFilesApi.list()
    setFiles(res.data.files || [])
  }

  const startNewPackage = () => {
    setActivePackage({
      name: 'New Client Package',
      client: '',
      target_sharepoint_url: '',
      status: 'Draft',
      data: { folders: [], items: [] }
    })
  }

  const savePackage = async () => {
    if (!activePackage.name || !activePackage.client) {
      alert("Please provide a package name and client.")
      return
    }
    
    const isNew = !activePackage.id
    const res = isNew ? await workspaceApi.create(activePackage) : await workspaceApi.update(activePackage.id, activePackage)

    setActivePackage(res.data)
    fetchPackages()
  }

  const [zipping, setZipping] = useState(null)
  const downloadZip = async (pkg, saveFirst = false) => {
    if (!pkg?.id) { alert('Save the workspace first.'); return }
    setZipping(pkg.id)
    try {
      if (saveFirst) await workspaceApi.update(pkg.id, pkg)      // so the ZIP matches what's on screen
      const st = (await workspaceApi.filesStatus(pkg.id)).data
      if (st.total > 0 && st.available === 0) {
        alert(`None of this workspace's ${st.total} documents have their file on this server, so the ZIP would only hold empty folders.\n\n` +
          'If this is a local copy of the live site, download the files once with:\n' +
          '  .venv\\Scripts\\python.exe pull_live_data.py --files-only\n(run in the backend folder), then try again.')
        return
      }
      await workspaceApi.downloadZip(pkg.id, pkg.name)
      if (st.missing?.length) alert(`Downloaded. These documents have no file on this server and were left out: ${st.missing.join(', ')}`)
    } catch (e) {
      let msg = e.message
      try { msg = JSON.parse(await e.response?.data?.text?.())?.detail || msg } catch { /* not JSON */ }
      alert(msg || 'Could not download the ZIP.')
    } finally { setZipping(null) }
  }

  // Workspaces made from a filled form can be filled automatically: one folder per sheet, sub-folders
  // for its sections and sub-items, and the File Cabinet documents each one asks for. Documents and
  // folders added by hand are kept; the ones added automatically before are refreshed.
  const [autoFilling, setAutoFilling] = useState(false)
  const autoFillDocuments = async () => {
    const formId = activePackage?.data?.source_form_id
    if (!formId || !activePackage?.id) return
    setAutoFilling(true)
    try {
      await workspaceApi.update(activePackage.id, activePackage)     // keep any edits made on screen
      const r = await agentApi.buildDocumentsFolder(formId)
      const res = await workspaceApi.list()
      setPackages(res.data)
      const fresh = res.data.find(p => p.id === activePackage.id)
      if (fresh) setActivePackage(fresh)
      const missing = r.data?.missing || []
      if (missing.length) alert(`Documents filled. Not in the File Cabinet yet: ${missing.join(', ')}. Their folders are left empty for you to upload into.`)
    } catch (e) {
      alert(e.response?.data?.detail || e.message || 'Could not fill the documents.')
    } finally { setAutoFilling(false) }
  }

  const deletePackage = async (pkg) => {
    if (!pkg?.id) { setActivePackage(null); return }       // unsaved new package: just close it
    const extra = pkg.status === 'Exported' ? '\n\nFiles already exported to SharePoint will stay there.' : ''
    if (!window.confirm(`Delete the workspace "${pkg.name}"?\n\nThis can't be undone. The documents themselves stay in the File Cabinet.${extra}`)) return
    try {
      await workspaceApi.delete(pkg.id)
      setPackages(prev => prev.filter(p => p.id !== pkg.id))
      if (activePackage?.id === pkg.id) setActivePackage(null)
    } catch (e) {
      alert(e.response?.data?.detail || e.message || 'Could not delete the workspace.')
    }
  }

  const exportPackage = async () => {
    if (!exportTarget) return alert("Please provide a target SharePoint URL")
    
    try {
      // First save the package with the new target URL
      const pkgToSave = { ...activePackage, target_sharepoint_url: exportTarget }
      const isNew = !pkgToSave.id
      const saveRes = isNew ? await workspaceApi.create(pkgToSave) : await workspaceApi.update(pkgToSave.id, pkgToSave)
      const savedPkg = saveRes.data

      // Then trigger export
      const exportRes = await workspaceApi.export(savedPkg.id)

      setActivePackage(exportRes.data)
      fetchPackages()
      setShowExportModal(false)
      const failed = exportRes.data?.data?.export_failed || []
      alert(failed.length
        ? `Exported to SharePoint, but these documents could not be uploaded: ${failed.join(', ')}`
        : 'Package successfully exported to SharePoint!')
    } catch (e) {
      alert('Export to SharePoint failed: ' + (e.response?.data?.detail || e.message))
    }
  }

  const handleImportSubmit = async () => {
    if (!importData.name || !importData.client || !importData.target_sharepoint_url) {
      return alert("Please fill all fields")
    }
    setIsImporting(true)
    try {
      await workspaceApi.import(importData)
      await fetchPackages()
      setShowImportModal(false)
      setImportData({ name: '', client: '', target_sharepoint_url: '' })
      alert("Successfully imported folder!")
    } catch (e) {
      alert("Import error: " + (e.response?.data?.detail || e.message))
    } finally {
      setIsImporting(false)
    }
  }

  // Drag and Drop handlers
  const handleDragStart = (e, file) => {
    e.dataTransfer.setData('application/json', JSON.stringify({ type: 'file', payload: file }))
  }

  const handleDrop = (e, folderId) => {
    e.preventDefault()
    e.stopPropagation()          // nested folders: only the innermost one takes the file
    const dataString = e.dataTransfer.getData('application/json')
    if (!dataString) return
    const data = JSON.parse(dataString)

    if (data.type === 'file') {
      const file = data.payload
      // Check if already in folder
      if (!activePackage.data) activePackage.data = { folders: [], items: [] };
      if (!activePackage.data.items) activePackage.data.items = [];
      const exists = activePackage.data.items.find(i => i.file.id === file.id && i.folderId === folderId)
      if (exists) return

      const newItem = { id: `item_${Date.now()}`, folderId, file }
      setActivePackage(prev => ({
        ...prev,
        data: {
          ...prev.data,
          items: [...prev.data.items, newItem]
        }
      }))
    }
  }

  const handleDragOver = (e) => {
    e.preventDefault()
  }

  const addFolder = (parentId = null) => {
    const folderName = prompt(parentId ? "Sub-folder name:" : "Folder name:")
    if (!folderName) return
    const newFolder = { id: `folder_${Date.now()}`, name: folderName, parentId }
    setActivePackage(prev => ({
      ...prev,
      data: { ...prev.data, folders: [...prev.data.folders, newFolder] }
    }))
  }

  const removeItem = (itemId) => {
    setActivePackage(prev => ({
      ...prev,
      data: { ...prev.data, items: prev.data.items.filter(i => i.id !== itemId) }
    }))
  }
  
  const removeFolder = (folderId) => {
    setActivePackage(prev => {
      const folders = prev.data.folders || []
      // the folder and everything inside it
      const gone = new Set([folderId])
      let grew = true
      while (grew) {
        grew = false
        folders.forEach(f => { if (f.parentId && gone.has(f.parentId) && !gone.has(f.id)) { gone.add(f.id); grew = true } })
      }
      return {
        ...prev,
        data: {
          ...prev.data,
          folders: folders.filter(f => !gone.has(f.id)),
          items: (prev.data.items || []).filter(i => !gone.has(i.folderId))
        }
      }
    })
  }

  // Folders form a tree (parentId); a folder whose parent is missing shows at the top level.
  const folderList = activePackage?.data?.folders || []
  const folderIds = new Set(folderList.map(f => f.id))
  const childrenOf = (parentId) => folderList.filter(f => parentId ? f.parentId === parentId : (!f.parentId || !folderIds.has(f.parentId)))
  const renderFolder = (folder, depth = 0) => {
    const items = (activePackage?.data?.items || []).filter(i => i.folderId === folder.id)
    const kids = childrenOf(folder.id)
    return (
      <div
        key={folder.id}
        onDrop={(e) => handleDrop(e, folder.id)}
        onDragOver={handleDragOver}
        style={{ background: 'white', border: '1px solid #cbd5e1', borderRadius: 8, overflow: 'hidden', flexShrink: 0 }}
      >
        <div style={{ background: depth === 0 ? '#f1f5f9' : '#f8fafc', padding: depth === 0 ? '12px 16px' : '8px 12px', display: 'flex', alignItems: 'center', justifyContent: 'space-between', borderBottom: '1px solid #e2e8f0', gap: 8 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontWeight: depth === 0 ? 600 : 500, fontSize: depth === 0 ? 15 : 13, color: '#0f172a', minWidth: 0 }}>
            <Folder size={depth === 0 ? 18 : 15} color="#f59e0b" style={{ flexShrink: 0 }} />
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{folder.name}</span>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexShrink: 0 }}>
            <button onClick={() => addFolder(folder.id)} title="New sub-folder" style={{ background: 'none', border: 'none', color: '#4f46e5', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 3, fontSize: 12 }}>
              <FolderPlus size={15} /> Sub-folder
            </button>
            <button onClick={() => removeFolder(folder.id)} title="Remove this folder and everything in it" style={{ background: 'none', border: 'none', color: '#ef4444', cursor: 'pointer' }}><X size={16} /></button>
          </div>
        </div>
        <div style={{ padding: depth === 0 ? 16 : 12, minHeight: kids.length ? 0 : 50, display: 'flex', flexDirection: 'column', gap: 8 }}>
          {items.map(item => (
            <div key={item.id} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '8px 12px', background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 6 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13 }}>
                <File size={14} color="#64748b" /> {item.file.name}
              </div>
              <button onClick={() => removeItem(item.id)} style={{ background: 'none', border: 'none', color: '#94a3b8', cursor: 'pointer' }}><X size={14} /></button>
            </div>
          ))}
          {kids.map(k => renderFolder(k, depth + 1))}
          {items.length === 0 && kids.length === 0 && (
            <div style={{ fontSize: 13, color: '#94a3b8', fontStyle: 'italic', textAlign: 'center', padding: 10 }}>Drag files here</div>
          )}
        </div>
      </div>
    )
  }

  if (activePackage) {
    return (
      <div style={{ padding: 32, height: 'calc(100vh - 64px)', display: 'flex', flexDirection: 'column', boxSizing: 'border-box' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 24 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 16 }}>
            <button onClick={() => setActivePackage(null)} style={{ background: 'none', border: 'none', color: '#64748b', cursor: 'pointer' }}>
              ← Back to History
            </button>
            <input 
              value={activePackage.name} 
              onChange={e => setActivePackage({...activePackage, name: e.target.value})}
              style={{ fontSize: 24, fontWeight: 'bold', border: 'none', outline: 'none', background: 'transparent' }}
              placeholder="Package Name"
            />
            <span style={{ padding: '4px 8px', borderRadius: 12, fontSize: 12, fontWeight: 600, background: activePackage.status === 'Exported' ? '#dcfce7' : '#f1f5f9', color: activePackage.status === 'Exported' ? '#166534' : '#475569' }}>
              {activePackage.status}
            </span>
          </div>
          <div style={{ display: 'flex', gap: 12 }}>
            {activePackage.id && activePackage.data?.source_form_id && (
              <button onClick={autoFillDocuments} disabled={autoFilling} title="Make the sheet / section folders of this form and put in the documents it asks for. Anything you added by hand is kept." style={{ padding: '8px 16px', background: 'white', color: '#0f172a', border: '1px solid #cbd5e1', borderRadius: 6, cursor: 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 8, opacity: autoFilling ? 0.6 : 1 }}>
                <Wand2 size={16} /> {autoFilling ? 'Filling…' : 'Auto-fill documents'}
              </button>
            )}
            <button onClick={() => downloadZip(activePackage, true)} disabled={zipping === activePackage.id} title="Download this workspace as a ZIP, folders included" style={{ padding: '8px 16px', background: 'white', color: '#0f172a', border: '1px solid #cbd5e1', borderRadius: 6, cursor: 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 8, opacity: zipping === activePackage.id ? 0.6 : 1 }}>
              <Download size={16} /> {zipping === activePackage.id ? 'Preparing…' : 'Download ZIP'}
            </button>
            <button onClick={() => deletePackage(activePackage)} title="Delete this workspace" style={{ padding: '8px 16px', background: 'white', color: '#dc2626', border: '1px solid #fecaca', borderRadius: 6, cursor: 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Trash2 size={16} /> Delete
            </button>
            <button onClick={savePackage} style={{ padding: '8px 16px', background: '#f1f5f9', color: '#0f172a', border: 'none', borderRadius: 6, cursor: 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 8 }}>
              <HardDrive size={16} /> Save Draft
            </button>
            <button onClick={() => { setExportTarget(activePackage.target_sharepoint_url || ''); setShowExportModal(true) }} style={{ padding: '8px 16px', background: '#dc2626', color: 'white', border: 'none', borderRadius: 6, cursor: 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Send size={16} /> Export to SharePoint
            </button>
          </div>
        </div>

        <div style={{ display: 'flex', gap: 24, flex: 1, minHeight: 0 }}>
          {/* LEFT: File Cabinet */}
          <div style={{ width: 350, background: 'white', border: '1px solid #e2e8f0', borderRadius: 8, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
            <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', background: '#f8fafc' }}>
              <h3 style={{ margin: 0, fontSize: 16, display: 'flex', alignItems: 'center', gap: 8 }}><Archive size={18} /> File Cabinet</h3>
              <p style={{ margin: '4px 0 12px', fontSize: 13, color: '#64748b' }}>Drag files from here into your package</p>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <input 
                  type="text" 
                  placeholder="Search files..." 
                  value={fileSearch} 
                  onChange={(e) => setFileSearch(e.target.value)} 
                  style={{ width: '100%', padding: '6px 10px', border: '1px solid #cbd5e1', borderRadius: 6, fontSize: 13, boxSizing: 'border-box', outline: 'none' }}
                />
                <select 
                  value={fileCategory} 
                  onChange={(e) => setFileCategory(e.target.value)} 
                  style={{ width: '100%', padding: '6px 10px', border: '1px solid #cbd5e1', borderRadius: 6, fontSize: 13, boxSizing: 'border-box', outline: 'none' }}
                >
                  <option value="">All Categories</option>
                  {uniqueCategories.map(cat => <option key={cat} value={cat}>{cat}</option>)}
                </select>
              </div>
            </div>
            <div style={{ flex: 1, overflowY: 'auto', padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}>
              {filteredFiles.map(f => (
                <div 
                  key={f.id} 
                  draggable 
                  onDragStart={(e) => handleDragStart(e, f)}
                  style={{ padding: 12, border: '1px solid #e2e8f0', borderRadius: 6, cursor: 'grab', background: 'white', display: 'flex', alignItems: 'center', gap: 12, flexShrink: 0 }}
                >
                  <File size={16} color="#dc2626" />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: '#0f172a', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{f.name}</div>
                    <div style={{ fontSize: 11, color: '#64748b' }}>{f.category}</div>
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* RIGHT: Workspace */}
          <div style={{ flex: 1, background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, display: 'flex', flexDirection: 'column' }}>
            <div style={{ padding: '16px 20px', borderBottom: '1px solid #e2e8f0', background: 'white', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <div>
                <input 
                  value={activePackage.client} 
                  onChange={e => setActivePackage({...activePackage, client: e.target.value})}
                  style={{ fontSize: 14, padding: '4px 8px', border: '1px solid #cbd5e1', borderRadius: 4 }}
                  placeholder="Client Name..."
                />
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 10, flexWrap: 'wrap' }}>
                  <span style={{ fontSize: 11, fontWeight: 600, color: '#94a3b8', textTransform: 'uppercase', letterSpacing: 0.4 }}>Internal reference</span>
                  {[['bd_incharge', 'BD Incharge'], ['industry_sector', 'Industry / Sector'], ['client_name', 'Client Name']].map(([key, label]) => (
                    <input key={key} placeholder={label} title={`${label} (internal only)`}
                      value={activePackage.data?.internal_ref?.[key] || ''}
                      onChange={e => setActivePackage(prev => ({ ...prev, data: { ...(prev.data || {}), internal_ref: { ...(prev.data?.internal_ref || {}), [key]: e.target.value } } }))}
                      style={{ fontSize: 13, padding: '4px 8px', border: '1px solid #e2e8f0', borderRadius: 4, width: 150 }} />
                  ))}
                </div>
              </div>
              <button onClick={() => addFolder(null)} style={{ padding: '6px 12px', background: '#e0e7ff', color: '#4f46e5', border: 'none', borderRadius: 6, cursor: 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 6, fontSize: 13 }}>
                <Plus size={14} /> New Folder
              </button>
            </div>
            <div style={{ flex: 1, overflowY: 'auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
              {childrenOf(null).map(f => renderFolder(f, 0))}
              
              {(activePackage?.data?.folders || []).length === 0 && (
                <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', color: '#64748b' }}>
                  <Folder size={48} color="#cbd5e1" style={{ marginBottom: 16 }} />
                  <p style={{ margin: 0, fontSize: 16, fontWeight: 500 }}>Workspace is empty</p>
                  <p style={{ margin: '8px 0 0', fontSize: 14 }}>Create a new folder to start dragging files.</p>
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Export Modal */}
        {showExportModal && (
          <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.5)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 100 }}>
            <div style={{ background: 'white', padding: 32, borderRadius: 12, width: 500, maxWidth: '90%' }}>
              <h2 style={{ margin: '0 0 16px', fontSize: 20 }}>Export to SharePoint</h2>
              <p style={{ margin: '0 0 24px', color: '#64748b', fontSize: 14, lineHeight: 1.5 }}>
                Enter the target SharePoint Folder URL where this package should be created. The Microsoft Graph API will build the folders and upload the files.
              </p>
              <div style={{ marginBottom: 24 }}>
                <label style={{ display: 'block', fontSize: 13, fontWeight: 600, color: '#374151', marginBottom: 8 }}>Target Location URL</label>
                <input 
                  value={exportTarget}
                  onChange={e => setExportTarget(e.target.value)}
                  placeholder="https://company.sharepoint.com/sites/Documents/..."
                  style={{ width: '100%', padding: '10px 12px', border: '1px solid #cbd5e1', borderRadius: 6, boxSizing: 'border-box' }}
                />
              </div>
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 12 }}>
                <button onClick={() => setShowExportModal(false)} style={{ padding: '10px 16px', background: 'white', border: '1px solid #cbd5e1', borderRadius: 6, cursor: 'pointer', fontWeight: 500 }}>Cancel</button>
                <button onClick={exportPackage} style={{ padding: '10px 16px', background: '#dc2626', color: 'white', border: 'none', borderRadius: 6, cursor: 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 8 }}>
                  <UploadCloud size={16} /> Execute Export
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    )
  }

  return (
    <div style={{ padding: 32 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 32 }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 28, color: '#0f172a', display: 'flex', alignItems: 'center', gap: 12 }}>
            <Archive size={28} color="#dc2626" /> Client Workspaces
          </h1>
          <p style={{ margin: '8px 0 0', color: '#64748b', fontSize: 15 }}>
            Assemble packages and export directly to SharePoint.
          </p>
        </div>
        <div style={{ display: 'flex', gap: 12 }}>
          <button onClick={() => setShowImportModal(true)} style={{ background: 'white', color: '#0f172a', border: '1px solid #cbd5e1', padding: '10px 20px', borderRadius: 8, fontSize: 15, fontWeight: 600, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 8 }}>
            <UploadCloud size={18} color="#dc2626" /> Import from OneDrive
          </button>
          <button onClick={startNewPackage} style={{ background: '#dc2626', color: 'white', border: 'none', padding: '10px 20px', borderRadius: 8, fontSize: 15, fontWeight: 600, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 8 }}>
            <Plus size={18} /> New Package
          </button>
        </div>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(300px, 1fr))', gap: 20 }}>
        {packages.map(pkg => (
          <div key={pkg.id} style={{ background: 'white', border: '1px solid #e2e8f0', borderRadius: 12, padding: 20, display: 'flex', flexDirection: 'column' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', marginBottom: 12 }}>
              <h3 style={{ margin: 0, fontSize: 18, color: '#0f172a' }}>{pkg.name}</h3>
              {pkg.status === 'Exported' ? (
                <CheckCircle2 size={20} color="#10b981" />
              ) : (
                <Clock size={20} color="#f59e0b" />
              )}
            </div>
            <div style={{ fontSize: 14, color: '#64748b', marginBottom: 16 }}>Client: <span style={{ fontWeight: 600, color: '#333' }}>{pkg.client}</span></div>
            {(() => {
              const ref = pkg.data?.internal_ref || {}
              const rows = [['BD Incharge', ref.bd_incharge], ['Industry / Sector', ref.industry_sector], ['Client Name', ref.client_name]].filter(r => r[1])
              if (!rows.length) return null
              return (
                <div style={{ fontSize: 13, background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 6, padding: '8px 10px', marginBottom: 16, display: 'flex', flexDirection: 'column', gap: 3 }}>
                  <div style={{ fontSize: 11, fontWeight: 600, color: '#94a3b8', textTransform: 'uppercase', letterSpacing: 0.4 }}>Internal reference</div>
                  {rows.map(([k, v]) => (
                    <div key={k} style={{ color: '#64748b' }}>{k}: <span style={{ fontWeight: 600, color: '#334155' }}>{v}</span></div>
                  ))}
                </div>
              )
            })()}
            
            {pkg.updated_at && (
              <div style={{ fontSize: 12, color: '#94a3b8', marginBottom: 16 }}>
                Last updated: {new Date(pkg.updated_at).toLocaleString()}
              </div>
            )}

            {pkg.share_link && (
              <a href={pkg.share_link} target="_blank" rel="noreferrer" style={{ fontSize: 13, color: '#3b82f6', textDecoration: 'none', marginBottom: 16, display: 'inline-block' }}>
                Open in SharePoint ↗
              </a>
            )}

            <div style={{ marginTop: 'auto', paddingTop: 16, borderTop: '1px solid #f1f5f9', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <button onClick={() => deletePackage(pkg)} title="Delete this workspace" style={{ background: 'none', border: 'none', color: '#94a3b8', fontSize: 14, fontWeight: 500, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4 }}
                onMouseEnter={e => { e.currentTarget.style.color = '#dc2626' }} onMouseLeave={e => { e.currentTarget.style.color = '#94a3b8' }}>
                <Trash2 size={14} /> Delete
              </button>
              <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
                <button onClick={() => downloadZip(pkg)} disabled={zipping === pkg.id} title="Download as ZIP" style={{ background: 'none', border: 'none', color: '#475569', fontSize: 14, fontWeight: 500, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4 }}>
                  <Download size={14} /> {zipping === pkg.id ? 'Preparing…' : 'ZIP'}
                </button>
                <button onClick={() => setActivePackage(pkg)} style={{ background: 'none', border: 'none', color: '#dc2626', fontSize: 14, fontWeight: 600, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4 }}>
                <Edit size={14} /> Open Workspace
              </button>
              </div>
            </div>
          </div>
        ))}

        {packages.length === 0 && (
          <div style={{ gridColumn: '1 / -1', padding: 60, textAlign: 'center', background: 'white', border: '1px dashed #cbd5e1', borderRadius: 12, color: '#64748b' }}>
            <Archive size={48} color="#cbd5e1" style={{ marginBottom: 16 }} />
            <h3 style={{ margin: '0 0 8px', color: '#0f172a' }}>No packages yet</h3>
            <p style={{ margin: 0 }}>Create your first workspace to start assembling documents.</p>
          </div>
        )}
      </div>

      {showImportModal && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.5)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 100 }}>
          <div style={{ background: 'white', padding: 32, borderRadius: 12, width: 500, maxWidth: '90%' }}>
            <h2 style={{ margin: '0 0 16px', fontSize: 20 }}>Import from OneDrive</h2>
            <p style={{ margin: '0 0 24px', color: '#64748b', fontSize: 14, lineHeight: 1.5 }}>
              Enter the OneDrive or SharePoint URL of your existing client folder.
            </p>
            <div style={{ marginBottom: 16 }}>
              <label style={{ display: 'block', fontSize: 13, fontWeight: 600, color: '#374151', marginBottom: 8 }}>Client Name</label>
              <input 
                value={importData.client}
                onChange={e => setImportData({...importData, client: e.target.value})}
                placeholder="e.g. Jackson Solar"
                style={{ width: '100%', padding: '10px 12px', border: '1px solid #cbd5e1', borderRadius: 6, boxSizing: 'border-box' }}
              />
            </div>
            <div style={{ marginBottom: 16 }}>
              <label style={{ display: 'block', fontSize: 13, fontWeight: 600, color: '#374151', marginBottom: 8 }}>Package Name</label>
              <input 
                value={importData.name}
                onChange={e => setImportData({...importData, name: e.target.value})}
                placeholder="e.g. PQ Documents 2025"
                style={{ width: '100%', padding: '10px 12px', border: '1px solid #cbd5e1', borderRadius: 6, boxSizing: 'border-box' }}
              />
            </div>
            <div style={{ marginBottom: 24 }}>
              <label style={{ display: 'block', fontSize: 13, fontWeight: 600, color: '#374151', marginBottom: 8 }}>OneDrive Folder URL</label>
              <input 
                value={importData.target_sharepoint_url}
                onChange={e => setImportData({...importData, target_sharepoint_url: e.target.value})}
                placeholder="https://company-my.sharepoint.com/..."
                style={{ width: '100%', padding: '10px 12px', border: '1px solid #cbd5e1', borderRadius: 6, boxSizing: 'border-box' }}
              />
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 12 }}>
              <button onClick={() => setShowImportModal(false)} disabled={isImporting} style={{ padding: '10px 16px', background: 'white', border: '1px solid #cbd5e1', borderRadius: 6, cursor: 'pointer', fontWeight: 500 }}>Cancel</button>
              <button onClick={handleImportSubmit} disabled={isImporting} style={{ padding: '10px 16px', background: '#dc2626', color: 'white', border: 'none', borderRadius: 6, cursor: isImporting ? 'not-allowed' : 'pointer', fontWeight: 500, display: 'flex', alignItems: 'center', gap: 8, opacity: isImporting ? 0.7 : 1 }}>
                <UploadCloud size={16} /> {isImporting ? 'Importing...' : 'Start Import'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
