
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Activity,
  Archive,
  Boxes,
  Database,
  GitBranch,
  LayoutDashboard,
  Rocket,
} from 'lucide-react'
import {
  cloneProject,
  detectProject,
  fetchHealth,
  fetchProjects,
  fetchStartupDiagnostics,
  registerProject,
  searchProjects,
} from './services/api.js'
import DeploymentPanel from './DeploymentPanel.jsx'
import MongoDBInsights from './MongoDBInsights.jsx'
import RecoveredHistory from './RecoveredHistory.jsx'
import './App.css'

const navigationItems = [
  { id: 'overview', label: 'Overview', icon: LayoutDashboard },
  { id: 'projects', label: 'Projects', icon: GitBranch },
  { id: 'deployments', label: 'Deployments', icon: Rocket },
  { id: 'insights', label: 'MongoDB Insights', icon: Database },
  { id: 'recovered', label: 'Recovered projects', icon: Archive },
]

function MetricCard({ label, value, note, icon: Icon, accent }) {
  return (
    <article className="metric-card">
      <div className={`metric-icon ${accent}`}><Icon size={18} aria-hidden="true" /></div>
      <p className="metric-label">{label}</p>
      <p className="metric-value">{value ?? '—'}</p>
      <p className="metric-note">{note}</p>
    </article>
  )
}

function statusClass(status) {
  const classes = {
    running: 'status-running',
    cloned: 'status-running',
    completed: 'status-running',
    succeeded: 'status-running',
    failed: 'status-failed',
    unknown: 'status-unknown',
    checking_ready: 'status-progress',
    building: 'status-progress',
    cloning: 'status-progress',
    detecting: 'status-progress',
    stopped: 'status-stopped',
    not_detected: 'status-neutral',
  }
  return classes[status] || 'status-neutral'
}

function StatusItem({ label, value, tone }) {
  return (
    <div className="flex items-center justify-between gap-6 border-t border-white/10 py-5 first:border-t-0 first:pt-0 last:pb-0">
      <span className="text-sm text-slate-400">{label}</span>
      <span className="flex items-center gap-2 text-sm font-medium text-slate-100">
        <span className={`h-2 w-2 rounded-full ${tone}`} aria-hidden="true" />
        {value}
      </span>
    </div>
  )
}

function getRequestError(error, fallback) {
  const detail = error.response?.data?.detail

  if (typeof detail === 'string') return detail
  if (Array.isArray(detail) && detail[0]?.msg) return detail[0].msg
  if (error.response?.status) {
    return `${fallback} (HTTP ${error.response.status})`
  }

  return fallback
}

