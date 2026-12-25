variable "name" {
  description = "资源名前缀"
  type        = string
  default     = "support-case-bot"
}

variable "support_role_name" {
  description = "只挂 AWSSupportAccess、给浏览器登录控制台用的角色名"
  type        = string
  default     = "support-case-bot"
}

variable "extra_trusted_principals" {
  description = "除 Lambda 外，还允许 AssumeRole 到 support 角色的 IAM 角色 ARN（例如本地跑 open_case.py 的角色）。生产可留空"
  type        = list(string)
  default     = []
}

variable "notify_emails" {
  description = "接收失败通知的邮箱。订阅后每个邮箱要点确认邮件里的链接才会生效"
  type        = list(string)
}

variable "browser_region" {
  description = "AgentCore Browser 所在区域。留空则用部署区域"
  type        = string
  default     = ""
}

variable "canary_schedule" {
  description = "每日演练时间（EventBridge 表达式，UTC）。默认每天 01:00 UTC，即北京时间 09:00"
  type        = string
  default     = "cron(0 1 * * ? *)"
}

variable "lambda_zip" {
  description = "build.sh 生成的 zip 包路径"
  type        = string
  default     = "../build/lambda.zip"
}

variable "lambda_memory_mb" {
  type    = number
  default = 1024
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "screenshot_retention_days" {
  description = "失败截图保留天数"
  type        = number
  default     = 30
}
