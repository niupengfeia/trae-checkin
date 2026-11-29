#!/usr/bin/env python3
"""
豆包（Doubao）每日签到 + 任务中心领额度

接口逆向自 www.doubao.com 网页版（/alice 命名空间），鉴权为 sessionid cookie：
  - sessionid 有效期约 30 天（sid_guard 中含过期时间），过期后需重新获取
  - 实测纯 HTTP 调用可行：conversation/list 已验证 code:0（无强制签名墙）
  - 网关会通过响应头 x-ms-token 下发新 msToken，写操作前建议先调轻接口刷新

账号来源：飞书多维表格「豆包账号列表」（tbllufe1XziXROhl）
日志写入：飞书多维表格「豆包签到日志」（tblDSZn5l9hfpVPC）

任务中心接口（/alice/ug/campaign/*）参数结构已逆向，但 campaign_group_code /
scene 的真实值需抓包确认（填错会返回 invalid param 或 710010702 系统错误）。
确认后通过环境变量 DOUBAO_CAMPAIGN_GROUP_CODE / DOUBAO_SCENE 注入，或改下方常量。

用法：
  python3 doubao_checkin.py                    # 正常运行（读飞书表格）
  python3 doubao_checkin.py --status           # 只查状态不领取
  python3 doubao_checkin.py --session xxx      # 本地单账号测试（不依赖飞书表格）
"""

import os
import sys
import time
import json
import random
import string
import argparse

try:
    import requests
except ImportError:
    print("请先安装依赖：pip install requests", file=sys.stderr)
    sys.exit(1)

from feishu_bitable import FeishuBitable, _extract_text

# ========== 常量（逆向自豆包网页版 JS） ==========

DOUBAO_BASE = "https://www.doubao.com"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 接口端点（POST + JSON）
API_LANDING_CHECKIN = "/alice/ug/campaign/landing/checkin"      # 签到
API_LANDING_GET = "/alice/ug/campaign/landing/get"              # 活动落地页信息
API_CAMPAIGN_LIST = "/alice/ug/campaign/list/"                  # 任务列表
API_REWARD_CLAIM = "/alice/ug/campaign/item/reward/claim/"      # 领取任务奖励
API_QUOTA_RECORDS = "/alice/ug/campaign/quota/records/"         # 额度记录
API_CONVERSATION_LIST = "/alice/conversation/list"              # 对话列表（已验证）
API_PROFILE_SELF = "/alice/profile/self"                        # 用户信息

# 任务中心业务参数：真实值待抓包确认（当前为空 → 相关功能自动跳过并提示）
CAMPAIGN_GROUP_CODE = os.environ.get("DOUBAO_CAMPAIGN_GROUP_CODE", "").strip()
SCENE = os.environ.get("DOUBAO_SCENE", "agent_explore").strip()

# 飞书表格（与 trae-checkin 共用同一 Base）
DOUBAO_ACCOUNT_TABLE = os.environ.get("FEISHU_BITABLE_DOUBAO_ACCOUNT_TABLE", "tbllufe1XziXROhl")
DOUBAO_LOG_TABLE = os.environ.get("FEISHU_BITABLE_DOUBAO_LOG_TABLE", "tblDSZn5l9hfpVPC")


# ========== 豆包 API 客户端 ==========

# msToken 缓存（按 sessionid 隔离；网关经响应头 x-ms-token 下发新值）
_ms_token_cache: dict[str, str] = {}


def _visit_id() -> str:
    """生成埋点会话 ID（对齐网页版行为：32 位随机 hex）"""
    return "".join(random.choices(string.hexdigits.lower()[:16], k=32))


def doubao_headers(session_id: str) -> dict:
    return {
        "Content-Type": "application/json",
        "Cookie": f"sessionid={session_id}",
        "User-Agent": UA,
        "Referer": f"{DOUBAO_BASE}/pc/agent-explore",
        "Origin": DOUBAO_BASE,
    }


def api_call(session_id: str, path: str, data: dict, timeout: int = 15) -> dict:
    """
    调豆包接口：POST JSON，带 msToken query（如有缓存）。
    响应头 x-ms-token 会更新缓存（网关下发的刷新值，供后续写操作使用）。
    返回 {"http": 状态码, "code": 业务码, "msg": ..., "data": ...}
    """
    url = DOUBAO_BASE + path
    params = {}
    mst = _ms_token_cache.get(session_id)
    if mst:
        params["msToken"] = mst
    resp = requests.post(url, headers=doubao_headers(session_id),
                         json=data, params=params, timeout=timeout)
    # 网关下发的新 msToken：缓存供下次使用
    new_mst = resp.headers.get("x-ms-token")
    if new_mst:
        _ms_token_cache[session_id] = new_mst
    try:
        body = resp.json()
    except ValueError:
        raise RuntimeError(f"豆包接口响应异常 {path}: HTTP {resp.status_code} {resp.text[:120]}")
    return {
        "http": resp.status_code,
        "code": body.get("code"),
        "msg": body.get("msg") or body.get("message") or "",
        "data": body.get("data"),
    }


