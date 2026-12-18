# Success rate covers scheduled syncs only. Counting webhooks, which are far more frequent, would
# hide failing crawls.

locals {
  namespace  = "GleanConnectors"
  dimensions = { Environment = var.environment, Connector = var.datasource }
  sync_modes = ["full", "incremental"]
  ok         = "FILL(full_sum, 0) + FILL(incremental_sum, 0)"
  runs       = "FILL(full_runs, 0) + FILL(incremental_runs, 0)"

  mode_metrics = merge([
    for mode in local.sync_modes : {
      "${mode}_sum"  = { mode = mode, stat = "Sum" }
      "${mode}_runs" = { mode = mode, stat = "SampleCount" }
    }
  ]...)
}

resource "aws_cloudwatch_metric_alarm" "success_rate" {
  alarm_name          = "${local.name}-success-rate"
  alarm_description   = "Under ${var.success_rate_target}% of scheduled syncs succeeded over 24 hours."
  comparison_operator = "LessThanThreshold"
  threshold           = var.success_rate_target
  evaluation_periods  = 1
  treat_missing_data  = "ignore" # the heartbeat alarm covers silence
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]

  metric_query {
    id          = "rate"
    expression  = "100 * (${local.ok}) / (${local.runs})"
    label       = "Sync success rate (%)"
    return_data = true
  }
  dynamic "metric_query" {
    for_each = local.mode_metrics
    content {
      id = metric_query.key
      metric {
        namespace   = local.namespace
        metric_name = "SyncSuccess"
        dimensions  = merge(local.dimensions, { Mode = metric_query.value.mode })
        stat        = metric_query.value.stat
        period      = 86400
      }
    }
  }
}

# Catches what a failure metric cannot: tasks that never start or are killed before reporting.
resource "aws_cloudwatch_metric_alarm" "heartbeat" {
  alarm_name          = "${local.name}-heartbeat"
  alarm_description   = "No scheduled sync has succeeded for 3 hours."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 3
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]

  metric_query {
    id          = "successes"
    expression  = local.ok
    label       = "Successful syncs"
    return_data = true
  }
  dynamic "metric_query" {
    for_each = { for k, v in local.mode_metrics : k => v if v.stat == "Sum" }
    content {
      id = metric_query.key
      metric {
        namespace   = local.namespace
        metric_name = "SyncSuccess"
        dimensions  = merge(local.dimensions, { Mode = metric_query.value.mode })
        stat        = "Sum"
        period      = 3600
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "guard" {
  alarm_name          = "${local.name}-deletion-guard"
  alarm_description   = "A crawl looked incomplete and was not uploaded. A person needs to check."
  namespace           = local.namespace
  metric_name         = "GuardTripped"
  dimensions          = local.dimensions
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alarm_topic_arn]
}

resource "aws_cloudwatch_dashboard" "this" {
  dashboard_name = local.name
  dashboard_body = jsonencode({
    widgets = [
      {
        type = "metric", x = 0, y = 0, width = 12, height = 6
        properties = {
          title  = "Sync success rate (target ${var.success_rate_target}%)"
          region = data.aws_region.current.region
          view   = "timeSeries"
          yAxis  = { left = { min = 0, max = 100 } }
          annotations = {
            horizontal = [{ label = "Target", value = var.success_rate_target }]
          }
          metrics = concat(
            [[{ expression = "100 * (${local.ok}) / (${local.runs})", label = "Success rate (%)" }]],
            [for id, m in local.mode_metrics : [
              local.namespace, "SyncSuccess", "Environment", var.environment,
              "Connector", var.datasource, "Mode", m.mode,
              { id = id, stat = m.stat, period = 86400, visible = false }
            ]],
          )
        }
      },
      {
        type = "metric", x = 12, y = 0, width = 12, height = 6
        properties = {
          title  = "Documents indexed and deleted"
          region = data.aws_region.current.region
          view   = "timeSeries"
          stat   = "Sum"
          period = 3600
          metrics = [for metric in ["DocumentsIndexed", "DocumentsDeleted"] :
            [local.namespace, metric, "Environment", var.environment, "Connector", var.datasource]
          ]
        }
      },
      {
        type = "metric", x = 0, y = 6, width = 12, height = 6
        properties = {
          title  = "Sync duration (longest, seconds)"
          region = data.aws_region.current.region
          view   = "timeSeries"
          stat   = "Maximum"
          period = 3600
          metrics = [for mode in local.sync_modes :
            [local.namespace, "SyncDuration", "Environment", var.environment,
            "Connector", var.datasource, "Mode", mode]
          ]
        }
      },
    ]
  })
}
