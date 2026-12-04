# DeploySphere Docker deployment

## Start and stop

Copy `.env.example` to a local `.env`, review the values, then run:

```sh
docker compose up --build -d
docker compose ps
docker compose logs -f
docker compose down
```

`docker compose down` retains the MongoDB named volume. To remove persistent data, explicitly use `docker compose down -v` only when that data is no longer needed.

The UI is served on port 80 by default. Nginx proxies `/api/` to the backend; MongoDB and backend ports are not published. The frontend build uses `/api`, so browser traffic remains on the same origin.

## Optional Amazon ECR publishing

Docker image builds remain local and continue to work without AWS configuration. To publish an existing successful build, configure `DEPLOYSPHERE_ECR_REGION` and `DEPLOYSPHERE_ECR_REPOSITORY_URI` in the protected runtime environment, then call:

```sh
curl -X POST http://localhost/api/projects/<project-id>/builds/<build-id>/publish
```

The ECR repository must already exist in the configured region with **immutable image tags** enabled. DeploySphere tags an image as `build-<build-id>`, pushes it, then stores the repository URI, tag, ECR manifest digest and `<repository-uri>@sha256:...` reference on that build record. Repeating the request returns the stored result; if a push completed before persistence failed, the service recovers the digest by looking up that unique immutable tag.

The backend uses boto3's default AWS credential chain; credentials are not stored in project files or passed to the Docker CLI. On EC2, attach an IAM role restricted to the target ECR repository. It needs `ecr:GetAuthorizationToken` plus repository-scoped `ecr:DescribeRepositories`, `ecr:DescribeImages`, `ecr:BatchCheckLayerAvailability`, `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload`, and `ecr:PutImage`. Confirm the backend container can reach instance metadata and ECR endpoints before relying on this path. Docker login uses `--password-stdin` and a temporary isolated Docker config that is removed after publishing.

The backend joins both the existing `internal` application bridge and a new `metadata` bridge. The `metadata` bridge uses the predictable Linux bridge name `br-ds-imds` and is attached only to the backend. MongoDB and frontend stay on `internal`; monitoring remains on `monitoring`; user application containers are created by the Docker runtime without a network option and stay on Docker's default network. The backend still resolves MongoDB by its Compose service name over `internal`, and the frontend still reaches the backend over `internal`.

The Compose metadata network only gives the backend an intended path; the host firewall enforces the boundary. `scripts/security/control-plane-imds-firewall.py` uses the Docker `DOCKER-USER` chain only after confirming it exists, allows the backend bridge `br-ds-imds` to IPv4 IMDS, and drops other forwarded packets to IMDS. A Docker systemd `ExecStartPost` hook reapplies it after daemon startup and fails closed if installation fails. IPv6 metadata is disabled in Terraform; if enabled later, inspect and protect its forwarding path too. This is source configuration only until installed and verified on EC2. The backend remains root-equivalent because it has `/var/run/docker.sock`; the firewall cannot protect against a compromised backend.

Using a shared bridge plus a backend source-IP allowlist is less desirable because frontend and MongoDB share that bridge; it needs stable address assignment and precise host filtering. A dedicated bridge gives the host firewall a separate interface to match, but firewall enforcement and runtime verification are still required. Keep frontend and MongoDB off the metadata bridge so they cannot use the allow path.

Kubernetes deployments require the persisted ECR digest reference; Docker deployments continue using their local image tag and do not require ECR. This adds image publishing only: no Kubernetes resources are created. The publish endpoint currently follows the application's existing unauthenticated API model, so keep access restricted to trusted networks until authentication is implemented.

## Kubernetes deployment provider (local implementation)

The backend now has a Kubernetes adapter for the existing deployment-provider interface. It uses the official Kubernetes Python client, the shared `deploysphere` namespace, deterministic DeploySphere Deployment and NodePort Service names, and ownership labels. Kubernetes requests require an immutable ECR digest reference; the provider does not build or publish images. The pod spec references `DEPLOYSPHERE_KUBERNETES_IMAGE_PULL_SECRET` (default `deploysphere-ecr`) and disables ServiceAccount token automount for application Pods. The backend ServiceAccount is not assigned to user Pods.

