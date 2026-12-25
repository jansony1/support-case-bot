# support-case-bot

AWS Basic 支持计划调不了 Support API。这个项目用 Amazon Bedrock AgentCore Browser 和 Playwright 操作 Support Center 页面，自动开一个 **Account and billing → Account → Security** 工单（用于联系 AWS CIRT），也能关单和查单。界面一变就不提交。

## 两种用法

| | 用法一：只用 AgentCore Browser | 用法二：完整部署 |
|---|---|---|
| 你拿走的东西 | `support_page.py`（加上可选的 `examples/browser_only.py`） | 整个仓库，用 Terraform 部署 |
| 跑在哪 | 你自己的 Lambda / ECS / EC2 | 本仓库的 Lambda |
| 去重、重试、失败通知 | 调用方自己做 | 已经做好（DynamoDB、两层重试、SNS 邮件、每日演练） |
| 适合 | 已经有告警或工单系统，只缺"开 case"这一个动作 | 想直接拿来用 |

## 用法一：只用 AgentCore Browser

### 数据流

```mermaid
sequenceDiagram
    autonumber
    participant C as 调用方代码<br/>(你的 Lambda / ECS / EC2)
    participant STS as AWS STS
    participant FED as signin.aws.amazon.com<br/>联合登录接口
    participant AC as AgentCore Browser<br/>(aws.browser.v1)
    participant SC as Support Center 页面

    C->>STS: AssumeRole(support-case-bot)
    STS-->>C: 临时凭证（只有 AWSSupportAccess 权限）
    C->>FED: getSigninToken(临时凭证)
    FED-->>C: SigninToken → 拼出控制台免密登录链接
    C->>AC: StartBrowserSession(超时 600 秒)
    AC-->>C: sessionId
    C->>AC: 用 SigV4 签名的 WebSocket 连接 CDP
    C->>AC: page.goto(登录链接)
    AC->>SC: 以 support-case-bot 角色身份进入控制台
    Note over C,SC: 开单 / 关单 / 查单的页面步骤见第 2 节
    SC-->>AC: 页面上的确认文字（case ID / Resolved / 列表行）
    AC-->>C: Playwright 读回结果
    C->>AC: StopBrowserSession
```

- 浏览器里不输密码，也不走 MFA：第 3、4 步用临时凭证换来一次性的登录链接。
- 调用方和浏览器之间只有一条用 SigV4 签名的 WebSocket（第 7 步）。调用方不需要公网入口，本机也不用装 Chromium。

### 开单、关单、查单在页面上做了什么

| 操作 | 页面步骤 |
|---|---|
| 开单 | AI 描述框填描述 → Send → 等 **Create a case**（不超过 180 秒）→ 填 Subject，选 Account and billing / Account / Security / General question / Web → **回读校验** → Submit → 从 "You submitted support request N" 里取 case ID |
| 关单 | 打开 `#/case/?displayId=<case ID>` → **Resolve case** → 等 "Support request resolved" |
| 查单 | 打开 Support Cases 列表 → 在过滤框里搜 case ID 或者标题片段 → 读出这一行（含 Status） |

每一步怎么定位元素、等多久、失败时抛什么异常，见 [docs/BROWSER_ONLY.md](docs/BROWSER_ONLY.md) 第 2 节。

### 最小代码

```python
import support_page as sp

ROLE = "arn:aws:iam::<账号>:role/support-case-bot"   # 只挂 AWSSupportAccess
REGION = "us-west-2"

with sp.console_page(ROLE, REGION, sp.SUPPORT_HOME) as page:          # 开单
    subject = "Security incident: <简述> [req:<你的唯一ID>]"
    form = sp.fill_form(page, subject, "<问题描述>")
    sp.verify_form(page, form, subject)       # 不通过会抛 UiChanged：不要提交，转人工
    case_id = sp.submit(page, form)           # 没看到确认会抛 SubmitUncertain：先查单再决定

with sp.console_page(ROLE, REGION, f"https://support.console.aws.amazon.com/support/home#/case/?displayId={case_id}") as page:
    sp.resolve_case(page)                     # 关单

with sp.console_page(ROLE, REGION, sp.CASE_HISTORY) as page:
    print(sp.find_case_row(page, case_id, polls=1))   # 查单 → {"status": "Resolved", ...}
```

依赖：`pip install boto3 bedrock-agentcore playwright`，不需要执行 `playwright install`。在 Lambda 里跑时还要带上 `libatomic.so.1`，`build.sh` 会自动处理。

