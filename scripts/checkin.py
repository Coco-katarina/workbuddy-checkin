#!/usr/bin/env python3
"""WorkBuddy 每日签到（幂等）。

原理：客户端「Buddy加油站 → 立即领取」本质是一次带登录态的 HTTP 请求。
      只读本机登录态文件拿 accessToken，不修改、不上传任何凭据。

接口（域名取登录态里的 auth.domain，实测 www.codebuddy.cn）：
    POST /v2/billing/meter/checkin-activity-status   查今天签了没
    POST /v2/billing/meter/daily-checkin             执行签到
    请求头：Authorization: Bearer <accessToken>、X-User-Id: <uid>

用法：
    python3 checkin.py            # 查状态 -> 未签则领取
    python3 checkin.py --status   # 只看状态，不领取
    python3 checkin.py --json     # 机器可读输出

退出码：0 成功（含"今天已领"）/ 2 登录态缺失或过期 / 3 其他失败
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime

STATUS_EP = "/v2/billing/meter/checkin-activity-status"
CHECKIN_EP = "/v2/billing/meter/daily-checkin"
DEFAULT_DOMAIN = "www.workbuddy.cn"
GROWTH_DOMAIN = "codebuddy.cn"
GROWTH_WRITE_DOMAIN = "www.codebuddy.cn"

# 登录态文件候选路径（macOS 优先，兼容 Windows / Linux）
TOKEN_PATHS = [
    "~/Library/Application Support/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info",
    os.path.expandvars(r"%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\workbuddy-desktop.info"),
    "~/.config/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info",
]

LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "checkin.log")
DECRYPT_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_decrypt.js")


def emit(line):
    """输出到 stdout。计划任务里用 pyw.exe 运行时 stdout 可能为 None，静默降级。"""
    try:
        if sys.stdout is not None:
            print(line, flush=True)
    except Exception:
        pass


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    emit(line)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def mask(tok):
    return f"{tok[:8]}...{tok[-4:]}" if tok and len(tok) > 16 else "***"


def is_encrypted_field(value):
    """新版客户端把敏感字段存成 {$wbEncrypted: 1, envelope: '<base64>'}。"""
    return isinstance(value, dict) and value.get("$wbEncrypted") == 1 and isinstance(value.get("envelope"), str)


def find_electron_bin():
    """找到能跑 _decrypt.js 的 Electron 可执行文件（以 node 模式运行）。"""
    candidates = []
    app_path = os.environ.get("WORKBUDDY_APP_PATH")  # 形如 .../resources/app.asar
    if app_path:
        res = os.path.dirname(app_path)
        root = os.path.dirname(res)
        candidates.append(os.path.join(root, "WorkBuddy-app.exe"))
        candidates.append(os.path.join(root, "WorkBuddy.exe"))
    for var in ("ProgramFiles", "PROGRAMFILES"):
        base = os.environ.get(var)
        if base:
            candidates.append(os.path.join(base, "WorkBuddy", "WorkBuddy.exe"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Programs", "WorkBuddy", "WorkBuddy.exe"))
    candidates.append("/Applications/WorkBuddy.app/Contents/MacOS/WorkBuddy")
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def decrypt_credential(auth, account):
    """客户端 >= 5.9 会把敏感字段加密，借 Electron 原生模块解出明文 token。"""
    helper = DECRYPT_HELPER
    if not os.path.isfile(helper):
        raise RuntimeError("缺少解密脚本 _decrypt.js")
    electron = find_electron_bin()
    if not electron:
        raise RuntimeError("未找到 WorkBuddy 客户端可执行文件，无法解密登录态")
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    for k in ("NODE_CHANNEL_FD", "NODE_CHANNEL_SERIALIZATION_MODE"):
        env.pop(k, None)
    proc = subprocess.run([electron, helper], capture_output=True, timeout=90, env=env)
    for line in reversed((proc.stdout or b"").decode("utf-8", "replace").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            data = json.loads(line)
            if not data.get("ok"):
                raise RuntimeError(data.get("error") or "解密登录态失败")
            return data["token"], str(data.get("uid") or ""), data.get("nickname") or "", data.get("domain") or DEFAULT_DOMAIN
    detail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    raise RuntimeError("解密登录态失败：" + (detail[-1] if detail else "无输出"))


def load_credential():
    """返回 (token, uid, nickname, domain, path)。读不到抛 FileNotFoundError。"""
    tried = []
    for raw in TOKEN_PATHS:
        if not raw:
            continue
        path = os.path.expanduser(raw)
        if not os.path.isfile(path):
            tried.append(path)
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            tried.append(f"{path} ({e})")
            continue

        auth = data.get("auth") or {}
        account = data.get("account") or {}
        token = auth.get("accessToken") or auth.get("token") or auth.get("access_token") or ""
        domain = str(auth.get("domain") or DEFAULT_DOMAIN).strip() or DEFAULT_DOMAIN
        nickname = account.get("nickname") or ""
        if is_encrypted_field(token):
            tok, uid2, nick2, dom2 = decrypt_credential(auth, account)
            return tok, uid2 or str(account.get("uid") or ""), nick2 or "", dom2 or domain, path
        if not token:
            tried.append(f"{path} (无 accessToken 字段)")
            continue
        return token, str(account.get("uid") or ""), nickname, domain, path

    raise FileNotFoundError("未找到可用的登录态文件：" + "；".join(tried))


def call(domain, path, token, uid, timeout=30, method="POST", payload=None):
    """返回 (http_status, payload)。payload 是解析后的 dict（失败时可能含 raw）。"""
    body = None if method.upper() == "GET" else json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"https://{domain}{path}", data=body, method=method.upper(),
        headers={
            "Authorization": f"Bearer {token}",
            "X-User-Id": uid,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "WorkBuddy-DailyCheckin/1.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(text or "{}")
        except json.JSONDecodeError:
            return e.code, {"raw": text}


def pick(obj, *keys):
    """在嵌套结构里递归找第一个非空值。"""
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if v not in (None, "", []):
                return v
        for v in obj.values():
            r = pick(v, *keys)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = pick(v, *keys)
            if r not in (None, ""):
                return r
    return None


def as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def describe(payload):
    """把状态/签到返回统一成结构化信息。"""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    return {
        "checked_in": bool(
            pick(data, "today_checked_in", "todayCheckedIn", "today_checked") or False
        ),
        "code": pick(payload, "code", "Code", "retcode"),
        "msg": str(pick(payload, "msg", "message", "errMsg") or ""),
        "today_credit": as_int(pick(data, "today_credit", "todayCredit", "daily_credit")),
        "streak_days": as_int(pick(data, "streak_days", "streakDays", "continuousDays")),
        "total_credits": as_int(pick(data, "total_credits", "totalCredits")),
        "is_streak_day": bool(pick(data, "is_streak_day", "isStreakDay") or False),
        "streak_bonus": as_int(pick(data, "streak_bonus_credit", "streakBonusCredit")),
        "checked_dates": pick(data, "checkin_dates", "checkinDates") or [],
        "activity": pick(data, "activity_name", "activityName") or "",
    }


def _growth_host():
    return os.environ.get("WORKBUDDY_GROWTH_DOMAIN", GROWTH_DOMAIN).strip() or GROWTH_DOMAIN


def _growth_write_host():
    return os.environ.get("WORKBUDDY_GROWTH_WRITE_DOMAIN", GROWTH_WRITE_DOMAIN).strip() or GROWTH_WRITE_DOMAIN


def _api_ok(http, payload):
    if not (200 <= int(http or 0) < 300):
        return False
    return not isinstance(payload, dict) or payload.get("code") in (0, "0", None)


def _client_token():
    return str(uuid.uuid4())


def _fmt_eta(arrive_at, server_now):
    try:
        left = float(arrive_at) - float(server_now)
    except (TypeError, ValueError, OverflowError):
        return ""
    if left <= 0:
        return "已到达，待领取"
    minutes = max(1, int(round(left / 60)))
    if minutes < 60:
        return f"约 {minutes} 分钟后返回"
    return f"约 {left / 3600:.1f} 小时后返回"


def query_growth(domain, token, uid, travel_only=False):
    """只读查询旅行、7 日兑换和抽奖状态。"""
    host = _growth_host()
    snapshot = {"domain": host, "travel": {}, "redeem": {}, "lottery": {}, "errors": []}

    http, body = call(host, "/activity/growth/buddy/travel/status", token, uid, method="GET")
    if _api_ok(http, body):
        data = body.get("data") or body
        loc = data.get("location") or {}
        snapshot["travel"] = {
            "state": data.get("state") or "unknown",
            "record_id": data.get("record_id"),
            "location": loc.get("name") or "",
            "arrive_at": data.get("arrive_at"),
            "server_now": data.get("server_now"),
            "eta": _fmt_eta(data.get("arrive_at"), data.get("server_now")),
            "daily_limit_reached": bool(data.get("daily_limit_reached")),
            "reward_credit": data.get("reward_credit"),
        }
    else:
        snapshot["errors"].append(f"旅行状态查询失败（HTTP {http}）")

    if not travel_only:
        http, body = call(host, "/activity/growth/redeem/summary", token, uid, method="GET")
        if _api_ok(http, body):
            data = body.get("data") or body
            snapshot["redeem"] = {
                "starter_status": data.get("starter_status") or "unknown",
                "advanced_status": data.get("advanced_status") or "unknown",
                "legendary_status": data.get("legendary_status") or "unknown",
                "remaining_days": data.get("remaining_days"),
            }
        else:
            snapshot["errors"].append(f"兑换状态查询失败（HTTP {http}）")

        http, body = call(host, "/activity/growth/lottery/summary", token, uid, method="GET")
        if _api_ok(http, body):
            data = body.get("data") or body
            snapshot["lottery"] = {
                "chances": as_int(data.get("chances")) or 0,
                "enabled": bool((data.get("module") or {}).get("enabled")),
            }
        else:
            snapshot["errors"].append(f"抽奖状态查询失败（HTTP {http}）")
    return snapshot


def run_growth(domain, token, uid, status_only=False, all_tiers=False, travel_only=False):
    """执行旅行领奖/派发、连登兑换和抽奖；所有写请求都不自动重试。"""
    host = _growth_host()
    write_host = _growth_write_host()
    result = query_growth(host, token, uid, travel_only=travel_only)
    result["write_domain"] = write_host
    actions = []
    result["actions"] = actions

    def note(text):
        actions.append(text)
        log(f"成长中心：{text}")

    travel = result.get("travel") or {}
    state = travel.get("state")
    if state == "arrived" and not status_only:
        record_id = travel.get("record_id")
        http, body = call(write_host, "/activity/growth/buddy/travel/claim", token, uid,
                          payload={"record_id": record_id} if record_id else {})
        if _api_ok(http, body):
            data = body.get("data") or body
            reward = as_int(data.get("reward_credit"))
            if reward is None:
                reward = as_int(travel.get("reward_credit"))
            note(f"猫猫旅行礼物已领取（+{reward if reward is not None else '?'} 积分）")
            state = "idle"
        else:
            data = body.get("data") if isinstance(body, dict) else {}
            msg = body.get("msg") if isinstance(body, dict) else ""
            note(f"猫猫旅行领奖失败（HTTP {http}：{msg or data or '未知原因'}）")
            return result

    if state == "idle" and not status_only and not travel.get("daily_limit_reached"):
        http, config = call(host, "/activity/growth/buddy/travel/config", token, uid, method="GET")
        locations = ((config.get("data") or config).get("locations") or []) if _api_ok(http, config) else []
        if locations and isinstance(locations[0], dict):
            location_id = locations[0].get("id")
            http, body = call(write_host, "/activity/growth/buddy/travel/depart", token, uid,
                              payload={"location_id": location_id})
            if _api_ok(http, body):
                data = body.get("data") or body
                loc = data.get("location") or locations[0]
                note(f"已派猫猫前往「{loc.get('name') or location_id}」")
            else:
                note(f"派猫猫出行失败（HTTP {http}）")
        else:
            note("未获取到可派遣地点，跳过派猫猫出行")
    elif state == "idle" and travel.get("daily_limit_reached"):
        note("今日猫猫出行次数已用完")
    elif state == "traveling":
        note(f"猫猫出行中（{travel.get('eta') or '返回时间未知'}）")

    if travel_only:
        return result

    redeem = result.get("redeem") or {}
    tier_status = {"7d": redeem.get("starter_status"),
                   "14d": redeem.get("advanced_status"),
                   "28d": redeem.get("legendary_status")}
    tiers = ("7d", "14d", "28d") if all_tiers else ("7d",)
    for tier in tiers:
        if status_only or tier_status.get(tier) != "available":
            continue
        http, body = call(write_host, "/activity/growth/redeem", token, uid,
                          payload={"tier": tier, "client_token": _client_token()})
        if _api_ok(http, body):
            data = body.get("data") or body
            bits = []
            for key, label in (("credit_granted", "积分"), ("energy_granted", "能量"),
                               ("cards_granted", "补登卡"), ("chances_granted", "抽奖机会")):
                value = as_int(data.get(key))
                if value:
                    bits.append(f"+{value} {label}")
            note(f"{tier} 连登兑换成功（{'、'.join(bits) or '奖励已到账'}）")
        else:
            msg = body.get("msg") if isinstance(body, dict) else ""
            note(f"{tier} 连登兑换失败（HTTP {http}：{msg or '未知原因'}）")

    # 兑换可能增加抽奖机会，抽奖前重新查询，避免按旧余额决策。
    http, body = call(host, "/activity/growth/lottery/summary", token, uid, method="GET")
    if _api_ok(http, body):
        data = body.get("data") or body
        chances = as_int(data.get("chances")) or 0
        enabled = bool((data.get("module") or {}).get("enabled"))
        result["lottery"]["chances"] = chances
        result["lottery"]["enabled"] = enabled
    else:
        chances = (result.get("lottery") or {}).get("chances") or 0
        enabled = (result.get("lottery") or {}).get("enabled", False)

    if status_only:
        return result
    if not enabled:
        note("抽奖模块当前未开启")
    elif chances <= 0:
        note("暂无抽奖机会")
    else:
        http, body = call(write_host, "/activity/growth/lottery/draw", token, uid,
                          payload={"client_token": _client_token()})
        if _api_ok(http, body):
            data = body.get("data") or body
            prize = data.get("prize_name") or data.get("prize") or "未知奖品"
            if not isinstance(prize, str):
                prize = str(prize)
            if data.get("need_address") or data.get("require_address"):
                prize += "（实物奖，请到成长中心填写收件信息）"
            note(f"抽奖成功：{prize}")
            result["lottery"]["chances"] = max(0, chances - 1)
        else:
            msg = body.get("msg") if isinstance(body, dict) else ""
            note(f"抽奖失败（HTTP {http}：{msg or '未知原因'}）")
    return result


def main():
    ap = argparse.ArgumentParser(description="WorkBuddy 每日签到、猫猫出行、连登兑换与抽奖（幂等）")
    ap.add_argument("--status", action="store_true", help="只查询状态，不领取、不派遣、不兑换、不抽奖")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--growth-only", action="store_true", help="只执行成长中心玩法，不处理每日签到")
    ap.add_argument("--travel-only", action="store_true", help="只执行猫猫出行领奖与派遣，不处理签到、兑换和抽奖")
    ap.add_argument("--all-tiers", action="store_true", help="兑换所有已解锁连登档位（默认仅 7d）")
    args = ap.parse_args()

    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ.pop(k, None)

    result = {
        "ok": False, "action": "none", "message": "", "nickname": "",
        "today_credit": None, "streak_days": None, "total_credits": None,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    def finish(code):
        if args.json:
            emit(json.dumps(result, ensure_ascii=False))
        return code

    try:
        token, uid, nickname, domain, path = load_credential()
    except FileNotFoundError as e:
        result["message"] = f"{e}。请打开 WorkBuddy 客户端刷新登录态后重试。"
        log(f"✗ {result['message']}")
        return finish(2)

    result["nickname"] = nickname
    log(f"登录态已加载（{nickname or uid or 'unknown'}，token {mask(token)}）")

    def attach_growth(status_only=False):
        try:
            result["growth"] = run_growth(domain, token, uid, status_only=status_only,
                                          all_tiers=args.all_tiers, travel_only=args.travel_only)
        except Exception as e:
            result.setdefault("growth", {})["errors"] = [f"成长中心执行异常：{e}"]
            log(f"✗ 成长中心执行异常：{e}")

    if args.growth_only or args.travel_only:
        attach_growth(status_only=args.status)
        errors = (result.get("growth") or {}).get("errors") or []
        result["ok"] = not errors
        result["action"] = ("travel-status" if args.travel_only else "growth-status") if args.status else ("travel" if args.travel_only else "growth")
        result["message"] = ("猫猫出行状态查询完成" if args.travel_only else "成长中心状态查询完成") if args.status else ("猫猫出行任务执行完成" if args.travel_only else "成长中心玩法执行完成")
        if errors:
            result["message"] += "（部分项目失败）"
        return finish(0 if result["ok"] else 3)

    # 1. 先查状态
    try:
        http, st = call(domain, STATUS_EP, token, uid)
    except Exception as e:
        result["message"] = f"状态查询失败：{e}"
        log(f"✗ {result['message']}")
        return finish(3)

    info = describe(st)
    if http == 401 or info["code"] in (401, 10002):
        result["message"] = "登录态已过期，请打开 WorkBuddy 客户端后重试。"
        log(f"✗ {result['message']}")
        return finish(2)

    result["streak_days"] = info["streak_days"]
    result["total_credits"] = info["total_credits"]

    if args.status:
        attach_growth(status_only=True)
        if info["checked_in"]:
            result.update(ok=True, action="status-only", message="今天已领取",
                          today_credit=info["today_credit"])
            log(f"→ 今天已领取（连续 {info['streak_days']} 天，累计 {info['total_credits']} 积分）")
        else:
            result.update(ok=True, action="status-only", message="今天还未领取")
            log(f"→ 今天还未领取（连续 {info['streak_days']} 天，可领 {info['today_credit']} 积分）")
        return finish(0)

    if info["checked_in"]:
        result.update(ok=True, action="skip", message="今天已领取，跳过",
                      today_credit=info["today_credit"])
        log(f"→ 今天已领取，跳过（连续 {info['streak_days']} 天，累计 {info['total_credits']} 积分）")
        attach_growth()
        return finish(0)

    # 2. 执行签到
    try:
        http, ck = call(domain, CHECKIN_EP, token, uid)
    except Exception as e:
        result["message"] = f"签到请求失败：{e}"
        log(f"✗ {result['message']}")
        return finish(3)

    ckinfo = describe(ck)
    if ckinfo["code"] == 10001 or (not ck.get("data") and "已签到" in ckinfo["msg"]):
        result.update(ok=True, action="skip", message="今天已领取（接口幂等）")
        log(f"→ {ckinfo['msg'] or '今天已签到，请明天再来'}")
        attach_growth()
        return finish(0)

    if ckinfo["code"] in (0, "0", None) and ck.get("code") in (0, "0", None):
        gained = as_int(pick(ck.get("data") if isinstance(ck.get("data"), dict) else ck,
                             "today_credit", "credit", "points", "reward", "amount"))
        if gained is None:
            gained = info["today_credit"]
        result.update(ok=True, action="checkin", message="领取成功",
                      today_credit=gained, streak_days=ckinfo["streak_days"] or info["streak_days"])
        log(f"✓ 领取成功：+{gained if gained is not None else '?'} 积分"
            f"（连续 {result['streak_days']} 天）")
    else:
        result["message"] = f"签到失败：{ckinfo['msg'] or ck}"
        log(f"✗ {result['message']}")
        return finish(3)

    # 3. 二次核对
    try:
        time.sleep(1)
        _, st2 = call(domain, STATUS_EP, token, uid)
        i2 = describe(st2)
        if i2["checked_in"]:
            result["total_credits"] = i2["total_credits"]
            log(f"  二次核对通过，累计 {i2['total_credits']} 积分")
        else:
            log("  ⚠ 二次核对未确认已领取，请稍后在客户端查看")
    except Exception:
        pass

    attach_growth()
    return finish(0)


if __name__ == "__main__":
    sys.exit(main())
