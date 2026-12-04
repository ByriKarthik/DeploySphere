# DeploySphere AWS infrastructure

This folder provides the existing Terraform network and DeploySphere control-plane host, a separate K3s workload host and ECR repository, plus a separate CloudFormation template for a private S3 artifacts bucket. Terraform user data bootstraps the pinned K3s server on the workload host; it does not install DeploySphere on that host.

## What Terraform creates

- **VPC (`10.20.0.0/16`)**: a private network boundary for this project.
- **Public subnet (`10.20.1.0/24`, `ap-southeast-2a`)**: contains the EC2 host. Its route table has a default route to the Internet Gateway, and the instance receives a public IP.
- **Private subnet (`10.20.2.0/24`, `ap-southeast-2b`)**: reserved for future private resources. Its route table has only the VPC's automatic local route; there is no Internet Gateway or NAT route.
- **Internet Gateway**: connects the VPC's public route to the internet. It does not by itself make a subnet public; the route table association provides that route.
- **Route tables and associations**: attach the public and private subnet to their intended routing rules.
- **Security group**: permits SSH (22) and HTTP (80) only from the configured trusted IPv4 CIDR. Outbound traffic is allowed. MongoDB, the backend, Docker, Prometheus and Grafana have no public inbound rules.
- **EC2 instance**: Ubuntu 24.04 AMI `ami-0c66e65aa653719c5`, type `t3a.large`, key pair `deploysphere-key`, public subnet, encrypted 60 GB gp3 root disk, and IMDSv2 required.
- **K3s workload EC2**: a separate Ubuntu 24.04-compatible host in the existing public subnet, with encrypted gp3 storage, IMDSv2 required, a restricted workload security group, an ECR pull-only instance profile, and pinned K3s installation from user data.
- **ECR repository**: private repository with immutable image tags, AES-256 encryption, and scan-on-push enabled.
- **IAM roles and instance profiles**: separate EC2 roles let the control plane push to the one repository and the K3s node pull from it. No access keys or cluster token are placed in Terraform variables.
- **Workload security group**: SSH only from the developer CIDR; TCP 6443 and TCP 30000–32767 only from the control-plane security group; outbound traffic is allowed for bootstrap and ECR pulls. There are no public K3s API or NodePort rules.

The control-plane IMDSv2 response hop limit is set to 2 so the Compose backend can request instance-role credentials. IPv6 metadata is disabled on both EC2 instances. The backend joins the application `internal` bridge and a dedicated `metadata` bridge with Linux bridge name `br-ds-imds`; frontend and MongoDB stay on `internal`, monitoring stays on `monitoring`, and user Docker containers receive no network option and therefore use Docker's default bridge. The control-plane firewall installer only applies through `DOCKER-USER` after verifying that chain exists; it allows TCP port 80 to IMDS from `br-ds-imds` and drops other forwarded traffic to the metadata address. The repository does not prove which firewall backend is active on EC2. If `DOCKER-USER` is absent, installation fails rather than guessing at Docker's native nftables or another firewall path.

The firewall code is source only until installed on the EC2 host and verified there. `scripts/security/control-plane-imds-firewall.py` requires `docker info` to report the iptables firewall backend and the live `DOCKER-USER` chain; it fails closed for native nftables, disabled/unreported backends, or a missing chain. The exact Docker Engine version is not pinned in this repository, so preflight must confirm that its `docker info` output includes the explicit backend field. The helper owns only its `DEPLOYS_IMDS` chains and jumps; it does not flush Docker or operator chains. The Docker systemd drop-in runs it after Docker creates `DOCKER-USER`, and a nonzero result fails Docker startup. Since Docker restart policies can restore containers during daemon startup, the EC2 Compose overlay sets `restart: "no"` for frontend, backend, MongoDB and monitoring. `systemd/deploysphere-compose.service` starts the stack only after `docker.service` (including its `ExecStartPost`) and reruns it after Docker restarts. Existing containers retain their old restart policy until explicitly updated; follow the retrofit steps below before rebooting. The backend itself remains root with the Docker socket, so a compromised backend can create a container attached to `br-ds-imds`, modify Docker networking, or otherwise obtain host-equivalent control. This firewall does not isolate a compromised backend.

The provider is restricted to the supplied AWS account ID as a safety check. Terraform uses the AWS credentials already configured for the operator; credentials and the SSH private key do not belong in Terraform files. Terraform state stays local in the `terraform` directory and must not be committed.

