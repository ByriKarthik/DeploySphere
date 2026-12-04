data "aws_caller_identity" "current" {}

locals {
  kubeconfig_parameter_arn = "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${var.kubeconfig_parameter_name}"
}

resource "aws_kms_key" "kubernetes_credentials" {
  description             = "Encrypts the DeploySphere restricted K3s kubeconfig in SSM Parameter Store."
  deletion_window_in_days = 7
  enable_key_rotation     = true

  tags = {
    Name    = "deploysphere-kubernetes-credentials"
    Project = "DeploySphere"
  }
}

resource "aws_kms_alias" "kubernetes_credentials" {
  name          = "alias/deploysphere-kubeconfig"
  target_key_id = aws_kms_key.kubernetes_credentials.key_id
}
