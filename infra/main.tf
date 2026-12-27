terraform {
  required_version = ">= 1.6"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 5.0" }
    random = { source = "hashicorp/random", version = "~> 3.0" }
  }
  # State holds the session secret. Before real use, configure an encrypted S3 backend.
}

variable "region" {
  type    = string
  default = "ap-south-1"
}
variable "name" {
  type    = string
  default = "milaan"
}
variable "certificate_arn" {
  type        = string
  description = "ACM certificate for the site's domain, in the same region"
}
variable "buyer_gstin" { type = string }
variable "model_provider" {
  type        = string
  default     = "anthropic"
  description = "anthropic, or gemini. Gemini needs a key from a paid project: Google may use free tier content."
  validation {
    condition     = contains(["anthropic", "gemini"], var.model_provider)
    error_message = "Use anthropic or gemini."
  }
}
variable "running" {
  type        = bool
  default     = false
  description = "Leave false for the first apply. Then push both images, add the model key to its secret, and set true."
}
variable "image_tag" {
  type    = string
  default = "latest"
}

provider "aws" {
  region = var.region
  default_tags { tags = { app = var.name } }
}

data "aws_availability_zones" "az" { state = "available" }

# Network. Tasks sit in public subnets with a public IP to avoid paying for a NAT gateway.
# Their security group accepts traffic only from the load balancer.
resource "aws_vpc" "main" {
  cidr_block           = "10.20.0.0/16"
  enable_dns_hostnames = true
}
resource "aws_internet_gateway" "main" { vpc_id = aws_vpc.main.id }
resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.main.id
  cidr_block              = cidrsubnet(aws_vpc.main.cidr_block, 8, count.index)
  availability_zone       = data.aws_availability_zones.az.names[count.index]
  map_public_ip_on_launch = true
}
resource "aws_subnet" "db" {
  count             = 2
  vpc_id            = aws_vpc.main.id
  cidr_block        = cidrsubnet(aws_vpc.main.cidr_block, 8, 10 + count.index)
  availability_zone = data.aws_availability_zones.az.names[count.index]
}
resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main.id
  }
}
resource "aws_route_table_association" "public" {
  count          = 2
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_security_group" "alb" {
  name_prefix = "${var.name}-alb-"
  vpc_id      = aws_vpc.main.id
  dynamic "ingress" {
    for_each = [80, 443]
    content {
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      cidr_blocks = ["0.0.0.0/0"]
    }
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [aws_vpc.main.cidr_block]
  }
}
resource "aws_security_group" "tasks" {
  name_prefix = "${var.name}-tasks-"
  vpc_id      = aws_vpc.main.id
  dynamic "ingress" {
    for_each = [3100, 8100]
    content {
      from_port       = ingress.value
      to_port         = ingress.value
      protocol        = "tcp"
      security_groups = [aws_security_group.alb.id]
    }
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
resource "aws_security_group" "db" {
  name_prefix = "${var.name}-db-"
  vpc_id      = aws_vpc.main.id
  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.tasks.id]
  }
}

# Data
resource "aws_db_subnet_group" "main" {
  name_prefix = var.name
  subnet_ids  = aws_subnet.db[*].id
}
resource "aws_db_instance" "main" {
  identifier_prefix           = "${var.name}-"
  engine                      = "postgres"
  engine_version              = "16"
  instance_class              = "db.t4g.micro"
  allocated_storage           = 20
  storage_encrypted           = true
  db_name                     = "app"
  username                    = "app"
  manage_master_user_password = true
  db_subnet_group_name        = aws_db_subnet_group.main.name
  vpc_security_group_ids      = [aws_security_group.db.id]
  backup_retention_period     = 7
  deletion_protection         = true
  final_snapshot_identifier   = "${var.name}-final"
}
resource "aws_s3_bucket" "files" { bucket_prefix = "${var.name}-files-" }
resource "aws_s3_bucket_public_access_block" "files" {
  bucket                  = aws_s3_bucket.files.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_versioning" "files" {
  bucket = aws_s3_bucket.files.id
  versioning_configuration { status = "Enabled" }
}

# Secrets. The model key is created empty: add its value in the console so it never enters state.
resource "random_password" "session" {
  length  = 48
  special = false
}
resource "aws_secretsmanager_secret" "session" { name_prefix = "${var.name}-session-" }
resource "aws_secretsmanager_secret_version" "session" {
  secret_id     = aws_secretsmanager_secret.session.id
  secret_string = random_password.session.result
}
resource "aws_secretsmanager_secret" "model" { name_prefix = "${var.name}-model-key-" }

# Permissions
data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}
resource "aws_iam_role" "start" {
  name_prefix        = "${var.name}-start-"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}
resource "aws_iam_role_policy_attachment" "start" {
  role       = aws_iam_role.start.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}
