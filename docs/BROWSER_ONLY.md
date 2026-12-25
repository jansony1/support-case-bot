# 只用 AgentCore Browser：开单、关单、查单

这一章讲的是：调用方只用 Amazon Bedrock AgentCore Browser 和本仓库的 `support_page.py`，在 Support Center 页面上完成**开 Security case、关 case、查 case 状态**。不需要本仓库的 Lambda、DynamoDB、SNS、Terraform。

适合的情况：你已经有自己的告警或工单系统，只缺"在 Basic 支持计划下开 case"这一个动作（Basic 计划调不了 Support API）。

需要的文件只有两个：

- `support_page.py`：页面操作（登录、填表、回读校验、提交、关单、查单）
- `examples/browser_only.py`：命令行示例，演示怎么调用上面这些函数

## 1. 数据流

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

要点：

- **浏览器里不输密码，也不走 MFA**：第 3、4 步用临时凭证换来一次性的登录链接，链接本身就是登录凭证。
- **调用方和浏览器之间只有一条 WebSocket**：第 7 步的连接用调用方自己的 IAM 身份做 SigV4 签名。调用方不需要公网入口，也不监听任何端口。
- **Chrome 跑在 AgentCore 上**：调用方机器上不需要安装 Chromium，只需要 Python 包 `playwright` 作为客户端。

## 2. 三个操作的页面步骤

开单只能从 AI 描述框进入。直接打开建单 URL 会被跳回首页，切到经典版界面也是一样（2026-12-25 实测）。

### 开单 `fill_form` → `verify_form` → `submit`

| 步骤 | 页面动作 | 怎么定位 | 等多久 | 失败时 |
|---|---|---|---|---|
| 1 | 在 "Issue description" 框里填问题描述，点 Send message | 按无障碍名称（role + name） | 60 秒 | 超时异常，可以重试 |
| 2 | 等 AI 检查完，点 **Create a case** | 只能按按钮上的文字找，这个按钮不在无障碍树里 | 180 秒（实测几秒到 90 秒） | 超时异常，可以重试 |
| 3 | 填 Subject；下拉依次选 Case type = Account and billing、Service = Account、Category = Security、Severity = General question；联系方式选 Web | 按标签找下拉框，选项要求第一行文字完全一致 | 每项 15 秒 | 找不到选项时抛 `UiChanged` |
| 4 | **回读校验**：把表单上实际显示的值读回来，和预期逐项比对；字段清单里出现没见过的字段也算不符 | 同上 | 不需要等 | 抛 `UiChanged`，**不要提交，也不要重试** |
| 5 | 点 Submit，等页面出现 "You submitted support request N" | 按文字（正则）找 | 60 秒 | 抛 `SubmitUncertain`（见第 4 节） |
| 6 | 从确认文字里取出 N，就是 case ID | 正则 `request (\d+)` | 不需要等 | — |

Description 会自动带上第 1 步填的描述。Basic 计划下 Severity 只有 General question 这一档（24 小时内回复）。

### 关单 `resolve_case`

| 步骤 | 页面动作 | 失败时 |
|---|---|---|
| 1 | 登录后直接打开 `#/case/?displayId=<case ID>` | 超时异常 |
| 2 | 点 **Resolve case**，有确认框就再点一次确认 | 超时异常 |
| 3 | 等页面出现 "Support request resolved" | 超时异常（这时 case 可能已经关了，用查单确认） |

### 查单 `find_case_row`

| 步骤 | 页面动作 |
|---|---|
| 1 | 打开 Support Cases 列表 `#/case/history` |
| 2 | 在 "Search cases by subject…" 过滤框里输入 case ID 或者标题片段，回车 |
| 3 | 逐行读表格，返回第一行匹配的各列：created、subject、severity、case_id、case_type、status、language |

Basic 计划同样调不了 DescribeCases API，所以只能从列表页读。

## 3. 最小代码

```python
import support_page as sp

ROLE = "arn:aws:iam::<账号>:role/support-case-bot"   # 只挂 AWSSupportAccess
REGION = "us-west-2"                                 # AgentCore Browser 所在区域

# 开单（verify_form 不通过会抛 UiChanged，这时不要提交）
with sp.console_page(ROLE, REGION, sp.SUPPORT_HOME) as page:
    subject = "Security incident: <简述> [req:<你的唯一ID>]"
    form = sp.fill_form(page, subject, "<问题描述>")
    sp.verify_form(page, form, subject)
    case_id = sp.submit(page, form)

# 关单
with sp.console_page(ROLE, REGION, f"https://support.console.aws.amazon.com/support/home#/case/?displayId={case_id}") as page:
    sp.resolve_case(page)

# 查单
with sp.console_page(ROLE, REGION, sp.CASE_HISTORY) as page:
    row = sp.find_case_row(page, case_id, polls=1)   # → {"case_id": ..., "status": "Resolved", ...}
```

