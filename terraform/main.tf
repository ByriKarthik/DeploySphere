resource "aws_instance" "deploysphere" {
  ami                         = "ami-0c66e65aa653719c5"
  instance_type               = "m7i-flex.large"
  key_name                    = "deploysphere-key"
  subnet_id                   = aws_subnet.public.id
  vpc_security_group_ids      = [aws_security_group.deploysphere.id]
  iam_instance_profile        = aws_iam_instance_profile.control_plane.name
  associate_public_ip_address = true

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = var.control_plane_imds_hop_limit
    http_protocol_ipv6          = "disabled"
  }

  root_block_device {
    volume_size           = 60
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true
  }

  tags = {
    Name    = "deploysphere-ec2"
    Project = "DeploySphere"
  }
}

resource "aws_eip" "control_plane" {
  domain = "vpc"

  tags = {
    Name    = "deploysphere-control-plane-eip"
    Project = "DeploySphere"
  }
}

resource "aws_eip_association" "control_plane" {
  allocation_id        = aws_eip.control_plane.id
  network_interface_id = "eni-01225f58b8d0e00af"
}

resource "aws_instance" "k3s_workload" {
  ami                         = var.workload_ami_id
  instance_type               = "m7i-flex.large"
  key_name                    = var.workload_key_name
  subnet_id                   = aws_subnet.public.id
  vpc_security_group_ids      = [aws_security_group.k3s_workload.id]
  iam_instance_profile        = aws_iam_instance_profile.k3s_workload.name
  associate_public_ip_address = true

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    http_protocol_ipv6          = "disabled"
  }

  root_block_device {
    volume_size           = var.workload_root_volume_size
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true
  }

  # A user_data change updates this EC2 instance in place by default, which
  # stops/starts it. Review the plan before applying; do not enable replacement.
  user_data_base64 = base64gzip(<<-EOF
    #!/bin/bash
    set -Eeuo pipefail

    LOG_FILE=/var/log/deploysphere-k3s-bootstrap.log
    exec >>"$${LOG_FILE}" 2>&1
    trap 'status=$?; echo "K3s bootstrap failed at line $${LINENO} (exit $${status})."; exit "$${status}"' ERR

    echo "Starting DeploySphere K3s bootstrap."
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y curl unzip iptables

    AWS_CLI_VERSION=$(aws --version 2>&1 || true)
    if [[ "$${AWS_CLI_VERSION}" != aws-cli/2.* ]]; then
      AWS_CLI_INSTALLER_DIR=$(mktemp -d)
      curl -fsSL --retry 5 --retry-all-errors \
        https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip \
        -o "$${AWS_CLI_INSTALLER_DIR}/awscliv2.zip"
      unzip -q "$${AWS_CLI_INSTALLER_DIR}/awscliv2.zip" -d "$${AWS_CLI_INSTALLER_DIR}"
      if [[ -x /usr/local/aws-cli/v2/current/bin/aws ]]; then
        "$${AWS_CLI_INSTALLER_DIR}/aws/install" --update \
          --install-dir /usr/local/aws-cli \
          --bin-dir /usr/local/bin
      else
        "$${AWS_CLI_INSTALLER_DIR}/aws/install" \
          --install-dir /usr/local/aws-cli \
          --bin-dir /usr/local/bin
      fi
    fi

    AWS_CLI_VERSION=$(aws --version 2>&1)
    echo "$${AWS_CLI_VERSION}"
    if [[ "$${AWS_CLI_VERSION}" != aws-cli/2.* ]]; then
      echo "AWS CLI v2 verification failed." >&2
      exit 1
    fi

    install -d -o root -g root -m 0755 /usr/local/sbin /etc/systemd/system /etc/default /etc/systemd/system/k3s.service.d
    printf '%s' '${base64encode(file("${path.module}/user_data/deploysphere-pod-imds-firewall.py"))}' | base64 --decode > /usr/local/sbin/deploysphere-pod-imds-firewall.py
    printf '%s' '${base64encode(file("${path.module}/user_data/deploysphere-pod-imds-firewall.service"))}' | base64 --decode > /etc/systemd/system/deploysphere-pod-imds-firewall.service
    chmod 0750 /usr/local/sbin/deploysphere-pod-imds-firewall.py
    chmod 0644 /etc/systemd/system/deploysphere-pod-imds-firewall.service
    cat > /etc/default/deploysphere-pod-imds-firewall <<'DEPLOYSPHERE_FIREWALL_CONFIG'
    DEPLOYSPHERE_K3S_POD_CIDR='10.42.0.0/16'
    DEPLOYSPHERE_FIREWALL_CONFIG
    chmod 0600 /etc/default/deploysphere-pod-imds-firewall

    cat > /etc/systemd/system/k3s.service.d/20-deploysphere-imds.conf <<'DEPLOYSPHERE_K3S_ORDERING'
    [Unit]
    Requires=deploysphere-pod-imds-firewall.service
    After=deploysphere-pod-imds-firewall.service

    [Service]
    ExecStartPre=/usr/local/sbin/deploysphere-pod-imds-firewall.py apply
    DEPLOYSPHERE_K3S_ORDERING
    systemctl daemon-reload
    systemctl enable deploysphere-pod-imds-firewall.service

    IMDS_TOKEN=$(curl -fsS -X PUT \
      -H "X-aws-ec2-metadata-token-ttl-seconds: 60" \
      http://169.254.169.254/latest/api/token)
    WORKLOAD_PRIVATE_IP=$(curl -fsS \
      -H "X-aws-ec2-metadata-token: $${IMDS_TOKEN}" \
      http://169.254.169.254/latest/meta-data/local-ipv4)
    unset IMDS_TOKEN
    case "$${WORKLOAD_PRIVATE_IP}" in
      ""|*[!0-9.]*) echo "IMDS did not return a valid private IPv4 address." >&2; exit 1 ;;
    esac

    INSTALLER=/usr/local/sbin/deploysphere-k3s-install.sh
    curl -fsSL "https://raw.githubusercontent.com/k3s-io/k3s/${replace(var.k3s_version, "+", "%2B")}/install.sh" -o "$${INSTALLER}"
    chmod 0700 "$${INSTALLER}"

    INSTALL_K3S_VERSION='${var.k3s_version}' sh "$${INSTALLER}" server \
      --disable traefik \
      --secrets-encryption \
      --cluster-cidr 10.42.0.0/16 \
      --tls-san "$${WORKLOAD_PRIVATE_IP}" \
      --write-kubeconfig-mode 600

    install -d -o root -g root -m 0755 /usr/local/sbin /etc/systemd/system /etc/default
    printf '%s' '${base64encode(file("${path.module}/user_data/deploysphere-ecr-refresh.py"))}' | base64 --decode > /usr/local/sbin/deploysphere-ecr-refresh.py
    chmod 0750 /usr/local/sbin/deploysphere-ecr-refresh.py
    printf '%s' '${base64encode(file("${path.module}/user_data/deploysphere-ecr-refresh.service"))}' | base64 --decode > /etc/systemd/system/deploysphere-ecr-refresh.service
    printf '%s' '${base64encode(file("${path.module}/user_data/deploysphere-ecr-refresh.timer"))}' | base64 --decode > /etc/systemd/system/deploysphere-ecr-refresh.timer
    chmod 0644 /etc/systemd/system/deploysphere-ecr-refresh.service /etc/systemd/system/deploysphere-ecr-refresh.timer

    cat > /etc/default/deploysphere-ecr-refresh <<'DEPLOYSPHERE_ECR_CONFIG'
    AWS_REGION='${var.aws_region}'
    DEPLOYSPHERE_ECR_REGISTRY='${split("/", aws_ecr_repository.deploysphere_apps.repository_url)[0]}'
    DEPLOYSPHERE_KUBERNETES_NAMESPACE='deploysphere'
    DEPLOYSPHERE_KUBERNETES_IMAGE_PULL_SECRET='deploysphere-ecr'
    KUBECONFIG='/etc/rancher/k3s/k3s.yaml'
    DEPLOYSPHERE_ECR_CONFIG
    chmod 0600 /etc/default/deploysphere-ecr-refresh

    systemctl daemon-reload
    KUBECTL=/usr/local/bin/kubectl
    KUBECONFIG=/etc/rancher/k3s/k3s.yaml
    for ATTEMPT in $(seq 1 60); do
      if "$${KUBECTL}" --kubeconfig "$${KUBECONFIG}" get nodes --no-headers >/dev/null 2>&1; then
        break
      fi
      sleep 5
    done
    "$${KUBECTL}" --kubeconfig "$${KUBECONFIG}" get nodes --no-headers >/dev/null
    cat <<'DEPLOYSPHERE_NAMESPACE' | "$${KUBECTL}" --kubeconfig "$${KUBECONFIG}" apply -f - >/dev/null
    apiVersion: v1
    kind: Namespace
    metadata:
      name: deploysphere
      labels:
        pod-security.kubernetes.io/enforce: restricted
    DEPLOYSPHERE_NAMESPACE

    # Do not mark bootstrap complete until the first image-pull credential is ready.
    systemctl enable deploysphere-ecr-refresh.timer
    systemctl start deploysphere-ecr-refresh.timer
    systemctl start deploysphere-ecr-refresh.service
    echo "K3s bootstrap completed."
  EOF
  )

  tags = {
    Name    = "deploysphere-k3s-workload"
    Project = "DeploySphere"
    Role    = "K3sWorkload"
  }
}

resource "aws_ecr_repository" "deploysphere_apps" {
  name                 = var.ecr_repository_name
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }

  tags = {
    Name    = "deploysphere-apps"
    Project = "DeploySphere"
  }
}
