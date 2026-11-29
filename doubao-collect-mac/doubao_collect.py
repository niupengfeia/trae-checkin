#!/usr/bin/env python3
"""
豆包账号一键采集脚本（Mac / Windows 通用）

在「装了豆包桌面客户端且已登录目标账号」的机器上运行，
自动从客户端 Cookies 数据库解密登录态，组装完整 Cookie 串，
并自动写入飞书多维表格「豆包账号列表」。

采集内容：
  - SessionId    完整 Cookie 串（含 sessionid/sid_guard/ttwid 等，30 天有效）
  - 用户ID       cookie 里的 uid_tt（稳定唯一，作为表格行匹配键）

解密链路（逆向自豆包桌面客户端，Mac 端已实测验证）：
  Mac     ：Keychain「Doubao Safe Storage」→ PBKDF2-SHA1(saltysalt, 1003, 16 字节)
            → AES-128-CBC（v10 前缀，IV=16 空格，解密后剥前 32 字节 SHA256 校验）
  Windows ：Local State 的 os_crypt.encrypted_key → DPAPI 解出 32 字节 key
            → AES-256-GCM（v10 前缀；v20 app-bound 加密暂不支持，会明确报错）

用法：
  python3 doubao_collect.py                    # 采集并自动写入飞书表格（默认）
  python3 doubao_collect.py --name 张三        # 同上；新账号或需要改名时指定账号名称
  python3 doubao_collect.py --no-push          # 只显示凭证，不写表格
  python3 doubao_collect.py --list             # 列出本机所有豆包登录态
  python3 doubao_collect.py --no-verify        # 跳过 session 在线验证

自动写入多维表格：
  凭证从同目录 feishu_config.json 读取（模板 feishu_config.example.json，
  含 App Secret，已被 .gitignore 排除），也可改用 FEISHU_* 环境变量。
  匹配规则（对齐 trae-collect 惯例）：
    ① 按「用户ID」精确匹配 → 命中则覆盖凭证（续期/换登录态场景）
    ② 表中恰有一行用户ID为空 → 自动认领回填（存量行）
    ③ 显式传 --name → 按账号名称匹配（换了豆包账号、用户ID变化时用）
    ④ 都不中 → 新建一行（首次添加；账号名称取 --name，缺省用用户ID前 8 位）

仅依赖 Python 标准库（Mac 的 AES 解密依次尝试 pycryptodome / cryptography /
openssl 命令行；Windows 走 pycryptodome，便携包已自带）。
首次运行读取 Keychain（Mac）可能弹授权框，点「始终允许」即可。
输出包含敏感凭证，仅在本机终端查看，请勿截图或粘贴到公开场合。
"""

import os
import sys
import json
import shutil
import sqlite3
import hashlib
import argparse
import tempfile
import subprocess
import urllib.request
import urllib.parse

# 豆包网页接口（与 doubao_checkin.py 同款，用于在线验证 session）
DOUBAO_BASE = "https://www.doubao.com"
API_CONVERSATION_LIST = "/alice/conversation/list"
COMMON_QUERY = (
    "version_code=20800&language=zh&device_platform=web&aid=497858"
    "&real_aid=497858&samantha_web=1&web_platform=desktop"
    "&use-olympus-account=1&region=CN&sys_region=CN"
)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.37.18")

# 飞书账号表所需字段：(字段名, 类型 1=文本 7=复选框, 属性)
DOUBAO_ACCOUNT_FIELDS = [
    ("账号名称", 1, None),
    ("SessionId", 1, None),
    ("用户ID", 1, None),
    ("启用", 7, None),
]


# ========== Cookies 数据库定位 ==========