def classify_doubao_error(result: dict) -> str:
    """错误分类（对齐 trae_checkin 的 token_hint 思路）"""
    code = result.get("code")
    if code == 0:
        return ""
    if code in (710010202, 710010702):
        return "param"       # 参数/环境问题（多为 campaign_group_code 或 scene 值不对）
    return "session"         # 其余错误先按凭证问题处理（sessionid 约 30 天过期）


# ========== 业务动作 ==========

def get_conversations(session_id: str) -> list:
    """拉对话列表（已验证可用的接口；用于找任务对话 conversation_id）"""
    r = api_call(session_id, API_CONVERSATION_LIST, {})
    if r["code"] != 0:
        raise RuntimeError(f"获取对话列表失败: code={r['code']}, msg={r['msg']}")
    return (r["data"] or {}).get("conversation_list") or []


def do_signin(session_id: str, status_only: bool = False) -> dict:
    """
    每日签到（landing/checkin）。
    返回 {success, action: claimed/skipped/failed, earned, error}
    """
    result = {"success": False, "action": "failed", "earned": 0, "error": ""}
    payload = {
        "scene": SCENE,
        "biz_params": json.dumps({"enter_method": "fixed_entry"}),
        "AgwCommonParam": {},
    }
    r = api_call(session_id, API_LANDING_CHECKIN, payload)
    if r["code"] == 0:
        result["success"] = True
        result["action"] = "claimed"
        data = r["data"] or {}
        # 额度数字以实际响应结构为准（待首次成功后核对字段名）
        result["earned"] = int(data.get("credit") or data.get("quota") or data.get("amount") or 0)
        result["raw"] = data
    else:
        result["error"] = f"code={r['code']}, msg={r['msg']}"
        result["hint"] = classify_doubao_error(r)
    return result


def task_center(session_id: str, status_only: bool = False) -> dict:
    """
    任务中心：拉任务列表 → 领取已完成任务的奖励。
    依赖 CAMPAIGN_GROUP_CODE（待抓包确认），为空时跳过。
    """
    result = {"success": True, "action": "skipped", "claimed": 0, "detail": [], "error": ""}
    if not CAMPAIGN_GROUP_CODE:
        result["detail"] = ["任务中心未启用（DOUBAO_CAMPAIGN_GROUP_CODE 待抓包确认）"]
        return result

    payload = {
        "campaign_group_code": CAMPAIGN_GROUP_CODE,
        "pinned_campaign_code": "",
        "scene": SCENE,
        "AgwCommonParam": {},
    }
    r = api_call(session_id, API_CAMPAIGN_LIST, payload)
    if r["code"] != 0:
        result["success"] = False
        result["error"] = f"任务列表失败: code={r['code']}, msg={r['msg']}"
        result["hint"] = classify_doubao_error(r)
        return result

    campaigns = r["data"] or []
    for camp in campaigns:
        # 结构以真实响应为准（待抓包后细化：task_id / campaign_item_code / status 字段名）
        for item in (camp.get("item_list") or []):
            if item.get("status") == "can_claim" and not status_only:
                claim = api_call(session_id, API_REWARD_CLAIM, {
                    "task_id": item.get("task_id"),
                    "campaign_group_code": CAMPAIGN_GROUP_CODE,
                    "campaign_item_code": item.get("campaign_item_code"),
                    "AgwCommonParam": {},
                })
                ok = claim["code"] == 0
                result["claimed"] += 1 if ok else 0
                result["detail"].append(
                    f"{item.get('title', '任务')}: {'已领取' if ok else claim['msg']}")
    result["action"] = "claimed" if result["claimed"] else "skipped"
    return result


def checkin_single(account: dict, status_only: bool = False) -> dict:
    """单账号完整流程：签到 + 任务中心"""
    name = account.get("name", "未知账号")
    session_id = account.get("session_id", "")
    out = {"name": name, "success": False, "earned": 0, "task_detail": [], "error": ""}

    if not session_id:
        out["error"] = "SessionId 为空"
        return out

    try:
        sign = do_signin(session_id, status_only)
        out["signin"] = {"action": sign["action"], "earned": sign["earned"]}
        out["earned"] += sign.get("earned", 0)

        task = task_center(session_id, status_only)
        out["task_detail"] = task.get("detail") or []
        if not task.get("success"):
            out["error"] = task.get("error", "")

        out["success"] = sign.get("success", False) and task.get("success", False)
        out["action"] = sign.get("action", "failed")
        out["hint"] = sign.get("hint") or task.get("hint", "")
    except Exception as e:
        out["error"] = str(e)
        out["hint"] = "session"
    return out


# ========== 飞书表格 / 通知（复用 feishu_bitable 基础设施） ==========

