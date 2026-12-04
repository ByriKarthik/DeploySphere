import { useCallback, useEffect, useRef, useState } from 'react'
import {
  fetchRecoveredProjectHistory,
  fetchRecoveredProjectsPage,
} from './services/api.js'

const PROJECT_PAGE_SIZE = 20
const HISTORY_PAGE_SIZE = 10

function formatDate(value) {
  if (!value) return 'Not recorded'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'Not recorded' : date.toLocaleString()
}

function formatDuration(value) {
  return typeof value === 'number' && Number.isFinite(value)
    ? `${value.toFixed(2)}s`
    : 'Not recorded'
}

function safeRepositoryUrl(value) {
  if (typeof value !== 'string') return null
  try {
    const url = new URL(value)
    return url.protocol === 'https:' ? url.href : null
  } catch {
    return null
  }
}

function StatusBadge({ status }) {
  const normalized = typeof status === 'string' ? status.toLowerCase() : 'unknown'
  const styles = {
    completed: 'border-emerald-400/30 bg-emerald-400/10 text-emerald-300',
    succeeded: 'border-emerald-400/30 bg-emerald-400/10 text-emerald-300',
    success: 'border-emerald-400/30 bg-emerald-400/10 text-emerald-300',
    failed: 'border-rose-400/30 bg-rose-400/10 text-rose-300',
    stopped: 'border-amber-400/30 bg-amber-400/10 text-amber-300',
    running: 'border-cyan-400/30 bg-cyan-400/10 text-cyan-300',
  }

  return (
    <span
      className={`inline-flex rounded-full border px-2.5 py-1 text-xs font-medium ${
        styles[normalized] || 'border-slate-400/20 bg-slate-400/10 text-slate-300'
      }`}
    >
      {normalized}
    </span>
  )
}

function uniqueAppend(existing, incoming) {
  const knownIds = new Set(existing.map((item) => item.id))
  return [...existing, ...incoming.filter((item) => !knownIds.has(item.id))]
}

function emptyHistoryState() {
  return {
    loaded: false,
    loading: false,
    error: '',
    builds: { items: [], has_more: false, next_cursor: null, loading: false, error: '' },
    deployments: {
      items: [],
      has_more: false,
      next_cursor: null,
      loading: false,
      error: '',
    },
  }
}

