output "instance_public_ip" {
  description = "Public IPv4 address for the DeploySphere EC2 instance."
  value       = aws_instance.deploysphere.public_ip
}

output "control_plane_elastic_ip" {
  description = "Elastic IP address associated with the DeploySphere control-plane network interface."
  value       = aws_eip.control_plane.public_ip
}

output "instance_public_dns" {
  description = "Public DNS name for the DeploySphere EC2 instance."
  value       = aws_instance.deploysphere.public_dns
}

output "vpc_id" {
  description = "ID of the dedicated DeploySphere VPC."
  value       = aws_vpc.deploysphere.id
}

output "security_group_id" {
  description = "ID of the DeploySphere security group."
  value       = aws_security_group.deploysphere.id
}

output "k3s_workload_instance_id" {
  description = "EC2 instance ID of the K3s workload host."
  value       = aws_instance.k3s_workload.id
}

output "k3s_workload_private_ip" {
  description = "Private VPC address for control-plane Kubernetes API and application routing."
  value       = aws_instance.k3s_workload.private_ip
}

output "k3s_workload_public_ip" {
  description = "Public IP used by the workload host for outbound bootstrap and ECR access; inbound access remains security-group restricted."
  value       = aws_instance.k3s_workload.public_ip
}

output "k3s_workload_security_group_id" {
  description = "Security group attached to the K3s workload host."
  value       = aws_security_group.k3s_workload.id
}

output "ecr_repository_url" {
  description = "Private ECR repository URI for immutable DeploySphere application images."
  value       = aws_ecr_repository.deploysphere_apps.repository_url
}
