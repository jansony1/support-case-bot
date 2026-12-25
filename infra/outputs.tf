output "function_name" { value = aws_lambda_function.this.function_name }
output "table_name" { value = aws_dynamodb_table.requests.name }
output "topic_arn" { value = aws_sns_topic.alerts.arn }
output "bucket" { value = aws_s3_bucket.this.id }
output "support_role_arn" { value = aws_iam_role.support.arn }
