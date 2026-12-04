data "aws_iam_policy_document" "ec2_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "control_plane_ecr_push" {
  name               = "deploysphere-control-plane-ecr-push"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume_role.json

  tags = {
    Project = "DeploySphere"
    Role    = "ControlPlane"
  }
}

resource "aws_iam_role_policy" "control_plane_ecr_push" {
  name = "deploysphere-ecr-push"
  role = aws_iam_role.control_plane_ecr_push.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ecr:DescribeRepositories",
          "ecr:DescribeImages",
          "ecr:BatchCheckLayerAvailability",
          "ecr:CompleteLayerUpload",
          "ecr:InitiateLayerUpload",
          "ecr:PutImage",
          "ecr:UploadLayerPart",
        ]
        Resource = aws_ecr_repository.deploysphere_apps.arn
      },
    ]
  })
}

resource "aws_iam_role_policy" "control_plane_kubeconfig_read" {
  name = "deploysphere-kubeconfig-read"
  role = aws_iam_role.control_plane_ecr_push.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = local.kubeconfig_parameter_arn
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = aws_kms_key.kubernetes_credentials.arn
        Condition = {
          StringEquals = {
            "kms:EncryptionContext:PARAMETER_ARN" = local.kubeconfig_parameter_arn
          }
        }
      },
    ]
  })
}

resource "aws_iam_instance_profile" "control_plane" {
  name = "deploysphere-control-plane"
  role = aws_iam_role.control_plane_ecr_push.name

  tags = {
    Project = "DeploySphere"
  }
}

resource "aws_iam_role" "k3s_workload" {
  name               = "deploysphere-k3s-ecr-pull"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume_role.json

  tags = {
    Project = "DeploySphere"
    Role    = "K3sWorkload"
  }
}

resource "aws_iam_role_policy" "k3s_workload_ecr_pull" {
  name = "deploysphere-ecr-pull"
  role = aws_iam_role.k3s_workload.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = aws_ecr_repository.deploysphere_apps.arn
      },
    ]
  })
}

resource "aws_iam_instance_profile" "k3s_workload" {
  name = "deploysphere-k3s-workload"
  role = aws_iam_role.k3s_workload.name

  tags = {
    Project = "DeploySphere"
  }
}
