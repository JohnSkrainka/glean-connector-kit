output "cluster" { value = aws_ecs_cluster.this.name }
output "task_family" { value = aws_ecs_task_definition.sync.family }
output "security_group_id" { value = aws_security_group.sync.id }
output "source_secret_id" { value = aws_secretsmanager_secret.connector.name }
output "glean_secret_id" { value = aws_secretsmanager_secret.glean.name }
output "webhook_url" { value = one([for u in aws_lambda_function_url.receive : u.function_url]) }
