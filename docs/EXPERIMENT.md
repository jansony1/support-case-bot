# 实验记录：用 AgentCore Browser 自动开 Security 工单（2026-12-25）

测试账号为 Basic 支持（调 Support API 返回 `SubscriptionRequiredException`，已实测）。

## 链路

```
AssumeRole(support-case-bot, 只挂 AWSSupportAccess)
  → 联合登录接口换控制台免密登录链接
  → AgentCore Browser（系统自带的 aws.browser.v1，us-west-2）+ Playwright 通过 CDP 操作
  → Support Center：AI 描述框 → Send → 等 "Create a case" → 填表 → Submit
```

## 已验证（实测）

| 步骤 | 结果 |
|---|---|
| 联合登录进控制台 | 成功，右上角显示 `support-case-bot/support-case-bot`，没有验证码也没有 MFA |
| 直接打开经典建单 URL `#/case/create?issueType=customer-service` | 不行，会跳回首页 |
| "Switch to classic" / "Prefer the classic experience?" | 经典版同样先出 AI 描述框；后一个按钮只是一份反馈问卷 |
| AI 描述框 → Send | 大约 60 到 90 秒跑完 4 项检查，然后出现 "Create a case" |
| "Create a case" 按钮 | 不在无障碍树里，`get_by_role` 找不到，只能用 `locator("button", has_text=...)` |
| 表单字段 | Case type：Account and billing / Service limit increase / Technical。Service 选 Account，Category 里有 Security |
| Severity | Basic 计划下只有 General question（24 小时内回复） |
| 联系方式 | Web / Phone / Chat 三个都能选 |
| `open_case.py` 只填表模式完整跑一遍 | 成功，截图在 `shots/case_form.png`（截图含账号 ID，不上传），用时约 100 秒 |
| `open_case.py --submit` 真提交 | 成功，case `179817757500689`（Account and billing / Account / Security / General question / Web）。页面提示 "You submitted support request 179817757500689" |
| `close_case.py` 在页面上关闭 case | 成功，页面显示 "Support request resolved"，截图 `shots/case_closed.png`（不上传）。用的是页面上的 "Resolve case" 按钮，因为 Basic 计划调不了 ResolveCase API |

## 未验证

- `open_case.py` 里用正则从提示文字读 case ID 的代码，是在那次真提交之后才补上的，还没有再完整跑过一次。这段正则是照着实测页面上的原文写的。
- 这套流程在 Lambda 里能不能跑（Playwright 客户端的包大小、15 分钟超时）。只在本机跑过。
- 页面改版多久一次。AI 描述框这一步是新版界面，以后可能还会变。

## 实验在账号里留下的东西

- IAM 角色 `support-case-bot`（tag `purpose=support-case-bot-poc`）。
- Support Center 里有大约 7 条 AI 对话记录，都以 `[AUTOMATION TEST - please ignore` 开头。其中只有一条提交成了 case（`179817757500689`），已经关闭；其余只是 AI 对话，可能还留有表单草稿（页面显示过 "Draft saved"）。

清理角色：

```bash
aws iam detach-role-policy --role-name support-case-bot --policy-arn arn:aws:iam::aws:policy/AWSSupportAccess
aws iam delete-role --role-name support-case-bot
```
