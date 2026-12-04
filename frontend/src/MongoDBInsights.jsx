
import { useCallback, useEffect, useState } from 'react'
import {
  fetchDeploymentStatusCounts,
  fetchDeploymentQueryPlan,
  fetchCoveredDeploymentQueryPlan,
} from './services/api.js'

function errorMessage(error) {
  const detail = error.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (typeof detail?.message === 'string') return detail.message
  return error.response?.status
    ? `Request failed (HTTP ${error.response.status}).`
    : 'Could not connect to the DeploySphere API.'
}

function Metric({ label, value }) {
  return (
    <div className="rounded-lg border border-white/10 bg-slate-950/60 p-4">
      <p className="text-xs text-slate-400">{label}</p>
      <p className="mt-2 text-2xl font-semibold text-white">{value ?? '—'}</p>
    </div>
  )
}

function PlanCard({ title, plan, covered = false }) {
  if (!plan) return null

  return (
    <div className="rounded-xl border border-white/10 bg-slate-950/50 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="font-medium text-slate-200">{title}</h4>
        <span className={`rounded-full px-3 py-1 text-xs ${
          plan.uses_index
            ? 'bg-emerald-400/10 text-emerald-300'
            : 'bg-amber-400/10 text-amber-200'
        }`}>
          {plan.uses_index ? 'Index used' : 'No index used'}
        </span>
      </div>

      {covered && (
        <p className="mt-3 text-sm text-slate-300">
          Covered query: {plan.is_covered ? 'Yes' : 'No'}
        </p>
      )}

      <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
        <Metric label="Documents examined" value={plan.totalDocsExamined} />
        <Metric label="Keys examined" value={plan.totalKeysExamined} />
        <Metric label="Documents returned" value={plan.nReturned} />
        <Metric label="Execution time (ms)" value={plan.executionTimeMillis} />
      </div>

      <div className="mt-4 space-y-2 text-sm text-slate-400">
        <p>
          Index name:{' '}
          <span className="text-slate-200">{plan.index_name || 'None reported'}</span>
        </p>
        <p>
          Winning plan stages:{' '}
          <span className="text-cyan-200">
            {plan.winning_plan_stages?.join(' → ') || 'Not available'}
          </span>
        </p>
      </div>
    </div>
  )
}

