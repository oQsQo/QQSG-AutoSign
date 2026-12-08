"""QQ 互联 OAuth 2.0 扫码登录与会话校验模块.

完整复现官方 Milo-Next SDK (`Milo.loginByQQConnect` / `Milo.mobileLoginByQQConnect`) 的标准流程:
1. GET  https://xui.ptlogin2.qq.com/cgi-bin/xlogin         -> 获取 pt_login_sig
2. GET  https://ssl.ptlogin2.qq.com/ptqrshow               -> 获取二维码 PNG 与 qrsig
3. GET  https://ssl.ptlogin2.qq.com/ptqrlogin              -> 轮询扫码确认状态，拿到 check_sig URL
4. GET  <check_sig_url>                                    -> 在 graph.qq.com 写入 uin / p_skey
5. POST https://graph.qq.com/oauth2.0/authorize            -> 提交 OAuth 2.0 授权，从 302 Location 获取 code
6. GET  https://ams.game.qq.com/ams/userLoginSvr?a=qcCodeToOpenId -> 换取 openid / access_token / refresh_token
"""

from __future__ import annotations

import http.cookiejar
import json
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

from config import (
    ACT_PAGE_URL,
    DESKTOP_UA,
    MOBILE_UA,
    PROJECT_ROOT,
    PTLOGIN_APPID,
    PTLOGIN_DAID,
    PTLOGIN_LOGIN_JUMP,
    QQ_CONNECT_APPID,
    QQ_CONNECT_AUTH_REDIRECT_URI,
    QQ_CONNECT_REDIRECT_URI,
    QQ_CONNECT_SCOPE,
    USER_LOGIN_SVR_URL,
    QQSession,
)
from qr import render_qr_terminal, save_qr_png


class AuthError(RuntimeError):
    """QQ 认证或登录态异常."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """阻止自动跟随 30x 跳转，以便直接读取 OAuth Location 中的 code."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def hash33(s: str) -> int:
    """ptlogin2 的 ptqrtoken 计算算法 (DJB / hash33 变体)."""
    e = 0
    for ch in s:
        e += (e << 5) + ord(ch)
    return e & 0x7FFFFFFF


def calc_g_tk(s: str, default: str = "") -> int:
    """腾讯系 g_tk / ameCSRFToken 计算算法."""
    val = s or default
    h = 5381
    for ch in val:
        h += (h << 5) + ord(ch)
    return h & 0x7FFFFFFF


