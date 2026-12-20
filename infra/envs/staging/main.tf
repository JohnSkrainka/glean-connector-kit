terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
  # Supply the bucket with: terraform init -backend-config="bucket=..."
  backend "s3" {
    key          = "glean-connectors/staging.tfstate"
    region       = "us-west-2"
    use_lockfile = true
  }
}

provider "aws" {
  region = "us-west-2"
  default_tags { tags = { Project = "glean-connectors", Environment = "staging" } }
}

variable "image" { type = string }
variable "glean_server_url" { type = string }
variable "hubspot_portal_id" { type = string }
variable "hubspot_admin_emails" {
  type    = string
  default = ""
}
variable "zendesk_subdomain" {
  type        = string
  default     = ""
  description = "Empty leaves the Zendesk connector out."
}
variable "github_repos" {
  type        = string
  default     = ""
  description = "Comma separated owner/name list. Empty leaves the GitHub connector out."
}
variable "github_emails" {
  type        = string
  default     = "{}"
  description = "JSON object of GitHub login to work email"
}
variable "vpc_id" { type = string }
variable "subnet_ids" { type = list(string) }
variable "alarm_email" { type = string }

resource "aws_sns_topic" "alarms" { name = "gc-staging-alarms" }

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

module "hubspot" {
  source           = "../../modules/connector"
  environment      = "staging"
  connector        = "hubspot"
  datasource       = "hubspotcrm"
  image            = var.image
  glean_server_url = var.glean_server_url
  vpc_id           = var.vpc_id
  subnet_ids       = var.subnet_ids
  alarm_topic_arn  = aws_sns_topic.alarms.arn
  enable_webhooks  = true
  settings = {
    HUBSPOT_PORTAL_ID    = var.hubspot_portal_id
    HUBSPOT_ADMIN_EMAILS = var.hubspot_admin_emails
  }
}

module "zendesk" {
  count            = var.zendesk_subdomain == "" ? 0 : 1
  source           = "../../modules/connector"
  environment      = "staging"
  connector        = "zendesk"
  datasource       = "zendesktickets"
  image            = var.image
  glean_server_url = var.glean_server_url
  vpc_id           = var.vpc_id
  subnet_ids       = var.subnet_ids
  alarm_topic_arn  = aws_sns_topic.alarms.arn
  enable_webhooks  = true
  settings         = { ZENDESK_SUBDOMAIN = var.zendesk_subdomain }
}

module "github" {
  count            = var.github_repos == "" ? 0 : 1
  source           = "../../modules/connector"
  environment      = "staging"
  connector        = "github"
  datasource       = "githubissues"
  image            = var.image
  glean_server_url = var.glean_server_url
  vpc_id           = var.vpc_id
  subnet_ids       = var.subnet_ids
  alarm_topic_arn  = aws_sns_topic.alarms.arn
  settings = {
    GITHUB_REPOS  = var.github_repos
    GITHUB_EMAILS = var.github_emails
  }
}

output "hubspot" { value = module.hubspot }
output "zendesk" { value = module.zendesk }
