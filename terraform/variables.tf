variable "aws_region" {
  description = "AWS region where DeploySphere infrastructure will be created."
  type        = string
  default     = "ap-southeast-2"
}

variable "developer_ip_cidr" {
  description = "Trusted public IPv4 CIDR allowed to reach SSH and HTTP."
  type        = string
  default     = "128.185.168.207/32"

  validation {
    condition     = can(cidrnetmask(var.developer_ip_cidr))
    error_message = "developer_ip_cidr must be a valid IPv4 CIDR, for example 203.0.113.10/32."
  }
}

variable "workload_ami_id" {
  description = "Ubuntu 24.04 AMI used by the K3s workload EC2 in ap-southeast-2."
  type        = string
  default     = "ami-0c66e65aa653719c5"

  validation {
    condition     = can(regex("^ami-[0-9a-fA-F]{8,}$", var.workload_ami_id))
    error_message = "workload_ami_id must be an AMI ID such as ami-0123456789abcdef0."
  }
}

variable "workload_instance_type" {
  description = "EC2 instance type for the single-node K3s workload host."
  type        = string
  default     = "t3a.large"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]*\\.[a-z0-9]+$", var.workload_instance_type))
    error_message = "workload_instance_type must use EC2 instance type syntax, such as t3a.large."
  }
}

variable "workload_key_name" {
  description = "Existing EC2 key pair used for restricted workload-host SSH access."
  type        = string
  default     = "deploysphere-key"

  validation {
    condition     = length(trimspace(var.workload_key_name)) > 0
    error_message = "workload_key_name must name an existing EC2 key pair."
  }
}

variable "workload_root_volume_size" {
  description = "Encrypted gp3 root volume size in GiB for the K3s workload host."
  type        = number
  default     = 60

  validation {
    condition     = var.workload_root_volume_size >= 1 && floor(var.workload_root_volume_size) == var.workload_root_volume_size
    error_message = "workload_root_volume_size must be a positive whole number of GiB."
  }
}

variable "ecr_repository_name" {
  description = "Name of the private ECR repository for DeploySphere application images."
  type        = string
  default     = "deploysphere-apps"
}

variable "k3s_version" {
  description = "Pinned K3s release installed by workload EC2 user data."
  type        = string
  default     = "v1.37.2+k3s1"

  validation {
    condition     = can(regex("^v1\\.[0-9]+\\.[0-9]+\\+k3s[0-9]+$", var.k3s_version))
    error_message = "k3s_version must be an exact stable version such as v1.37.2+k3s1."
  }
}

variable "control_plane_imds_hop_limit" {
  description = "IMDSv2 response hop limit needed for the Compose backend container. Review container metadata exposure before setting above 1."
  type        = number
  default     = 2

  validation {
    condition     = var.control_plane_imds_hop_limit >= 1 && var.control_plane_imds_hop_limit <= 64
    error_message = "The IMDSv2 response hop limit must be from 1 through 64."
  }
}

variable "kubeconfig_parameter_name" {
  description = "Exact SSM SecureString parameter name holding the restricted control-plane kubeconfig."
  type        = string
  default     = "/deploysphere/k3s/control-plane-kubeconfig"

  validation {
    condition     = can(regex("^/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", var.kubeconfig_parameter_name))
    error_message = "kubeconfig_parameter_name must be an absolute SSM parameter path without wildcards."
  }
}