## Terraform files

- `versions.tf`: Terraform and AWS provider version requirements, provider region, and account safety check.
- `variables.tf`: region, developer CIDR, workload host, repository, K3s pin, and metadata hop-limit settings.
- `main.tf`: control-plane and workload EC2 instances, ECR repository, and root disks.
- `networking.tf`: VPC, subnets, Internet Gateway, route tables and subnet associations.
- `security.tf`: control-plane and workload ingress/egress security groups.
- `iam_ecr.tf`: EC2 trust policy, separate ECR push/pull roles and policies, and instance profiles.
- `outputs.tf`: instance addresses/IDs, VPC and security-group IDs, and ECR repository URL. No secret is output.
- `terraform.tfvars.example`: example values. Copy it to `terraform.tfvars` and update the IP if it changes. The real `.tfvars` file is ignored by Git.

## Review and create the EC2 infrastructure

Run these commands from the repository root in PowerShell. Terraform state and plan files are local; do not commit them.

```powershell
Copy-Item terraform/terraform.tfvars.example terraform/terraform.tfvars
Set-Location terraform
terraform init
terraform fmt -recursive
terraform validate
terraform plan -out=deploysphere.tfplan
terraform show deploysphere.tfplan
```

Read the complete plan and confirm the region, AMIs, CIDR ranges, SSH/HTTP source IP, K3s API and NodePort source security group, instance types, disk sizes, pinned K3s version, ECR repository name, IAM actions, and IMDS hop limit. Adding a profile to the existing control-plane instance and changing its metadata options should be reviewed in the plan; do not accept an unexpected instance replacement. Only after review and explicit approval:

```powershell
terraform apply deploysphere.tfplan
```

Do not put AWS access keys or the SSH private key in `terraform.tfvars`. The AWS CLI or another supported credential provider should supply Terraform's AWS identity.

## Connect to EC2

After Terraform reports the public address, connect from Windows PowerShell:

```powershell
ssh -i "C:\Users\byrik\Downloads\deploysphere-key.pem" ubuntu@<EC2_PUBLIC_IP>
```

If SSH rejects the private key because its permissions are too broad, restrict the key file's Windows ACL to your account before connecting. Never copy the private key to EC2 or commit it.

## CloudFormation artifacts bucket

The template creates one S3 bucket with all four S3 Block Public Access settings enabled, bucket-owner-enforced ownership, AES-256 server-side encryption, versioning, and a policy that denies non-HTTPS requests. The bucket name must be globally unique. The template does not create an IAM role or grant DeploySphere access to the bucket.

Deploy it separately in Sydney, using a unique bucket name:

```powershell
aws cloudformation deploy `
  --template-file cloudformation/artifacts-bucket.yaml `
  --stack-name deploysphere-artifacts `
  --parameter-overrides BucketName=deploysphere-artifacts-replace-me-12345 `
  --region ap-southeast-2
```

Replace the example suffix with a globally unique lowercase bucket name before deploying. Delete the stack when it is no longer needed:

```powershell
aws cloudformation delete-stack --stack-name deploysphere-artifacts --region ap-southeast-2
aws cloudformation wait stack-delete-complete --stack-name deploysphere-artifacts --region ap-southeast-2
```

S3 will not delete a non-empty versioned bucket. Before deleting the stack, permanently empty the bucket, including all object versions and delete markers, using the S3 console or an approved version-aware cleanup process. Ordinary deletion of the latest object versions alone may not empty it.

## Cost and cleanup

AWS charges for a running EC2 instance, its EBS volume, and its public IPv4 address; S3 storage and requests can also incur charges. Stopping EC2 reduces compute charges but does not remove the EBS volume or necessarily stop public IPv4 charges. Deleting only the CloudFormation stack does not destroy Terraform's VPC or EC2 resources, and `terraform destroy` does not delete the CloudFormation bucket.

When finished, first empty and delete the CloudFormation stack as described above, then review and run:

```powershell
Set-Location terraform
terraform plan -destroy
terraform destroy
```

This removes the EC2 instance, root disk, security group, route tables, subnets, Internet Gateway and VPC managed by this Terraform state. Keep the local state until destruction succeeds; it records which resources Terraform manages. Check the AWS console afterward for any separately created resources before assuming billing has stopped.

