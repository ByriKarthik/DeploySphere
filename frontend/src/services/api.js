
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

// MongoDB aggregation: deployment totals grouped by lifecycle status.
export async function fetchDeploymentStatusCounts(projectId = '') {
  const response = await axios.get(`${API_BASE_URL}/api/deployments/status-counts`, {
    params: projectId ? { project_id: projectId } : {},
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

// Read-only historical project and deployment history.
export async function fetchRecoveredHistory() {
  const response = await axios.get(`${API_BASE_URL}/api/recovered/projects`)
  return response.data
}