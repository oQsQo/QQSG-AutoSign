"""微信公众平台接口测试帐号模板消息通知模块（纯标准库实现）."""

from __future__ import annotations

import datetime
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from config import PROJECT_ROOT

WX_TOKEN_URL = "https://api.weixin.qq.com/cgi-bin/token"
WX_USER_GET_URL = "https://api.weixin.qq.com/cgi-bin/user/get"
WX_TPL_LIST_URL = "https://api.weixin.qq.com/cgi-bin/template/get_all_private_template"
WX_TPL_SEND_URL = "https://api.weixin.qq.com/cgi-bin/message/template/send"


def _load_dotenv(env_path: Path | None = None) -> dict[str, str]:
    """从项目根目录 .env 文件加载环境变量（系统环境变量优先级更高）."""
    path = env_path or (PROJECT_ROOT / ".env")
    values: dict[str, str] = {}
    if path.exists():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            values[k] = v
    merged = dict(values)
    for k in (
        "WX_APPID",
        "WX_APPSecret",
        "WX_Template_Success",
        "WX_Template_Failure",
        "WX_OpenID",
    ):
        if os.environ.get(k):
            merged[k] = os.environ[k]
    return merged


def _http_get_json(url: str, params: dict[str, str] | None = None, timeout: int = 15) -> dict[str, Any]:
    full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
    with urllib.request.urlopen(full_url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _http_post_json(url: str, body: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _get_access_token(appid: str, secret: str) -> str:
    res = _http_get_json(
        WX_TOKEN_URL,
        {"grant_type": "client_credential", "appid": appid, "secret": secret},
    )
    token = str(res.get("access_token") or "")
    if not token:
        raise RuntimeError(f"获取微信 access_token 失败: errcode={res.get('errcode')}, errmsg={res.get('errmsg')}")
    return token


def _get_followers(access_token: str) -> list[str]:
    res = _http_get_json(WX_USER_GET_URL, {"access_token": access_token})
    if res.get("errcode"):
        raise RuntimeError(f"获取关注用户列表失败: errcode={res.get('errcode')}, errmsg={res.get('errmsg')}")
    return list((res.get("data") or {}).get("openid") or [])


def _get_templates(access_token: str) -> list[dict[str, Any]]:
    res = _http_get_json(WX_TPL_LIST_URL, {"access_token": access_token})
    if res.get("errcode"):
        raise RuntimeError(f"获取模板列表失败: errcode={res.get('errcode')}, errmsg={res.get('errmsg')}")
    return list(res.get("template_list") or [])


def _build_template_data(
    template_content: str,
    title: str,
    message: str | list[str],
) -> dict[str, dict[str, str]]:
    """根据模板占位符组装消息体（推荐单变量模板：详情：{{content.DATA}}）."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = (
        [str(x).strip() for x in message if str(x).strip()]
        if isinstance(message, list)
        else [ln.strip() for ln in str(message or "").splitlines() if ln.strip()]
    )
    full_text = "\r\n".join([f"{title} ({now_str})", *lines]) if lines else f"{title} ({now_str})"

    fields = re.findall(r"\{\{(\w+)\.DATA\}\}", template_content or "")
    if not fields:
        return {"content": {"value": full_text}}

    # 单变量模板（推荐）：把完整汇总直接填入这一个变量，代码端完全自由排版
    if len(fields) == 1:
        return {fields[0]: {"value": full_text}}

    # 兼容多变量模板
    body_text = "\r\n".join(lines) if lines else title
    data: dict[str, dict[str, str]] = {}
    for f in fields:
        fl = f.lower()
        if fl in ("time", "date"):
            data[f] = {"value": now_str}
        elif fl in ("title", "result", "summary"):
            data[f] = {"value": title}
        elif fl in ("content", "detail", "message", "msg", "info"):
            data[f] = {"value": body_text}

    unmatched = [f for f in fields if f not in data]
    for f, val in zip(unmatched, [title, body_text, now_str]):
        data[f] = {"value": val}
    return data


def notify(title: str, message: str | list[str], success: bool = True) -> bool:
    """通过微信公众平台接口测试帐号发送模板消息通知.

    success=True  -> 使用 .env 中的 WX_Template_Success
    success=False -> 使用 .env 中的 WX_Template_Failure（所有异常事件均走失败模板）
    """
    env = _load_dotenv()
    appid = env.get("WX_APPID", "").strip()
    secret = env.get("WX_APPSecret", "").strip()
    if not appid or not secret:
        print("[通知跳过] .env 中缺少 WX_APPID 或 WX_APPSecret")
        return False

    try:
        access_token = _get_access_token(appid, secret)

        # 1. 确定接收人 openid（优先读 .env 中的 WX_OpenID，未填则自动发给测试号所有关注者）
        raw_openids = env.get("WX_OpenID", "").strip()
        if raw_openids:
            openids = [o.strip() for o in raw_openids.split(",") if o.strip()]
        else:
            openids = _get_followers(access_token)

        if not openids:
            print("[通知失败] 测试号尚无关注用户，请先用个人微信扫描测试号二维码关注，或在 .env 配置 WX_OpenID")
            return False

        # 2. 按 success/failure 选择模板 ID 与模板原文
        templates = _get_templates(access_token)
        tpl_key = "WX_Template_Success" if success else "WX_Template_Failure"
        fallback_key = "WX_Template_Failure" if success else "WX_Template_Success"
        template_id = (env.get(tpl_key) or env.get(fallback_key) or "").strip()
        template_content = ""

        if template_id:
            for t in templates:
                if t.get("template_id") == template_id:
                    template_content = str(t.get("content") or "")
                    break
        else:
            if not templates:
                print(
                    "[通知失败] 测试号尚未创建任何消息模板，请在测试号后台新增模板："
                    "详情：{{data.DATA}}"
                )
                return False
            template_id = str(templates[0].get("template_id") or "")
            template_content = str(templates[0].get("content") or "")

        if template_content and "：" not in template_content and ":" not in template_content:
            print(
                "[通知提示] 当前模板缺少中文冒号标签前缀，新版微信可能会隐藏正文！"
                "建议改为：详情：{{data.DATA}}"
            )

        tpl_data = _build_template_data(template_content, title, message)
        send_url = f"{WX_TPL_SEND_URL}?{urllib.parse.urlencode({'access_token': access_token})}"

        ok_count = 0
        for openid in openids:
            res = _http_post_json(
                send_url,
                {
                    "touser": openid,
                    "template_id": template_id,
                    "data": tpl_data,
                },
            )
            if res.get("errcode") == 0:
                ok_count += 1
            else:
                print(
                    f"[通知失败] 发送给 {openid[:6]}*** 失败: "
                    f"errcode={res.get('errcode')}, errmsg={res.get('errmsg')}"
                )

        if ok_count > 0:
            tpl_tag = "成功模板" if success else "失败模板"
            print(f"[通知成功] 已通过微信{tpl_tag}推送给 {ok_count}/{len(openids)} 位用户")
            return True
        return False
    except Exception as exc:
        print(f"[通知异常] 微信模板消息推送失败: {exc}")
        return False