def _load_feishu_config():
    """本地运行时从 trae-collect-win/feishu_config.json 补飞书凭证（环境变量优先，同项目惯例）"""
    import pathlib
    cfg = pathlib.Path(__file__).resolve().parent / "trae-collect-win" / "feishu_config.json"
    if not cfg.exists():
        return
    try:
        vals = json.loads(cfg.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return
    for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET",
              "FEISHU_BITABLE_APP_TOKEN", "FEISHU_BITABLE_ACCOUNT_TABLE",
              "FEISHU_BITABLE_LOG_TABLE", "FEISHU_WEBHOOK_URL"):
        v = str(vals.get(k, "")).strip()
        if v and not os.environ.get(k):
            os.environ[k] = v


def load_accounts_from_bitable() -> list[dict]:
    _load_feishu_config()
    accounts = []
    try:
        bitable = FeishuBitable()
        for rec in bitable.list_records(DOUBAO_ACCOUNT_TABLE):
            f = rec.get("fields", {})
            if not f.get("启用"):
                continue
            accounts.append({
                "name": _extract_text(f.get("账号名称")) or "未命名账号",
                "session_id": _extract_text(f.get("SessionId")),
                "conversation_id": _extract_text(f.get("任务对话ID")),
                "record_id": rec.get("record_id", ""),
            })
    except Exception as e:
        print(f"[警告] 读取豆包账号表失败: {e}", file=sys.stderr)
    return accounts


def write_logs_to_bitable(results: list[dict]):
    try:
        bitable = FeishuBitable()
        for r in results:
            earned = r.get("earned", 0)
            status = "成功" if r.get("success") else "失败"
            fields = {
                "签到时间": int(time.time() * 1000),
                "账号": r.get("name", "未知"),
                "状态": status,
                "本次获得额度": earned if r.get("success") else 0,
            }
            detail = "; ".join(r.get("task_detail") or [])
            if detail:
                fields["任务明细"] = detail[:500]
            if r.get("error"):
                fields["错误信息"] = r["error"][:500]
            bitable.create_record(DOUBAO_LOG_TABLE, fields)
    except Exception as e:
        print(f"[警告] 写入豆包日志失败: {e}", file=sys.stderr)


def send_feishu_notification(results: list[dict]) -> bool:
    """简版卡片（与 trae-checkin 同一 webhook，标题区分）"""
    webhook = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
    if not webhook:
        return False

    total = len(results)
    ok = sum(1 for r in results if r.get("success"))
    icon = "🎉" if ok == total and total > 0 else ("⚠️" if ok else "❌")
    color = "green" if ok == total and total > 0 else "red"

    lines = []
    for r in results:
        mark = "✅" if r.get("success") else "❌"
        sign = r.get("signin", {})
        parts = [f"{mark} **{r['name']}**"]
        if sign.get("action") == "claimed":
            parts.append(f"+{sign.get('earned', 0)} 额度")
        elif sign.get("action") == "skipped":
            parts.append("已签到")
        if r.get("error"):
            parts.append(r["error"][:60])
        lines.append("：".join(parts))

    elements = [{
        "tag": "div",
        "text": {"tag": "lark_md", "content": "\n".join(lines)},
    }, {
        "tag": "note",
        "elements": [{"tag": "plain_text",
                      "content": f"⏰ {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(time.time() + 8 * 3600))}"}],
    }]

    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text",
                                  "content": f"{icon} 豆包每日签到 · {ok}/{total} 成功"},
                       "template": color},
            "elements": elements,
        },
    }
    try:
        resp = requests.post(webhook, json=payload,
                             headers={"Content-Type": "application/json"}, timeout=10)
        return resp.json().get("code") == 0
    except Exception as e:
        print(f"[警告] 飞书通知发送失败: {e}", file=sys.stderr)
        return False


# ========== 主流程 ==========

def main() -> int:
    parser = argparse.ArgumentParser(description="豆包每日签到 + 任务中心")
    parser.add_argument("--status", action="store_true", help="只查状态，不领取")
    parser.add_argument("--session", default="", help="本地测试：直接指定 sessionid")
    parser.add_argument("--name", default="本地测试", help="本地测试账号名")
    parser.add_argument("--conversations", action="store_true",
                        help="列出该账号的对话列表（用于获取任务对话ID）")
    args = parser.parse_args()

    if args.session:
        accounts = [{"name": args.name, "session_id": args.session}]
    else:
        accounts = load_accounts_from_bitable()
        if not accounts:
            print("❌ 飞书表「豆包账号列表」中没有启用的账号")
            return 1

    if args.conversations:
        for acc in accounts:
            print(f"── {acc['name']} 的对话列表 ──")
            try:
                for c in get_conversations(acc["session_id"])[:20]:
                    print(f"  {c.get('conversation_id','')[:20]} | {str(c.get('name') or '')[:30]}")
            except Exception as e:
                print(f"  拉取失败: {e}")
        return 0

    results = [checkin_single(a, status_only=args.status) for a in accounts]

    print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    write_logs_to_bitable(results)
    send_feishu_notification(results)
    return 0 if all(r.get("success") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
