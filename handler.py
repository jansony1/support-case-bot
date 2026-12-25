"""Lambda 入口。

调用方式（必须异步调用，Lambda 自己的重试和失败转发只对异步调用生效）：
  开单：{"request_id": "...", "subject": "...", "body": "..."}
        不带 request_id 时用 EventBridge 事件的 id
        加 "dry_run": true 时走完全部流程（含去重、重试、失败邮件），但不点 Submit，用于验收和故障演练
  演练：{"mode": "canary"}   只填表、不提交，失败才发邮件
  关单：{"mode": "close", "case_id": "..."}   在页面上 Resolve 指定 case（Basic 计划调不了 ResolveCase API）
  查单：{"mode": "status", "case_id": "..."}  只读，从 Support Cases 列表读出这一行（含 Status）

重试分两层：
  - 脚本内部：点 Submit 之前的失败最多试 MAX_ATTEMPTS 次；界面变化（UiChanged）不重试，直接发邮件
  - Lambda 层：崩溃或超时时由 Lambda 异步调用自动重试，DynamoDB 里的状态保证不会重复开单
处理过的失败（已发邮件）正常返回，不抛异常，免得 Lambda 再重试一轮、重复发邮件。
"""
import json
import os
import time
import traceback

import boto3

os.environ.setdefault("HOME", "/tmp")  # Playwright 的 node 驱动需要可写的 HOME

import support_page as sp  # noqa: E402

ROLE_ARN = os.environ["CASE_ROLE_ARN"]
BROWSER_REGION = os.environ.get("BROWSER_REGION", os.environ.get("AWS_REGION"))
TABLE = os.environ["TABLE_NAME"]
TOPIC_ARN = os.environ["TOPIC_ARN"]
BUCKET = os.environ["BUCKET_NAME"]
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "3"))
BACKOFF_S = [30, 60]
MIN_TIME_FOR_ATTEMPT_MS = 300_000  # 剩余时间不够跑一次（实测约 100 到 150 秒，另留余量）就不再开新的一次
LEASE_S = 960  # 比 Lambda 超时（900 秒）略长：上一次调用超时被杀后，Lambda 重试时租约已过期

ddb = boto3.resource("dynamodb").Table(TABLE)
sns = boto3.client("sns")
s3 = boto3.client("s3")

# 状态：IN_PROGRESS 处理中 / SUBMITTING 已点 Submit 未确认 / SUBMITTED 已提交 / MANUAL 已转人工
CANARY_SUBJECT = "[AUTOMATION CANARY - not submitted] daily UI check"
CANARY_BODY = "[AUTOMATION CANARY - please ignore, this form is filled but never submitted] Daily UI check."


def handler(event, context):
    if event.get("mode") == "canary":
        return run_canary(context)
    if event.get("mode") == "close":
        return run_close(event["case_id"])
    if event.get("mode") == "status":
        with sp.console_page(ROLE_ARN, BROWSER_REGION, sp.CASE_HISTORY) as page:
            return sp.find_case_row(page, event["case_id"], polls=1) or {"case_id": event["case_id"], "status": "NOT_FOUND"}
    return run_open_case(event, context)


# ---------- 开单 ----------