export default function MongoDBInsights({ projects = [], onCountsChange }) {
  const [selectedProjectId, setSelectedProjectId] = useState(null)

  // null means no explicit selection yet. Use the first project as the default.
  const activeProjectId = selectedProjectId === null
    ? projects[0]?.id ?? ''
    : selectedProjectId

  const [counts, setCounts] = useState(null)
  const [countsLoading, setCountsLoading] = useState(true)
  const [countsError, setCountsError] = useState('')

  const [planState, setPlanState] = useState({
    projectId: '',
    plans: null,
    error: '',
  })

  // Initial aggregation fetch. State updates happen after the API request settles.
  useEffect(() => {
    let current = true

    fetchDeploymentStatusCounts()
      .then((result) => {
        if (current) {
          setCounts(result)
          onCountsChange?.(result)
        }
      })
      .catch((error) => {
        if (current) setCountsError(errorMessage(error))
      })
      .finally(() => {
        if (current) setCountsLoading(false)
      })

    return () => {
      current = false
    }
  }, [onCountsChange])

  // Used by the manual refresh button.
  const loadCounts = useCallback(async () => {
    setCountsLoading(true)
    setCountsError('')

    try {
      const result = await fetchDeploymentStatusCounts()
      setCounts(result)
      onCountsChange?.(result)
    } catch (error) {
      setCountsError(errorMessage(error))
    } finally {
      setCountsLoading(false)
    }
  }, [onCountsChange])

  // Load query plans whenever the selected project changes.
  useEffect(() => {
    if (!activeProjectId) return undefined

    let current = true

    Promise.all([
      fetchDeploymentQueryPlan(activeProjectId),
      fetchCoveredDeploymentQueryPlan(activeProjectId),
    ])
      .then(([standard, covered]) => {
        if (current) {
          setPlanState({
            projectId: activeProjectId,
            plans: { standard, covered },
            error: '',
          })
        }
      })
      .catch((error) => {
        if (current) {
          setPlanState({
            projectId: activeProjectId,
            plans: null,
            error: errorMessage(error),
          })
        }
      })

    return () => {
      current = false
    }
  }, [activeProjectId])

  // Only display results belonging to the currently selected project.
  const plans = planState.projectId === activeProjectId
    ? planState.plans
    : null

  const plansError = planState.projectId === activeProjectId
    ? planState.error
    : ''

  const plansLoading = Boolean(
    activeProjectId && planState.projectId !== activeProjectId,
  )

  return (
    <section className="mt-8 rounded-2xl border border-white/10 bg-slate-900/80 p-6 shadow-2xl shadow-black/20 sm:p-8">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.2em] text-cyan-300">
            Database observability
          </p>
          <h2 className="mt-2 text-xl font-semibold text-white">MongoDB Insights</h2>
          <p className="mt-1 text-sm text-slate-400">
            Live deployment aggregation and read-only query-plan diagnostics.
          </p>
        </div>

        <button
          type="button"
          onClick={loadCounts}
          disabled={countsLoading}
          className="rounded-lg border border-white/10 px-3 py-2 text-sm text-slate-300 hover:bg-white/5 disabled:opacity-50"
        >
          {countsLoading ? 'Refreshing…' : 'Refresh counts'}
        </button>
      </div>

      <div className="mt-6">
        <h3 className="text-sm font-medium text-slate-200">
          Deployment status aggregation
        </h3>
        <p className="mt-1 text-xs text-slate-500">
          Calculated from MongoDB deployment records using an aggregation pipeline.
        </p>

        {countsError && (
          <p role="alert" className="mt-3 text-sm text-rose-300">{countsError}</p>
        )}

        {countsLoading && (
          <p className="mt-3 text-sm text-slate-400">Loading deployment counts…</p>
        )}

        {counts && !countsLoading && (
          <>
            <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3">
              <Metric label="Total deployments" value={counts.total} />
              {(counts.status_counts || [])
                .filter((item) => item.count > 0)
                .map((item) => (
                  <Metric key={item.status} label={item.status} value={item.count} />
                ))}
            </div>

            {counts.total === 0 && (
              <p className="mt-3 text-sm text-slate-500">
                No deployment records currently exist in this database.
              </p>
            )}
          </>
        )}
      </div>

      <div className="mt-7 border-t border-white/10 pt-6">
        <h3 className="text-sm font-medium text-slate-200">
          Query execution-plan diagnostics
        </h3>
        <p className="mt-1 text-xs text-slate-500">
          Compare a standard deployment-history query with a covered query.
        </p>

        <label className="mt-4 block text-sm text-slate-300">
          Select project
          <select
            value={activeProjectId}
            onChange={(event) => setSelectedProjectId(event.target.value)}
            className="mt-2 w-full rounded-lg border border-white/10 bg-slate-950 px-3 py-3 text-white outline-none focus:border-cyan-300"
          >
            <option value="">Select a project</option>
            {projects.map((project) => (
              <option key={project.id} value={project.id}>
                {project.name} — {project.branch}
              </option>
            ))}
          </select>
        </label>

        {plansLoading && (
          <p className="mt-4 text-sm text-slate-400">
            Running MongoDB explain diagnostics…
          </p>
        )}

        {plansError && (
          <p role="alert" className="mt-4 text-sm text-rose-300">{plansError}</p>
        )}

        {!activeProjectId && (
          <p className="mt-4 text-sm text-slate-500">
            Register a project to inspect its query plans.
          </p>
        )}

        {plans && (
          <div className="mt-4 space-y-3">
            <PlanCard title="Deployment history query" plan={plans.standard} />
            <PlanCard
              title="Covered deployment history query"
              plan={plans.covered}
              covered
            />
          </div>
        )}
      </div>
    </section>
  )
}
