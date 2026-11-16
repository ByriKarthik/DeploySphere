
import { useEffect, useState } from 'react'
import { fetchRecoveredHistory } from './services/api.js'

function formatDate(value) {
  if (!value) return 'Not recorded'

  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'Not recorded' : date.toLocaleString()
}

function StatusBadge({ status }) {
  const normalized = String(status || 'unknown').toLowerCase()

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
        styles[normalized] ||
        'border-slate-400/20 bg-slate-400/10 text-slate-300'
      }`}
    >
      {normalized}
    </span>
  )
}

function RecoveredHistory() {
  const [history, setHistory] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false

    async function loadHistory() {
      try {
        const data = await fetchRecoveredHistory()

        if (!cancelled) {
          setHistory(Array.isArray(data.projects) ? data.projects : [])
        }
      } catch {
        if (!cancelled) {
          setError('Could not load archived project history.')
        }
      } finally {
        if (!cancelled) {
          setLoading(false)
        }
      }
    }

    loadHistory()

    return () => {
      cancelled = true
    }
  }, [])

  const totalBuilds = history.reduce(
    (total, project) => total + (project.builds?.length || 0),
    0,
  )

  const totalDeployments = history.reduce(
    (total, project) => total + (project.deployments?.length || 0),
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
        <p className="mt-6 text-sm text-slate-400">
          Loading archived history...
        </p>
      ) : error ? (
        <p role="alert" className="mt-6 text-sm text-rose-300">
          {error}
        </p>
      ) : history.length === 0 ? (
        <p className="mt-6 text-sm text-slate-400">
          No archived projects were found.
        </p>
      ) : (
        <>
          <div className="mt-6 grid gap-3 sm:grid-cols-3">
            <div className="rounded-xl border border-white/10 bg-slate-950/60 p-4">
              <p className="text-sm text-slate-400">Archived projects</p>
              <p className="mt-2 text-2xl font-semibold text-white">
                {history.length}
              </p>
            </div>
            <div className="rounded-xl border border-white/10 bg-slate-950/60 p-4">
              <p className="text-sm text-slate-400">Build attempts</p>
              <p className="mt-2 text-2xl font-semibold text-white">
                {totalBuilds}
              </p>
            </div>
            <div className="rounded-xl border border-white/10 bg-slate-950/60 p-4">
              <p className="text-sm text-slate-400">Deployments</p>
              <p className="mt-2 text-2xl font-semibold text-white">
                {totalDeployments}
              </p>
            </div>
          </div>

          <div className="mt-5 space-y-5">
            {history.map((project) => (
              <article
                key={project.id}
                className="rounded-xl border border-white/10 bg-slate-950/50 p-5"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h3 className="text-lg font-semibold text-white">
                      {project.name || 'Unnamed project'}
                    </h3>
                    <a
                      href={project.repository_url}
                      target="_blank"
                      rel="noreferrer"
                      className="mt-1 block break-all text-sm text-cyan-300 hover:text-cyan-200"
                    >
                      {project.repository_url}
                    </a>
                    <p className="mt-2 text-xs text-slate-500">
                      Branch: {project.branch || 'Not recorded'} · Created:{' '}
                      {formatDate(project.created_at)}
                    </p>
                  </div>
                  <span className="rounded-full border border-amber-300/20 bg-amber-300/10 px-3 py-1 text-xs text-amber-200">
                    Historical
                  </span>
                </div>

                <div className="mt-5">
                  <h4 className="text-sm font-semibold text-slate-200">
                    Build history ({project.builds?.length || 0})
                  </h4>

                  {!project.builds?.length ? (
                    <p className="mt-2 text-sm text-slate-500">
                      No build records.
                    </p>
                  ) : (
                    <div className="mt-3 space-y-2">
                      {project.builds.map((build) => (
                        <div
                          key={build.id}
                          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-white/10 bg-slate-900/70 p-3"
                        >
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-2">
                              <StatusBadge status={build.status} />
                              <span className="text-xs text-slate-400">
                                {formatDate(build.created_at)}
                              </span>
                            </div>
                            <p className="mt-2 break-all font-mono text-xs text-slate-400">
                              Image: {build.image_tag || 'Not recorded'}
                            </p>
                            <p className="mt-1 font-mono text-xs text-slate-500">
                              Commit: {build.commit_hash || 'Not recorded'}
                            </p>
                            {build.error?.message && (
                              <p className="mt-2 text-xs text-rose-300">
                                {build.error.message}
                              </p>
                            )}
                          </div>
                          <span className="text-xs text-slate-400">
                            {Number(build.build_duration || 0).toFixed(2)}s
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="mt-5 border-t border-white/10 pt-5">
                  <h4 className="text-sm font-semibold text-slate-200">
                    Deployment history ({project.deployments?.length || 0})
                  </h4>

                  {!project.deployments?.length ? (
                    <p className="mt-2 text-sm text-slate-500">
                      No deployment records.
                    </p>
                  ) : (
                    <div className="mt-3 space-y-2">
                      {project.deployments.map((deployment) => (
                        <div
                          key={deployment.id}
                          className="rounded-lg border border-white/10 bg-slate-900/70 p-3"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <StatusBadge status={deployment.status} />
                            <span className="text-xs text-slate-400">
                              {formatDate(deployment.created_at)}
                            </span>
                          </div>
                          <p className="mt-2 break-all font-mono text-xs text-slate-400">
                            Image: {deployment.image_tag || 'Not recorded'}
                          </p>
                          {deployment.container_port != null && (
                            <p className="mt-1 text-xs text-slate-500">
                              Container port: {deployment.container_port}
                            </p>
                          )}
                          {deployment.error?.message && (
                            <p className="mt-2 text-xs text-rose-300">
                              {deployment.error.message}
                            </p>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </article>
            ))}
          </div>
        </>
      )}
    </section>
  )
}

export default RecoveredHistory
