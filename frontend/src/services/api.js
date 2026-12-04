
import axios from 'axios'

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8001'

export async function fetchHealth() {
  const response = await axios.get(`${API_BASE_URL}/api/health`)
  return response.data
}

export async function fetchStartupDiagnostics() {
  const response = await axios.get(`${API_BASE_URL}/api/diagnostics/startup-inspection`)
  return response.data
}

export async function registerProject(project) {
  const response = await axios.post(`${API_BASE_URL}/api/projects`, project)
  return response.data
}

export async function fetchProjects() {
  const response = await axios.get(`${API_BASE_URL}/api/projects`)
  return response.data
}

export async function searchProjects(query, limit = 50) {
  const response = await axios.get(`${API_BASE_URL}/api/projects/search`, {
    params: { q: query, limit },
  })
  return response.data
}

export async function cloneProject(projectId) {
  const response = await axios.post(`${API_BASE_URL}/api/projects/${projectId}/clone`)
  return response.data
}

export async function detectProject(projectId) {
  const response = await axios.post(`${API_BASE_URL}/api/projects/${projectId}/detect`)
  return response.data
}

export async function fetchProjectDetection(projectId) {
  const response = await axios.get(`${API_BASE_URL}/api/projects/${projectId}/detection`)
  return response.data
}

export async function buildProjectImage(projectId) {
  const response = await axios.post(`${API_BASE_URL}/api/projects/${projectId}/build`)
  return response.data
}

export async function fetchProjectBuilds(projectId) {
  const response = await axios.get(`${API_BASE_URL}/api/projects/${projectId}/builds`, {
    params: { skip: 0, limit: 100 },
  })
  return response.data
}

export async function createProjectDeployment(projectId, deployment, idempotencyKey) {
  const response = await axios.post(
    `${API_BASE_URL}/api/projects/${projectId}/deployments`,
    deployment,
    { headers: { 'Idempotency-Key': idempotencyKey } },
  )
  return response.data
}

export async function fetchProjectDeployments(projectId, skip = 0, limit = 10) {
  const response = await axios.get(`${API_BASE_URL}/api/projects/${projectId}/deployments`, {
    params: { skip, limit },
  })
  return response.data
}

export async function fetchActiveDeployment(projectId) {
  const response = await axios.get(`${API_BASE_URL}/api/projects/${projectId}/deployments/active`)
  return response.data
}

export async function stopProjectDeployment(projectId, deploymentId) {
  const response = await axios.post(
    `${API_BASE_URL}/api/projects/${projectId}/deployments/${deploymentId}/stop`,
  )
  return response.data
}

export async function restartProjectDeployment(projectId, deploymentId) {
  const response = await axios.post(
    `${API_BASE_URL}/api/projects/${projectId}/deployments/${deploymentId}/restart`,
  )
  return response.data
}

export async function reconcileProjectDeployment(projectId, deploymentId) {
  const response = await axios.post(
    `${API_BASE_URL}/api/projects/${projectId}/deployments/${deploymentId}/reconcile`,
  )
  return response.data
}

// MongoDB aggregation: deployment totals grouped by lifecycle status.
export async function fetchDeploymentStatusCounts(projectId = '') {
  const response = await axios.get(`${API_BASE_URL}/api/deployments/status-counts`, {
    params: projectId ? { project_id: projectId } : {},
  })
  return response.data
}

export async function fetchBuildAnalytics({ days = 30, limit = 10, projectId = '' } = {}) {
  const response = await axios.get(`${API_BASE_URL}/api/analytics/builds`, {
    params: {
      days,
      limit,
      ...(projectId ? { project_id: projectId } : {}),
    },
  })
  return response.data
}

// MongoDB explain diagnostics for deployment history.
export async function fetchDeploymentQueryPlan(projectId) {
  const response = await axios.get(
    `${API_BASE_URL}/api/diagnostics/query-plans/deployment-history`,
    { params: { project_id: projectId } },
  )
  return response.data
}

// MongoDB explain diagnostics for a covered deployment-history query.
export async function fetchCoveredDeploymentQueryPlan(projectId) {
  const response = await axios.get(
    `${API_BASE_URL}/api/diagnostics/query-plans/deployment-history-covered`,
    { params: { project_id: projectId } },
  )
  return response.data
}

// Read-only, cursor-paginated recovery project listing.
export async function fetchRecoveredProjectsPage({ limit = 20, cursor, signal } = {}) {
  const response = await axios.get(`${API_BASE_URL}/api/recovered/projects/page`, {
    params: { limit, ...(cursor ? { cursor } : {}) },
    signal,
  })
  return response.data
}

// Build and deployment history use separate cursors on the recovery API.
export async function fetchRecoveredProjectHistory(
  projectId,
  {
    buildLimit = 10,
    deploymentLimit = 10,
    buildCursor,
    deploymentCursor,
    signal,
  } = {},
) {
  const response = await axios.get(
    `${API_BASE_URL}/api/recovered/projects/${projectId}/history`,
    {
      params: {
        build_limit: buildLimit,
        deployment_limit: deploymentLimit,
        ...(buildCursor ? { build_cursor: buildCursor } : {}),
        ...(deploymentCursor ? { deployment_cursor: deploymentCursor } : {}),
      },
      signal,
    },
  )
  return response.data
}

// Kept for any existing callers of the backward-compatible legacy endpoint.
export async function fetchRecoveredHistory() {
  const response = await axios.get(`${API_BASE_URL}/api/recovered/projects`)
  return response.data
}