def cookies_db_candidates() -> list:
    """本机豆包客户端 Cookies 数据库路径（按修改时间倒序，最新登录的在前）"""
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        bases = [os.path.join(home, "Library", "Application Support", "Doubao")]
    else:
        local = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        roaming = os.environ.get("APPDATA", os.path.join(home, "AppData", "Roaming"))
        bases = [os.path.join(local, "Doubao"), os.path.join(roaming, "Doubao")]
    out = []
    for base in bases:
        # Chromium 各版本布局都列上，存在哪个算哪个
        for rel in ("Default/Network/Cookies", "Default/Cookies",
                    "Profile 1/Cookies", "User Data/Default/Network/Cookies",
                    "User Data/Default/Cookies"):
            p = os.path.join(base, rel)
            if os.path.exists(p):
                out.append(p)
    out.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return out


def _copy_db(db_path: str) -> str:
    """把 Cookies 库复制到临时目录再读（避开客户端运行中的 SQLite 锁；
    -wal/-shm 一起复制，否则最近写入的 sessionid 会丢）"""
    tmpdir = tempfile.mkdtemp(prefix="doubao_cookies_")
    dst = os.path.join(tmpdir, "Cookies")
    shutil.copy2(db_path, dst)
    for suffix in ("-wal", "-shm"):
        src = db_path + suffix
        if os.path.exists(src):
            shutil.copy2(src, dst + suffix)
    return dst


# ========== 解密后端 ==========

def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16:
        return data
    n = data[-1]
    if 1 <= n <= 16 and data[-n:] == bytes([n]) * n:
        return data[:-n]
    return data


def aes_128_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """AES-128-CBC 解密（Mac v10 用），依次尝试 pycryptodome / cryptography / openssl CLI"""
    try:
        from Crypto.Cipher import AES
        return _pkcs7_unpad(AES.new(key, AES.MODE_CBC, iv).decrypt(data))
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return dec.update(data) + dec.finalize()
    except ImportError:
        pass
    try:
        out = subprocess.run(
            ["openssl", "enc", "-d", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex()],
            input=data, capture_output=True, timeout=10,
        )
        if out.returncode == 0:
            return out.stdout
        raise RuntimeError(out.stderr.decode(errors="replace").strip())
    except FileNotFoundError:
        raise RuntimeError(
            "缺少 AES 解密后端，请任装其一：\n"
            "  pip3 install pycryptodome\n"
            "  pip3 install cryptography\n"
            "  （或安装 openssl 命令行工具）"
        )


def mac_keychain_password() -> str:
    """读 Keychain「Doubao Safe Storage」（首次会弹授权框，选「始终允许」）"""
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", "Doubao Safe Storage"],
            capture_output=True, timeout=15,
        )
    except FileNotFoundError:
        raise RuntimeError("找不到 security 命令（非 Mac 环境？）")
    if out.returncode != 0:
        raise RuntimeError(
            "读取 Keychain「Doubao Safe Storage」失败：请确认本机已安装豆包客户端并至少登录过一次"
        )
    return out.stdout.decode(errors="replace").strip()


def mac_derive_key(password: str) -> bytes:
    """PBKDF2-SHA1(saltysalt, 1003, 16字节) 派生 AES key（新版密码可能为 hex，两种都试）"""
    pw = password.encode("utf-8")
    if len(pw) == 64:
        try:
            pw = bytes.fromhex(password)
        except ValueError:
            pass
    return hashlib.pbkdf2_hmac("sha1", pw, b"saltysalt", 1003, dklen=16)


def win_dpapi_key(local_state_path: str) -> bytes:
    """Windows：Local State 里 DPAPI 保护的 os_crypt key → 32 字节 AES-256 key"""
    import base64
    import ctypes
    import ctypes.wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob_from_bytes(b: bytes) -> DATA_BLOB:
        buf = ctypes.create_string_buffer(b, len(b))
        return DATA_BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    cfg = json.load(open(local_state_path, encoding="utf-8"))
    enc_key = base64.b64decode(cfg["os_crypt"]["encrypted_key"])
    if not enc_key.startswith(b"DPAPI"):
        raise ValueError("Local State 的 encrypted_key 格式异常（非 DPAPI 前缀）")
    enc_key = enc_key[len(b"DPAPI"):]

    blob_in = blob_from_bytes(enc_key)
    blob_out = DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    )
    if not ok:
        raise RuntimeError("CryptUnprotectData 失败（须在登录该豆包账号的同一 Windows 用户下运行）")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _find_local_state(db_path: str) -> str:
    """从 Cookies 库路径向上找 Local State（User Data 根下）"""
    cur = os.path.dirname(os.path.dirname(db_path))  # .../Default/Network → .../
    for base in (cur, os.path.dirname(os.path.dirname(db_path))):
        cand = os.path.join(base, "Local State")
        if os.path.exists(cand):
            return cand
    raise RuntimeError("找不到 Local State（豆包客户端目录结构异常）")


