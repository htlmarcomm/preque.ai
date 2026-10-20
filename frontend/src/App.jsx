import { useEffect, useState } from 'react'
import { BrowserRouter, Routes, Route, NavLink, Navigate } from 'react-router-dom'
import { Database, FolderOpen, History, Zap, Archive, Briefcase, Search, Users, LogOut, Layers, Presentation, ExternalLink } from 'lucide-react'
import FillForm from './pages/FillForm'
import CompanyDB from './pages/CompanyDB'
import FormHistory from './pages/FormHistory'
import ProjectFiles from './pages/ProjectFiles'
import Workspace from './pages/Workspace'
import DocumentSearch from './pages/DocumentSearch'
import SubContractors from './pages/SubContractors'
import ProjectHistory from './pages/ProjectHistory'
import UnifiedProjects from './pages/UnifiedProjects'
import Login from './pages/Login'
import { authApi, getToken, clearToken } from './lib/api'

// The Documents tab was removed from the menu: Fill Form builds each form's documents folder from the File Cabinet.
// The deck platform is a separate app (own login). The button just opens it.
const DECK_APP_URL = import.meta.env.VITE_DECK_APP_URL || 'https://htl-deck-app.vercel.app'

const navItems = [
  { to: '/',          icon: Zap,        label: 'Fill Form'    },
  { to: '/history',   icon: History,    label: 'History'      },
  { to: '/company',   icon: Database,   label: 'Company Data' },
  { to: '/files',     icon: Archive,    label: 'File Cabinet' },
  { to: '/workspaces',icon: Briefcase,  label: 'Workspaces'   },
  { to: '/subcontractors', icon: Users, label: 'Subcontractors' },
  { to: '/unified', icon: Layers, label: 'Unified Projects' },
  { to: '/projects', icon: Briefcase, label: 'Project History' },
  { to: '/search',    icon: Search,     label: 'Document Search' },
]

export default function App() {
  // SECURITY: gates the whole app behind real login (see backend/auth.py +
  // routers/auth_router.py) instead of the old model where a static key
  // baked into the build meant anyone who found the URL was already "in".
  // `checking` avoids a flash of the login screen while the token in
  // localStorage (from a previous session) is still being verified.
  const [username, setUsername] = useState(null)
  const [checking, setChecking] = useState(true)

  useEffect(() => {
    const token = getToken()
    if (!token) {
      setChecking(false)
      return
    }
    authApi.me()
      .then((res) => setUsername(res.data.username))
      .catch(() => clearToken())
      .finally(() => setChecking(false))
  }, [])

  const logout = () => {
    clearToken()
    setUsername(null)
  }

  if (checking) return null

  if (!username) {
    return <Login onLogin={setUsername} />
  }

  return (
    <BrowserRouter>
      <div className="min-h-screen flex">
        <aside className="w-56 bg-white border-r border-gray-100 flex flex-col py-6 px-3 fixed h-full z-10">
          <div className="px-3 mb-8">
            <div className="h-10 w-auto flex items-center font-bold text-xl text-gray-800">HTL PreQue</div>
          </div>
          <nav className="flex-1 space-y-1">
            {navItems.map(({ to, icon: Icon, label }) => (
              <NavLink key={to} to={to} end={to === '/'}
                className={({ isActive }) =>
                  `flex items-center gap-3 px-3 py-2 rounded-lg text-sm font-medium transition-colors ${
                    isActive ? 'bg-red-50 text-red-700' : 'text-gray-500 hover:text-red-700 hover:bg-red-50'
                  }`}
              >
                <Icon size={17} />{label}
              </NavLink>
            ))}
          </nav>
          <a href={DECK_APP_URL} target="_blank" rel="noopener noreferrer"
            className="mx-1 mb-4 flex items-center gap-2.5 px-3 py-2.5 rounded-lg text-sm font-semibold bg-red-600 text-white hover:bg-red-700 transition-colors shadow-sm">
            <Presentation size={17} />
            <span className="flex-1">Deck App</span>
            <ExternalLink size={13} className="opacity-80" />
          </a>
          <div className="px-3 pt-4 border-t border-gray-100">
            <p className="text-xs text-gray-700 font-medium">{username}</p>
            <button onClick={logout} className="mt-2 flex items-center gap-1.5 text-xs text-gray-400 hover:text-red-600 transition-colors">
              <LogOut size={13} />Sign out
            </button>
            <p className="text-xs text-gray-300 mt-3">Pre-Qual Automation</p>
            <p className="text-xs text-gray-300 mt-0.5">v1.0 · HTL Internal</p>
          </div>
        </aside>
        <main className="ml-56 flex-1 min-h-screen">
          <Routes>
            <Route path="/" element={<FillForm />} />
            <Route path="/history" element={<FormHistory />} />
            <Route path="/company" element={<CompanyDB />} />
            <Route path="/files" element={<ProjectFiles />} />
            <Route path="/workspaces" element={<Workspace />} />
            <Route path="/subcontractors" element={<SubContractors />} />
            <Route path="/unified" element={<UnifiedProjects />} />
            <Route path="/projects" element={<ProjectHistory />} />
            <Route path="/search" element={<DocumentSearch />} />
            {/* Any address the app has no screen for (/login after a session expires, an old bookmark) lands on Fill Form */}
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </main>
      </div>
    </BrowserRouter>
  )
}
