"""只用 AgentCore Browser 开 / 关 / 查 Support case 的最小示例。不依赖 Lambda、DynamoDB、SNS。

去重、重试、失败通知都交给调用方自己做，见 docs/BROWSER_ONLY.md 的"调用方要自己处理的事"一节。

用法（在仓库根目录执行）:
  export CASE_ROLE_ARN=arn:aws:iam::<账号>:role/support-case-bot   # 只挂 AWSSupportAccess 的角色
  export BROWSER_REGION=us-west-2
  python3 examples/browser_only.py open  --subject "..." --body "..."            # 只填表 + 回读校验，不提交
  python3 examples/browser_only.py open  --subject "..." --body "..." --submit   # 真提交，输出 case ID
  python3 examples/browser_only.py close  <case_id>
  python3 examples/browser_only.py status <case_id 或标题片段>

退出码：0 成功；2 界面和预期不符（不要重试，转人工）；3 点了 Submit 但没看到确认（先 status 查，别直接重试）；1 其他错误（可重试）。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import support_page as sp  # noqa: E402

ROLE_ARN = os.environ["CASE_ROLE_ARN"]
REGION = os.environ.get("BROWSER_REGION", "us-west-2")


def cmd_open(a):
    with sp.console_page(ROLE_ARN, REGION, sp.SUPPORT_HOME) as page:
        form = sp.fill_form(page, a.subject, a.body)
        sp.verify_form(page, form, a.subject)
        if not a.submit:
            return {"status": "DRY_RUN_OK"}
        return {"status": "SUBMITTED", "case_id": sp.submit(page, form)}


def cmd_close(a):
    dest = f"https://support.console.aws.amazon.com/support/home#/case/?displayId={a.case_id}"
    with sp.console_page(ROLE_ARN, REGION, dest) as page:
        sp.resolve_case(page)
    return {"status": "RESOLVED", "case_id": a.case_id}


def cmd_status(a):
    with sp.console_page(ROLE_ARN, REGION, sp.CASE_HISTORY) as page:
        return sp.find_case_row(page, a.text, polls=1) or {"status": "NOT_FOUND"}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open")
    o.add_argument("--subject", required=True)
    o.add_argument("--body", required=True)
    o.add_argument("--submit", action="store_true")
    o.set_defaults(fn=cmd_open)
    c = sub.add_parser("close")
    c.add_argument("case_id")
    c.set_defaults(fn=cmd_close)
    s = sub.add_parser("status")
    s.add_argument("text")
    s.set_defaults(fn=cmd_status)
    a = ap.parse_args()
    try:
        print(json.dumps(a.fn(a), ensure_ascii=False))
    except sp.UiChanged as e:
        print(json.dumps({"status": "UI_CHANGED", "reason": str(e)}, ensure_ascii=False))
        sys.exit(2)
    except sp.SubmitUncertain as e:
        print(json.dumps({"status": "SUBMIT_UNCERTAIN", "reason": str(e)}, ensure_ascii=False))
        sys.exit(3)


if __name__ == "__main__":
    main()
