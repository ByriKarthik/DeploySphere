resource "aws_security_group" "deploysphere" {
  name        = "deploysphere-security-group"
  description = "SSH and HTTP access from the configured trusted IP only."
  vpc_id      = aws_vpc.deploysphere.id

  ingress {
    description = "SSH from developer IP"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.developer_ip_cidr]
  }

  ingress {
    description = "HTTP demo access from developer IP"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = [var.developer_ip_cidr]
  }

  egress {
    description = "Allow outbound traffic"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name    = "deploysphere-security-group"
    Project = "DeploySphere"
  }
}

resource "aws_security_group" "k3s_workload" {
  name        = "deploysphere-k3s-workload-security-group"
  description = "Restricted management and control-plane access to the K3s workload host."
  vpc_id      = aws_vpc.deploysphere.id

  ingress {
    description = "SSH from developer IP"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.developer_ip_cidr]
  }

  ingress {
    description     = "K3s API from the DeploySphere control plane only"
    from_port       = 6443
    to_port         = 6443
    protocol        = "tcp"
    security_groups = [aws_security_group.deploysphere.id]
  }

  ingress {
    description     = "Kubernetes application NodePorts from the control plane only"
    from_port       = 30000
    to_port         = 32767
    protocol        = "tcp"
    security_groups = [aws_security_group.deploysphere.id]
  }

  egress {
    description = "Outbound access for Ubuntu updates, K3s bootstrap, and ECR image pulls"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name    = "deploysphere-k3s-workload-security-group"
    Project = "DeploySphere"
  }
}