Configure `DEPLOYSPHERE_KUBECONFIG` to the restricted kubeconfig and set `DEPLOYSPHERE_KUBERNETES_NODE_IP` to the workload EC2 private IPv4 address. The kubeconfig must verify the API server certificate and must not be the K3s administrator kubeconfig. The opt-in `docker-compose.kubernetes.yml` overlay mounts the parent directory read-only at `/run/secrets/kubernetes`; the file at `/run/secrets/kubernetes/kubeconfig` is replaced atomically by the control-plane SSM sync service. Keep the operator’s temporary token files protected and outside Git. The Terraform-created KMS key and exact-parameter IAM permissions do not create or populate the SecureString value; an operator must upload it separately.

The provider creates resources at zero replicas, scales to one when the coordinator starts the deployment, checks Deployment and pod readiness, then probes the verified Service NodePort. Stop scales to zero and retains Deployment/Service identity; restart requests a rollout. The UI still disables Kubernetes. Docker remains the default and its current workflow is unchanged.

### Manual Kubernetes API demonstration (not available in the webpage)

The frontend intentionally keeps Kubernetes disabled and does not publish builds. The backend API supports this manual flow when the restricted K3s credential, control-plane ECR push role, workload ECR pull role, `deploysphere` namespace/RBAC, and `deploysphere-ecr` pull Secret are configured. This source setup is not proof those AWS/K3s prerequisites are deployed.

Start with a registered project whose repository has been cloned and successfully detected. Use the API only through a trusted, network-restricted connection; DeploySphere does not currently authenticate users.

1. Build the detected Dockerfile with `POST /api/projects/{project_id}/build` and no body. On success, retain the response `id` as `BUILD_ID` (`status` is `succeeded`).
2. Publish with `POST /api/projects/{project_id}/builds/{build_id}/publish`. Confirm the response has `ecr_image_reference` ending in `@sha256:<digest>` and an `ecr_image_digest`.
3. Deploy with `POST /api/projects/{project_id}/deployments`, a fresh `Idempotency-Key` header, and JSON fields `image_build_id`, `container_port`, `health_path`, and `provider: "kubernetes"`. Example request body:

   ```json
   {"image_build_id":"<BUILD_ID>","container_port":3000,"health_path":"/","provider":"kubernetes"}
   ```

   Success is a response with `provider: "kubernetes"`, `status: "running"`, and `health_status: "ready"`. If `DEPLOYSPHERE_PUBLIC_BASE_URL` is set, the response also includes `application_url`.
4. Verify with `GET /api/projects/{project_id}/deployments/{deployment_id}`, then open the returned `application_url` (or `/apps/{deployment_id}/` under the configured public base URL).
5. Lifecycle routes are `POST /api/projects/{project_id}/deployments/{deployment_id}/stop` and `POST /api/projects/{project_id}/deployments/{deployment_id}/restart`. Verify the returned status and repeat the GET. Stop scales the workload to zero without deleting its resource identity.

Required non-secret backend settings include `DEPLOYSPHERE_ECR_REGION`, `DEPLOYSPHERE_ECR_REPOSITORY_URI`, `DEPLOYSPHERE_KUBECONFIG=/run/secrets/kubernetes/kubeconfig`, `DEPLOYSPHERE_KUBECONFIG_HOST_PATH=/run/deploysphere/kubernetes`, `DEPLOYSPHERE_KUBERNETES_NODE_IP` (workload private IP), `DEPLOYSPHERE_KUBERNETES_NAMESPACE=deploysphere`, `DEPLOYSPHERE_KUBERNETES_IMAGE_PULL_SECRET=deploysphere-ecr`, and `DEPLOYSPHERE_PUBLIC_BASE_URL`. The host sync service additionally needs non-secret `AWS_REGION`, `DEPLOYSPHERE_KUBECONFIG_PARAMETER`, `DEPLOYSPHERE_KUBERNETES_NODE_IP`, and `DEPLOYSPHERE_KUBECONFIG_OUTPUT=/run/deploysphere/kubernetes/kubeconfig` in its protected service configuration. The instance role reads the operator-populated SSM SecureString; do not put kubeconfig or token contents in `.env`, Git, or command arguments.

The ECR refresh helper runs on the workload host every six hours using its ECR pull-only instance role. It creates or updates `deploysphere-ecr` with server-side apply after verifying that any existing Secret is DeploySphere-managed. The 12-hour ECR token is not logged or passed in arguments; updates do not restart running Pods. The control-plane sync timer refreshes the kubeconfig file from SSM but does not renew the Kubernetes ServiceAccount token. Operators must rotate that token before its decoded JWT expiry.

