# Run once per AWS account by an administrator: image registry and keyless GitHub deploy roles.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

variable "region" {
  type    = string
  default = "us-west-2"
}

variable "github_repository" {
  type        = string
  description = "owner/name of the repository allowed to deploy"
}

variable "state_bucket" {
  type        = string
  description = "Existing, versioned S3 bucket that holds Terraform state"
}

provider "aws" {
  region = var.region
}

data "aws_caller_identity" "current" {}

resource "aws_ecr_repository" "connectors" {
  name                 = "glean-connectors"
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration { scan_on_push = true }
}

# Lambda pulls the image as a service, so it needs access granted on the repository itself.
resource "aws_ecr_repository_policy" "lambda" {
  repository = aws_ecr_repository.connectors.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

# One role per GitHub environment, so prod credentials need the prod environment's approval.
resource "aws_iam_role" "deploy" {
  for_each = toset(["staging", "prod"])
  name     = "glean-connector-deploy-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:${var.github_repository}:environment:${each.key}"
        }
      }
    }]
  })
}

# Terraform creates many kinds of resource. PowerUserAccess excludes IAM, which is then limited to
# this project's roles. Being able to write role policies is still powerful: in a shared account,
# add a permissions boundary.
resource "aws_iam_role_policy_attachment" "deploy" {
  for_each   = aws_iam_role.deploy
  role       = each.value.name
  policy_arn = "arn:aws:iam::aws:policy/PowerUserAccess"
}

resource "aws_iam_role_policy" "deploy_iam" {
  for_each = aws_iam_role.deploy
  role     = each.value.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = [
        "iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:PassRole", "iam:TagRole",
        "iam:PutRolePolicy", "iam:GetRolePolicy", "iam:DeleteRolePolicy", "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole", "iam:UpdateAssumeRolePolicy",
      ]
      Resource = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/gc-${each.key}-*"
    }]
  })
}

output "ecr_repository_url" { value = aws_ecr_repository.connectors.repository_url }
output "deploy_role_arns" { value = { for k, r in aws_iam_role.deploy : k => r.arn } }
output "state_bucket" { value = var.state_bucket }
