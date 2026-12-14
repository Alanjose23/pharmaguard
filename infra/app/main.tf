# Applied by GitHub Actions (.github/workflows/deploy.yml) on every push to main.
#
#   terraform init -backend-config="bucket=pharmaguard-<account>"
#   terraform apply -var image_tag=<git sha>

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.27" }
  }
  backend "s3" {
    key          = "tfstate/app.tfstate"
    region       = "us-east-1"
    use_lockfile = true
  }
}

provider "aws" { region = var.region }

variable "region" { default = "us-east-1" }
variable "image_tag" {
  description = "ECR image tag to run; empty creates everything but the service (first apply, before any image exists)"
  default     = ""
}
variable "daily_budget_usd" {
  description = "live model spend per UTC day before /api/ask answers only cached questions"
  default     = "2.00"
}
variable "otlp_endpoint" {
  description = "OpenTelemetry traces endpoint, e.g. https://us.cloud.langfuse.com/api/public/otel; empty turns tracing off"
  default     = ""
}

data "aws_iam_role" "execution" { name = "pharmaguard-execution" }
data "aws_iam_role" "infrastructure" { name = "pharmaguard-infrastructure" }

resource "aws_ecr_repository" "app" {
  name                 = "pharmaguard"
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({ rules = [{
    rulePriority = 1, description = "keep the last 10 images"
    selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
    action       = { type = "expire" }
  }] })
}

# One secret, JSON keys ANTHROPIC_API_KEY and OTEL_EXPORTER_OTLP_HEADERS. Terraform makes the
# container only; the values are set with the AWS CLI so they never enter Terraform state.
resource "aws_secretsmanager_secret" "app" {
  name                    = "pharmaguard/app"
  recovery_window_in_days = 7
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/ecs/pharmaguard"
  retention_in_days = 14
}

resource "aws_ecs_express_gateway_service" "app" {
  count                   = var.image_tag == "" ? 0 : 1
  service_name            = "pharmaguard"
  execution_role_arn      = data.aws_iam_role.execution.arn
  infrastructure_role_arn = data.aws_iam_role.infrastructure.arn
  cpu                     = "512"
  memory                  = "1024"
  health_check_path       = "/health"
  # exactly one task: the rate limiter, answer cache and daily budget live in its memory
  scaling_target = [{
    min_task_count            = 1
    max_task_count            = 1
    auto_scaling_metric       = "AVERAGE_CPU"
    auto_scaling_target_value = 60
  }]

  primary_container {
    image          = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
    container_port = 8000
    aws_logs_configuration = [{
      log_group         = aws_cloudwatch_log_group.app.name
      log_stream_prefix = "app"
    }]

    environment {
      name  = "TRUST_PROXY"
      value = "1"
    }
    environment {
      name  = "DAILY_BUDGET_USD"
      value = var.daily_budget_usd
    }
    dynamic "environment" {
      for_each = var.otlp_endpoint == "" ? [] : [var.otlp_endpoint]
      content {
        name  = "OTEL_EXPORTER_OTLP_ENDPOINT"
        value = environment.value
      }
    }
    secret {
      name       = "ANTHROPIC_API_KEY"
      value_from = "${aws_secretsmanager_secret.app.arn}:ANTHROPIC_API_KEY::"
    }
    dynamic "secret" {
      for_each = var.otlp_endpoint == "" ? [] : [1]
      content {
        name       = "OTEL_EXPORTER_OTLP_HEADERS"
        value_from = "${aws_secretsmanager_secret.app.arn}:OTEL_EXPORTER_OTLP_HEADERS::"
      }
    }
  }
}

output "ecr_repository_url" { value = aws_ecr_repository.app.repository_url }
output "secret_arn" { value = aws_secretsmanager_secret.app.arn }
output "url" { value = one(aws_ecs_express_gateway_service.app[*].ingress_paths[0].endpoint) }