def parse_jsonp(text: str) -> dict[str, Any]:
    """解析腾讯接口返回的 JSONP（含 try{cb({...});}catch(e){}）或纯 JSON 字符串."""
    text = text.strip()
    if not text:
        raise ValueError("接口返回空响应")
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    m = re.search(r"\(\s*(\{.*\})\s*\)", text, re.DOTALL)
    if m:
        try:
            obj, _ = decoder.raw_decode(m.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    idx = 0
    while True:
        idx = text.find("{", idx)
        if idx == -1:
            break
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx += 1

    raise ValueError(f"无法从响应中解析 JSON: {text[:200]}")


def parse_ptui_cb(text: str) -> list[str]:
    """解析 ptuiCB('66','0','','0','二维码未失效。', '') 返回字段列表."""
    m = re.search(r"ptuiCB\((.*)\)", text.strip(), re.DOTALL)
    if not m:
        raise AuthError(f"无法解析 ptqrlogin 响应: {text[:200]}")
    return re.findall(r"'([^']*)'", m.group(1))


def _get_cookie(cj: http.cookiejar.CookieJar, name: str, domain_hint: str = "") -> str:
    """从 CookieJar 提取指定 Cookie，优先匹配 domain_hint."""
    fallback = ""
    for c in cj:
        if c.name == name and c.value:
            if domain_hint and domain_hint in (c.domain or ""):
                return c.value
            fallback = c.value
    return fallback


def _extract_uin_number(raw_uin: str) -> str:
    m = re.search(r"(\d+)", raw_uin or "")
    return m.group(1).lstrip("0") if m else ""


def _open_image_macos(path: Path) -> None:
    if sys.platform == "darwin":
        try:
            subprocess.Popen(
                ["open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass


def _build_oauth_authorize_url(state: str = "STATE") -> str:
    return "https://graph.qq.com/oauth2.0/authorize?" + urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": QQ_CONNECT_APPID,
            "redirect_uri": QQ_CONNECT_AUTH_REDIRECT_URI,
            "scope": QQ_CONNECT_SCOPE,
            "state": state,
        }
    )


def _exchange_code_to_session(code: str, uin: str, nick_name: str) -> QQSession:
    """调用官方 userLoginSvr?a=qcCodeToOpenId 将 OAuth code 换取 openid & access_token."""
    callback = f"milo_qc_{random.randint(10000, 99999)}"
    url = USER_LOGIN_SVR_URL + "?" + urllib.parse.urlencode(
        {
            "a": "qcCodeToOpenId",
            "qc_code": code,
            "appid": QQ_CONNECT_APPID,
            "redirect_uri": QQ_CONNECT_REDIRECT_URI,
            "callback": callback,
        }
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": MOBILE_UA,
            "Referer": ACT_PAGE_URL,
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")

    data = parse_jsonp(raw)
    if str(data.get("iRet")) != "0":
        raise AuthError(
            f"qcCodeToOpenId 换取凭证失败: iRet={data.get('iRet')}, sMsg={data.get('sMsg')}"
        )

    openid = str(data.get("openid", "")).strip()
    access_token = str(data.get("access_token", "")).strip()
    if not openid or not access_token:
        raise AuthError(f"qcCodeToOpenId 返回缺少 openid/access_token: {data}")

    expires_in = int(data.get("expires_in") or 86400)
    return QQSession(
        uin=uin,
        acctype="qc",
        appid=QQ_CONNECT_APPID,
        openid=openid,
        access_token=access_token,
        refresh_token=str(data.get("refresh_token", "") or ""),
        nickName=nick_name,
        expires_in=expires_in,
        expires_time=int(time.time()) + expires_in,
    )


def login_by_qr(
    qr_file: Optional[Path] = None,
    open_qr: bool = False,
    no_terminal_qr: bool = False,
    timeout_seconds: int = 180,
) -> QQSession:
    """执行完整 QQ 手机扫码登录并返回 QQSession."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", DESKTOP_UA)]

    state = "STATE"
    auth_page_url = _build_oauth_authorize_url(state=state)
    qr_output = qr_file or (PROJECT_ROOT / "qr.png")

    # 预访问 authorize 页，读取默认勾选的 openapi 权限项
    openapi_ids = ["1010"]
    try:
        auth_html = opener.open(auth_page_url, timeout=15).read().decode("utf-8", errors="ignore")
        found = re.findall(r'name="api_choose"[^>]*value="(\d+)"', auth_html)
        if found:
            openapi_ids = found
    except Exception:
        pass

    deadline = time.time() + timeout_seconds

    while True:
        # 1. 初始化 xlogin 获取 pt_login_sig
        xlogin_url = "https://xui.ptlogin2.qq.com/cgi-bin/xlogin?" + urllib.parse.urlencode(
            {
                "appid": PTLOGIN_APPID,
                "daid": PTLOGIN_DAID,
                "style": "33",
                "login_text": "登录",
                "hide_title_bar": "1",
                "hide_border": "1",
                "target": "self",
                "s_url": PTLOGIN_LOGIN_JUMP,
                "pt_3rd_aid": QQ_CONNECT_APPID,
                "theme": "2",
            }
        )
        opener.open(xlogin_url, timeout=15).read()
        login_sig = _get_cookie(cj, "pt_login_sig")

        # 2. 获取二维码图片与 qrsig
        qr_url = "https://ssl.ptlogin2.qq.com/ptqrshow?" + urllib.parse.urlencode(
            {
                "appid": PTLOGIN_APPID,
                "e": "2",
                "l": "M",
                "s": "3",
                "d": "72",
                "v": "4",
                "t": str(random.random()),
                "daid": PTLOGIN_DAID,
                "pt_3rd_aid": QQ_CONNECT_APPID,
            }
        )
        qr_bytes = opener.open(qr_url, timeout=15).read()
        qrsig = _get_cookie(cj, "qrsig")
        if not qrsig:
            raise AuthError("未能从 ptqrshow 响应获取到 qrsig Cookie")

        ptqrtoken = hash33(qrsig)
        save_qr_png(qr_bytes, qr_output)

        print("\n" + "=" * 54)
        print("请使用【手机 QQ】扫描下方二维码授权登录")
        print(f"二维码图片也已保存至: {qr_output}")
        print("=" * 54)
        if not no_terminal_qr:
            try:
                print(render_qr_terminal(qr_bytes, invert=True))
            except Exception as exc:
                print(f"[提示] 终端渲染二维码失败({exc})，请直接打开图片扫码: {qr_output}")
        if open_qr:
            _open_image_macos(qr_output)

        # 3. 轮询 ptqrlogin 状态
        last_status = ""
        check_sig_url = ""
        nickname = ""

        while time.time() < deadline:
            poll_url = "https://ssl.ptlogin2.qq.com/ptqrlogin?" + urllib.parse.urlencode(
                {
                    "u1": PTLOGIN_LOGIN_JUMP,
                    "ptqrtoken": str(ptqrtoken),
                    "ptredirect": "0",
                    "h": "1",
                    "t": "1",
                    "g": "1",
                    "from_ui": "1",
                    "ptlang": "2052",
                    "action": f"0-0-{int(time.time() * 1000)}",
                    "js_ver": "24081216",
                    "js_type": "1",
                    "login_sig": login_sig,
                    "pt_uistyle": "40",
                    "aid": PTLOGIN_APPID,
                    "daid": PTLOGIN_DAID,
                    "pt_3rd_aid": QQ_CONNECT_APPID,
                }
            )
            poll_req = urllib.request.Request(
                poll_url,
                headers={"Referer": "https://xui.ptlogin2.qq.com/"},
            )
            poll_text = opener.open(poll_req, timeout=15).read().decode("utf-8", errors="ignore")
            parts = parse_ptui_cb(poll_text)
            status = parts[0] if len(parts) > 0 else ""
            msg = parts[4] if len(parts) > 4 else ""

            if status != last_status:
                if status == "66":
                    print("[等待扫码] 二维码有效，等待手机 QQ 扫描...")
                elif status == "67":
                    print("[已扫码] 请在手机 QQ 上点击【确认登录】...")
                elif status == "65":
                    print("[二维码已过期] 正在自动刷新新二维码...")
                elif status == "68":
                    raise AuthError(f"用户拒绝/取消了本次登录: {msg}")
                last_status = status

            if status == "0":
                check_sig_url = parts[2] if len(parts) > 2 else ""
                nickname = parts[5] if len(parts) > 5 else ""
                print(f"[扫码确认成功] QQ 昵称: {nickname or '(未知)'}，正在完成 QQ 互联 OAuth 授权...")
                break
            if status == "65":
                break
            if status not in ("66", "67"):
                raise AuthError(f"扫码登录异常 (status={status}): {msg} | raw={poll_text}")

            time.sleep(2)
        else:
            raise AuthError(f"等待扫码超时（>{timeout_seconds}秒）")

        if check_sig_url:
            break

    # 4. 访问 check_sig，在 graph.qq.com 域写入 p_skey / uin
    opener.open(check_sig_url, timeout=15).read()
    p_skey = _get_cookie(cj, "p_skey", domain_hint="graph.qq.com") or _get_cookie(cj, "skey")
    raw_uin = _get_cookie(cj, "p_uin", domain_hint="graph.qq.com") or _get_cookie(cj, "uin")
    uin = _extract_uin_number(raw_uin)

    if not p_skey:
        raise AuthError("check_sig 后未获取到 graph.qq.com 的 p_skey，无法完成 OAuth 授权")

    # 5. 提交 POST https://graph.qq.com/oauth2.0/authorize 获取一次性授权 code
    no_redirect_opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        _NoRedirectHandler(),
    )
    form_data = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": QQ_CONNECT_APPID,
            "redirect_uri": QQ_CONNECT_AUTH_REDIRECT_URI,
            "scope": QQ_CONNECT_SCOPE,
            "state": state,
            "switch": "",
            "from_ptlogin": "1",
            "src": "1",
            "update_auth": "1",
            "openapi": "_".join(openapi_ids),
            "g_tk": str(calc_g_tk(p_skey)),
            "auth_time": str(int(time.time() * 1000)),
            "ui": str(uuid.uuid4()).upper(),
        }
    ).encode("utf-8")

    auth_req = urllib.request.Request(
        "https://graph.qq.com/oauth2.0/authorize",
        data=form_data,
        headers={
            "User-Agent": DESKTOP_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://graph.qq.com",
            "Referer": auth_page_url,
        },
        method="POST",
    )

    location = ""
    body = ""
    try:
        with no_redirect_opener.open(auth_req, timeout=15) as resp:
            location = resp.headers.get("Location", "")
            body = resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as err:
        if err.code in (301, 302, 303, 307, 308):
            location = err.headers.get("Location", "")
        else:
            raise AuthError(f"OAuth 授权请求返回 HTTP {err.code}") from err

    code = ""
    if location:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
        code = (qs.get("code") or [""])[0]
    if not code and body:
        m = re.search(r"[?&]code=([A-Za-z0-9]+)", body)
        if m:
            code = m.group(1)

    if not code:
        raise AuthError(
            f"OAuth 授权未返回 code（Location={location!r}，可能触发风控或需要重新授权）"
        )

    # 6. 调用官方 qcCodeToOpenId 换取 openid / access_token
    session = _exchange_code_to_session(code=code, uin=uin, nick_name=nickname)

    # 登录完成后清理临时二维码图片
    try:
        if qr_file is None and qr_output.exists():
            qr_output.unlink()
    except OSError:
        pass

    return session


def unquote_text(text: str, max_rounds: int = 3) -> str:
    """递归解码腾讯接口中单次或双重 URL 编码的中文文本."""
    val = str(text or "")
    for _ in range(max_rounds):
        decoded = urllib.parse.unquote(val)
        if decoded == val:
            break
        val = decoded
    return val


def check_login_status(session: QQSession) -> dict[str, Any]:
    """调用官方 ams.game.qq.com/ams/userLoginSvr 校验当前登录态是否有效."""
    callback = f"milo_chk_{random.randint(10000, 99999)}"
    params = {
        "acctype": session.acctype,
        "appid": session.appid,
        "openid": session.openid,
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "callback": callback,
    }
    url = USER_LOGIN_SVR_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": MOBILE_UA,
            "Referer": ACT_PAGE_URL,
            "Cookie": session.to_cookie_header(),
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    data = parse_jsonp(raw)
    if data.get("nickName"):
        data["nickName"] = unquote_text(str(data["nickName"]))
    return data


def import_session_from_cookie_str(
    cookie_str: str,
    expires_in: int = 86400 * 30,
) -> QQSession:
    """从浏览器/抓包复制的 Cookie 字符串解析并构造 QQSession（兜底登录方式）."""
    kv: dict[str, str] = {}
    for item in cookie_str.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            kv[k.strip()] = v.strip()

    openid = kv.get("openid", "")
    access_token = kv.get("access_token", "")
    if not openid or not access_token:
        raise AuthError("Cookie 中缺少必需字段 openid 或 access_token")

    uin = _extract_uin_number(kv.get("uin", "") or kv.get("p_uin", ""))
    return QQSession(
        uin=uin,
        acctype=kv.get("acctype", "qc") or "qc",
        appid=kv.get("appid", QQ_CONNECT_APPID) or QQ_CONNECT_APPID,
        openid=openid,
        access_token=access_token,
        refresh_token=kv.get("refresh_token", ""),
        expires_in=expires_in,
        expires_time=int(time.time()) + expires_in,
    )