def run_open_case(event, context):
    req_id = event.get("request_id") or event.get("id")
    subject, body = event.get("subject"), event.get("body")
    detail = event.get("detail") or {}
    subject = subject or detail.get("subject")
    body = body or detail.get("body")
    if not (req_id and subject and body):
        raise ValueError("事件里缺少 request_id / subject / body")
    dry_run = bool(event.get("dry_run"))
    marker = f"[req:{req_id}]"
    full_subject = f"{subject} {marker}"[:250]

    state = acquire(req_id, full_subject, context.aws_request_id)
    if state is None:
        # 抛异常而不是正常返回：让 Lambda 稍后重试；重试用完会走 on-failure 转发到 SNS，不会悄悄丢掉
        raise RuntimeError(f"{req_id}: 另一次调用持有处理租约")
    if state.get("status") in ("SUBMITTED", "MANUAL"):
        print(f"{req_id}: 已是 {state['status']}，不再处理")
        return {"request_id": req_id, "status": state["status"], "case_id": state.get("case_id")}

    # 上一次调用点了 Submit 之后挂了：先查 case 是否已经开出来
    if state.get("status") == "SUBMITTING":
        case_id = lookup(marker)
        if case_id:
            return finish(req_id, case_id)

    last_error, shot_key = None, None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if context.get_remaining_time_in_millis() < MIN_TIME_FOR_ATTEMPT_MS:
            last_error = f"Lambda 剩余时间不足，第 {attempt} 次未开始"
            break
        try:
            with sp.console_page(ROLE_ARN, BROWSER_REGION, sp.SUPPORT_HOME) as page:
                try:
                    form = sp.fill_form(page, full_subject, body)
                    sp.verify_form(page, form, full_subject)
                    if dry_run:
                        return finish_dry_run(req_id)
                    set_status(req_id, "SUBMITTING")
                    case_id = sp.submit(page, form)
                    return finish(req_id, case_id)
                except Exception:
                    shot_key = save_screenshot(page, req_id, attempt)
                    raise
        except sp.UiChanged as e:
            return to_manual(req_id, full_subject, body, f"界面和预期不符（未提交，未重试）：{e}", shot_key, attempt, dry_run)
        except sp.SubmitUncertain as e:
            last_error = str(e)
            case_id = lookup(marker)
            if case_id:
                return finish(req_id, case_id)
            print(f"{req_id}: 第 {attempt} 次提交未确认，列表里也没查到，准备重试")
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            print(f"{req_id}: 第 {attempt} 次失败：{last_error}\n{traceback.format_exc()}")
        if attempt < MAX_ATTEMPTS:
            time.sleep(BACKOFF_S[min(attempt - 1, len(BACKOFF_S) - 1)])

    return to_manual(req_id, full_subject, body, f"重试 {MAX_ATTEMPTS} 次仍失败：{last_error}", shot_key, MAX_ATTEMPTS, dry_run)


def lookup(marker):
    try:
        with sp.console_page(ROLE_ARN, BROWSER_REGION, sp.CASE_HISTORY) as page:
            return sp.find_case(page, marker)
    except Exception as e:
        print(f"查 case 失败：{e}")
        return None


def finish(req_id, case_id):
    ddb.update_item(Key={"request_id": req_id},
                    UpdateExpression="SET #s = :s, case_id = :c, lease_until = :z",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":s": "SUBMITTED", ":c": case_id, ":z": 0})
    print(f"{req_id}: 已提交 case {case_id}")
    return {"request_id": req_id, "status": "SUBMITTED", "case_id": case_id}


def finish_dry_run(req_id):
    ddb.update_item(Key={"request_id": req_id},
                    UpdateExpression="SET #s = :s, lease_until = :z",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":s": "DRY_RUN_OK", ":z": 0})
    print(f"{req_id}: dry run 通过（未提交）")
    return {"request_id": req_id, "status": "DRY_RUN_OK"}


def to_manual(req_id, subject, body, reason, shot_key, attempt, dry_run=False):
    prefix = "[DRY RUN - test only] " if dry_run else ""
    notify(
        f"{prefix}[ACTION REQUIRED] Security case NOT opened automatically ({req_id})",
        ("这是一次 dry run 演练，下面的内容只用于验证通知，不需要开单。\n\n" if dry_run else "")
        + "安全告警未能自动开 case，请人工到 Support Center 开单。\n\n"
        f"原因：{reason}\n"
        f"request_id：{req_id}\n"
        f"尝试次数：{attempt}\n"
        f"失败截图：{f's3://{BUCKET}/{shot_key}' if shot_key else '无'}\n\n"
        "请按下面的内容手动开单：\n"
        "  Support Center → 描述问题 → Create a case\n"
        "  Case type: Account and billing / Service: Account / Category: Security\n\n"
        f"Subject:\n{subject}\n\nDescription:\n{body}\n",
    )
    ddb.update_item(Key={"request_id": req_id},
                    UpdateExpression="SET #s = :s, reason = :r, lease_until = :z",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":s": "MANUAL", ":r": reason, ":z": 0})
    return {"request_id": req_id, "status": "MANUAL", "reason": reason}