`console_page` 负责第 1 节数据流里的第 1 到 9 步和最后的 StopBrowserSession。退出 `with` 时一定会关闭浏览器会话。

命令行版本：

```bash
export CASE_ROLE_ARN=arn:aws:iam::<账号>:role/support-case-bot BROWSER_REGION=us-west-2
python3 examples/browser_only.py open --subject "..." --body "..."            # 不提交，输出 {"status": "DRY_RUN_OK"}
python3 examples/browser_only.py open --subject "..." --body "..." --submit   # 输出 {"status": "SUBMITTED", "case_id": "..."}
python3 examples/browser_only.py close <case_id>                             # 输出 {"status": "RESOLVED", ...}
python3 examples/browser_only.py status <case_id>                            # 输出列表里的那一行
```

依赖：`pip install boto3 bedrock-agentcore playwright`。不需要执行 `playwright install`，因为不在本机启动浏览器。放到 Lambda 里跑时，要额外带上 `libatomic.so.1`，否则 Playwright 的 node 驱动起不来；本仓库的 `build.sh` 会自动处理。

## 4. 调用方要自己处理的事

本仓库的 Lambda 已经做了下面这些；只用浏览器这一层时，需要你在自己的系统里实现：

| 情况 | 怎么处理 | 原因 |
|---|---|---|
| 同一个告警可能触发多次 | 在 Subject 里放一个唯一标记（例如 `[req:<ID>]`），自己记录这个 ID 是否已经开过单 | 页面上不做去重，每调用一次就开一个新 case |
| 抛出 `UiChanged` | **不要重试**，转人工，并把 Subject 和 Description 交给人工 | 说明界面已经改了，重试结果一样 |
| 抛出 `SubmitUncertain` | 先用 `find_case_row(page, "<req 标记>")` 查；查到了就算成功，确认查不到才重试 | 已经点了 Submit，case 很可能已经开出来了，直接重试会重复开单 |
| 超时或其他异常（在 Submit 之前） | 可以重试，每次重新开一个会话 | 实测 AI 那一步偶尔会慢 |
| 进程被强制杀掉 | 不用处理：`console_page` 已把会话超时设为 600 秒，最多多计费 10 分钟 | SDK 默认是 3600 秒 |
| 打日志 | 不要打印登录链接 | 链接里带 SigninToken，拿到它就能以 support 角色登录控制台；`console_page` 打不开链接时，报错信息里已经去掉了 URL |

## 5. IAM 权限

**调用方的身份**（运行上面代码的 Lambda 或 ECS 任务角色）：

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Action": "sts:AssumeRole",
      "Resource": "arn:aws:iam::<账号>:role/support-case-bot" },
    { "Effect": "Allow",
      "Action": ["bedrock-agentcore:StartBrowserSession", "bedrock-agentcore:StopBrowserSession",
                 "bedrock-agentcore:GetBrowserSession", "bedrock-agentcore:ConnectBrowserAutomationStream"],
      "Resource": "arn:aws:bedrock-agentcore:<区域>:aws:browser/aws.browser.v1" }
  ]
}
```

**support-case-bot 角色**：挂托管策略 `AWSSupportAccess`，信任策略里只允许上面那个调用方角色 AssumeRole。浏览器登录控制台后只有这个角色的权限，就算页面上点错了地方，也碰不到账号里的其他资源。

## 6. 成本

实测一次只填表、不提交的会话（约 40 秒）：0.00697 vCPU 小时 + 0.0405 GB 小时。按官方价格（vCPU 每小时 $0.0895，内存每 GB 每小时 $0.00945，按秒计费）算，约 **$0.001/次**。数据来自 CloudWatch `AWS/Bedrock-AgentCore` 命名空间，取的是只有这一个会话在跑的那两分钟。开单比只填表多一步提交，会多几秒。

## 7. 验证情况

| 内容 | 状态 | 怎么验证的 |
|---|---|---|
| `support_page.py` 的开单、关单、查单 | 已验证 | 在 Lambda 里开了 case 179819124700210，用关单关掉，再用查单读到 Resolved（2026-12-25） |
| 回读校验能拦住界面变化 | 已验证 | 用真实页面模拟了三种情况：值不符、多出字段、找不到选项，都拦住了 |
| 第 5 节的 IAM 权限够用 | 已验证 | 本仓库 Lambda 用的就是这 4 个动作，运行正常 |
| `examples/browser_only.py` 这个脚本本身 | **未运行** | 它只是调用上面那些已验证的函数。按用户要求没有在本机跑，也没有放进 Lambda 跑 |
| 界面真的改版时的表现 | 未验证 | 只能等 AWS 改版时才知道 |
