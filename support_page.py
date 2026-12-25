"""Support Center 页面操作：登录、填表、提交前回读校验、提交、按标题查 case、关闭 case。

页面结构是 2026-12-25 实测的。界面一变，这里的定位就会失效：
- 找不到元素：抛 Playwright 的超时异常（调用方当作可重试错误）
- 找到了但值不对、或者出现没见过的字段：抛 UiChanged（不要重试，转人工）
- 点了 Submit 但没看到确认：抛 SubmitUncertain（先查 case 是否已存在，再决定）
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager

import boto3
from bedrock_agentcore.tools.browser_client import BrowserClient
from playwright.sync_api import sync_playwright

SUPPORT_HOME = "https://support.console.aws.amazon.com/support/home#/"
CASE_HISTORY = "https://support.console.aws.amazon.com/support/home#/case/history"

# 下拉框按这个顺序选；回读时要求页面上显示的值和这里完全相等
SECURITY_CASE = {
    "Case type": "Account and billing",
    "Service": "Account",
    "Category": "Security",
    "Severity": "General question",
}
# 实测表单里出现过的字段。出现这之外的字段，说明表单改了（可能多了必填项）
KNOWN_FIELDS = {
    "Subject", "Description", "Case type", "Service", "Category", "Severity",
    "Communication preference", "Additional contacts - optional",
}
CREATE_CASE_TIMEOUT_MS = int(os.environ.get("CREATE_CASE_TIMEOUT_MS", "180000"))  # 实测 AI 回复 60 到 90 秒
CONFIRM_TIMEOUT_MS = 60_000


class UiChanged(Exception):
    """页面元素都在，但内容和预期不符。重试没用，要转人工。"""


class SubmitUncertain(Exception):
    """已经点了 Submit，但没看到确认提示。case 可能已经开出来了。"""


def console_login_url(role_arn: str, destination: str) -> str:
    """AssumeRole 后换成控制台联合登录链接，浏览器里不需要密码和 MFA。"""
    c = boto3.client("sts").assume_role(RoleArn=role_arn, RoleSessionName="support-case-bot")["Credentials"]
    session = json.dumps({"sessionId": c["AccessKeyId"], "sessionKey": c["SecretAccessKey"],
                          "sessionToken": c["SessionToken"]})
    q = urllib.parse.urlencode({"Action": "getSigninToken", "Session": session})
    token = json.load(urllib.request.urlopen(f"https://signin.aws.amazon.com/federation?{q}", timeout=30))["SigninToken"]
    q = urllib.parse.urlencode({"Action": "login", "Issuer": "support-case-bot",
                                "Destination": destination, "SigninToken": token})
    return f"https://signin.aws.amazon.com/federation?{q}"


@contextmanager
def console_page(role_arn: str, region: str, destination: str):
    """开一个 AgentCore Browser 会话，登录到 destination，交出 page；退出时关闭会话。"""
    login = console_login_url(role_arn, destination)
    client = BrowserClient(region)
    # 会话超时设短：Lambda 被强制杀掉时 finally 来不及执行，会话最多再计费 10 分钟（SDK 默认 3600 秒）
    client.start(viewport={"width": 1440, "height": 1000}, session_timeout_seconds=600)
    try:
        ws, headers = client.generate_ws_headers()
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(ws, headers=headers)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                # 只等到收到响应；页面元素由后续各步骤自己等
                page.goto(login, wait_until="commit", timeout=60_000)
            except Exception as e:
                # Playwright 的报错里带完整 URL（含 SigninToken），不能原样抛出，否则令牌会进日志
                raise RuntimeError(f"打开控制台登录链接失败：{type(e).__name__}") from None
            try:
                yield page
            finally:
                browser.close()
    finally:
        client.stop()


def _select(page, form, label, option):
    form.get_by_label(label, exact=False).first.click(timeout=15_000)
    # 选项文字可能带说明（如 Severity），按第一行精确匹配，避免 "Account" 选中 "Account Activation"
    page.get_by_role("option").first.wait_for(timeout=15_000)
    for opt in page.get_by_role("option").all():
        if _first_line(opt.inner_text()) == option:
            opt.click(timeout=15_000)
            time.sleep(2)
            return
    raise UiChanged(f"{label} 下拉里找不到选项 {option!r}")


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0].strip() if text.strip() else ""


def fill_form(page, subject: str, body: str, fields: dict = SECURITY_CASE):
    """从 AI 描述框进入建单，填好表单，返回 form 定位器。不提交。"""
    page.get_by_role("textbox", name="Issue description").fill(body, timeout=60_000)
    page.get_by_role("button", name="Send message").click()
    # "Create a case" 不在无障碍树里，只能按文字找
    create = page.locator("button", has_text="Create a case")
    create.wait_for(timeout=CREATE_CASE_TIMEOUT_MS)
    create.click()

    form = page.locator("form").filter(has_text="Case type").first
    form.wait_for(timeout=30_000)
    form.get_by_label("Subject").fill(subject)
    for label, option in fields.items():
        _select(page, form, label, option)
    page.locator('input[type=radio][value="web"]').check(force=True)
    return form


def verify_form(page, form, subject: str, fields: dict = SECURITY_CASE):
    """提交前回读。任何一项和预期不符就抛 UiChanged。"""
    problems = []
    actual_subject = form.get_by_label("Subject").input_value()
    if actual_subject != subject:
        problems.append(f"Subject 实际是 {actual_subject!r}")
    for label, expected in fields.items():
        actual = _first_line(form.get_by_label(label, exact=False).first.inner_text())
        if actual != expected:
            problems.append(f"{label} 预期 {expected!r}，实际 {actual!r}")
    if not page.locator('input[type=radio][value="web"]').is_checked():
        problems.append("联系方式没有选中 Web")
    labels = {t.strip() for t in form.locator("label").all_inner_texts() if t.strip()}
    unknown = sorted(labels - KNOWN_FIELDS)
    if unknown:
        problems.append(f"表单出现没见过的字段：{unknown}")
    if problems:
        raise UiChanged("；".join(problems))


def submit(page, form) -> str:
    """点 Submit，返回 case ID。没看到确认提示就抛 SubmitUncertain。"""
    form.get_by_role("button", name="Submit").click()
    done = page.get_by_text(re.compile(r"You submitted support request \d+"))
    try:
        done.wait_for(timeout=CONFIRM_TIMEOUT_MS)
    except Exception as e:
        raise SubmitUncertain(f"点了 Submit，{CONFIRM_TIMEOUT_MS // 1000} 秒内没看到确认提示") from e
    return re.search(r"request (\d+)", done.inner_text()).group(1)


COLUMNS = ["created", "subject", "severity", "case_id", "case_type", "status", "language"]  # 列表页列顺序（实测）


def find_case_row(page, text: str, polls: int = 3, wait_s: int = 20):
    """在 Support Cases 列表里按 text（标题片段或 case ID）搜索，返回第一行匹配的各列；找不到返回 None。

    刚提交的 case 不一定马上出现在列表里，所以多查几次。
    """
    for i in range(polls):
        page.goto(CASE_HISTORY, wait_until="commit", timeout=60_000)
        box = page.get_by_placeholder("Search cases by subject", exact=False)
        box.wait_for(timeout=60_000)
        box.fill(text)
        box.press("Enter")
        time.sleep(5)
        for row in page.locator("table tbody tr").all():
            cells = [c.strip() for c in row.locator("td").all_inner_texts()]
            if len(cells) >= len(COLUMNS) and cells[3].isdigit() and (text in cells[1] or text == cells[3]):
                return dict(zip(COLUMNS, cells))
        if i < polls - 1:
            time.sleep(wait_s)
    return None


def find_case(page, marker: str, polls: int = 3, wait_s: int = 20):
    """按标题里的 marker 查 case，返回 case ID 或 None。"""
    row = find_case_row(page, marker, polls, wait_s)
    return row["case_id"] if row else None


def resolve_case(page):
    """在 case 详情页点 Resolve case（Basic 计划调不了 ResolveCase API）。"""
    resolve = page.locator("button", has_text="Resolve case")
    resolve.first.wait_for(timeout=90_000)
    resolve.first.click()
    time.sleep(3)
    dlg = page.get_by_role("dialog").filter(has_text="Resolve")
    if dlg.count():
        dlg.first.locator("button", has_text="Resolve").last.click()
    page.get_by_text("Support request resolved").first.wait_for(timeout=60_000)