## Deployment and security notes

The EC2 security group initially allows HTTP only from the specified developer IP. A professor using another network cannot reach the demo until that source range is deliberately updated and reviewed. Do not solve this by opening all ports or exposing MongoDB/backend ports. The current application has no user authentication, so retain the IP restriction and do not treat the URL or deployment ID as authentication. Install Docker and host Nginx and start the existing AWS Compose overlay separately after the instance is created; these Terraform resources do not perform those steps. The private subnet is created for the requested topology but is not used by this single-instance application yet.

## K3s and ECR follow-up

The workload host is placed in the public subnet because this VPC has no NAT Gateway or VPC endpoints; it needs outbound access for Ubuntu/K3s bootstrap and ECR image pulls. Its public IP does not grant inbound access by itself: the workload security group only accepts SSH from the configured developer CIDR and ports 6443/30000–32767 from the control-plane security group. The control plane should use the workload host's private IP for the Kubernetes API and application routing.

K3s is installed at the exact `k3s_version` in user data with Traefik disabled, Kubernetes Secrets encryption enabled at initial server creation, and the workload's IMDSv2-derived private IPv4 address added as a TLS SAN. The install script is downloaded from the matching version tag in the official `k3s-io/k3s` source repository instead of the mutable `get.k3s.io` URL. The upstream installer is still fetched at boot; for stronger supply-chain pinning, review and pin its immutable source commit or vendor a reviewed copy with a verified checksum. Do not invent a checksum. The bootstrap writes progress/failure details to `/var/log/deploysphere-k3s-bootstrap.log`; it does not echo the IMDS token, cluster token or kubeconfig. K3s writes its admin kubeconfig with mode 0600 on the workload host, and this file must not be copied to DeploySphere.

The source now includes `kubernetes/bootstrap/deploysphere-rbac.yaml`, a namespace-scoped Role for the backend ServiceAccount, a SecureString delivery path, and an ECR Secret refresh service. These are source definitions only; their AWS and K3s deployment has not been verified.

The backend Role grants `get/create/patch` on Deployments, `get/patch` on the scale subresource, `get/create` on Services, and `list` on Pods. It has no Secret permission and is not cluster-admin. The provider relies on an existing namespace and no longer reads cluster-scoped Namespace objects. It labels resources and verifies those labels in application code, but RBAC cannot enforce arbitrary ownership-label restrictions: top-level `create` cannot be restricted by `resourceNames`, and a Pod list with a label selector is still authorized at the namespace resource level. Treat the shared `deploysphere` namespace as an MVP scope, not a tenant security boundary. The backend and application Pods set ServiceAccount token automount off; the backend ServiceAccount is not assigned to user workloads.

For control-plane API access, Terraform creates a customer-managed KMS key and adds only `ssm:GetParameter` on the configured parameter ARN and `kms:Decrypt` on that key, conditioned on the Parameter Store parameter ARN encryption context, to the existing control-plane role. The role receives no `PutParameter` permission. An operator supplies the restricted kubeconfig value separately as a SecureString; Terraform does not store the value. Keep the Standard parameter at or below 4,096 bytes. The control-plane sync service fetches it through the instance role, validates the private API address, CA, token subject and expiry, then atomically replaces a root-owned mode-0600 file under `/run`. The Kubernetes Compose overlay mounts the containing directory read-only so replacement is visible without an inode-pinned file mount. The backend Kubernetes client continues to verify TLS.

The kubeconfig uses a short-lived token for `system:serviceaccount:deploysphere:deploysphere-backend`. `scripts/kubernetes/build-kubeconfig.py` checks the token subject and reads its actual JWT expiration without displaying the token. The SSM timer only synchronizes the stored value; it does not renew the Kubernetes token. An operator must create a new token and update the SecureString before expiry. To revoke tokens before expiry, delete and recreate the ServiceAccount, then publish a new token; this temporarily interrupts backend Kubernetes API operations. Keep the operator’s temporary token and kubeconfig files in a protected directory and remove them after upload.

