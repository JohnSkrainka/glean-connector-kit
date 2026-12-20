# Source -> receive (verify, enqueue) -> SQS -> process (re-read record, index or delete)

locals {
  webhooks = toset(var.enable_webhooks ? ["this"] : [])
  # Timeouts in seconds. HubSpot itself gives up on `receive` after 5.
  lambdas   = { for name, timeout in { receive = 5, process = 300 } : name => timeout if var.enable_webhooks }
  queue_arn = one([for q in aws_sqs_queue.webhooks : q.arn])

  lambda_statements = {
    receive = [
      { Effect = "Allow", Action = "sqs:SendMessage", Resource = local.queue_arn },
      { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = aws_secretsmanager_secret.connector.arn },
    ]
    process = concat(local.sync_permissions, [{
      Effect   = "Allow"
      Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
      Resource = local.queue_arn
    }])
  }
}

resource "aws_sqs_queue" "dead_letters" {
  for_each                  = local.webhooks
  name                      = "${local.name}-webhooks-dead"
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "webhooks" {
  for_each                   = local.webhooks
  name                       = "${local.name}-webhooks"
  visibility_timeout_seconds = 1800 # AWS advises 6 times the consumer's timeout
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dead_letters[each.key].arn
    maxReceiveCount     = 5
  })
}

resource "aws_cloudwatch_log_group" "webhooks" {
  for_each          = local.lambdas
  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = 30
}

resource "aws_iam_role" "webhooks" {
  for_each           = local.lambdas
  name               = "${local.name}-${each.key}"
  assume_role_policy = jsonencode(local.assume["lambda"])
}

resource "aws_iam_role_policy" "webhooks" {
  for_each = local.lambdas
  role     = aws_iam_role.webhooks[each.key].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(local.lambda_statements[each.key], [{
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.webhooks[each.key].arn}:*"
    }])
  })
}

resource "aws_lambda_function" "webhooks" {
  for_each      = local.lambdas
  function_name = "${local.name}-${each.key}"
  role          = aws_iam_role.webhooks[each.key].arn
  package_type  = "Image"
  image_uri     = var.image
  timeout       = each.value
  memory_size   = 512
  image_config {
    entry_point = ["python", "-m", "awslambdaric"]
    command     = ["connector_app.webhook_lambdas.${each.key}"]
  }
  environment {
    variables = merge(local.env, { WEBHOOK_QUEUE_URL = aws_sqs_queue.webhooks["this"].url })
  }
  depends_on = [aws_cloudwatch_log_group.webhooks, aws_iam_role_policy.webhooks]
}

resource "aws_lambda_event_source_mapping" "process" {
  for_each                           = local.webhooks
  event_source_arn                   = aws_sqs_queue.webhooks["this"].arn
  function_name                      = aws_lambda_function.webhooks["process"].arn
  batch_size                         = 10
  maximum_batching_window_in_seconds = 5
  scaling_config { maximum_concurrency = 2 } # keeps bursts under the source's rate limits
}

# Public by necessity: sources cannot sign AWS requests. The handler checks the source's signature.
resource "aws_lambda_function_url" "receive" {
  for_each           = local.webhooks
  function_name      = aws_lambda_function.webhooks["receive"].function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "receive_url" {
  for_each               = local.webhooks
  statement_id           = "PublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.webhooks["receive"].function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "receive_invoke" {
  for_each                 = local.webhooks
  statement_id             = "PublicInvokeViaUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.webhooks["receive"].function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_cloudwatch_metric_alarm" "dead_letters" {
  for_each            = local.webhooks
  alarm_name          = "${local.name}-webhook-dead-letters"
  alarm_description   = "Webhook events failed 5 times. See docs/delivery/runbook.md."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dead_letters["this"].name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alarm_topic_arn]
}