# ---------- DynamoDB 状态 ----------

def acquire(req_id, subject, holder):
    """拿到这条请求的处理权，返回当前状态；另一次调用持有租约时返回 None。

    holder 是 Lambda 的 request ID。同一次异步调用的重试 request ID 不变，可以直接接手自己的租约。
    """
    now = int(time.time())
    try:
        ddb.put_item(
            Item={"request_id": req_id, "status": "IN_PROGRESS", "subject": subject, "holder": holder,
                  "lease_until": now + LEASE_S, "created_at": now, "expires_at": now + 90 * 86400},
            ConditionExpression="attribute_not_exists(request_id)",
        )
        return {"status": "IN_PROGRESS"}
    except ddb.meta.client.exceptions.ConditionalCheckFailedException:
        pass
    item = ddb.get_item(Key={"request_id": req_id}, ConsistentRead=True)["Item"]
    if item["status"] in ("SUBMITTED", "MANUAL"):
        return item
    try:
        ddb.update_item(Key={"request_id": req_id},
                        UpdateExpression="SET lease_until = :l, holder = :h",
                        ConditionExpression="lease_until < :now OR holder = :h",
                        ExpressionAttributeValues={":l": now + LEASE_S, ":now": now, ":h": holder})
        return item
    except ddb.meta.client.exceptions.ConditionalCheckFailedException:
        return None


def set_status(req_id, status):
    ddb.update_item(Key={"request_id": req_id}, UpdateExpression="SET #s = :s",
                    ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": status})


# ---------- 关单 ----------

def run_close(case_id):
    dest = f"https://support.console.aws.amazon.com/support/home#/case/?displayId={case_id}"
    with sp.console_page(ROLE_ARN, BROWSER_REGION, dest) as page:
        try:
            sp.resolve_case(page)
        except Exception:
            save_screenshot(page, f"close-{case_id}", 1)
            raise
    print(f"已关闭 case {case_id}")
    return {"mode": "close", "case_id": case_id, "status": "RESOLVED"}


# ---------- 演练 ----------

def run_canary(context):
    last_error, shot_key = None, None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if context.get_remaining_time_in_millis() < MIN_TIME_FOR_ATTEMPT_MS:
            break
        try:
            with sp.console_page(ROLE_ARN, BROWSER_REGION, sp.SUPPORT_HOME) as page:
                try:
                    form = sp.fill_form(page, CANARY_SUBJECT, CANARY_BODY)
                    sp.verify_form(page, form, CANARY_SUBJECT)
                    print("canary OK（未提交）")
                    return {"mode": "canary", "status": "OK", "attempt": attempt}
                except Exception:
                    shot_key = save_screenshot(page, "canary", attempt)
                    raise
        except sp.UiChanged as e:
            last_error = f"界面和预期不符：{e}"
            break
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            print(f"canary 第 {attempt} 次失败：{last_error}")
            if attempt < MAX_ATTEMPTS:
                time.sleep(BACKOFF_S[min(attempt - 1, len(BACKOFF_S) - 1)])
    notify("[ACTION REQUIRED] support-case-bot daily canary FAILED",
           "每日演练失败：自动开 case 的脚本现在很可能跑不通。真出安全告警时会转人工。\n\n"
           f"原因：{last_error}\n失败截图：{f's3://{BUCKET}/{shot_key}' if shot_key else '无'}\n")
    return {"mode": "canary", "status": "FAILED", "reason": last_error}


# ---------- 通知 ----------

def save_screenshot(page, name, attempt):
    try:
        key = f"failures/{name}/{int(time.time())}-attempt{attempt}.png"
        s3.put_object(Bucket=BUCKET, Key=key, Body=page.screenshot(full_page=True), ContentType="image/png")
        return key
    except Exception as e:
        print(f"截图上传失败：{e}")
        return None


def notify(subject, message):
    sns.publish(TopicArn=TOPIC_ARN, Subject=subject[:100], Message=message)
    print("已发通知：", subject)


if __name__ == "__main__":
    class _Ctx:
        aws_request_id = "local"

        @staticmethod
        def get_remaining_time_in_millis():
            return 900_000
    print(json.dumps(handler(json.loads(input()), _Ctx())))
