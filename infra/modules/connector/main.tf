terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

data "aws_region" "current" {}

locals {
  name = "gc-${var.environment}-${var.connector}"
  env = merge(var.settings, {
    ENVIRONMENT         = var.environment
    CONNECTOR           = var.connector
    STATE_TABLE         = aws_dynamodb_table.state.name
    CONNECTOR_SECRET_ID = aws_secretsmanager_secret.connector.arn
    GLEAN_SECRET_ID     = aws_secretsmanager_secret.glean.arn
    GLEAN_SERVER_URL    = var.glean_server_url
  })
  # What any process running a sync needs, and nothing else.
  sync_permissions = [
    {
      Effect   = "Allow"
      Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"]
      Resource = aws_dynamodb_table.state.arn
    },
    {
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"]
      Resource = aws_secretsmanager_secret.connector.arn # written when tokens are refreshed
    },
    {
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = aws_secretsmanager_secret.glean.arn
    },
  ]
}

resource "aws_dynamodb_table" "state" {
  name         = "${local.name}-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  attribute {
    name = "pk"
    type = "S"
  }
  point_in_time_recovery { enabled = true }
}

# Terraform creates the secrets but never their values, so credentials stay out of state files.
resource "aws_secretsmanager_secret" "connector" {
  name = "${local.name}/source"
}

resource "aws_secretsmanager_secret" "glean" {
  name = "${local.name}/glean"
}

resource "aws_cloudwatch_log_group" "sync" {
  name              = "/${local.name}/sync"
  retention_in_days = 30
}

# --- scheduled syncs on Fargate (a full crawl can outlast Lambda's 15 minutes) ---------------

resource "aws_ecs_cluster" "this" {
  name = local.name
}

resource "aws_security_group" "sync" {
  name        = "${local.name}-sync"
  description = "Outbound HTTPS only"
  vpc_id      = var.vpc_id
  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_iam_role" "execution" {
  name               = "${local.name}-execution"
  assume_role_policy = jsonencode(local.assume["ecs-tasks"])
}

resource "aws_iam_role_policy" "execution" {
  role = aws_iam_role.execution.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
        Resource = "arn:aws:ecr:*:*:repository/glean-connectors"
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.sync.arn}:*"
      },
    ]
  })
}

resource "aws_iam_role" "task" {
  name               = "${local.name}-task"
  assume_role_policy = jsonencode(local.assume["ecs-tasks"])
}

resource "aws_iam_role_policy" "task" {
  role   = aws_iam_role.task.name
  policy = jsonencode({ Version = "2012-10-17", Statement = local.sync_permissions })
}

resource "aws_ecs_task_definition" "sync" {
  family                   = local.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  container_definitions = jsonencode([{
    name        = "sync"
    image       = var.image
    essential   = true
    command     = ["sync", var.connector, "--mode", "incremental"]
    environment = [for k, v in local.env : { name = k, value = v }]
    stopTimeout = 60 # time to release the run lock
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.sync.name
        awslogs-region        = data.aws_region.current.region
        awslogs-stream-prefix = "sync"
      }
    }
  }])
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.name}-scheduler"
  assume_role_policy = jsonencode(local.assume["scheduler"])
}

resource "aws_iam_role_policy" "scheduler" {
  role = aws_iam_role.scheduler.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ecs:RunTask"
        Resource = "${aws_ecs_task_definition.sync.arn_without_revision}:*"
      },
      {
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = [aws_iam_role.execution.arn, aws_iam_role.task.arn]
      },
    ]
  })
}

resource "aws_scheduler_schedule" "sync" {
  for_each = {
    full        = var.full_schedule
    incremental = var.incremental_schedule
  }
  name                = "${local.name}-${each.key}"
  schedule_expression = each.value
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_ecs_cluster.this.arn
    role_arn = aws_iam_role.scheduler.arn
    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.sync.arn
      launch_type         = "FARGATE"
      network_configuration {
        subnets          = var.subnet_ids
        security_groups  = [aws_security_group.sync.id]
        assign_public_ip = true
      }
    }
    input = jsonencode({
      containerOverrides = [{
        name    = "sync"
        command = ["sync", var.connector, "--mode", each.key]
      }]
    })
  }
}

locals {
  assume = {
    for service in ["ecs-tasks", "scheduler", "lambda"] : service => {
      Version = "2012-10-17"
      Statement = [{
        Effect    = "Allow"
        Action    = "sts:AssumeRole"
        Principal = { Service = "${service}.amazonaws.com" }
      }]
    }
  }
}