function RecoveredHistory() {
  const [projects, setProjects] = useState([])
  const [projectPage, setProjectPage] = useState({ hasMore: false, cursor: null })
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [projectError, setProjectError] = useState('')
  const [expandedIds, setExpandedIds] = useState(() => new Set())
  const [histories, setHistories] = useState({})

  const mounted = useRef(false)
  const projectRequest = useRef(false)
  const historyRequests = useRef(new Set())
  const controllers = useRef(new Set())

  const makeController = useCallback(() => {
    const controller = new AbortController()
    controllers.current.add(controller)
    return controller
  }, [])

  useEffect(() => {
    const activeControllers = controllers.current
    const activeHistoryRequests = historyRequests.current
    mounted.current = true
    return () => {
      mounted.current = false
      for (const controller of activeControllers) controller.abort()
      activeControllers.clear()
      activeHistoryRequests.clear()
      projectRequest.current = false
    }
  }, [])

  const loadProjectPage = useCallback(async ({ cursor = null, append = false } = {}) => {
    if (projectRequest.current) return
    projectRequest.current = true
    const controller = makeController()
    setProjectError('')
    if (append) setLoadingMore(true)
    else setLoading(true)

    try {
      const page = await fetchRecoveredProjectsPage({
        limit: PROJECT_PAGE_SIZE,
        cursor,
        signal: controller.signal,
      })
      if (!mounted.current) return

      const incoming = Array.isArray(page.projects) ? page.projects : []
      setProjects((current) => {
        if (!append) return uniqueAppend([], incoming)
        return uniqueAppend(current, incoming)
      })
      setProjectPage({
        hasMore: page.has_more === true && typeof page.next_cursor === 'string',
        cursor: typeof page.next_cursor === 'string' ? page.next_cursor : null,
      })
    } catch {
      if (mounted.current && !controller.signal.aborted) {
        setProjectError('Could not load archived projects. Please retry.')
      }
    } finally {
      controllers.current.delete(controller)
      projectRequest.current = false
      if (mounted.current) {
        setLoading(false)
        setLoadingMore(false)
      }
    }
  }, [makeController])

  useEffect(() => {
    Promise.resolve().then(() => {
      if (mounted.current) loadProjectPage()
    })
  }, [loadProjectPage])

  const loadInitialHistory = useCallback(async (projectId, retry = false) => {
    const requestKey = `${projectId}:initial`
    if (historyRequests.current.has(requestKey)) return
    if (!retry && histories[projectId]?.loaded) return

    historyRequests.current.add(requestKey)
    const controller = makeController()
    setHistories((current) => ({
      ...current,
      [projectId]: {
        ...(current[projectId] || emptyHistoryState()),
        loading: true,
        error: '',
      },
    }))

    try {
      const result = await fetchRecoveredProjectHistory(projectId, {
        buildLimit: HISTORY_PAGE_SIZE,
        deploymentLimit: HISTORY_PAGE_SIZE,
        signal: controller.signal,
      })
      if (!mounted.current) return
      setHistories((current) => ({
        ...current,
        [projectId]: {
          loaded: true,
          loading: false,
          error: '',
          builds: {
            ...(result.builds || {}),
            items: Array.isArray(result.builds?.items) ? result.builds.items : [],
            loading: false,
            error: '',
          },
          deployments: {
            ...(result.deployments || {}),
            items: Array.isArray(result.deployments?.items)
              ? result.deployments.items
              : [],
            loading: false,
            error: '',
          },
        },
      }))
    } catch {
      if (mounted.current && !controller.signal.aborted) {
        setHistories((current) => ({
          ...current,
          [projectId]: {
            ...(current[projectId] || emptyHistoryState()),
            loading: false,
            error: 'Could not load this project history. Please retry.',
          },
        }))
      }
    } finally {
      controllers.current.delete(controller)
      historyRequests.current.delete(requestKey)
      if (mounted.current) {
        setHistories((current) => ({
          ...current,
          [projectId]: {
            ...(current[projectId] || emptyHistoryState()),
            loading: false,
          },
        }))
      }
    }
  }, [histories, makeController])

  const toggleProject = (projectId) => {
    const isExpanded = expandedIds.has(projectId)
    setExpandedIds((current) => {
      const next = new Set(current)
      if (next.has(projectId)) next.delete(projectId)
      else next.add(projectId)
      return next
    })
    if (!isExpanded) loadInitialHistory(projectId)
  }

  const loadMoreHistory = async (projectId, kind) => {
    const requestKey = `${projectId}:${kind}`
    const currentHistory = histories[projectId]
    const page = currentHistory?.[kind]
    if (!page?.has_more || !page.next_cursor || historyRequests.current.has(requestKey)) {
      return
    }

    historyRequests.current.add(requestKey)
    const controller = makeController()
    setHistories((current) => ({
      ...current,
      [projectId]: {
        ...current[projectId],
        [kind]: { ...current[projectId][kind], loading: true, error: '' },
      },
    }))

    try {
      const result = await fetchRecoveredProjectHistory(projectId, {
        buildLimit: HISTORY_PAGE_SIZE,
        deploymentLimit: HISTORY_PAGE_SIZE,
        ...(kind === 'builds' ? { buildCursor: page.next_cursor } : {}),
        ...(kind === 'deployments' ? { deploymentCursor: page.next_cursor } : {}),
        signal: controller.signal,
      })
      if (!mounted.current) return
      const nextPage = result[kind] || {}
      setHistories((current) => {
        const existing = current[projectId]
        const previousPage = existing[kind]
        const incoming = Array.isArray(nextPage.items) ? nextPage.items : []
        return {
          ...current,
          [projectId]: {
            ...existing,
            [kind]: {
              ...previousPage,
              items: uniqueAppend(previousPage.items, incoming),
              has_more: nextPage.has_more === true
                && typeof nextPage.next_cursor === 'string',
              next_cursor: typeof nextPage.next_cursor === 'string'
                ? nextPage.next_cursor
                : null,
              loading: false,
              error: '',
            },
          },
        }
      })
    } catch {
      if (mounted.current && !controller.signal.aborted) {
        setHistories((current) => ({
          ...current,
          [projectId]: {
            ...current[projectId],
            [kind]: {
              ...current[projectId][kind],
              loading: false,
              error: `Could not load more ${kind === 'builds' ? 'build' : 'deployment'} records. Please retry.`,
            },
          },
        }))
      }
    } finally {
      controllers.current.delete(controller)
      historyRequests.current.delete(requestKey)
      if (mounted.current) {
        setHistories((current) => ({
          ...current,
          [projectId]: {
            ...current[projectId],
            [kind]: { ...current[projectId][kind], loading: false },
          },
        }))
      }
    }
  }

  const totalBuilds = projects.reduce(
    (total, project) => total + (histories[project.id]?.builds.items.length || 0),
    0,
  )
  const totalDeployments = projects.reduce(
    (total, project) => total + (histories[project.id]?.deployments.items.length || 0),
    0,
  )

  return (
    <section className="mt-8 rounded-2xl border border-amber-300/20 bg-slate-900/70 p-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.2em] text-amber-300">
            Archived records
          </p>
          <h2 className="mt-2 text-xl font-semibold text-white">
            Recovered project history
          </h2>
          <p className="mt-2 max-w-2xl text-sm text-slate-400">
            Historical project, build, and deployment records restored into a
            separate read-only database. These records do not represent active
            deployments.
          </p>
        </div>
        <span className="rounded-full border border-amber-300/30 bg-amber-300/10 px-3 py-1.5 text-xs font-medium text-amber-200">
          Read only
        </span>
      </div>

      {loading ? (
        <p className="mt-6 text-sm text-slate-400" role="status">
          Loading archived projects...
        </p>
      ) : projectError && projects.length === 0 ? (
        <div className="mt-6" role="alert">
          <p className="text-sm text-rose-300">{projectError}</p>
          <button
            type="button"
            onClick={() => loadProjectPage()}
            className="mt-3 rounded-lg border border-white/15 px-3 py-2 text-sm text-slate-200 hover:bg-white/5"
          >
            Retry loading projects
          </button>
        </div>
      ) : projects.length === 0 ? (
        <p className="mt-6 text-sm text-slate-400">No archived projects were found.</p>
      ) : (
        <>
          <div className="mt-6 grid gap-3 sm:grid-cols-3">
            <div className="rounded-xl border border-white/10 bg-slate-950/60 p-4">
              <p className="text-sm text-slate-400">Projects loaded</p>
              <p className="mt-2 text-2xl font-semibold text-white">{projects.length}</p>
            </div>
            <div className="rounded-xl border border-white/10 bg-slate-950/60 p-4">
              <p className="text-sm text-slate-400">Build records loaded</p>
              <p className="mt-2 text-2xl font-semibold text-white">{totalBuilds}</p>
            </div>
            <div className="rounded-xl border border-white/10 bg-slate-950/60 p-4">
              <p className="text-sm text-slate-400">Deployment records loaded</p>
              <p className="mt-2 text-2xl font-semibold text-white">{totalDeployments}</p>
            </div>
          </div>

          {projectError && (
            <p className="mt-4 text-sm text-rose-300" role="alert">{projectError}</p>
          )}

          <div className="mt-5 space-y-4">
            {projects.map((project) => {
              const isExpanded = expandedIds.has(project.id)
              const history = histories[project.id] || emptyHistoryState()
              const repositoryLink = safeRepositoryUrl(project.repository_url)

              return (
                <article
                  key={project.id}
                  className="rounded-xl border border-white/10 bg-slate-950/50 p-5"
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <h3 className="text-lg font-semibold text-white">
                        {typeof project.name === 'string' ? project.name : 'Unnamed project'}
                      </h3>
                      {repositoryLink ? (
                        <a
                          href={repositoryLink}
                          target="_blank"
                          rel="noreferrer"
                          className="mt-1 block break-all text-sm text-cyan-300 hover:text-cyan-200"
                        >
                          {project.repository_url}
                        </a>
                      ) : (
                        <p className="mt-1 break-all text-sm text-slate-400">
                          {typeof project.repository_url === 'string'
                            ? project.repository_url
                            : 'Repository URL not recorded'}
                        </p>
                      )}
                      <p className="mt-2 text-xs text-slate-500">
                        Branch: {typeof project.branch === 'string' ? project.branch : 'Not recorded'}
                        {' · '}Created: {formatDate(project.created_at)}
                      </p>
                      <div className="mt-3 flex flex-wrap gap-2 text-xs">
                        <span className="rounded-full border border-white/10 px-2.5 py-1 text-slate-300">
                          Workspace: {project.workspace?.status || 'not recorded'}
                        </span>
                        <span className="rounded-full border border-white/10 px-2.5 py-1 text-slate-300">
                          Detection: {project.detection?.status || 'not recorded'}
                        </span>
                        {project.detection?.application_type && (
                          <span className="rounded-full border border-cyan-400/20 bg-cyan-400/5 px-2.5 py-1 text-cyan-200">
                            {project.detection.application_type} · {project.detection.build_method || 'method unknown'}
                          </span>
                        )}
                      </div>
                    </div>
                    <button
                      type="button"
                      aria-expanded={isExpanded}
                      aria-controls={`recovered-history-${project.id}`}
                      onClick={() => toggleProject(project.id)}
                      className="rounded-lg border border-amber-300/30 bg-amber-300/10 px-3 py-2 text-sm font-medium text-amber-100 transition hover:bg-amber-300/15"
                    >
                      {isExpanded ? 'Hide history' : 'View history'}
                    </button>
                  </div>

                  {isExpanded && (
                    <div id={`recovered-history-${project.id}`} className="mt-5 border-t border-white/10 pt-5">
                      {history.loading && !history.loaded ? (
                        <p className="text-sm text-slate-400" role="status">
                          Loading this project’s history...
                        </p>
                      ) : history.error ? (
                        <div role="alert">
                          <p className="text-sm text-rose-300">{history.error}</p>
                          <button
                            type="button"
                            onClick={() => loadInitialHistory(project.id, true)}
                            className="mt-3 rounded-lg border border-white/15 px-3 py-2 text-sm text-slate-200 hover:bg-white/5"
                          >
                            Retry history
                          </button>
                        </div>
                      ) : (
                        <div className="grid gap-6 lg:grid-cols-2">
                          <HistorySection
                            kind="builds"
                            title="Build history"
                            page={history.builds}
                            onLoadMore={() => loadMoreHistory(project.id, 'builds')}
                          />
                          <HistorySection
                            kind="deployments"
                            title="Deployment history"
                            page={history.deployments}
                            onLoadMore={() => loadMoreHistory(project.id, 'deployments')}
                          />
                        </div>
                      )}
                    </div>
                  )}
                </article>
              )
            })}
          </div>

          {projectPage.hasMore && (
            <button
              type="button"
              disabled={loadingMore}
              onClick={() => loadProjectPage({ cursor: projectPage.cursor, append: true })}
              className="mt-5 rounded-lg border border-white/15 px-4 py-2 text-sm font-medium text-slate-200 transition hover:bg-white/5 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {loadingMore ? 'Loading projects...' : 'Load more projects'}
            </button>
          )}
        </>
      )}
    </section>
  )
}

