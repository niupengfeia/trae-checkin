#!/usr/bin/env python3
"""
豆包（Doubao）每日自动签到

接口逆向自 www.doubao.com 网页版（2026-11 实测，/alice 命名空间）：
  - 鉴权：sessionid cookie（30 天有效，过期需重新获取）；表格里也可存完整 Cookie 串
  - 两个接口已实测验证（无需 a_bogus 签名）：
      v3/detail/          查签到状态（需公共 query 参数 + Agw-Js-Conv 头）
      landing/checkin     执行签到（biz_params 必须传对象；幂等，重复调用返回 idempotent:true）
  - 签到 +200 额度/天（连续签到有里程碑奖励）
  - 任务中心（每日完成工作任务 +50）已按要求移除，只做签到

账号来源：飞书多维表格「豆包账号列表」（tbllufe1XziXROhl，字段：账号名称/SessionId/用户ID/启用）
日志写入：飞书多维表格「豆包签到日志」（tblDSZn5l9hfpVPC）

sessionid 有效期 30 天，无法自动续期（实测各接口不下发新 sessionid）；
临期（<7 天）时飞书卡片会黄色提醒，届时在装了豆包客户端的机器上
双击 doubao-collect-mac/ 或 doubao-collect-win/ 的「一键采集」重新采集即可。

用法：
  python3 doubao_checkin.py                    # 正常运行（读飞书表格）
  python3 doubao_checkin.py --status           # 只查状态，不签到、不写日志、不发卡片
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

# ========== 常量（2026-11-29 实测自豆包网页版抓包） ==========

DOUBAO_BASE = "https://www.doubao.com"
# 客户端 UA（任务中心页面 /pc/agent-explore 仅豆包桌面版可打开，浏览器打不开；
# 对齐客户端真实流量，接口不校验 UA 但贴近真实更稳）
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.37.18")

# 公共 query 参数：缺失会返回 invalid param（实测 v3/detail 必需；msToken 单独追加）
COMMON_QUERY = (
    "version_code=20800&language=zh&device_platform=web&aid=497858"
    "&real_aid=497858&samantha_web=1&web_platform=desktop"
    "&use-olympus-account=1&region=CN&sys_region=CN"
)

# 接口端点（POST + JSON）
API_LANDING_CHECKIN = "/alice/ug/campaign/landing/checkin"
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
    """拉对话列表（调试辅助：--conversations 时用）"""
    body = api_call(session_id, API_CONVERSATION_LIST, {})
    return (body.get("data") or {}).get("conversation_list") or []


# ========== 业务动作 ==========

def do_signin(session_id: str, status_only: bool = False) -> dict:
    """
    每日签到（landing/checkin，幂等）。
    签到接口本身幂等：今天已签过时返回 idempotent:true（reward_amount 是档位值，
    不是本次新得，不记额度）——无需预查状态，直接调这一个接口即可
    （也避开了 v3/detail 在海外 IP 上的地区门禁）。
    返回 {action: signed/checked, earned, days, error}
    """
    out = {"action": "", "earned": 0, "days": 0, "error": ""}

    if status_only:
        out["action"] = "pending"
        return out

    # 执行签到（2026-11-30 起服务端只认 scene=活动码；旧值 agent_explore 报
    # 710010702 system error，客户端抓包实测新 body 只有 scene 一个字段）
    body = api_call(session_id, API_LANDING_CHECKIN, {
        "scene": "pc_incentive_task_mvp_v3",
    })
    data = body.get("data") or {}
    if data.get("idempotent"):
        # 今天其实已签过：不记额度
        out["action"] = "checked"
        out["days"] = data.get("continuous_days", 0)
        return out
    out["action"] = "signed"
    out["earned"] = int(data.get("reward_amount") or 0)
    out["days"] = data.get("continuous_days", 0)
    return out


def session_days_left(session_id: str):
    """
    从 cookie 的 sid_guard 解析 sessionid 剩余有效天数。
    sid_guard 格式：sessionid|签发时间戳|有效期秒|过期GMT串（URL 编码，| 为 %7C）。
    解析不了（纯 sessionid 值、格式变化）返回 None，不影响签到流程。
    """
    import re
    from urllib.parse import unquote
    m = re.search(r"sid_guard=([^;]+)", session_id)
    if not m:
        return None
    parts = unquote(m.group(1)).split("|")
    if len(parts) >= 3:
        try:
            issued, ttl = int(parts[1]), int(parts[2])
            return (issued + ttl - time.time()) / 86400
        except ValueError:
            return None
    return None


def checkin_single(account: dict, status_only: bool = False) -> dict:
    """单账号签到流程"""
    name = account.get("name", "未知账号")
    session_id = account.get("session_id", "")
    out = {"name": name, "success": False, "earned": 0, "signin_days": 0,
           "note": "", "error": "", "days_left": None}

    if not session_id:
        out["error"] = "SessionId 为空"
        return out

    out["days_left"] = session_days_left(session_id)

    try:
        sign = do_signin(session_id, status_only)
        out["signin_action"] = sign["action"]
        out["earned"] += sign.get("earned", 0)
        out["signin_days"] = sign.get("days", 0)
        if sign.get("error"):
            out["error"] = sign["error"]

        out["success"] = sign["action"] in ("signed", "checked") and not out["error"]
        out["action"] = "claimed" if sign["action"] == "signed" else "skipped"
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
                # 三态对齐 Trae 日志表：本轮新签到=成功（记额度）、今天已签过=已签到（0）、失败=失败
                "状态": ("成功" if r.get("action") == "claimed"
                         else "已签到" if r.get("success")
                         else "失败"),
                "本次获得额度": r.get("earned", 0) if r.get("action") == "claimed" else 0,
            }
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
    # 三态：有失败=红；无失败但有 session 临期（<7 天）=黄；其余=绿
    expiring = [r for r in results
                if r.get("days_left") is not None and r["days_left"] < 7]
    if ok < total:
        icon, color = "❌", "red"
    elif expiring:
        icon, color = "⚠️", "yellow"
    else:
        icon, color = "🎉", "green"

    lines = []
    for r in results:
        mark = "✅" if r.get("success") else "❌"
        parts = [f"{mark} **{r['name']}**"]
        if r.get("action") == "claimed":
            parts.append(f"+{r['earned']} 额度")
        elif r.get("success"):
            parts.append("已签到")
        if r.get("error"):
            parts.append(r["error"][:50])
        elif r.get("days_left") is not None and r["days_left"] < 7:
            parts.append(f"⚠️ session 约 {max(int(r['days_left']), 0) + 1} 天后过期，请重跑采集包")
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
                        help="调试：列出该账号的对话列表")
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
    if all(r.get("action") == "skipped" for r in results):
        # 全部已签到（schedule 多档冗余时撞上重复运行）：静默跳过，不刷日志不刷卡片
        print("今天已全部签过（幂等），跳过日志与卡片")
        return 0
    write_logs_to_bitable(results)
    send_feishu_notification(results)
    return 0 if all(r.get("success") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