def make_decrypter(db_path: str):
    """按平台构造 cookie 解密函数：入参原始 encrypted_value，返回明文 bytes"""
    if sys.platform == "darwin":
        key = mac_derive_key(mac_keychain_password())

        def dec(v: bytes) -> bytes:
            if v[:3] != b"v10":
                raise ValueError(f"未知加密前缀 {v[:3]!r}（非 v10）")
            # IV=16 空格；解密后剥前 32 字节 SHA256 校验
            return _pkcs7_unpad(aes_128_cbc_decrypt(v[3:], key, b" " * 16))[32:]
        return dec

    # Windows
    key = win_dpapi_key(_find_local_state(db_path))

    def dec(v: bytes) -> bytes:
        if v[:3] == b"v10":
            from Crypto.Cipher import AES  # 便携包自带 pycryptodome
            nonce, payload = v[3:15], v[15:]
            return AES.new(key, AES.MODE_GCM, nonce=nonce).decrypt_and_verify(
                payload[:-16], payload[-16:])
        if v[:3] == b"v20":
            raise ValueError(
                "v20（app-bound）加密：暂不支持，请联系管理员更新采集脚本"
            )
        raise ValueError(f"未知加密前缀 {v[:3]!r}")
    return dec


# ========== 读取与组装 Cookie ==========

def read_cookies(db_path: str, decrypt) -> dict:
    """读取 doubao.com 域的全部 cookie，返回 {name: value}"""
    tmp_db = _copy_db(db_path)
    try:
        conn = sqlite3.connect(f"file:{urllib.parse.quote(tmp_db)}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT name, value, encrypted_value FROM cookies "
                "WHERE host_key LIKE '%doubao.com'",
            ).fetchall()
        finally:
            conn.close()
    finally:
        shutil.rmtree(os.path.dirname(tmp_db), ignore_errors=True)

    cookies = {}
    for name, value, enc in rows:
        v = value or ""
        if not v and enc:
            v = decrypt(enc).decode("utf-8", errors="replace")
        if name and v:
            cookies[name] = v  # 同名 cookie 以后写入的为准（新值）
    return cookies


def build_cookie_string(cookies: dict) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def session_expiry(cookies: dict):
    """从 sid_guard 解析 (签发时间戳+有效期)；解析不了返回 None"""
    guard = cookies.get("sid_guard", "")
    parts = urllib.parse.unquote(guard).split("|")
    if len(parts) >= 3:
        try:
            return int(parts[1]) + int(parts[2])
        except ValueError:
            pass
    return None


def verify_session(cookie_str: str) -> dict:
    """调 conversation/list 在线验证 session（标准库实现）"""
    body = b"{}"
    req = urllib.request.Request(
        f"{DOUBAO_BASE}{API_CONVERSATION_LIST}?{COMMON_QUERY}", data=body,
        headers={
            "Content-Type": "application/json",
            "Agw-Js-Conv": "str",
            "Cookie": cookie_str,
            "User-Agent": UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        if data.get("code") in (0, "0"):
            return {"ok": True}
        return {"ok": False, "error": f"code={data.get('code')}, msg={data.get('message')}"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:150]}


# ========== 飞书推送（复用 feishu_bitable 基础设施） ==========

def load_feishu_config() -> dict:
    """读同目录 feishu_config.json，缺失项补进环境变量（已设的环境变量优先）"""
    import pathlib
    cfg_path = pathlib.Path(__file__).resolve().parent / "feishu_config.json"
    if not cfg_path.exists():
        return {}
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        print(f"⚠️  feishu_config.json 解析失败: {e}")
        return {}
    loaded = {}
    for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET",
                "FEISHU_BITABLE_APP_TOKEN", "FEISHU_BITABLE_DOUBAO_ACCOUNT_TABLE"):
        val = str(cfg.get(key, "")).strip()
        if val and not os.environ.get(key):
            os.environ[key] = val
            loaded[key] = val
    return loaded