### 调用方要自己处理的事

- **去重**：页面上不做去重，调用一次就开一单。在 Subject 里放唯一标记，自己记录这个标记有没有开过单。
- **`UiChanged`**：不要重试，转人工。
- **`SubmitUncertain`**：先用 `find_case_row` 按标记查，确认没开出来才重试。
- **日志**：不要打印登录链接，里面带 SigninToken。

调用方需要的 IAM 权限、成本和验证情况，见 [docs/BROWSER_ONLY.md](docs/BROWSER_ONLY.md) 第 5 到 7 节。

## 用法二：完整部署（Lambda + DynamoDB + SNS）

### Architecture

主链路：`调用方（异步 Invoke）→ Lambda → STS AssumeRole → 控制台联合登录 → AgentCore Browser (Playwright over CDP) → Support Center 页面`

```mermaid
flowchart LR
    CALLER["调用方<br/>（告警系统 / 人工）"] -->|"异步 Invoke<br/>request_id + subject + body"| LB["Lambda<br/>support-case-bot"]
    SCHED["EventBridge 定时规则<br/>每天一次"] -->|"mode=canary"| LB

    LB <-->|"按 request_id 记录状态<br/>防重复开单"| DDB[("DynamoDB")]
    LB -->|"① AssumeRole"| ROLE["IAM 角色 support-case-bot<br/>只挂 AWSSupportAccess"]
    LB -->|"② getSigninToken"| FED["signin.aws.amazon.com<br/>联合登录接口"]
    LB -->|"③ CDP WebSocket (SigV4)"| BR["AgentCore Browser<br/>aws.browser.v1"]
    BR -->|"④ 填表 / 回读校验 / 提交"| SC["Support Center 页面"]
    SC -->|"⑤ 工单进入队列"| SUP["AWS Support → CIRT"]

    LB -->|"失败截图"| S3[("S3（私有）")]
    LB -->|"转人工邮件"| SNS["SNS → 邮箱"]
    LB -.->|"Lambda 自身崩溃，重试用完<br/>on-failure 转发原始事件"| SNS
```

### 一次开单请求的处理流程

```mermaid
flowchart TD
    A["收到请求 request_id"] --> B{"DynamoDB 状态"}
    B -->|"SUBMITTED / MANUAL"| Z["直接返回，不打开浏览器"]
    B -->|"别的调用持有租约"| R["抛异常，交给 Lambda 重试"]
    B -->|"SUBMITTING（上次点了提交后挂了）"| L{"在 Support Cases 列表<br/>按 [req:id] 查到了？"}
    L -->|"是"| OK["记 SUBMITTED，返回 case ID"]
    L -->|"否"| T
    B -->|"新请求 / IN_PROGRESS"| T["第 N 次尝试（最多 3 次）"]
    T --> F["AI 描述框 → Create a case → 填表"]
    F --> V{"回读校验<br/>字段值、字段清单"}
    V -->|"不符"| M["界面变了：不提交、不重试<br/>截图 + 邮件转人工，记 MANUAL"]
    V -->|"通过"| D{"dry_run？"}
    D -->|"是"| DR["记 DRY_RUN_OK，不提交"]
    D -->|"否"| S["记 SUBMITTING → 点 Submit"]
    S --> C{"60 秒内看到<br/>You submitted support request N？"}
    C -->|"是"| OK
    C -->|"否"| L2{"列表里查到了？"}
    L2 -->|"是"| OK
    L2 -->|"否"| T
    F -->|"超时 / 找不到元素"| N{"还有次数和时间？"}
    N -->|"是，等 30 / 60 秒"| T
    N -->|"否"| M2["截图 + 邮件转人工，记 MANUAL"]
```

### Prerequisites

- Terraform 1.5+，AWS provider 6.x
- Python 3.11+（只用于打包），`curl`、`zip`
- 部署区域开通了 Bedrock AgentCore Browser（实测 `us-west-2`，用系统自带浏览器 `aws.browser.v1`，不用自己创建）
- 部署用的凭证能创建 IAM、Lambda、S3、DynamoDB、SNS、EventBridge 资源

### Deploy

```bash
# 1. 打 Lambda zip 包（依赖 + Lambda 运行环境缺的 libatomic，自动从 Amazon Linux 2023 仓库下载并核对 sha256）
./build.sh

# 2. 填配置：收件邮箱必填
cp infra/terraform.tfvars.example infra/terraform.tfvars && vi infra/terraform.tfvars

# 3. 部署（账号和区域从当前凭证自动获取）
cd infra && terraform init && AWS_REGION=us-west-2 terraform apply

# 4. 去邮箱点 SNS 的订阅确认链接，不点就收不到失败通知
```