These features are locally implemented but have not been deployed to AWS or tested against live K3s. Before enabling Kubernetes deployments, verify IAM, the control-plane-to-workload security-group path, both systemd timers, Pod IMDS blocking, and a complete image pull/deployment/HTTP/stop/restart test. The shared namespace and Docker socket do not provide production-grade multi-tenant isolation.

## Host prerequisites and persistence

The host needs Docker Engine, the Compose plugin, Git, and a Unix Docker socket at `/var/run/docker.sock`. The workspace bind mount defaults to `./data/workspaces`; set `DEPLOYSPHERE_HOST_WORKSPACE_DIR` to an absolute persistent host directory for EC2. The backend sees it at `/workspaces`, matching `DEPLOYSPHERE_WORKSPACE_ROOT`.

User-project containers are created by the host Docker daemon. The Docker CLI in the backend container talks to that daemon through the mounted socket. Its generated names, labels, resource limits, and loopback port bindings remain controlled by the existing runtime. Image build contexts are streamed by the Docker CLI from the backend container; workspace files remain available through the persistent mount.

When `DEPLOYSPHERE_READINESS_PROBE_IMAGE` is configured, readiness uses a short-lived container from that trusted backend image with `--network container:<verified-container-id>`. The helper probes `127.0.0.1` inside the target's network namespace, gets no published port or host mount, and is removed on exit. User workloads remain on Docker's default network and are not attached to the backend/MongoDB Compose network. The generated application URL continues to use the host's loopback-published port.

## Security and demo access

Mounting `/var/run/docker.sock` gives the backend effectively root-equivalent control over the host Docker daemon. A backend compromise can generally take control of the host and other containers. Docker resource limits and container flags do not make arbitrary user Dockerfiles or workloads safely isolated. Do not treat this as a secure multi-tenant deployment.

The metadata bridge is not an isolation boundary by itself. The Docker socket remains a significant limitation: code controlling the backend can ask the host daemon to create containers with other network or host settings. User-provided Dockerfiles also execute arbitrary build instructions. These controls do not provide production-grade multi-tenant isolation.

The application has no authentication layer established by this deployment setup. For a temporary demonstration, restrict inbound access using the EC2 security group to a trusted fixed IP/CIDR, and keep SSH similarly restricted. Do not expose the deployment API to the public internet. Add a proper authenticated access layer and workload isolation before broader use.

No credentials belong in this Compose file or Dockerfiles. Keep `.env` local and uncommitted; provide production secrets through a protected host environment or secret manager. MongoDB is not published and this initial stack does not configure MongoDB authentication, so keep it on the private Compose network and do not publish its port.

The Compose health checks verify MongoDB ping, the backend health endpoint (including MongoDB), and frontend HTTP response. They do not exercise cloning, image builds, or user-container deployment. Application database schema initialization remains an explicit separate operation and is not run automatically by this stack.

## Linux EC2 application access through host Nginx

On EC2, install host Nginx and use `nginx/deploysphere.conf` as its site configuration. Host Nginx is the only public HTTP entry point. It proxies the UI to `127.0.0.1:8080` and the API to `127.0.0.1:8001`. The AWS Compose overlay publishes backend port 8001 only on host loopback; it is not bound to public interfaces and requires no security-group rule. For Docker deployments, the backend verifies the container ID, deterministic name, ownership labels, requested container port, and actual `127.0.0.1` host binding; Nginx then proxies to that loopback port. For Kubernetes deployments, the backend asks the selected provider to verify Deployment and Service ownership labels, service selectors, application port, and NodePort. It also requires the target IP to exactly match `DEPLOYSPHERE_KUBERNETES_NODE_IP`, configured as the private workload-node IP. Nginx receives the verified host and port only in the internal authorization response; it does not choose an upstream from browser headers, request parameters, or arbitrary database target fields.

The application URL prefix is `/apps/<deployment-id>/`; Nginx strips this prefix, preserves the query string, and forwards WebSocket upgrade headers. Docker requests remain loopback-only. Kubernetes requests go from host Nginx to the configured private workload-node IP and its verified NodePort. The workload security group must permit TCP 30000–32767 only from the control-plane security group; do not expose NodePorts or the Kubernetes API publicly.

Set `DEPLOYSPHERE_PUBLIC_BASE_URL` in the untracked host `.env` to the explicit public origin, for example `http://<EC2-public-DNS>`. The backend uses that configured value to generate `application_url`; it never derives the link from an incoming Host header. `deployment_url` remains the runtime's internal loopback URL for reconciliation and lifecycle behavior. Without the public base URL, the API returns no `application_url`.

