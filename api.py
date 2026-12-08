"""QQ三国公众号签到活动 AMS / Milo-IDE 后端接口客户端."""

from __future__ import annotations

import datetime
import json
import random
import string
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from config import (
    ACT_DESC_URL,
    ACT_ID,
    ACT_PAGE_URL,
    AMS_AME_URL,
    FLOW_QUERY_BIND_AREA,
    IDE_API_URL,
    IDE_FLOW_CLAIM,
    IDE_FLOW_INIT,
    IDE_FLOW_SIGN,
    MOBILE_UA,
    REWARD_MILESTONES,
    SDID,
    SERVICE_DEPARTMENT,
    SERVICE_TYPE,
    QQSession,
)
from auth import calc_g_tk, check_login_status, unquote_text


@dataclass
class BindAreaInfo:
    """已绑定的游戏大区与角色信息."""

    area_id: str = ""
    area_name: str = ""
    role_id: str = ""
    role_name: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class SignStatus:
    """当月签到进度与奖励领取状态."""

    month_days: int = 0
    signed_today: bool = False
    claimed_milestones: dict[int, bool] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class SignResult:
    """单次签到执行结果."""

    ok: bool
    already_signed: bool
    month_days: int
    message: str
    reward_name: str = ""
    reward_day: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


def build_milo_tag(flow_id: str, service_type: str = SERVICE_TYPE, act_id: str = ACT_ID) -> str:
    """生成与 Milo-Next SDK (`serialNum`) 格式一致的请求流水号."""
    now = datetime.datetime.now().strftime("%m%d%H%M%S")
    chars = string.digits + string.ascii_uppercase + string.ascii_lowercase
    rand_str = "".join(random.choice(chars) for _ in range(6))
    return f"AMS-{service_type}-{now}-{rand_str}-{act_id}-{flow_id}"


