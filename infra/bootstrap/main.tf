# Applied once, by hand, with admin credentials. Everything that grants permissions lives
# here, so the CI role (created below) can deploy the app but never widen its own access.
#
#   cd infra/bootstrap && terraform init && terraform apply

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.27" }
  }
}

provider "aws" { region = var.region }

variable "region" { default = "us-east-1" }
variable "github_repo" {
  description = "owner/name of the repository whose main branch may deploy"
  default     = "Alanjose23/pharmaguard"
}

data "aws_caller_identity" "me" {}

locals {
  account = data.aws_caller_identity.me.account_id
  bucket  = "pharmaguard-${local.account}"
}

# Terraform state (tfstate/) and the built database (data/pharmaguard.db) for CI image builds
resource "aws_s3_bucket" "main" { bucket = local.bucket }

resource "aws_s3_bucket_public_access_block" "main" {
  bucket                  = aws_s3_bucket.main.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "main" {
  bucket = aws_s3_bucket.main.id
  versioning_configuration { status = "Enabled" }
}

# --- roles ECS uses -----------------------------------------------------------

resource "aws_iam_role" "execution" {
  name = "pharmaguard-execution"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ecs-tasks.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# the task reads its API keys from this one secret, injected as environment variables at start
resource "aws_iam_role_policy" "execution_secret" {
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = "arn:aws:secretsmanager:${var.region}:${local.account}:secret:pharmaguard/app-*"
    }]
  })
}

resource "aws_iam_role" "infrastructure" {
  name = "pharmaguard-infrastructure"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ecs.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy_attachment" "infrastructure" {
  role       = aws_iam_role.infrastructure.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSInfrastructureRoleforExpressGatewayServices"
}

# --- GitHub Actions, through OIDC: no long-lived AWS keys in GitHub -----------
# If the account already has this provider, import it: terraform import
# aws_iam_openid_connect_provider.github arn:aws:iam::<account>:oidc-provider/token.actions.githubusercontent.com

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "deploy" {
  name = "github-pharmaguard-deploy"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:${var.github_repo}:ref:refs/heads/main"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "deploy" {
  role = aws_iam_role.deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "State", Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.main.arn },
      { Sid = "StateObjects", Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      Resource = "${aws_s3_bucket.main.arn}/tfstate/*" },
      { Sid = "Data", Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.main.arn}/data/*" },
      { Sid = "EcrLogin", Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
      { Sid = "Ecr", Effect = "Allow", Action = ["ecr:*"],
      Resource = "arn:aws:ecr:${var.region}:${local.account}:repository/pharmaguard" },
      { Sid = "Secret", Effect = "Allow", Action = ["secretsmanager:*"],
      Resource = "arn:aws:secretsmanager:${var.region}:${local.account}:secret:pharmaguard/app-*" },
      # CI manages the secret's container, never its value
      { Sid    = "NoSecretValues", Effect = "Deny",
        Action = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret"],
      Resource = "*" },
      { Sid = "LogsList", Effect = "Allow", Action = ["logs:DescribeLogGroups"], Resource = "*" },
      { Sid = "Logs", Effect = "Allow", Action = ["logs:*"],
      Resource = "arn:aws:logs:${var.region}:${local.account}:log-group:/ecs/pharmaguard*" },
      { Sid = "Ecs", Effect = "Allow", Action = ["ecs:*"], Resource = "*" },
      { Sid = "ReadRoles", Effect = "Allow", Action = ["iam:GetRole"],
      Resource = [aws_iam_role.execution.arn, aws_iam_role.infrastructure.arn] },
      { Sid      = "PassRoles", Effect = "Allow", Action = ["iam:PassRole"],
        Resource = [aws_iam_role.execution.arn, aws_iam_role.infrastructure.arn],
      Condition = { StringEquals = { "iam:PassedToService" = ["ecs.amazonaws.com", "ecs-tasks.amazonaws.com"] } } },
      { Sid = "EcsServiceLinkedRole", Effect = "Allow", Action = ["iam:CreateServiceLinkedRole"], Resource = "*",
      Condition = { StringEquals = { "iam:AWSServiceName" = "ecs.amazonaws.com" } } },
    ]
  })
}

output "bucket" { value = aws_s3_bucket.main.bucket }
output "deploy_role_arn" { value = aws_iam_role.deploy.arn }
