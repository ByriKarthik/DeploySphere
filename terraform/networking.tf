resource "aws_vpc" "deploysphere" {
  cidr_block           = "10.20.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name    = "deploysphere-vpc"
    Project = "DeploySphere"
  }
}

resource "aws_subnet" "public" {
  vpc_id                  = aws_vpc.deploysphere.id
  cidr_block              = "10.20.1.0/24"
  availability_zone       = "ap-southeast-2a"
  map_public_ip_on_launch = true

  tags = {
    Name    = "deploysphere-public-subnet"
    Project = "DeploySphere"
  }
}

resource "aws_subnet" "private" {
  vpc_id                  = aws_vpc.deploysphere.id
  cidr_block              = "10.20.2.0/24"
  availability_zone       = "ap-southeast-2b"
  map_public_ip_on_launch = false

  tags = {
    Name    = "deploysphere-private-subnet"
    Project = "DeploySphere"
  }
}

resource "aws_internet_gateway" "deploysphere" {
  vpc_id = aws_vpc.deploysphere.id

  tags = {
    Name    = "deploysphere-internet-gateway"
    Project = "DeploySphere"
  }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.deploysphere.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.deploysphere.id
  }

  tags = {
    Name    = "deploysphere-public-route-table"
    Project = "DeploySphere"
  }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.deploysphere.id

  # AWS adds the VPC-local route automatically. There is no internet or NAT route.
  tags = {
    Name    = "deploysphere-private-route-table"
    Project = "DeploySphere"
  }
}

resource "aws_route_table_association" "private" {
  subnet_id      = aws_subnet.private.id
  route_table_id = aws_route_table.private.id
}
