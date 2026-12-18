variable "environment" {
  type = string
  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "Use staging or prod."
  }
}

variable "connector" {
  type        = string
  description = "Name in connectors/registry.py"
}

variable "datasource" {
  type        = string
  description = "Glean datasource name, which is also the Connector metric dimension"
}

variable "image" {
  type        = string
  description = "Image URI pinned by digest"
  validation {
    condition     = strcontains(var.image, "@sha256:")
    error_message = "Pin the image by digest so that prod runs exactly what staging tested."
  }
}

variable "settings" {
  type        = map(string)
  default     = {}
  description = "Non-secret connector settings, passed as environment variables"
}

variable "glean_server_url" { type = string }
variable "vpc_id" { type = string }
variable "subnet_ids" {
  type        = list(string)
  description = "Public subnets: tasks get a public IP for outbound calls and accept no inbound"
}
variable "alarm_topic_arn" { type = string }

variable "enable_webhooks" {
  type    = bool
  default = false
}

variable "full_schedule" {
  type    = string
  default = "cron(0 8 * * ? *)" # 08:00 UTC, overnight in Denver
}

variable "incremental_schedule" {
  type    = string
  default = "rate(15 minutes)"
}

variable "success_rate_target" {
  type    = number
  default = 95
}
