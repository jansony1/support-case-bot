terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = { source = "hashicorp/aws", version = ">= 6.0" }
  }
}

provider "aws" {}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  account_id     = data.aws_caller_identity.current.account_id
  region         = data.aws_region.current.region
  browser_region = var.browser_region != "" ? var.browser_region : local.region
}

# ---------- S3：Lambda 包 + 失败截图（私有） ----------

resource "aws_s3_bucket" "this" {
  bucket = "${var.name}-${local.account_id}-${local.region}"
}

resource "aws_s3_bucket_public_access_block" "this" {
  bucket                  = aws_s3_bucket.this.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "this" {
  bucket = aws_s3_bucket.this.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  bucket = aws_s3_bucket.this.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "this" {
  bucket = aws_s3_bucket.this.id
  rule {
    id     = "expire-failure-screenshots"
    status = "Enabled"
    filter { prefix = "failures/" }
    expiration { days = var.screenshot_retention_days }
  }
}

resource "aws_s3_bucket_policy" "tls_only" {
  bucket = aws_s3_bucket.this.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.this.arn, "${aws_s3_bucket.this.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  depends_on = [aws_s3_bucket_public_access_block.this]
}

resource "aws_s3_object" "lambda_zip" {
  bucket      = aws_s3_bucket.this.id
  key         = "artifacts/lambda.zip"
  source      = var.lambda_zip
  source_hash = filemd5(var.lambda_zip)
}

# ---------- DynamoDB：按 request_id 记录状态，防重复开单 ----------

resource "aws_dynamodb_table" "requests" {
  name         = "${var.name}-requests"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "request_id"
  attribute {
    name = "request_id"
    type = "S"
  }
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

# ---------- SNS：失败通知 ----------

resource "aws_sns_topic" "alerts" {
  name = "${var.name}-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  for_each  = toset(var.notify_emails)
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = each.value
}

# ---------- IAM：Lambda 执行角色 ----------

resource "aws_iam_role" "lambda" {
  name = "${var.name}-lambda"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "lambda" {
  role = aws_iam_role.lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.lambda.arn}:*" },
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"], Resource = aws_dynamodb_table.requests.arn },
      { Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.alerts.arn },
      { Effect = "Allow", Action = "s3:PutObject", Resource = "${aws_s3_bucket.this.arn}/failures/*" },
      { Effect = "Allow", Action = "sts:AssumeRole", Resource = aws_iam_role.support.arn },
      {
        Effect = "Allow"
        Action = [
          "bedrock-agentcore:StartBrowserSession",
          "bedrock-agentcore:StopBrowserSession",
          "bedrock-agentcore:GetBrowserSession",
          "bedrock-agentcore:ConnectBrowserAutomationStream",
        ]
        Resource = "arn:aws:bedrock-agentcore:${local.browser_region}:aws:browser/aws.browser.v1"
      },
    ]
  })
}

# ---------- IAM：浏览器登录控制台用的角色，只有 Support 权限 ----------

resource "aws_iam_role" "support" {
  name        = var.support_role_name
  description = "PoC: open Support Center cases via AgentCore Browser"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = concat([aws_iam_role.lambda.arn], var.extra_trusted_principals) }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { purpose = "support-case-bot-poc" }
}

resource "aws_iam_role_policy_attachment" "support" {
  role       = aws_iam_role.support.name
  policy_arn = "arn:aws:iam::aws:policy/AWSSupportAccess"
}

# ---------- Lambda ----------

resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "this" {
  function_name    = var.name
  role             = aws_iam_role.lambda.arn
  runtime          = "python3.12"
  architectures    = ["x86_64"]
  handler          = "handler.handler"
  s3_bucket        = aws_s3_object.lambda_zip.bucket
  s3_key           = aws_s3_object.lambda_zip.key
  source_code_hash = filebase64sha256(var.lambda_zip)
  memory_size      = var.lambda_memory_mb
  timeout          = 900 # 脚本自己在剩余时间少于 300 秒时不再开新的一次，保证不会提交到一半被杀
  environment {
    variables = {
      CASE_ROLE_ARN  = aws_iam_role.support.arn
      BROWSER_REGION = local.browser_region
      TABLE_NAME     = aws_dynamodb_table.requests.name
      TOPIC_ARN      = aws_sns_topic.alerts.arn
      BUCKET_NAME    = aws_s3_bucket.this.id
    }
  }
  depends_on = [aws_cloudwatch_log_group.lambda, aws_iam_role_policy.lambda]
}

# 异步调用：保留 Lambda 默认的 2 次重试；重试用完把原始事件转发到 SNS
resource "aws_lambda_function_event_invoke_config" "this" {
  function_name                = aws_lambda_function.this.function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 3600
  destination_config {
    on_failure { destination = aws_sns_topic.alerts.arn }
  }
}

# ---------- 每日演练 ----------

resource "aws_cloudwatch_event_rule" "canary" {
  name                = "${var.name}-canary"
  schedule_expression = var.canary_schedule
}

resource "aws_cloudwatch_event_target" "canary" {
  rule  = aws_cloudwatch_event_rule.canary.name
  arn   = aws_lambda_function.this.arn
  input = jsonencode({ mode = "canary" })
}

resource "aws_lambda_permission" "canary" {
  statement_id  = "AllowCanarySchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.this.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.canary.arn
}
