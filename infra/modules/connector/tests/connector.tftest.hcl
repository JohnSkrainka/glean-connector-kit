# Plans against a mocked provider, so this needs no AWS account: `terraform test`.

mock_provider "aws" {}

variables {
  environment      = "staging"
  connector        = "hubspot"
  datasource       = "hubspotcrm"
  image            = "123456789012.dkr.ecr.us-west-2.amazonaws.com/glean-connectors@sha256:abc"
  glean_server_url = "https://example-be.glean.com"
  vpc_id           = "vpc-1"
  subnet_ids       = ["subnet-1"]
  alarm_topic_arn  = "arn:aws:sns:us-west-2:123456789012:alerts"
  enable_webhooks  = true
}

run "with_webhooks" {
  command = plan
  assert {
    condition     = length(aws_lambda_function.webhooks) == 2
    error_message = "Expected the receive and process functions."
  }
  assert {
    condition     = local.env["CONNECTOR"] == "hubspot"
    error_message = "The webhook functions read CONNECTOR to know which source they serve."
  }
  assert {
    condition     = alltrue([for rule in aws_security_group.sync.egress : rule.to_port == 443])
    error_message = "Sync tasks should only make HTTPS calls."
  }
  assert {
    condition     = aws_cloudwatch_metric_alarm.heartbeat.treat_missing_data == "breaching"
    error_message = "Silence must raise the heartbeat alarm."
  }
}

run "without_webhooks" {
  command = plan
  variables { enable_webhooks = false }
  assert {
    condition     = length(aws_lambda_function_url.receive) == 0
    error_message = "No public endpoint should exist when webhooks are off."
  }
}

run "rejects_unpinned_image" {
  command = plan
  variables { image = "glean-connectors:latest" }
  expect_failures = [var.image]
}