Credential setup is a manual, one-time operator procedure; Terraform deliberately does not upload a credential. First apply `kubernetes/bootstrap/deploysphere-rbac.yaml` on the workload host using its local administrator access. Create a short-lived token into a mode-0600 file (never terminal output), obtain only the public K3s CA certificate as base64 data, and run `scripts/kubernetes/build-kubeconfig.py` with those protected input files and the workload private IPv4. The helper verifies the token subject and expiry, and reports expiry only. Upload its protected output as a SecureString using the `alias/deploysphere-kubeconfig` KMS key and the exact configured parameter name; do not place the parameter value in shell arguments or logs. Remove the temporary token, CA-data and kubeconfig files after confirming the SSM write succeeded.

On the control plane, install `scripts/kubernetes/sync-kubeconfig.py` as `/usr/local/sbin/deploysphere-sync-kubeconfig.py`, then install the matching `.service` and `.timer` files from `scripts/kubernetes/` into `/etc/systemd/system/`. Create root-owned mode-0600 `/etc/deploysphere/kubernetes-sync.env` containing only the non-secret `AWS_REGION`, `DEPLOYSPHERE_KUBECONFIG_PARAMETER`, and `DEPLOYSPHERE_KUBERNETES_NODE_IP` settings. Enable/start `deploysphere-kubeconfig-sync.timer` and run the oneshot once; verify service status and file metadata (`root:root`, mode `0600`) without printing the file. The timer refreshes the file from SSM every five minutes. The operator must still rotate the short-lived ServiceAccount token and SecureString before the token expiry.

The sync helper defaults to `/run/deploysphere/kubernetes/kubeconfig`; set `DEPLOYSPHERE_KUBECONFIG_OUTPUT` to that exact path in the protected sync environment file if specifying it explicitly. Install the Kubernetes startup checker and unit as root-owned files:

```sh
sudo install -D -o root -g root -m 0750 scripts/kubernetes/check-kubeconfig-ready.py /usr/local/sbin/deploysphere-check-kubeconfig.py
sudo install -D -o root -g root -m 0644 systemd/deploysphere-kubernetes.service /etc/systemd/system/deploysphere-kubernetes.service
```

The checker reads file metadata only and requires root ownership, mode `0600` on the regular credential file, and root-owned mode-`0700` parent directories. The opt-in unit requires a successful run of `deploysphere-kubeconfig-sync.service`, reruns the existing firewall gate, then checks those permissions before Compose starts. It mounts `/run/deploysphere/kubernetes` through `docker-compose.kubernetes.yml`. A missing, expired, invalid, or incorrectly installed credential therefore prevents Kubernetes-mode startup. Docker-only startup remains independent of the SSM sync service and does not include the Kubernetes overlay.

