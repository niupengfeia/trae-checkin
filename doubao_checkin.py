#!/usr/bin/env python3
"""
豆包（Doubao）每日签到 + 任务中心领额度

接口逆向自 www.doubao.com 网页版（2026-11 实测，/alice 命名空间）：
  - 鉴权：sessionid cookie（30 天有效，过期需重新获取）
  - 三大接口已实测验证（无需 a_bogus 签名）：
      v3/detail/          活动任务列表（需公共 query 参数 + Agw-Js-Conv 头）
      landing/checkin     每日签到（biz_params 必须传对象；幂等，重复调用返回 idempotent:true）
      item/reward/claim/  领取任务奖励（重复领取返回 biz_error"已成功领取"，视为成功）
  - 每日签到 +200 额度/天（连续签到有里程碑奖励）；「每日完成一项工作任务」+50/天
  - 任务完成动作（往工作对话发一条消息）待验证：未完成时脚本先跳过并记录，
    已完成（当天用过工作对话）时自动领取 —— 所以每天在用豆包的成员无需发消息功能

账号来源：飞书多维表格「豆包账号列表」（tbllufe1XziXROhl，字段：账号名称/SessionId/任务对话ID/启用）
日志写入：飞书多维表格「豆包签到日志」（tblDSZn5l9hfpVPC）

用法：
  python3 doubao_checkin.py                    # 正常运行（读飞书表格）
  python3 doubao_checkin.py --status           # 只查状态，不签到不领取
  python3 doubao_checkin.py --session xxx      # 本地单账号测试（不依赖飞书表格）
  python3 doubao_checkin.py --conversations    # 列出对话（辅助找任务对话ID）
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

# ========== 常量（2026-11-29 实测自豆包网页版抓包） ==========

DOUBAO_BASE = "https://www.doubao.com"
# 客户端 UA（任务中心页面 /pc/agent-explore 仅豆包桌面版可打开，浏览器打不开；
# 对齐客户端真实流量，接口不校验 UA 但贴近真实更稳）
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.37.18")

# 任务中心活动码（抓包确认）
CAMPAIGN_GROUP_CODE = "pc_incentive_task_mvp_v3"
# 「每日完成一项工作任务」的任务码（claim 用）
WORK_TASK_ITEM_CODE = "pc_task_complete_work_task_daily"

# 公共 query 参数：缺失会返回 invalid param（实测 v3/detail 必需；msToken 单独追加）
COMMON_QUERY = (
    "version_code=20800&language=zh&device_platform=web&aid=497858"
    "&real_aid=497858&samantha_web=1&web_platform=desktop"
    "&use-olympus-account=1&region=CN&sys_region=CN"
)

# 接口端点（POST + JSON）
API_V3_DETAIL = "/alice/ug/campaign/v3/detail/"
API_LANDING_CHECKIN = "/alice/ug/campaign/landing/checkin"
API_REWARD_CLAIM = "/alice/ug/campaign/item/reward/claim/"
API_CONVERSATION_LIST = "/alice/conversation/list"

# 飞书表格（与 trae-checkin 共用同一 Base 与自建应用）
DOUBAO_ACCOUNT_TABLE = os.environ.get("FEISHU_BITABLE_DOUBAO_ACCOUNT_TABLE", "tbllufe1XziXROhl")
DOUBAO_LOG_TABLE = os.environ.get("FEISHU_BITABLE_DOUBAO_LOG_TABLE", "tblDSZn5l9hfpVPC")


# ========== 豆包 API 客户端 ==========

# msToken 缓存（按 sessionid 隔离；网关经响应头 x-ms-token 下发新值）
_ms_token_cache: dict[str, str] = {}


def doubao_headers(session_id: str) -> dict:
    # SessionId 列兼容两种格式：纯 sessionid 值 / 完整 Cookie 串（含 = 和 ; 时）。
    # 完整串带 ttwid/odin_tt/flow_user_country=CN 等，可绕过部分按 cookie 判地区的限制
    # （Actions 海外 IP 上 v3/detail 报 campaign not found 的实验修复）
    cookie = session_id if ("=" in session_id and ";" in session_id) else f"sessionid={session_id}"
    return {
        "Content-Type": "application/json",
        "Agw-Js-Conv": "str",
        "Cookie": cookie,
        "User-Agent": UA,
        "Referer": f"{DOUBAO_BASE}/pc/agent-explore?enter_method=fixed_entry",
        "Origin": DOUBAO_BASE,
    }


def api_call(session_id: str, path: str, data: dict, timeout: int = 15) -> dict:
    """
    调豆包接口：POST JSON + 公共 query + msToken（如有缓存）。
    响应头 x-ms-token 会更新缓存。返回原始 JSON（dict）。
    code==0 视为请求成功（业务幂等结果在 data.biz_error 里，由调用方判断）。
    """
    params = COMMON_QUERY
    mst = _ms_token_cache.get(session_id)
    if mst:
        params += f"&msToken={mst}"
    resp = requests.post(DOUBAO_BASE + path, headers=doubao_headers(session_id),
                         json=data, params=params, timeout=timeout)
    new_mst = resp.headers.get("x-ms-token")
    if new_mst:
        _ms_token_cache[session_id] = new_mst
    try:
        body = resp.json()
    except ValueError:
        raise RuntimeError(f"豆包接口响应异常 {path}: HTTP {resp.status_code} {resp.text[:120]}")
    if body.get("code") not in (0, "0"):
        raise RuntimeError(f"豆包接口失败 {path}: code={body.get('code')}, msg={body.get('message') or body.get('msg')}")
    return body


def get_conversations(session_id: str) -> list:
    """拉对话列表（已验证；用于找任务对话 conversation_id）"""
    body = api_call(session_id, API_CONVERSATION_LIST, {})
    return (body.get("data") or {}).get("conversation_list") or []


# ========== 业务动作 ==========

def do_signin(session_id: str, status_only: bool = False) -> dict:
    """
    每日签到（landing/checkin，幂等）。
    返回 {action: signed/checked, earned, days, error}
    """
    out = {"action": "", "earned": 0, "days": 0, "error": ""}
    # 查当前状态（v3/detail 的 daily_checkin）。
    # 海外 IP 上该接口可能报 campaign not found（活动按地区下发）——失败不阻断，
    # 继续直接调签到接口（landing/checkin 是否同样限地区待实测）
    try:
        detail = api_call(session_id, API_V3_DETAIL, {"campaign_group_code": CAMPAIGN_GROUP_CODE})
        tasks = (detail.get("data") or {}).get("tasks") or []
        signin_task = next((t for t in tasks if t.get("task_kind") == "daily_signin"), None)
        if signin_task:
            dc = signin_task.get("daily_checkin") or {}
            if dc.get("checked_in_today"):
                out["action"] = "checked"   # 今天已签（可能本轮之前已领）
                out["days"] = dc.get("continuous_days", 0)
                return out
    except Exception as e:
        out["query_error"] = f"状态查询失败(不阻断): {str(e)[:120]}"

    if status_only:
        out["action"] = "pending"
        return out

    # 执行签到：biz_params 必须是对象（传字符串会报 expected map）
    body = api_call(session_id, API_LANDING_CHECKIN, {
        "scene": "agent_explore",
        "biz_params": {"enter_method": "fixed_entry"},
        "AgwCommonParam": {},
    })
    data = body.get("data") or {}
    out["action"] = "checked" if (data.get("checked_in") or data.get("idempotent")) else "signed"
    out["earned"] = int(data.get("reward_amount") or 0)
    out["days"] = data.get("continuous_days", 0)
    return out


def task_center(session_id: str, status_only: bool = False) -> dict:
    """
    任务中心：处理「每日完成一项工作任务」（+50/天）。
    - 任务已完成待领取 → claim
    - 任务未完成 → 记录（自动发消息完成任务待二期上线）
    - 已领取 → 跳过
    """
    out = {"action": "skipped", "earned": 0, "detail": "", "error": ""}
    # v3/detail 可能因地区门禁失败（海外 IP）——不阻断签到结果，只记附注
    try:
        detail = api_call(session_id, API_V3_DETAIL, {"campaign_group_code": CAMPAIGN_GROUP_CODE})
    except Exception as e:
        out["detail"] = f"任务列表拉取失败: {str(e)[:100]}"
        return out
    tasks = (detail.get("data") or {}).get("tasks") or []
    task = next((t for t in tasks if t.get("campaign_code") == WORK_TASK_ITEM_CODE), None)
    if not task:
        out["detail"] = "任务列表中未找到「每日完成一项工作任务」"
        return out

    # task_status 枚举：3 = 已完成已领取（实测当日已做时）；其余待领取/未完成需实测细分
    status = task.get("task_status")
    task_id = str(task.get("task_id") or "")
    reward = (task.get("reward_summaries") or [{}])[0].get("reward_amount", 0)

    if status == 3:
        out["detail"] = "工作任务今日已完成已领取"
        return out

    if status_only:
        out["detail"] = f"工作任务状态 {status}（--status 模式不领取）"
        return out

    # 尝试领取（未完成时服务端会拒绝，不产生副作用）
    body = api_call(session_id, API_REWARD_CLAIM, {
        "task_id": task_id,
        "campaign_group_code": CAMPAIGN_GROUP_CODE,
        "campaign_item_code": WORK_TASK_ITEM_CODE,
    })
    data = body.get("data") or {}
    biz_err = (data.get("biz_error") or {})
    if biz_err and "已成功领取" in (biz_err.get("message") or ""):
        # 重复领取：说明之前已领过
        out["detail"] = "工作任务奖励已领取过"
        return out
    if biz_err:
        out["detail"] = f"工作任务未完成或不可领（{biz_err.get('message', '')[:40]}）；自动发消息功能待二期"
        return out

    out["action"] = "claimed"
    out["earned"] = int(reward or 0)
    out["detail"] = f"工作任务奖励 +{reward}"
    return out


def checkin_single(account: dict, status_only: bool = False) -> dict:
    """单账号完整流程：签到 + 工作任务"""
    name = account.get("name", "未知账号")
    session_id = account.get("session_id", "")
    out = {"name": name, "success": False, "earned": 0, "signin_days": 0,
           "task_detail": "", "error": ""}

    if not session_id:
        out["error"] = "SessionId 为空"
        return out

    try:
        sign = do_signin(session_id, status_only)
        out["signin_action"] = sign["action"]
        out["earned"] += sign.get("earned", 0)
        out["signin_days"] = sign.get("days", 0)
        # 状态查询失败（如海外 IP 的地区门禁）不阻断签到结果，只附注
        if sign.get("query_error"):
            out["task_detail"] = (out["task_detail"] + "; " if out["task_detail"] else "") + sign["query_error"]
        if sign.get("error"):
            out["error"] = sign["error"]

        task = task_center(session_id, status_only)
        out["earned"] += task.get("earned", 0)
        if task.get("detail"):
            out["task_detail"] = (out["task_detail"] + "; " if out["task_detail"] else "") + task["detail"]
        if task.get("error"):
            out["error"] = out["error"] or task["error"]

        out["success"] = sign["action"] in ("signed", "checked") and not out["error"]
        out["action"] = "claimed" if (sign["action"] == "signed" or task.get("action") == "claimed") else "skipped"
    except Exception as e:
        out["error"] = str(e)[:200]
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
            fields = {
                "签到时间": int(time.time() * 1000),
                "账号": r.get("name", "未知"),
                "状态": "成功" if r.get("success") else "失败",
                "本次获得额度": r.get("earned", 0) if r.get("success") else 0,
            }
            parts = []
            if r.get("signin_days"):
                parts.append(f"签到连签{r['signin_days']}天")
            if r.get("task_detail"):
                parts.append(r["task_detail"])
            if parts:
                fields["任务明细"] = "; ".join(parts)[:500]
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
        parts = [f"{mark} **{r['name']}**"]
        if r.get("earned"):
            parts.append(f"+{r['earned']} 额度")
        if r.get("signin_days"):
            parts.append(f"连签 {r['signin_days']} 天")
        if r.get("error"):
            parts.append(r["error"][:50])
        lines.append("：".join(parts))

    elements = [{
        "tag": "div",
        "text": {"tag": "lark_md", "content": "\n".join(lines)},
    }, {
        "tag": "note",
        "elements": [{"tag": "plain_text",
                      # 固定北京时间（Actions 服务器是 UTC）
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
    parser.add_argument("--status", action="store_true", help="只查状态，不签到不领取")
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
                    print(f"  {str(c.get('conversation_id',''))[:24]} | {str(c.get('name') or '')[:30]}")
            except Exception as e:
                print(f"  拉取失败: {e}")
        return 0

    results = [checkin_single(a, status_only=args.status) for a in accounts]

    print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    if args.status:
        # 查询模式不写日志、不发卡片（只读检查）
        return 0
    write_logs_to_bitable(results)
    send_feishu_notification(results)
    return 0 if all(r.get("success") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