def fetch_activity_desc() -> dict[str, Any]:
    """拉取活动配置 gmi_act.desc.js，用于验证活动是否仍在有效期内."""
    req = urllib.request.Request(
        ACT_DESC_URL,
        headers={"User-Agent": MOBILE_UA, "Referer": ACT_PAGE_URL},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


class QQSGSignClient:
    """QQ三国签到页面 (`a20240429gzhqd`, actId=638986) API 客户端."""

    def __init__(self, session: QQSession, timeout: int = 15) -> None:
        self.session = session
        self.timeout = timeout

    def _base_headers(self) -> dict[str, str]:
        return {
            "User-Agent": MOBILE_UA,
            "Referer": ACT_PAGE_URL,
            "Origin": "https://sg.qq.com",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": self.session.to_cookie_header(),
        }

    def verify_login(self) -> tuple[bool, dict[str, Any]]:
        """校验登录态是否仍被腾讯服务器接受."""
        res = check_login_status(self.session)
        is_ok = str(res.get("errorCode")) == "0" and bool(res.get("isLogin"))
        return is_ok, res

    def _post_ams(self, flow_id: str, extra: dict[str, str] | None = None) -> dict[str, Any]:
        """调用 AMS 经典接口 (x8m8.ams.game.qq.com/ams/ame/amesvr)."""
        url = AMS_AME_URL + "?" + urllib.parse.urlencode(
            {
                "sServiceType": SERVICE_TYPE,
                "iActivityId": ACT_ID,
                "sServiceDepartment": SERVICE_DEPARTMENT,
                "sSDID": SDID,
            }
        )
        payload: dict[str, str] = {
            "sServiceType": SERVICE_TYPE,
            "iActivityId": ACT_ID,
            "sServiceDepartment": SERVICE_DEPARTMENT,
            "iFlowId": flow_id,
            "g_tk": str(calc_g_tk("", default="a1b2c3")),
            "e_code": "0",
            "g_code": "0",
            "eas_url": ACT_PAGE_URL,
            "eas_refer": "",
            "sMiloTag": build_milo_tag(flow_id),
        }
        if extra:
            payload.update(extra)

        req = urllib.request.Request(
            url,
            data=urllib.parse.urlencode(payload).encode("utf-8"),
            headers=self._base_headers(),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="ignore"))

    def _post_ide(
        self,
        flow_cfg: dict[str, str],
        extra: dict[str, str] | None = None,
        max_retries: int = 10,
    ) -> dict[str, Any]:
        """调用 Milo-IDE 活动接口 (comm.ams.game.qq.com/ide/)，遇到 110001 限频自动指数退避重试."""
        last_res: dict[str, Any] = {}
        for attempt in range(max_retries + 1):
            payload: dict[str, str] = {
                "iChartId": flow_cfg["chart_id"],
                "iSubChartId": flow_cfg["chart_id"],
                "sIdeToken": flow_cfg["ide_token"],
                "sMiloTag": build_milo_tag(flow_cfg["gmi_flow_id"]),
                "e_code": "0",
                "g_code": "0",
                "eas_url": ACT_PAGE_URL,
                "eas_refer": "",
            }
            if extra:
                payload.update(extra)

            req = urllib.request.Request(
                IDE_API_URL,
                data=urllib.parse.urlencode(payload).encode("utf-8"),
                headers=self._base_headers(),
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                last_res = json.loads(resp.read().decode("utf-8", errors="ignore"))

            outer_ret = str(last_res.get("iRet", last_res.get("ret", "")))
            if outer_ret != "110001" or attempt >= max_retries:
                return last_res

            wait_sec = min(2**attempt, 60) + random.uniform(0.0, 1.0)
            print(
                f"[限频] {flow_cfg['name']} 触发频率限制 (110001)，"
                f"{wait_sec:.1f} 秒后重试 ({attempt + 1}/{max_retries})..."
            )
            time.sleep(wait_sec)

        return last_res

    def query_bind_area(self) -> tuple[int, str, BindAreaInfo | None]:
        """查询当前 QQ 号绑定的《QQ三国》大区与角色 (flow 1035202)."""
        res = self._post_ams(FLOW_QUERY_BIND_AREA, {"query": "true"})
        flow_ret = res.get("flowRet") or {}
        ret_code = int(res.get("ret", flow_ret.get("iRet", -1)))
        msg = str(flow_ret.get("sMsg") or res.get("msg") or "")

        if ret_code != 0:
            return ret_code, msg, None

        # 解析 modRet.jData.data (格式形如 "area=1&areaName=xxx&roleId=xxx&roleName=xxx")
        mod_ret = res.get("modRet") or {}
        jdata = mod_ret.get("jData") or {}
        raw_str = jdata.get("data", "")
        parsed: dict[str, str] = {}
        if isinstance(raw_str, str) and "=" in raw_str:
            for k, vals in urllib.parse.parse_qs(raw_str, keep_blank_values=True).items():
                parsed[k] = unquote_text(vals[0]) if vals else ""
        elif isinstance(raw_str, dict):
            parsed = {str(k): unquote_text(str(v)) for k, v in raw_str.items()}

        info = BindAreaInfo(
            area_id=parsed.get("area", parsed.get("Farea", "")),
            area_name=unquote_text(parsed.get("areaName", parsed.get("FareaName", ""))),
            role_id=parsed.get("roleId", parsed.get("FroleId", "")),
            role_name=unquote_text(parsed.get("roleName", parsed.get("FroleName", ""))),
            raw=res,
        )
        if not info.area_name and not info.role_name and not info.role_id:
            return 99998, "尚未绑定游戏大区与角色", None
        return 0, msg or "ok", info

    def query_sign_status(self) -> tuple[int, str, SignStatus | None]:
        """初始化查询当月累计签到天数、今日是否已签到及各档奖励领取情况 (flow 288091)."""
        res = self._post_ide(IDE_FLOW_INIT)
        outer_ret = int(res.get("iRet", res.get("ret", -1)))
        if outer_ret != 0:
            return outer_ret, str(res.get("sMsg") or res.get("msg") or "查询失败"), None

        jdata = res.get("jData") or (res.get("details") or {}).get("jData") or {}
        inner_ret = int(jdata.get("iRet", 0))
        if inner_ret != 0:
            return inner_ret, str(jdata.get("sMsg") or "查询异常"), None

        ticket_raw = jdata.get("ticket", 0)
        try:
            month_days = int(ticket_raw)
        except (TypeError, ValueError):
            month_days = 0

        hold = jdata.get("hold") or {}
        sign_hold = hold.get("sign") or {}
        signed_today = int(sign_hold.get("iUsedNum", 0) or 0) > 0

        claimed: dict[int, bool] = {}
        for day in REWARD_MILESTONES:
            day_hold = hold.get(f"day{day}") or {}
            claimed[day] = int(day_hold.get("iUsedNum", 0) or 0) > 0

        return (
            0,
            "ok",
            SignStatus(
                month_days=month_days,
                signed_today=signed_today,
                claimed_milestones=claimed,
                raw=res,
            ),
        )

    def do_sign(self) -> SignResult:
        """执行每日签到 (flow 288092)."""
        res = self._post_ide(IDE_FLOW_SIGN)
        outer_ret = int(res.get("iRet", res.get("ret", -1)))
        if outer_ret != 0:
            msg = str(res.get("sMsg") or res.get("msg") or "签到请求失败")
            return SignResult(
                ok=False,
                already_signed=False,
                month_days=0,
                message=f"[{outer_ret}] {msg}",
                raw=res,
            )

        jdata = res.get("jData") or (res.get("details") or {}).get("jData") or {}
        inner_ret = int(jdata.get("iRet", -1))
        try:
            ticket = int(jdata.get("ticket", 0))
        except (TypeError, ValueError):
            ticket = 0

        if inner_ret == 0 and ticket >= 1:
            reward_name = str(jdata.get("packageName", "") or "")
            try:
                reward_day = int(jdata.get("day", 0) or 0)
            except (TypeError, ValueError):
                reward_day = 0
            return SignResult(
                ok=True,
                already_signed=False,
                month_days=ticket,
                message="恭喜，今日签到成功！",
                reward_name=reward_name,
                reward_day=reward_day,
                raw=res,
            )

        smsg = str(jdata.get("sMsg") or res.get("sMsg") or "签到未成功")
        already = "已签到" in smsg or "上限" in smsg or "重复" in smsg
        return SignResult(
            ok=already,
            already_signed=already,
            month_days=ticket,
            message=smsg,
            raw=res,
        )

    def claim_reward(self) -> tuple[bool, str, dict[str, Any]]:
        """手动触发领奖接口 (flow 288093，通常签到达成档位时会自动发奖)."""
        res = self._post_ide(IDE_FLOW_CLAIM)
        outer_ret = int(res.get("iRet", res.get("ret", -1)))
        if outer_ret != 0:
            return False, f"[{outer_ret}] {res.get('sMsg') or res.get('msg') or '领奖失败'}", res

        jdata = res.get("jData") or (res.get("details") or {}).get("jData") or {}
        inner_ret = int(jdata.get("iRet", -1))
        pkg = jdata.get("packageName")
        day = jdata.get("day", 0)
        if inner_ret == 0 and isinstance(pkg, str) and pkg and int(day or 0) >= 1:
            return True, f"领取第 {day} 天累计奖励成功：{pkg}（请到游戏内邮件查收）", res
        return False, str(jdata.get("sMsg") or "当前没有可额外领取的累计奖励"), res