The workload role remains ECR pull-only. Bootstrap installs AWS CLI and installs a root-owned refresh helper and systemd service/timer. It obtains a new ECR token through the instance role every six hours, then creates or server-side applies the `deploysphere-ecr` Secret in `deploysphere`. The helper refuses to update a same-name Secret unless its type and DeploySphere management label match. It sends the Secret manifest to kubectl over stdin, does not put the token in arguments/logs, and leaves existing Pods running. New or retrying Pods use the updated Secret through the provider’s `imagePullSecrets` field. ECR tokens expire after 12 hours, so inspect timer health and the last successful run. [AWS documents the 12-hour ECR token validity](https://docs.aws.amazon.com/AmazonECR/latest/userguide/registry_auth.html).

The K3s workload node has IMDSv2 hop limit 1, but this alone is not proof that application Pods cannot obtain the instance role. Before running untrusted workloads, verify the host firewall blocks metadata requests from ordinary Pods and verify Pod Security Admission rejects host-network and privileged Pods. The workload role is pull-only, but stolen role credentials still expose the repository’s images. The control-plane role now includes access to the restricted kubeconfig, so the backend-only IMDS firewall policy is a prerequisite before exposing user workloads.

The workload role permits ECR pulls only. A root-owned systemd helper obtains a new 12-hour ECR token through the instance role every six hours and updates `deploysphere-ecr` in the `deploysphere` namespace. The helper refuses to overwrite a same-name Secret unless it verifies the expected type and DeploySphere management label. It passes the token through process memory and stdin, not command-line arguments or logs. A failed refresh leaves the existing Secret unchanged; a failed refresh that persists until the old token expires can prevent future image pulls, so check the timer and service status. Existing running Pods are not restarted by a Secret update.

K3s is explicitly configured with the IPv4 Pod CIDR `10.42.0.0/16`, separate from the current VPC `10.20.0.0/16`; do not change either range without reviewing routing and firewall configuration. `terraform/user_data/deploysphere-pod-imds-firewall.py` installs an owned forwarding chain that drops Pod-CIDR traffic to IPv4 IMDS, and drops forwarded IPv6 IMDS traffic if the IPv6 firewall frontend is present. IPv6 IMDS is disabled in the EC2 metadata options. The firewall is a required systemd dependency and a K3s `ExecStartPre`; inability to add and verify rules prevents K3s from starting. This is a host-level rule and must be checked against the actual K3s CNI rules after bootstrap. It does not block host-network Pods by itself.

The `deploysphere` namespace enforces Pod Security Admission `restricted`. The generated application Pod has `runAsNonRoot`, `allowPrivilegeEscalation: false`, all Linux capabilities dropped, `RuntimeDefault` seccomp and ServiceAccount automount disabled. It does not request host networking, host PID/IPC, host ports or host paths. Images that run only as UID 0 or require Linux capabilities may be rejected by the kubelet or fail at runtime; DeploySphere does not rewrite user images. Such workloads must fail deployment rather than weakening the namespace policy. Admission settings and firewall enforcement require live verification; local tests cannot establish EC2 packet filtering or PSA activation.

### Existing-instance installation and verification

Terraform user data runs on first boot; changing it does not rerun cloud-init on an already-bootstrapped host. Do not apply a plan that replaces or restarts an instance without reviewing it separately. All commands below are examples for a later, approved host change; none were run during this source implementation.

**Read-only control-plane preflight:**

```sh
cd /home/ubuntu/deploysphere
docker info | grep -i -E 'Server Version|Firewall Backend'
sudo iptables -S DOCKER-USER
ip link show br-ds-imds
docker compose --env-file .env -f docker-compose.yml -f docker-compose.monitoring.yml -f docker-compose.aws.yml ps
docker compose --env-file .env -f docker-compose.yml -f docker-compose.monitoring.yml -f docker-compose.aws.yml ps -q | xargs -r sudo docker inspect --format '{{.Name}} {{.HostConfig.RestartPolicy.Name}}'
systemctl cat docker.service
```

Stop if Docker does not explicitly report `Firewall Backend: iptables`, `DOCKER-USER` is absent, or the metadata bridge name differs. Do not install the drop-in on a native nftables/unknown backend. Also confirm the running service container set and restart policies before changing them.

**Control-plane retrofit — changes host files and container restart policies:** install the helper, Docker hook and Compose unit; set all existing Compose-managed containers to `no` so dockerd cannot start them ahead of the firewall; apply the rules now; then enable the ordered Compose service. Updating an existing container’s restart policy does not stop it. The AWS overlay also sets `restart: "no"` for future/recreated containers.

```sh
cd /home/ubuntu/deploysphere
sudo install -D -o root -g root -m 0750 scripts/security/control-plane-imds-firewall.py /usr/local/sbin/deploysphere-control-plane-imds-firewall.py
sudo install -D -o root -g root -m 0644 systemd/docker.service.d/20-deploysphere-imds.conf /etc/systemd/system/docker.service.d/20-deploysphere-imds.conf
sudo install -D -o root -g root -m 0644 systemd/deploysphere-compose.service /etc/systemd/system/deploysphere-compose.service
docker compose --env-file .env -f docker-compose.yml -f docker-compose.monitoring.yml -f docker-compose.aws.yml ps -q | xargs -r sudo docker update --restart=no
sudo /usr/local/sbin/deploysphere-control-plane-imds-firewall.py apply
sudo systemctl daemon-reload
sudo systemctl enable deploysphere-compose.service
sudo systemctl start deploysphere-compose.service
```

`deploysphere-compose.service` has `After=docker.service` and repeats the firewall check in `ExecStartPre`. Its `PartOf=docker.service` ordering stops the Compose stack before a Docker restart and starts it again only after Docker’s `ExecStartPost` succeeds. The Compose service runs the base file, monitoring overlay, then AWS overlay so AWS restart policies and loopback port overrides win. It uses `up -d --no-recreate` so first activation does not replace already-running application or monitoring containers just to adopt the host startup policy; containers absent from the host can still be created. The retrofit command above changes existing restart policies in place. The unit uses `stop`, not `down`, preserving named volumes. Do not run a standalone Compose `up` on EC2 after this migration; use the unit so startup stays behind the firewall. For a deliberate application/configuration update, first verify the firewall is active, then run a separately reviewed Compose update command; the systemd boot unit intentionally does not recreate containers. A failure in Docker’s post-start hook intentionally prevents the ordered stack from starting.

**Opt-in Kubernetes Compose mode:** keep exactly one of `deploysphere-compose.service` and `deploysphere-kubernetes.service` enabled. Docker-only remains the default. First complete the SSM setup above and verify the one-shot sync succeeds and the protected file has the expected owner/mode. Install the checker and Kubernetes unit as root-owned files, run `systemctl daemon-reload`, then select Kubernetes mode with:

```sh
sudo systemctl disable deploysphere-compose.service
sudo systemctl enable deploysphere-kubernetes.service
sudo systemctl start deploysphere-kubernetes.service
sudo systemctl status deploysphere-kubeconfig-sync.service deploysphere-kubernetes.service
```

The Kubernetes unit orders after Docker, the sync oneshot, and the existing Docker-only unit; it conflicts with the Docker-only unit, repeats the firewall check, checks the kubeconfig metadata, and only then runs Compose with base, monitoring, AWS, and Kubernetes overlays. Its Compose `stop` action preserves containers and named volumes. The overlay changes the backend's kubeconfig mount, so Compose can recreate the backend if its configuration differs; it does not run `down` and does not target separately managed user workload containers. To return to Docker-only mode, disable the Kubernetes unit, enable the Docker-only unit, and start the Docker-only unit. Do not enable both for boot. Review live status and expected backend interruption before switching modes.

**First-time control-plane bootstrap:** Terraform does not install DeploySphere or these control-plane files. Install Docker, transfer the source files, perform the same backend and firewall preflight, install the helper and units, apply the firewall, then enable/start `deploysphere-compose.service`. On a new host there are no existing Compose containers to update. Do not enable the Compose unit before the hook and helper are installed.

**Read-only workload preflight:**

```sh
sudo systemctl cat k3s.service
sudo grep -n 'cluster-cidr' /etc/rancher/k3s/config.yaml
sudo kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml get nodes -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.podCIDR}{"\n"}{end}'
sudo iptables -S FORWARD
sudo ip6tables -S FORWARD
sudo kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml get namespace deploysphere --show-labels
```

For a Terraform-bootstrapped new cluster the configured cluster CIDR is `10.42.0.0/16`. For an existing cluster, determine its actual cluster-wide CIDR from its K3s configuration and node assignments; do not copy the new-cluster value blindly. Stop if they do not agree with the helper’s configured source range.

**Workload retrofit — changes host files, firewall rules, systemd and namespace policy:** install the helper/unit and root-owned environment file with the verified Pod CIDR; install the K3s unit drop-in from the Terraform bootstrap; reload systemd; start the firewall unit and verify its exact owned rule before permitting deployments. Apply the restricted bootstrap manifest only after reviewing existing workloads for compatibility; it can reject existing Pods that do not meet `restricted`.

```sh
sudo install -D -o root -g root -m 0750 terraform/user_data/deploysphere-pod-imds-firewall.py /usr/local/sbin/deploysphere-pod-imds-firewall.py
sudo install -D -o root -g root -m 0644 terraform/user_data/deploysphere-pod-imds-firewall.service /etc/systemd/system/deploysphere-pod-imds-firewall.service
sudo install -D -o root -g root -m 0600 /dev/null /etc/default/deploysphere-pod-imds-firewall
sudoedit /etc/default/deploysphere-pod-imds-firewall
sudo install -d -o root -g root -m 0755 /etc/systemd/system/k3s.service.d
sudo tee /etc/systemd/system/k3s.service.d/20-deploysphere-imds.conf >/dev/null <<'EOF'
[Unit]
Requires=deploysphere-pod-imds-firewall.service
After=deploysphere-pod-imds-firewall.service

[Service]
ExecStartPre=/usr/local/sbin/deploysphere-pod-imds-firewall.py apply
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now deploysphere-pod-imds-firewall.service
sudo iptables -S FORWARD
sudo kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml apply -f /home/ubuntu/deploysphere/kubernetes/bootstrap/deploysphere-rbac.yaml
```

These commands assume the reviewed repository is at `/home/ubuntu/deploysphere`; transfer the source files there first if needed. Set the firewall environment file to the Pod CIDR verified from the running K3s cluster, not a guessed value. Do not restart K3s until the firewall unit is active and the live rule matches that verified CIDR. On the next K3s start the `Requires`, `After`, and `ExecStartPre` settings enforce the same check. Verify IPv4/IPv6 metadata denial from a controlled ordinary Pod, host-network/privileged Pod rejection by admission, and normal Pod DNS, Service, and outbound traffic. Host-network Pods do not traverse the Pod-CIDR forwarding rule; the namespace-level restricted admission policy is what rejects them.

**Reboot verification:** after a scheduled reboot, read `systemctl status docker.service deploysphere-compose.service`, inspect the exact `DOCKER-USER` chain and confirm Compose containers only started after the firewall hook. On the workload host, verify the firewall service succeeded before K3s, inspect the forwarding chain, namespace labels, and K3s readiness. Then verify host-side ECR refresh and application health. Do not print IMDS responses, tokens, or Secret data.

**Rollback:** this removes the host enforcement and weakens IMDS protection; stop user deployments first and use only as an incident-recovery action. On the control plane:

```sh
sudo systemctl disable --now deploysphere-compose.service
sudo rm -f /etc/systemd/system/docker.service.d/20-deploysphere-imds.conf
sudo rm -f /etc/systemd/system/deploysphere-compose.service
sudo systemctl daemon-reload
sudo /usr/local/sbin/deploysphere-control-plane-imds-firewall.py remove
sudo rm -f /usr/local/sbin/deploysphere-control-plane-imds-firewall.py
```

The Compose unit stops the stack without deleting volumes. If returning to Docker-managed restarts, restore only the restart policies recorded during preflight, using the corresponding container IDs; do not guess their previous values.

On the workload host, first stop all DeploySphere workloads and confirm no application Pods remain. Then:

```sh
sudo systemctl disable --now deploysphere-pod-imds-firewall.service
sudo /usr/local/sbin/deploysphere-pod-imds-firewall.py remove
sudo rm -f /usr/local/sbin/deploysphere-pod-imds-firewall.py
sudo rm -f /etc/systemd/system/k3s.service.d/20-deploysphere-imds.conf
sudo rm -f /etc/systemd/system/deploysphere-pod-imds-firewall.service
sudo rm -f /etc/default/deploysphere-pod-imds-firewall
sudo systemctl daemon-reload
```

These procedures remove only named DeploySphere unit files and firewall chains/jumps; never flush shared firewall tables. No host commands or runtime verification were performed for this change.

For workload isolation, create one namespace per deployment with a quota/LimitRange, labels containing the verified project/deployment IDs and provider, and a restricted service account. Set CPU/memory requests and limits plus readiness and liveness probes on each Kubernetes Deployment. Before routing, the backend must read back the Service and selected pods, verify namespace and ownership labels, verify the assigned NodePort is in 30000–32767, and construct the proxy destination only from the fixed workload private IP plus this verified port. Never accept an upstream host or arbitrary port from a client or database field. Nginx should continue to reach the backend's authorization endpoint; it must not become an unrestricted proxy to caller-supplied destinations.

The current source implements Deployments, Services, readiness, lifecycle operations, and provider-authorized Nginx routing through a fixed private workload IP and a verified NodePort. It still uses one shared namespace, has no Kubernetes resource quotas/limits, and provides no strong isolation for untrusted workloads. Ownership labels are checked by the provider but cannot constrain RBAC create/list authorization.

Before using this Terraform state on an account with an existing repository named `deploysphere-apps`, inspect the plan for a name collision and import the repository if it is already the intended resource. Do not delete ECR images while removing the repository. The workload `aws_instance.k3s_workload` does not set `user_data_replace_on_change`; with the AWS provider, a user-data change defaults to an in-place stop/start, while setting that option to true forces replacement. [AWS provider lifecycle reference](https://registry.terraform.io/providers/hashicorp/aws/5.13.1/docs/resources/instance). The existing inline bootstrap is cloud-init per-instance; a Terraform stop/start alone does not guarantee edited user data reruns. For an already-created K3s node, install the refresh files through a separately reviewed host procedure or deliberately rebuild only that workload node after reviewing the plan. Do not modify the control-plane instance user data for this milestone. The new KMS key, workload EC2/EBS, public IPv4, ECR storage/data transfer, and snapshots/logs can incur recurring charges. The CloudFormation S3 artifact bucket remains separate and unchanged.