### Verify it worked

不提交的验收（走完全部流程，最后不点 Submit）：

```bash
aws lambda invoke --region us-west-2 --cli-read-timeout 900 --function-name support-case-bot \
  --payload '{"request_id":"accept-1","subject":"[TEST] security alert","body":"[TEST - please ignore] dry run","dry_run":true}' out.json && cat out.json
# → {"request_id": "accept-1", "status": "DRY_RUN_OK"}   约 40 秒
```

正式调用（**会开出真工单**，必须异步调用，Lambda 的重试和失败转发只对异步调用生效）：

```bash
aws lambda invoke --region us-west-2 --invocation-type Event --function-name support-case-bot \
  --payload '{"request_id":"<唯一ID>","subject":"<标题>","body":"<问题描述>"}' /dev/null
# → 202。结果看 DynamoDB 表 support-case-bot-requests 里这条 request_id 的 status / case_id
```

关闭一个 case：`--payload '{"mode":"close","case_id":"<case ID>"}'`

查一个 case 的状态（只读，Basic 计划调不了 DescribeCases API，所以从列表页读）：`--payload '{"mode":"status","case_id":"<case ID>"}'`
→ `{"case_id": "...", "subject": "...", "status": "Resolved", ...}`

### Teardown

```bash
cd infra && AWS_REGION=us-west-2 terraform destroy
```

S3 桶里有失败截图时，先清空：`aws s3 rm s3://<bucket 输出值> --recursive`。Support Center 里的 AI 对话记录和已关闭的工单删不掉，会一直留着。

## 成本

| 项目 | 单价（来源） | 实测用量 | 金额 |
|---|---|---|---|
| AgentCore Browser | vCPU $0.0895/小时，内存 $0.00945/GB 小时，按秒计费（官方价格页，2026-12-25 读取） | 一次演练（约 40 秒）：0.00697 vCPU 小时 + 0.0405 GB 小时（CloudWatch `AWS/Bedrock-AgentCore`，单独一次运行的那两分钟） | 约 $0.0010/次 |
| Lambda | $0.0000166667/GB 秒（官方价格页，页面上只列了 us-east-1） | 1024 MB × 约 39 秒（实测峰值内存 312 MB） | 约 $0.00065/次 |
| DynamoDB、SNS 邮件、S3、CloudWatch Logs | 按量付费 | 每天一次演练的量级 | 每月不到 $0.01（估算，未单独测量） |

- **每天一次演练**：每月约 30 × $0.0017 ≈ **$0.05**。
- **每开一单**：顺利时约 $0.002。最坏情况是 3 次尝试加一次列表查询，约 $0.01。
- Lambda 峰值内存只用到 312 MB，把内存调到 512 MB 还能把 Lambda 这部分费用减半（未测）。
- 钱以外的代价：每次演练和每次开单，都会在 Support Center 里多留一条 AI 对话记录，删不掉。

## Known limitations

- **依赖页面结构**：开单只能从 AI 描述框进入，直接打开建单 URL 会被跳回首页；"Create a case" 按钮不在无障碍树里，只能按按钮上的文字找。AWS 一改版脚本就可能失效。界面变化会被回读校验拦住并转人工，但不会自动修复，每日演练是用来提前发现这种情况的。
- **Basic 计划只有 General question 一档 severity**（24 小时内回复）。自动化只能省掉人工开单的时间，AWS 回复不会因此变快。
- **重复开单的防护有一个空档**：点了 Submit 但没看到确认提示时，靠 Support Cases 列表按标题查重。刚提交的 case 如果 60 秒内（3 次 × 20 秒）还没出现在列表里，就会被当成"没开出来"再提交一次。这个延迟没有实测过上限。
- SNS 主题没开 KMS 加密，邮件正文里有工单的 Subject 和 Description。
- 只支持英文界面，只在一个 Basic 账号、us-west-2 里测过。中国区（BJS/ZHY）不支持 CIRT。
- 调用方要自己保证 request_id 唯一。同一个 request_id 第二次调用，不会再开单。

实验过程见 [docs/EXPERIMENT.md](docs/EXPERIMENT.md)，计划和验证记录见 [docs/PLAN.md](docs/PLAN.md)。