def push_to_bitable(cookie_str: str, user_id: str, name: str = "") -> bool:
    """把采集值写入飞书「豆包账号列表」，匹配规则见文件头注释"""
    load_feishu_config()

    # Windows 便携版 Python（embeddable）带 ._pth 时不把脚本目录加进 sys.path，手动补
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    if pkg_dir not in sys.path:
        sys.path.insert(0, pkg_dir)

    try:
        from feishu_bitable import FeishuBitable, _extract_text
    except ImportError as e:
        print(f"❌ 写入多维表格需要同目录 feishu_bitable.py: {e}")
        return False

    table_id = os.environ.get("FEISHU_BITABLE_DOUBAO_ACCOUNT_TABLE", "").strip()
    if not table_id:
        print("❌ 缺少飞书表格配置（FEISHU_BITABLE_DOUBAO_ACCOUNT_TABLE）")
        print("   配置方法：把 feishu_config.example.json 复制为 feishu_config.json，填入 4 个参数")
        return False

    try:
        bitable = FeishuBitable()

        # 补齐缺失字段
        existing = {f["field_name"] for f in bitable.list_fields(table_id)}
        for field_name, field_type, property_ in DOUBAO_ACCOUNT_FIELDS:
            if field_name not in existing:
                print(f"  ➕ 补建字段「{field_name}」")
                try:
                    bitable.create_field(table_id, field_name, field_type, property_)
                except Exception as e:
                    print(f"     [警告] 创建失败: {e}")

        # 匹配已有行：① 用户ID精确匹配 ② 唯一空用户ID行认领 ③ --name 按名称匹配
        record_id = ""
        row_name = ""
        empty_uid_rows = []
        for rec in bitable.list_records(table_id):
            f = rec.get("fields", {})
            uid = _extract_text(f.get("用户ID"))
            if uid == user_id and uid:
                record_id = rec.get("record_id", "")
                row_name = _extract_text(f.get("账号名称"))
                break
            if not uid:
                empty_uid_rows.append((rec.get("record_id", ""),
                                       _extract_text(f.get("账号名称"))))
        if not record_id and len(empty_uid_rows) == 1:
            record_id, row_name = empty_uid_rows[0]  # 存量行：自动认领回填用户ID
        if not record_id and name:
            for rec in bitable.list_records(table_id):
                f = rec.get("fields", {})
                if _extract_text(f.get("账号名称")) == name:
                    record_id = rec.get("record_id", "")
                    row_name = name
                    break

        fields = {
            "SessionId": cookie_str,
            "用户ID": user_id,
            "启用": True,
        }

        if record_id:
            if name:  # 只有显式传 --name 才更新账号名称
                fields["账号名称"] = name
                row_name = name
            bitable.update_record(table_id, record_id, fields)
            print(f"✅ 已更新多维表格账号「{row_name}」（用户ID: {user_id}）")
        else:
            row_name = name or user_id[:8]
            fields["账号名称"] = row_name
            bitable.create_record(table_id, fields)
            print(f"🆕 表格中无此用户ID，已新建账号行「{row_name}」（用户ID: {user_id}）")
            if not name:
                print("    ⚠️  新行账号名称暂用用户ID前 8 位，建议加 --name 人名重跑，或到表格中直接改名")
        return True
    except Exception as e:
        print(f"❌ 写入多维表格失败: {e}")
        return False