resource "aws_iam_role_policy" "secrets" {
  role = aws_iam_role.start.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "secretsmanager:GetSecretValue",
    Resource = [aws_secretsmanager_secret.session.arn, aws_secretsmanager_secret.model.arn,
    aws_db_instance.main.master_user_secret[0].secret_arn]
  }] })
}
resource "aws_iam_role" "api" {
  name_prefix        = "${var.name}-api-"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}
resource "aws_iam_role_policy" "shell" {
  role = aws_iam_role.api.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Resource = "*",
    Action = ["ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel",
    "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"]
  }] })
}
resource "aws_iam_role_policy" "files" {
  role = aws_iam_role.api.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${aws_s3_bucket.files.arn}/*"
  }] })
}

# Load balancer: /api goes straight to the API, everything else to the web app.
resource "aws_lb" "main" {
  name_prefix                = "mil-"
  load_balancer_type         = "application"
  subnets                    = aws_subnet.public[*].id
  security_groups            = [aws_security_group.alb.id]
  drop_invalid_header_fields = true
}
resource "aws_lb_target_group" "app" {
  for_each    = { web = { port = 3100, path = "/login" }, api = { port = 8100, path = "/api/health" } }
  name_prefix = "${each.key}-"
  port        = each.value.port
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id
  health_check { path = each.value.path }
}
resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}
resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.main.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app["web"].arn
  }
}
resource "aws_lb_listener_rule" "api" {
  listener_arn = aws_lb_listener.https.arn
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app["api"].arn
  }
  condition {
    path_pattern { values = ["/api/*"] }
  }
}

# Containers
resource "aws_ecr_repository" "app" {
  for_each = toset(["web", "api"])
  name     = "${var.name}-${each.key}"
  image_scanning_configuration { scan_on_push = true }
}
resource "aws_cloudwatch_log_group" "app" {
  name              = "/ecs/${var.name}"
  retention_in_days = 30
}
resource "aws_ecs_cluster" "main" { name = var.name }

locals {
  env = {
    APP_ENV = "production", SEED_DEMO = "false", LLM_MODE = "live", BUYER_GSTIN = var.buyer_gstin
    DB_HOST = aws_db_instance.main.address, S3_BUCKET = aws_s3_bucket.files.id, AWS_REGION = var.region
    # Only the load balancer's address range may set X-Forwarded-For.
    FORWARDED_ALLOW_IPS = aws_vpc.main.cidr_block
    GEMINI_PAID         = tostring(var.model_provider == "gemini")
  }
  secrets = {
    APP_SECRET                                                                = aws_secretsmanager_secret.session.arn
    DB_PASSWORD                                                               = "${aws_db_instance.main.master_user_secret[0].secret_arn}:password::"
    (var.model_provider == "gemini" ? "GEMINI_API_KEY" : "ANTHROPIC_API_KEY") = aws_secretsmanager_secret.model.arn
  }
  services = {
    web    = { image = "web", cpu = 256, memory = 512, port = 3100, command = null, env = {}, secrets = {} }
    api    = { image = "api", cpu = 512, memory = 3072, port = 8100, command = null, env = merge(local.env, { RUN_WORKER = "false" }), secrets = local.secrets }
    worker = { image = "api", cpu = 512, memory = 3072, port = null, command = ["python", "-m", "app.worker"], env = local.env, secrets = local.secrets }
  }
}

resource "aws_ecs_task_definition" "app" {
  for_each                 = local.services
  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.start.arn
  task_role_arn            = each.key == "web" ? null : aws_iam_role.api.arn
  container_definitions = jsonencode([{
    name         = each.key
    image        = "${aws_ecr_repository.app[each.value.image].repository_url}:${var.image_tag}"
    essential    = true
    command      = each.value.command
    portMappings = each.value.port == null ? [] : [{ containerPort = each.value.port }]
    environment  = [for k, v in each.value.env : { name = k, value = v }]
    secrets      = [for k, v in each.value.secrets : { name = k, valueFrom = v }]
    logConfiguration = {
      logDriver = "awslogs"
      options   = { awslogs-group = aws_cloudwatch_log_group.app.name, awslogs-region = var.region, awslogs-stream-prefix = each.key }
    }
  }])
}
resource "aws_ecs_service" "app" {
  for_each        = local.services
  name            = each.key
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.app[each.key].arn
  desired_count   = var.running ? 1 : 0
  launch_type     = "FARGATE"
  # Needed once, to create the first users. The database cannot be reached from outside:
  # aws ecs execute-command --cluster milaan --task ID --container api --interactive --command "python -m app.users ..."
  enable_execute_command = each.key == "api"
  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = true
  }
  dynamic "load_balancer" {
    for_each = each.value.port == null ? [] : [1]
    content {
      target_group_arn = aws_lb_target_group.app[each.key].arn
      container_name   = each.key
      container_port   = each.value.port
    }
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  depends_on = [aws_lb_listener.https]
}

output "url" { value = "https://${aws_lb.main.dns_name}" }
output "repositories" { value = { for k, r in aws_ecr_repository.app : k => r.repository_url } }
