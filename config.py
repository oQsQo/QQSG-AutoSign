"""活动常量配置与本地会话存储管理."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

# ==================== 活动与接口常量 ====================
ACT_PAGE_URL = "https://sg.qq.com/cp/a20240429gzhqd/index.html"
ACT_DESC_URL = "https://sg.qq.com/comm-htdocs/js/ams/actDesc/986/638986/gmi_act.desc.js"

ACT_ID = "638986"
SERVICE_TYPE = "sg"
SERVICE_DEPARTMENT = "group_g"
SDID = "1d027a5da7ec7edea26e5dfff6243ff2"

# QQ 互联 OAuth 2.0 (来自 act.js -> Milo.mobileLoginByQQConnect)
QQ_CONNECT_APPID = "101491592"
QQ_CONNECT_SCOPE = "get_user_info"
QQ_CONNECT_REDIRECT_URI = "https://milo.qq.com/comm-htdocs/login/qc_redirect.html"
QQ_CONNECT_AUTH_REDIRECT_URI = (
    "https://milo.qq.com/comm-htdocs/login/qc_redirect.html"
    "?parent_domain=https%3A%2F%2Fsg.qq.com&isMiloSDK=1&isPc=1"
)

# ptlogin2 (来自 graph.qq.com/oauth2.0/authorize 内嵌 iframe)
PTLOGIN_APPID = "716027609"
PTLOGIN_DAID = "383"
PTLOGIN_LOGIN_JUMP = "https://graph.qq.com/oauth2.0/login_jump"

# 后端接口地址
USER_LOGIN_SVR_URL = "https://ams.game.qq.com/ams/userLoginSvr"
AMS_AME_URL = "https://x8m8.ams.game.qq.com/ams/ame/amesvr"
IDE_API_URL = "https://comm.ams.game.qq.com/ide/"

# AMS / IDE 流程定义 (来自 gmi_act.desc.js & act.js)
FLOW_QUERY_BIND_AREA = "1035202"    # alias: ba286a (AMS)
FLOW_COMMIT_BIND_AREA = "1035201"   # alias: 297388 (AMS)

IDE_FLOW_INIT = {
    "chart_id": "288091",
    "ide_token": "tZP91Q",
    "gmi_flow_id": "1035342",
    "name": "初始化查询",
}
IDE_FLOW_SIGN = {
    "chart_id": "288092",
    "ide_token": "IlzTIB",
    "gmi_flow_id": "1035343",
    "name": "每日签到",
}
IDE_FLOW_CLAIM = {
    "chart_id": "288093",
    "ide_token": "GD0kcM",
    "gmi_flow_id": "1035344",
    "name": "领取累计奖励",
}

# 累计签到奖励配置 (来自 index.html & act.js)
REWARD_MILESTONES: dict[int, str] = {
    1: "抗性丸×5",
    3: "双倍经验丸×1",
    5: "张飞扭蛋大补丸×1",
    7: "装备守护神石×1",
    10: "小熊睡衣套装(15天)",
    15: "签到惊喜奖×1（随机心愿符*2 或 精华兑换币(绑)*1）",
}

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 QQ/9.0.80"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PROJECT_ROOT = Path(__file__).resolve().parent
SESSIONS_FILE = PROJECT_ROOT / "sessions.json"


@dataclass
class QQSession:
    """持久化的 QQ 互联登录态凭证（字段名严格对齐腾讯官方 Milo / userLoginSvr 接口）."""

    uin: str = ""
    acctype: str = "qc"
    appid: str = QQ_CONNECT_APPID
    openid: str = ""
    access_token: str = ""
    refresh_token: str = ""
    nickName: str = ""
    expires_in: int = 86400
    expires_time: int = 0

    def __post_init__(self) -> None:
        if not self.expires_time:
            self.expires_time = int(time.time()) + max(0, int(self.expires_in or 0))

    @property
    def remaining_seconds(self) -> int:
        return int(self.expires_time - time.time())

    def to_cookie_header(self) -> str:
        """构造发送给 AMS / IDE 的 Cookie 请求头."""
        parts = [
            f"acctype={self.acctype}",
            f"appid={self.appid}",
            f"openid={self.openid}",
            f"access_token={self.access_token}",
        ]
        if self.refresh_token:
            parts.append(f"refresh_token={self.refresh_token}")
        return "; ".join(parts)

    def to_dict(self) -> dict:
        data = asdict(self)
        if not data.get("refresh_token"):
            data.pop("refresh_token", None)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "QQSession":
        normalized = dict(data)
        # 兼容旧版字段迁移
        if "nickName" not in normalized and "nickname" in normalized:
            normalized["nickName"] = normalized.pop("nickname")
        if "expires_time" not in normalized and "login_time" in normalized:
            login_ts = float(normalized.pop("login_time") or 0)
            exp_in = int(normalized.get("expires_in") or 86400)
            normalized["expires_time"] = int(login_ts + exp_in)

        allowed = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in normalized.items() if k in allowed}
        return cls(**filtered)


def _read_sessions_list(sessions_file: Optional[Path] = None) -> list[QQSession]:
    """从 sessions.json 读取全部 QQ 账号会话列表（保持追加顺序）."""
    path = sessions_file or SESSIONS_FILE
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return []
        data = json.loads(raw)
    except Exception:
        return []

    if isinstance(data, list):
        return [QQSession.from_dict(item) for item in data if isinstance(item, dict)]

    # 兼容旧版 dict 格式自动迁移
    if isinstance(data, dict):
        if "openid" in data or "access_token" in data:
            return [QQSession.from_dict(data)]
        result: list[QQSession] = []
        for key, item in data.items():
            if isinstance(item, dict):
                sess = QQSession.from_dict(item)
                if not sess.uin and str(key).isdigit():
                    sess.uin = str(key)
                result.append(sess)
        return result

    return []


def _write_sessions_list(sessions: list[QQSession], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [s.to_dict() for s in sessions]
    tmp_path = path.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(path)
    return path


def save_session(session: QQSession, sessions_file: Optional[Path] = None) -> Path:
    """保存登录态到 sessions.json（对象数组）：已存在则原地更新，新账号追加到末尾."""
    path = sessions_file or SESSIONS_FILE
    if not session.uin and not session.openid:
        raise ValueError("无法保存会话：缺少 uin 与 openid")

    sessions = _read_sessions_list(path)
    for idx, existing in enumerate(sessions):
        if (session.uin and existing.uin == session.uin) or (
            session.openid and existing.openid == session.openid
        ):
            sessions[idx] = session
            return _write_sessions_list(sessions, path)

    sessions.append(session)
    return _write_sessions_list(sessions, path)


def load_session(uin: str, sessions_file: Optional[Path] = None) -> Optional[QQSession]:
    """按 QQ 号读取登录态."""
    for s in _read_sessions_list(sessions_file):
        if s.uin == uin:
            return s
    return None


def list_sessions(sessions_file: Optional[Path] = None) -> list[QQSession]:
    """按保存顺序返回 sessions.json 中的全部 QQ 账号会话."""
    return _read_sessions_list(sessions_file)


def delete_session(uin: str, sessions_file: Optional[Path] = None) -> bool:
    """按 QQ 号从 sessions.json 删除账号."""
    path = sessions_file or SESSIONS_FILE
    sessions = _read_sessions_list(path)
    remaining = [s for s in sessions if s.uin != uin]
    if len(remaining) == len(sessions):
        return False
    _write_sessions_list(remaining, path)
    return True