function HistorySection({ kind, title, page, onLoadMore }) {
  const items = Array.isArray(page?.items) ? page.items : []
  const isBuild = kind === 'builds'

  return (
    <section aria-label={title} className="min-w-0">
      <h4 className="text-sm font-semibold text-slate-200">{title}</h4>
      {items.length === 0 ? (
        <p className="mt-2 text-sm text-slate-500">
          No {isBuild ? 'build' : 'deployment'} records with a valid creation date.
        </p>
      ) : (
        <div className="mt-3 space-y-2">
          {items.map((item) => (
            <article
              key={item.id}
              className="rounded-lg border border-white/10 bg-slate-900/70 p-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <StatusBadge status={item.status} />
                <span className="text-xs text-slate-400">{formatDate(item.created_at)}</span>
              </div>
              <p className="mt-2 break-all font-mono text-xs text-slate-400">
                Image: {item.image_tag || 'Not recorded'}
              </p>
              {isBuild ? (
                <>
                  <p className="mt-1 break-all font-mono text-xs text-slate-500">
                    Commit: {item.commit_hash || 'Not recorded'}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    Duration: {formatDuration(item.build_duration)}
                  </p>
                </>
              ) : (
                <div className="mt-1 space-y-1 text-xs text-slate-400">
                  {item.container_port != null && (
                    <p>Container port: {item.container_port}/tcp</p>
                  )}
                  {item.allocated_port != null && (
                    <p>Allocated host port: {item.allocated_port}</p>
                  )}
                </div>
              )}
              {item.error?.code && (
                <p className="mt-2 text-xs text-rose-300">Error: {item.error.code}</p>
              )}
              {item.error?.message && (
                <p className="mt-1 break-words text-xs text-rose-200/80">
                  {item.error.message}
                </p>
              )}
            </article>
          ))}
        </div>
      )}

      {page?.error && (
        <div role="alert" className="mt-3">
          <p className="text-sm text-rose-300">{page.error}</p>
          <button
            type="button"
            onClick={onLoadMore}
            disabled={page.loading}
            className="mt-2 rounded-lg border border-white/15 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50"
          >
            Retry
          </button>
        </div>
      )}

      {page?.has_more && !page.error && (
        <button
          type="button"
          onClick={onLoadMore}
          disabled={page.loading}
          className="mt-3 rounded-lg border border-white/15 px-3 py-2 text-xs font-medium text-slate-200 hover:bg-white/5 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {page.loading ? 'Loading...' : `Load more ${isBuild ? 'builds' : 'deployments'}`}
        </button>
      )}
    </section>
  )
}

export default RecoveredHistory