# ========== 主流程 ==========

def _collect_one(db_path: str, decrypt) -> dict:
    cookies = read_cookies(db_path, decrypt)
    if "sessionid" not in cookies:
        raise ValueError("该登录态无 sessionid（未登录或已退出）")
    if "uid_tt" not in cookies:
        raise ValueError("该登录态无 uid_tt（无法确定用户ID）")
    return cookies


def main() -> int:
    parser = argparse.ArgumentParser(description="豆包账号一键采集")
    parser.add_argument("--list", action="store_true", help="仅列出本机所有豆包登录态")
    parser.add_argument("--no-verify", action="store_true", help="跳过 session 在线验证")
    parser.add_argument("--no-push", action="store_true", help="只显示凭证，不写入飞书多维表格")
    parser.add_argument("--name", default="", help="账号显示名（新账号或改名时填；老账号按用户ID自动匹配）")
    args = parser.parse_args()

    candidates = cookies_db_candidates()
    if not candidates:
        print("❌ 未找到豆包客户端的 Cookies 数据库")
        print("   请确认本机已安装豆包桌面客户端并登录目标账号")
        return 1

    try:
        decrypt = make_decrypter(candidates[0])
    except Exception as e:
        print(f"❌ 构造解密后端失败: {e}")
        return 1

    if args.list:
        print(f"本机共 {len(candidates)} 个豆包 Cookies 库：\n")
        for i, p in enumerate(candidates):
            try:
                cookies = _collect_one(p, decrypt)
                exp = session_expiry(cookies)
                left = (exp - __import__("time").time()) / 86400 if exp else None
                left_s = f"{left:.0f} 天" if left is not None else "未知"
                print(f"  [{i}] {p}")
                print(f"      uid_tt: {cookies['uid_tt'][:12]}...  session 剩余: {left_s}")
            except Exception as e:
                print(f"  [{i}] {p}\n      读取失败: {e}")
        return 0

    cookies = None
    used_path = ""
    for p in candidates:
        try:
            cookies = _collect_one(p, decrypt)
            used_path = p
            break
        except Exception as e:
            print(f"[跳过] {p}: {e}")
    if cookies is None:
        print("❌ 所有登录态读取失败，请先在豆包客户端中登录目标账号")
        return 1

    cookie_str = build_cookie_string(cookies)
    user_id = cookies["uid_tt"]
    exp = session_expiry(cookies)
    import time as _t
    import datetime
    left = (exp - _t.time()) / 86400 if exp else None

    verify = None if args.no_verify else verify_session(cookie_str)

    print("=" * 60)
    print("  豆包账号信息采集")
    print("=" * 60)
    print(f"客户端Cookies库: {used_path}")
    print(f"用户ID (uid_tt): {user_id}")
    if exp:
        print(f"session 到期: {datetime.datetime.fromtimestamp(exp):%Y-%m-%d %H:%M}"
              f"（剩余 {left:.0f} 天）")
    print()
    print("── 验证 ──")
    if verify is None:
        print("  （已跳过在线验证）")
    elif verify.get("ok"):
        print("  [✓] session 有效（conversation/list 验证通过）")
    else:
        print(f"  [✗] session 验证失败: {verify.get('error', '')}")
        print("      可能登录态已过期，请在豆包客户端中重新登录后再运行本脚本")
    print()

    if args.no_push:
        print("💡 提示：本脚本默认自动写入多维表格（按用户ID匹配行），加 --no-push 可只查看不写入")
    else:
        if verify is not None and not verify.get("ok"):
            print("  [✗] session 无效，已跳过写入（请在豆包客户端重新登录后再采集）")
            return 1
        print("── 写入多维表格 ──")
        if not push_to_bitable(cookie_str, user_id, args.name.strip()):
            return 1
    print()
    print("⚠️  以上值包含敏感凭证，仅写入自己的多维表格，请勿外传。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