function App() {
  const [activeSection, setActiveSection] = useState('overview')
  const [health, setHealth] = useState(null)
  const [isLoadingHealth, setIsLoadingHealth] = useState(true)
  const [healthError, setHealthError] = useState('')

  const [startupDiagnostics, setStartupDiagnostics] = useState(null)
  const [isLoadingStartupDiagnostics, setIsLoadingStartupDiagnostics] = useState(true)
  const [startupDiagnosticsError, setStartupDiagnosticsError] = useState('')

  const [projects, setProjects] = useState([])
  const [isLoadingProjects, setIsLoadingProjects] = useState(true)
  const [projectsError, setProjectsError] = useState('')
  const [projectSearchQuery, setProjectSearchQuery] = useState('')
  const [projectSearchState, setProjectSearchState] = useState({
    query: '',
    projects: [],
    loading: false,
    error: '',
  })
  const [deploymentCounts, setDeploymentCounts] = useState(null)
  const normalizedProjectSearch = projectSearchQuery.trim()
  const publishDeploymentCounts = useCallback((counts) => {
    setDeploymentCounts(counts)
  }, [])

  const [form, setForm] = useState({
    name: '',
    repository_url: '',
    branch: 'main',
  })

  const [isSubmitting, setIsSubmitting] = useState(false)
  const [formError, setFormError] = useState('')
  const [formMessage, setFormMessage] = useState('')

  const [cloningProjectIds, setCloningProjectIds] = useState(() => new Set())
  const [detectingProjectIds, setDetectingProjectIds] = useState(() => new Set())

  const detectingRequests = useRef(new Set())

  const [detectionErrors, setDetectionErrors] = useState({})
  const [deploymentProjectIds, setDeploymentProjectIds] = useState(() => new Set())

  useEffect(() => {
    async function loadHealth() {
      try {
        setHealth(await fetchHealth())
      } catch (requestError) {
        if (requestError.response?.data) {
          setHealth(requestError.response.data)
        }

        setHealthError(
          getRequestError(requestError, 'Could not reach the DeploySphere API.')
        )
      } finally {
        setIsLoadingHealth(false)
      }
    }

    async function loadProjects() {
      try {
        setProjects(await fetchProjects())
      } catch (requestError) {
        setProjectsError(
          getRequestError(requestError, 'Could not load registered projects.')
        )
      } finally {
        setIsLoadingProjects(false)
      }
    }

    async function loadStartupDiagnostics() {
      try {
        setStartupDiagnostics(await fetchStartupDiagnostics())
      } catch {
        setStartupDiagnosticsError(
          'Startup inspection snapshot is unavailable.'
        )
      } finally {
        setIsLoadingStartupDiagnostics(false)
      }
    }

    loadHealth()
    loadProjects()
    loadStartupDiagnostics()
  }, [])

  useEffect(() => {
    let current = true

    if (!normalizedProjectSearch || isLoadingProjects || projectsError) {
      return () => {
        current = false
      }
    }

    const timeoutId = setTimeout(async () => {
      setProjectSearchState({
        query: normalizedProjectSearch,
        projects: [],
        loading: true,
        error: '',
      })
      try {
        const results = await searchProjects(normalizedProjectSearch, 50)
        if (current) {
          setProjectSearchState({
            query: normalizedProjectSearch,
            projects: results,
            loading: false,
            error: '',
          })
        }
      } catch (requestError) {
        if (current) {
          setProjectSearchState({
            query: normalizedProjectSearch,
            projects: [],
            loading: false,
            error: getRequestError(
              requestError,
              'Could not search registered projects.',
            ),
          })
        }
      }
    }, 300)

    return () => {
      current = false
      clearTimeout(timeoutId)
    }
  }, [normalizedProjectSearch, isLoadingProjects, projectsError])

  async function handleSubmit(event) {
    event.preventDefault()

    setFormError('')
    setFormMessage('')

    if (
      !/^https:\/\/github\.com\/[A-Za-z0-9-]+\/[A-Za-z0-9._-]+(?:\.git)?\/?$/i.test(
        form.repository_url.trim()
      )
    ) {
      setFormError(
        'Enter a GitHub repository URL such as https://github.com/owner/repository.'
      )
      return
    }

    setIsSubmitting(true)

    try {
      const project = await registerProject({
        name: form.name,
        repository_url: form.repository_url,
        branch: form.branch,
      })

      setProjects((currentProjects) => [
        project,
        ...currentProjects,
      ])

      setForm({
        name: '',
        repository_url: '',
        branch: 'main',
      })

      setFormMessage(`${project.name} was registered successfully.`)
    } catch (requestError) {
      setFormError(
        getRequestError(requestError, 'Could not register this project.')
      )
    } finally {
      setIsSubmitting(false)
    }
  }

  async function handleClone(project) {
    setCloningProjectIds((currentIds) => {
      const nextIds = new Set(currentIds)
      nextIds.add(project.id)
      return nextIds
    })

    setProjects((currentProjects) =>
      currentProjects.map((item) =>
        item.id === project.id
          ? {
              ...item,
              workspace: {
                ...item.workspace,
                status: 'cloning',
                repository_url: item.repository_url,
                branch: item.branch,
              },
            }
          : item
      )
    )

    try {
      const workspace = await cloneProject(project.id)

      setProjects((currentProjects) =>
        currentProjects.map((item) =>
          item.id === project.id
            ? { ...item, workspace }
            : item
        )
      )
    } catch (requestError) {
      const message = getRequestError(
        requestError,
        'The repository could not be cloned.'
      )

      try {
        setProjects(await fetchProjects())
      } catch {
        setProjects((currentProjects) =>
          currentProjects.map((item) =>
            item.id === project.id
              ? {
                  ...item,
                  workspace: {
                    ...item.workspace,
                    status: 'failed',
                    repository_url: item.repository_url,
                    branch: item.branch,
                    error: { message },
                  },
                }
              : item
          )
        )
      }
    } finally {
      setCloningProjectIds((currentIds) => {
        const nextIds = new Set(currentIds)
        nextIds.delete(project.id)
        return nextIds
      })
    }
  }

  async function handleDetect(project) {
    if (detectingRequests.current.has(project.id)) return

    detectingRequests.current.add(project.id)

    setDetectingProjectIds((currentIds) => {
      const nextIds = new Set(currentIds)
      nextIds.add(project.id)
      return nextIds
    })

    setDetectionErrors((currentErrors) => {
      const nextErrors = { ...currentErrors }
      delete nextErrors[project.id]
      return nextErrors
    })

    try {
      const detection = await detectProject(project.id)

      setProjects((currentProjects) =>
        currentProjects.map((item) =>
          item.id === project.id
            ? { ...item, detection }
            : item
        )
      )
    } catch (requestError) {
      const message = getRequestError(
        requestError,
        'Application detection could not be completed.'
      )

      setDetectionErrors((currentErrors) => ({
        ...currentErrors,
        [project.id]: message,
      }))

      try {
        setProjects(await fetchProjects())
      } catch {
        // Keep the request error visible if the API is unavailable.
      }
    } finally {
      detectingRequests.current.delete(project.id)

      setDetectingProjectIds((currentIds) => {
        const nextIds = new Set(currentIds)
        nextIds.delete(project.id)
        return nextIds
      })
    }
  }

  const apiStatus =
    health?.api_status ?? (healthError ? 'unavailable' : 'checking')

  const mongoStatus =
    health?.mongodb_status ?? (healthError ? 'unavailable' : 'checking')

  const apiTone =
    apiStatus === 'ok' ? 'bg-emerald-400' : 'bg-amber-400'

  const mongoTone =
    mongoStatus === 'connected' ? 'bg-emerald-400' : 'bg-rose-400'

  const projectSearchIsCurrent =
    projectSearchState.query === normalizedProjectSearch
  const isSearchingProjects = Boolean(
    normalizedProjectSearch &&
    (!projectSearchIsCurrent || projectSearchState.loading),
  )
  const projectSearchError = projectSearchIsCurrent
    ? projectSearchState.error
    : projectsError && normalizedProjectSearch
      ? 'Project details could not be loaded for search results.'
      : ''
  const projectsById = new Map(projects.map((project) => [project.id, project]))
  const visibleProjects = normalizedProjectSearch
    ? projectSearchIsCurrent
      ? projectSearchState.projects
          .map((result) => projectsById.get(result.id))
          .filter(Boolean)
      : []
    : projects
  const getDeploymentCount = (status) =>
    deploymentCounts?.status_counts?.find((item) => item.status === status)?.count ?? null

  return (
    <div className="app-shell">
      <aside className="app-sidebar">
        <a className="brand-lockup" href="#overview" onClick={() => setActiveSection('overview')}>
          <span className="brand-symbol"><Boxes size={19} aria-hidden="true" /></span>
          <span><strong>DeploySphere</strong><small>Developer platform</small></span>
        </a>
        <p className="sidebar-caption">Workspace</p>
        <nav className="sidebar-nav" aria-label="Main navigation">
          {navigationItems.map(({ id, label, icon: Icon }) => (
            <a
              key={id}
              href={`#${id}`}
              className={`nav-link ${activeSection === id ? 'is-active' : ''}`}
              aria-current={activeSection === id ? 'page' : undefined}
              onClick={() => setActiveSection(id)}
            >
              <Icon size={17} aria-hidden="true" /><span>{label}</span>
            </a>
          ))}
        </nav>
        <div className="sidebar-footer">
          <span className={`health-dot ${apiStatus === 'ok' ? 'is-healthy' : 'is-warning'}`} />
          <span>{isLoadingHealth ? 'Checking platform' : `API ${apiStatus}`}</span>
          <span className="sidebar-footer-value">{mongoStatus}</span>
        </div>
      </aside>

      <div className="app-main">
        <header className="topbar">
          <div className="topbar-title">
            <span className="breadcrumb">Workspace <span>/</span> DeploySphere</span>
            <h2>Cloud deployment control plane</h2>
          </div>
          <div className="topbar-status" aria-live="polite">
            <span className={`status-chip ${apiStatus === 'ok' ? 'status-good' : 'status-warn'}`}><span className="health-dot" />API {apiStatus}</span>
            <span className={`status-chip ${mongoStatus === 'connected' ? 'status-good' : 'status-bad'}`}><span className="health-dot" />MongoDB {mongoStatus}</span>
          </div>
        </header>
        <nav className="mobile-nav" aria-label="Workspace sections">
          {navigationItems.map(({ id, label }) => (
            <a
              key={id}
              href={`#${id}`}
              className={activeSection === id ? 'is-active' : ''}
              onClick={() => setActiveSection(id)}
            >
              {label}
            </a>
          ))}
        </nav>

        <main className="app-content">
          <section id="overview" className="overview-hero">
            <div className="hero-copy">
              <p className="eyebrow"><Activity size={14} aria-hidden="true" />Deployment management</p>
              <h1>Ship with confidence.</h1>
              <p>Connect a repository, build an image, and manage local deployments from one operational workspace.</p>
            </div>
            <a className="primary-action" href="#register" onClick={() => setActiveSection('projects')}>
              <GitBranch size={17} aria-hidden="true" />Register a project
            </a>
          </section>
          <section className="metric-grid" aria-label="Platform summary">
            <MetricCard label="Projects" value={isLoadingProjects ? '…' : projects.length} note="Registered repositories" icon={GitBranch} accent="violet" />
            <MetricCard label="Deployments" value={deploymentCounts?.total ?? '—'} note="Across all projects" icon={Rocket} accent="blue" />
            <MetricCard label="Running" value={getDeploymentCount('running')} note="Running applications" icon={Activity} accent="green" />
            <MetricCard label="Failed" value={getDeploymentCount('failed')} note="Deployments needing attention" icon={Archive} accent="red" />
          </section>
          <div className="overview-grid">

        {/* System health */}
        <section
          aria-labelledby="health-heading"
          className="dashboard-card health-card"
        >
          <div className="mb-6 flex items-start justify-between gap-4">
            <div>
              <h2 id="health-heading" className="text-lg font-semibold">
                System health
              </h2>

              <p className="mt-1 text-sm text-slate-400">
                Live status from the DeploySphere API
              </p>
            </div>

            {isLoadingHealth && (
              <span className="rounded-full bg-violet-400/10 px-3 py-1 text-xs font-medium text-violet-200">
                Checking…
              </span>
            )}
          </div>

          {healthError && (
            <p
              role="alert"
              className="mb-5 rounded-lg border border-rose-400/20 bg-rose-400/10 px-4 py-3 text-sm text-rose-200"
            >
              {healthError}
            </p>
          )}

          <div aria-live="polite">
            <StatusItem label="API status" value={apiStatus} tone={apiTone} />
            <StatusItem label="MongoDB status" value={mongoStatus} tone={mongoTone} />
            <StatusItem
              label="Database"
              value={health?.database ?? '—'}
              tone="bg-slate-500"
            />
          </div>
        </section>

        {/* Startup diagnostics */}
        <section
          aria-labelledby="startup-diagnostics-heading"
          className="dashboard-card diagnostics-card"
        >
          <h2 id="startup-diagnostics-heading" className="text-lg font-semibold">
            Startup deployment inspection
          </h2>

          <p className="mt-1 text-sm text-slate-400">
            A read-only snapshot captured when this backend started.
          </p>

          {isLoadingStartupDiagnostics && (
            <p className="mt-4 text-sm text-slate-400">
              Loading startup snapshot…
            </p>
          )}

          {startupDiagnosticsError && (
            <p role="status" className="mt-4 text-sm text-slate-400">
              {startupDiagnosticsError}
            </p>
          )}

          {startupDiagnostics && (
            <div className="mt-4 space-y-3">
              <p className="text-sm text-slate-300">
                Outcome:{' '}
                <span className="font-medium text-white">
                  {startupDiagnostics.outcome}
                </span>
                {' · '}
                Captured{' '}
                {new Date(startupDiagnostics.captured_at).toLocaleString()}
              </p>

              <p className="rounded-lg border border-amber-300/20 bg-amber-300/5 px-3 py-2 text-xs text-amber-100">
                {startupDiagnostics.warning}
              </p>

              <div>
                <h3 className="text-sm font-medium text-slate-200">
                  Classification counts
                </h3>

                {Object.keys(startupDiagnostics.classification_counts).length === 0 ? (
                  <p className="mt-1 text-sm text-slate-400">
                    No deployment findings were recorded.
                  </p>
                ) : (
                  <ul className="mt-1 space-y-1 text-sm text-slate-400">
                    {Object.entries(startupDiagnostics.classification_counts).map(
                      ([classification, count]) => (
                        <li key={classification}>
                          {classification}: {count}
                        </li>
                      )
                    )}
                  </ul>
                )}
              </div>

              {startupDiagnostics.results.some(
                (result) =>
                  ![
                    'running_verified',
                    'exited_verified',
                    'created_verified',
                  ].includes(result.classification)
              ) && (
                <div>
                  <h3 className="text-sm font-medium text-slate-200">
                    Unresolved findings
                  </h3>

                  <ul className="mt-1 space-y-2">
                    {startupDiagnostics.results
                      .filter(
                        (result) =>
                          ![
                            'running_verified',
                            'exited_verified',
                            'created_verified',
                          ].includes(result.classification)
                      )
                      .map((result, index) => (
                        <li
                          key={`${result.deployment_id}-${index}`}
                          className="text-sm text-amber-100"
                        >
                          Deployment {result.deployment_id}:{' '}
                          {result.classification} — {result.reason}
                        </li>
                      ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </section>
          </div>

        {/* Register project */}
        <section
          id="register"
          aria-labelledby="register-heading"
          className="dashboard-card registration-card content-section"
        >
          <h2 id="register-heading" className="text-lg font-semibold">
            Register a project
          </h2>

          <p className="mt-1 text-sm text-slate-400">
            Add a GitHub repository and the branch you want to manage.
          </p>

          <form className="mt-6 space-y-5" onSubmit={handleSubmit}>
            <label className="block text-sm font-medium text-slate-300">
              Project name
              <input
                required
                maxLength={100}
                value={form.name}
                onChange={(event) =>
                  setForm({ ...form, name: event.target.value })
                }
                className="mt-2 w-full rounded-lg border border-white/10 bg-slate-950 px-4 py-3 text-white outline-none transition placeholder:text-slate-600 focus:border-violet-400"
                placeholder="My application"
              />
            </label>

            <label className="block text-sm font-medium text-slate-300">
              GitHub repository URL
              <input
                required
                type="url"
                maxLength={300}
                value={form.repository_url}
                onChange={(event) =>
                  setForm({ ...form, repository_url: event.target.value })
                }
                className="mt-2 w-full rounded-lg border border-white/10 bg-slate-950 px-4 py-3 text-white outline-none transition placeholder:text-slate-600 focus:border-violet-400"
                placeholder="https://github.com/owner/repository"
              />
            </label>

            <label className="block text-sm font-medium text-slate-300">
              Branch
              <input
                required
                maxLength={250}
                value={form.branch}
                onChange={(event) =>
                  setForm({ ...form, branch: event.target.value })
                }
                className="mt-2 w-full rounded-lg border border-white/10 bg-slate-950 px-4 py-3 text-white outline-none transition placeholder:text-slate-600 focus:border-violet-400"
                placeholder="main"
              />
            </label>

            {formError && (
              <p role="alert" className="text-sm text-rose-300">
                {formError}
              </p>
            )}

            {formMessage && (
              <p role="status" className="text-sm text-emerald-300">
                {formMessage}
              </p>
            )}

            <button
              type="submit"
              disabled={isSubmitting}
              className="w-full rounded-lg bg-violet-600 px-5 py-3 font-semibold text-white transition hover:bg-violet-500 disabled:cursor-wait disabled:opacity-60"
            >
              {isSubmitting ? 'Registering…' : 'Register project'}
            </button>
          </form>
        </section>

        {/* Registered projects */}
        <section
          id="projects"
          aria-labelledby="projects-heading"
          className="content-section projects-section"
        >
          <div className="flex items-end justify-between gap-4">
            <div>
              <h2 id="projects-heading" className="text-xl font-semibold">
                Registered projects
              </h2>

              <p className="mt-1 text-sm text-slate-400">
                Repositories connected to DeploySphere
              </p>
            </div>

            {!isLoadingProjects && !projectsError && (
              <span className="text-sm text-slate-500">
                {normalizedProjectSearch
                  ? `${visibleProjects.length} matches`
                  : `${projects.length} total`}
              </span>
            )}
          </div>

          <label className="mt-4 block text-sm font-medium text-slate-300">
            Search projects
            <input
              type="search"
              value={projectSearchQuery}
              onChange={(event) => {
                setProjectSearchState({
                  query: '',
                  projects: [],
                  loading: false,
                  error: '',
                })
                setProjectSearchQuery(event.target.value)
              }}
              disabled={Boolean(projectsError)}
              maxLength={200}
              placeholder="Name, GitHub repository, or branch"
              className="mt-2 w-full rounded-lg border border-white/10 bg-slate-950 px-4 py-3 text-white outline-none transition placeholder:text-slate-600 focus:border-cyan-300 disabled:opacity-50"
            />
            <span className="mt-1 block text-xs text-slate-500">
              Ranked MongoDB text search across project names, repositories, and branches.
            </span>
          </label>

          {isSearchingProjects && (
            <p className="mt-4 text-sm text-slate-400" role="status">
              Searching projects…
            </p>
          )}

          {projectSearchError && (
            <p role="alert" className="mt-4 text-sm text-rose-300">
              {projectSearchError}
            </p>
          )}

          {isLoadingProjects && (
            <p className="mt-5 text-sm text-slate-400">
              Loading projects…
            </p>
          )}

          {projectsError && (
            <p
              role="alert"
              className="mt-5 rounded-lg border border-rose-400/20 bg-rose-400/10 px-4 py-3 text-sm text-rose-200"
            >
              {projectsError}
            </p>
          )}

          {!isLoadingProjects &&
            !projectsError &&
            !normalizedProjectSearch &&
            projects.length === 0 && (
            <p className="mt-5 rounded-xl border border-dashed border-white/10 p-6 text-sm text-slate-400">
              No projects registered yet. Add your first repository using the
              form above.
            </p>
          )}

          {!isLoadingProjects &&
            !projectsError &&
            normalizedProjectSearch &&
            !isSearchingProjects &&
            !projectSearchError &&
            visibleProjects.length === 0 && (
              <p className="mt-5 rounded-xl border border-dashed border-white/10 p-6 text-sm text-slate-400">
                No projects match “{normalizedProjectSearch}”.
              </p>
            )}

          {visibleProjects.length > 0 && (
            <ul className="project-list">
              {visibleProjects.map((project) => (
                <li
                  key={project.id}
                  className="project-card"
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div>
                      <h3 className="font-medium text-white">
                        {project.name}
                      </h3>

                      <a
                        href={project.repository_url}
                        target="_blank"
                        rel="noreferrer"
                        className="mt-1 inline-block break-all text-sm text-violet-300 hover:text-violet-200"
                      >
                        {project.repository_url}
                      </a>
                    </div>

                    <div className="project-tags">
                      <span className="project-tag"><GitBranch size={12} aria-hidden="true" />{project.branch}</span>
                      <span className="project-tag">{project.project_type || 'Application'}</span>
                    </div>
                  </div>

                  <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-white/10 pt-4">
                    <div>
                      <p className="text-sm text-slate-300">
                        Clone status:{' '}
                        <span className={`status-pill ${statusClass(project.workspace?.status)}`}>
                          {project.workspace?.status ?? 'not cloned'}
                        </span>
                      </p>

                      {project.workspace?.commit_hash && (
                        <p className="mt-1 text-xs text-slate-500">
                          Commit {project.workspace.commit_hash.slice(0, 12)}
                        </p>
                      )}

                      {project.workspace?.error?.message && (
                        <p className="mt-1 text-sm text-rose-300">
                          {project.workspace.error.message}
                        </p>
                      )}
                    </div>

                    <button
                      type="button"
                      onClick={() => handleClone(project)}
                      disabled={
                        cloningProjectIds.has(project.id) ||
                        project.workspace?.status === 'cloned'
                      }
                      className="rounded-lg border border-violet-400/30 bg-violet-400/10 px-4 py-2 text-sm font-medium text-violet-200 transition hover:bg-violet-400/20 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      {cloningProjectIds.has(project.id)
                        ? 'Cloning…'
                        : project.workspace?.status === 'failed'
                          ? 'Retry clone'
                          : project.workspace?.status === 'cloned'
                            ? 'Cloned'
                            : 'Clone Repository'}
                    </button>
                  </div>

                  <div className="mt-5 border-t border-white/10 pt-4">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div>
                        <p className="text-sm text-slate-300">
                          Detection status:{' '}
                          <span
                            className={`status-pill ${statusClass(
                              detectingProjectIds.has(project.id)
                                ? 'detecting'
                                : project.detection?.status || (detectionErrors[project.id] ? 'failed' : 'not_detected')
                            )}`}
                          >
                            {detectingProjectIds.has(project.id)
                              ? 'detecting'
                              : project.detection?.status ??
                                (detectionErrors[project.id]
                                  ? 'failed'
                                  : 'not detected for current commit')}
                          </span>
                        </p>

                        {project.detection &&
                          project.detection.status !== 'detecting' && (
                            <div className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-sm text-slate-400">
                              <span>
                                Application:{' '}
                                <span className="text-slate-200">
                                  {project.detection.application_type === 'nodejs'
                                    ? 'Node.js'
                                    : project.detection.application_type}
                                </span>
                              </span>

                              <span>
                                Build method:{' '}
                                <span className="text-slate-200">
                                  {project.detection.build_method}
                                </span>
                              </span>

                              <span>
                                Confidence:{' '}
                                <span className="text-slate-200">
                                  {Math.round(
                                    project.detection.confidence * 100
                                  )}
                                  %
                                </span>
                              </span>
                            </div>
                          )}
                      </div>

                      {project.workspace?.status === 'cloned' && (
                        <button
                          type="button"
                          onClick={() => handleDetect(project)}
                          disabled={
                            detectingProjectIds.has(project.id) ||
                            project.detection?.status === 'detecting'
                          }
                          className="rounded-lg border border-cyan-300/30 bg-cyan-300/10 px-4 py-2 text-sm font-medium text-cyan-100 transition hover:bg-cyan-300/20 disabled:cursor-wait disabled:opacity-50"
                        >
                          {detectingProjectIds.has(project.id)
                            ? 'Detecting…'
                            : project.detection?.status === 'detecting'
                              ? 'Detection in progress'
                              : project.detection?.status === 'failed'
                                ? 'Retry detection'
                                : project.detection?.status === 'completed'
                                  ? 'Detect again'
                                  : 'Detect application'}
                        </button>
                      )}
                    </div>

                    {detectionErrors[project.id] && (
                      <p
                        role="alert"
                        className="mt-3 rounded-lg border border-rose-400/20 bg-rose-400/10 px-3 py-2 text-sm text-rose-200"
                      >
                        {detectionErrors[project.id]}
                      </p>
                    )}

                    {project.detection?.status === 'completed' && (
                      <details className="mt-4 rounded-lg border border-white/10 bg-slate-950/50 p-3">
                        <summary className="cursor-pointer text-sm font-medium text-slate-300">
                          Detected files and warnings
                        </summary>

                        <div className="mt-3 grid gap-4 sm:grid-cols-2">
                          <div>
                            <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">
                              Detected files
                            </h4>

                            {project.detection.detected_files.length > 0 ? (
                              <ul className="mt-2 space-y-1 text-sm text-slate-300">
                                {project.detection.detected_files.map((file) => (
                                  <li
                                    key={file}
                                    className="break-all font-mono text-xs"
                                  >
                                    {file}
                                  </li>
                                ))}
                              </ul>
                            ) : (
                              <p className="mt-2 text-sm text-slate-500">
                                No indicator files found.
                              </p>
                            )}
                          </div>

                          <div>
                            <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">
                              Warnings
                            </h4>

                            {project.detection.warnings.length > 0 ? (
                              <ul className="mt-2 space-y-1 text-sm text-amber-200/80">
                                {project.detection.warnings.map((warning) => (
                                  <li key={warning}>{warning}</li>
                                ))}
                              </ul>
                            ) : (
                              <p className="mt-2 text-sm text-slate-500">
                                No warnings.
                              </p>
                            )}
                          </div>
                        </div>
                      </details>
                    )}

                    {project.detection?.status === 'failed' && (
                      <p className="mt-3 text-sm text-rose-300">
                        Detection failed. Review the request message above or
                        retry the scan.
                      </p>
                    )}

                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section id="deployments" aria-labelledby="deployments-heading" className="content-section deployments-section">
          <div className="section-heading">
            <div>
              <p className="eyebrow">Release operations</p>
              <h2 id="deployments-heading">Deployments</h2>
              <p>Build images, launch applications, and review lifecycle history for each project.</p>
            </div>
          </div>
          {projects.length === 0 ? (
            <div className="empty-state">Register a project to manage image builds and deployments.</div>
          ) : (
            <div className="deployment-project-list">
              {projects.map((project) => (
                <article key={project.id} className="deployment-project-card">
                  <div className="deployment-project-heading">
                    <div className="min-w-0">
                      <h3>{project.name}</h3>
                      <p>{project.repository_url} <span>·</span> {project.branch}</p>
                    </div>
                    <button
                      type="button"
                      aria-expanded={deploymentProjectIds.has(project.id)}
                      onClick={() => setDeploymentProjectIds((currentIds) => {
                        const nextIds = new Set(currentIds)
                        if (nextIds.has(project.id)) nextIds.delete(project.id)
                        else nextIds.add(project.id)
                        return nextIds
                      })}
                      className="secondary-action"
                    >
                      {deploymentProjectIds.has(project.id) ? 'Hide controls' : 'Manage deployments'}
                    </button>
                  </div>
                  {deploymentProjectIds.has(project.id) && <DeploymentPanel project={project} />}
                </article>
              ))}
            </div>
          )}
        </section>

        <section id="insights" className="content-section feature-section">
          <MongoDBInsights projects={projects} onCountsChange={publishDeploymentCounts} />
        </section>

        <section id="recovered" className="content-section feature-section recovered-feature">
          <RecoveredHistory />
        </section>
        </main>

      <footer className="app-footer">
        DeploySphere · Application deployment platform
      </footer>
      </div>
    </div>
  )
}

export default App