Use Docker Compose v2.24.4 or newer for the overlay's `!override` port replacement. On a Linux EC2 host, after installing/configuring Nginx and setting `.env`:

```sh
sudo cp nginx/deploysphere.conf /etc/nginx/conf.d/deploysphere.conf
sudo nginx -t
sudo systemctl reload nginx
docker compose --env-file .env -f docker-compose.yml -f docker-compose.monitoring.yml -f docker-compose.aws.yml up --build -d
docker compose --env-file .env -f docker-compose.yml -f docker-compose.monitoring.yml -f docker-compose.aws.yml ps
```

The overlay replaces the frontend's normal public binding with `127.0.0.1:8080:80` and publishes the API only at `127.0.0.1:8001:8001`. MongoDB remains unpublished. On an existing EC2 deployment, the Docker-only systemd unit uses `--no-recreate`, so it will not adopt a newly added backend port mapping on its own. After reviewing live service state, apply the targeted configuration update with `docker compose --env-file .env -f docker-compose.yml -f docker-compose.monitoring.yml -f docker-compose.aws.yml up -d backend`; this may recreate only the backend container and preserves named volumes and other services. Do not use `down`. Do not open dynamic application ports in the EC2 security group. Restrict inbound HTTP to trusted demonstration IPs because the application has no user authentication; provider ownership checks prevent arbitrary target selection but do not provide user identity or safe multi-tenant isolation. For Kubernetes routing, allow workload NodePorts only from the control-plane security group and keep the workload private IP fixed in backend configuration. The Docker socket remains root-equivalent, and user-controlled Dockerfiles can execute arbitrary build instructions. Path-based app proxying can require application configuration for root-relative links or cookie paths; use application-specific prefixes or a different host name if the demo app cannot operate below a URL prefix. Configure HTTPS at the host Nginx before sending sensitive traffic.

## Prometheus and Grafana monitoring

The Compose stack also runs Prometheus, Grafana and node-exporter on a separate private Docker network. Prometheus scrapes itself and host metrics from node-exporter. Grafana provisions Prometheus as its default datasource and loads the `DeploySphere Overview` dashboard automatically, with host CPU, memory and filesystem panels. Prometheus retains up to seven days of metrics and has a 2 GB TSDB cap. Grafana and Prometheus data persist in named volumes. No monitoring service is exposed publicly: their host ports bind to `127.0.0.1` only.

Before starting on EC2, add a unique `GRAFANA_ADMIN_PASSWORD` to the untracked host `.env` file (do not put it in Git). The example file contains a placeholder, not a usable production password. Then deploy with the same Compose files used by the application:

```sh
docker compose --env-file .env -f docker-compose.yml -f docker-compose.aws.yml up --build -d
docker compose --env-file .env -f docker-compose.yml -f docker-compose.aws.yml ps
docker compose --env-file .env -f docker-compose.yml -f docker-compose.aws.yml logs --tail=100 prometheus grafana node-exporter
```

This updates/reconciles the existing Compose services and adds the monitoring services; it does not require opening security-group ports. To view Grafana from a Windows PowerShell terminal, create an SSH tunnel (replace the host/key path as appropriate), then open `http://127.0.0.1:3000` locally:

```powershell
ssh -i "C:\Users\byrik\Downloads\deploysphere-key.pem" -L 3000:127.0.0.1:3000 -L 9090:127.0.0.1:9090 ubuntu@<EC2_PUBLIC_IP>
```

Sign in with the configured Grafana user and password; open **Dashboards → DeploySphere → DeploySphere Overview**. Prometheus is available locally at `http://127.0.0.1:9090/targets` through the same tunnel. The Prometheus and node-exporter scrape targets should be `UP`. Container metrics are not enabled in this minimal setup.

The monitoring services have Compose memory ceilings totaling about 832 MiB (Prometheus 384 MiB, Grafana 384 MiB, node-exporter 64 MiB), plus small CPU caps; these are ceilings, not guaranteed actual usage. cAdvisor is intentionally omitted: it needs broad host/container visibility, and a read-only Docker socket mount would still allow Docker API operations. Host metrics remain available without that additional trust and privilege surface. Monitor memory during the demo and stop the monitoring services if they cause pressure.

To stop only monitoring services while leaving the application stack running, run from the repository root:

```sh
docker compose --env-file .env -f docker-compose.yml -f docker-compose.aws.yml stop prometheus grafana node-exporter
```

Do not use `docker compose down -v` unless intentionally deleting all persistent application and monitoring data.
