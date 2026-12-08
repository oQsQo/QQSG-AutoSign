#!/usr/bin/env python3
"""命令行入口：账号管理 (auth)、签到 (sign)、状态查询 (status)、定时任务 (systemd)."""

from __future__ import annotations

import argparse
import datetime
import os
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

from api import QQSGSignClient
from auth import AuthError, import_session_from_cookie_str, login_by_qr
from config import (
    ACT_PAGE_URL,
    PROJECT_ROOT,
    REWARD_MILESTONES,
    QQSession,
    delete_session,
    list_sessions,
    save_session,
)
from notify import notify

SYSTEMD_UNIT_NAME = "qqsg-sign"


def _fmt_remaining(seconds: int) -> str:
    if seconds <= 0:
        return "已到预计过期时间（以服务端校验为准）"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"约 {days} 天 {hours} 小时"
    if hours > 0:
        return f"约 {hours} 小时 {mins} 分钟"
    return f"约 {mins} 分钟"


def _run_for_session(session: QQSession, do_sign: bool) -> tuple[int, str]:
    uin = session.uin or session.openid
    client = QQSGSignClient(session)

    # 1. 校验登录态
    is_valid, login_res = client.verify_login()
    if not is_valid:
        err_msg = login_res.get("errorStr") or "登录态已失效"
        msg = f"QQ {uin} 登录态失效 ({err_msg})，请运行 python3 app.py auth add 重新登录"
        print(f"[失败] {msg}")
        return 2, f"- {uin}({session.nickName or '未知'}): [登录失效] 需重新 auth add"

    nick = login_res.get("nickName") or session.nickName or "(未知)"
    display_uin = login_res.get("userUin") or uin
    print(f"\n=== QQ: {display_uin} ({nick}) ===")
    print(f"预计凭证剩余有效期: {_fmt_remaining(session.remaining_seconds)}")

    # 2. 查询大区角色绑定
    ret, msg, bind_info = client.query_bind_area()
    if ret == 101:
        tip = f"QQ {display_uin} 登录态失效 (iRet=101)，请运行 python3 app.py auth add 重新登录"
        print(f"[失败] {tip}")
        return 2, f"- {display_uin}({nick}): [登录失效] 需重新 auth add"
    if ret != 0 or bind_info is None:
        tip = f"QQ {display_uin} 未绑定游戏大区角色或查询失败 (ret={ret}): {msg}"
        print(f"[提示] {tip}")
        print(f"请先在手机 QQ 中打开一次活动页完成大区角色绑定: {ACT_PAGE_URL}")
        return 3, f"- {display_uin}({nick}): [未绑定角色]"

    print(f"绑定角色: {bind_info.area_name} - {bind_info.role_name}")

    # 3. 查询当月签到状态
    st_ret, st_msg, status = client.query_sign_status()
    if st_ret == 101:
        print(f"[失败] QQ {display_uin} 登录态失效 (iRet=101): {st_msg}")
        return 2, f"- {display_uin}({nick}): [登录失效] 需重新 auth add"
    if st_ret == 110001:
        print(f"[失败] QQ {display_uin} 查询签到状态触发限频 (110001): {st_msg}")
        return 1, f"- {display_uin}({nick}): [接口限频110001] 查询重试失败"
    if st_ret != 0 or status is None:
        print(f"[错误] 查询签到状态失败 (iRet={st_ret}): {st_msg}")
        return 1, f"- {display_uin}({nick}): [查询失败{st_ret}] {st_msg}"

    print(f"当月已签到: {status.month_days} 天 | 今日状态: {'已签到' if status.signed_today else '未签到'}")
    print("累计奖励进度:")
    for day, reward in REWARD_MILESTONES.items():
        done_flag = "已领取" if status.claimed_milestones.get(day) else "未领取"
        print(f"  - 满 {day:>2d} 天: [{done_flag}] {reward}")

    # 4. 执行签到
    if do_sign:
        if status.signed_today:
            summary = f"[{display_uin}] 今日已签到，本月累计 {status.month_days} 天。"
            print(f"[跳过] {summary}")
            return 0, f"- {display_uin}({nick}): 已签 | 本月{status.month_days}天"

        result = client.do_sign()
        if result.ok:
            summary = f"[{display_uin}] {result.message} 本月累计 {result.month_days} 天。"
            reward_part = ""
            if result.reward_name:
                summary += f" 触发第 {result.reward_day} 天奖励：{result.reward_name}（已发往游戏邮箱）"
                reward_part = f" [奖:{result.reward_name}]"
            print(f"[成功] {summary}")
            return 0, f"- {display_uin}({nick}): 签到成功 | 本月{result.month_days}天{reward_part}"

        summary = f"[{display_uin}] 签到失败: {result.message}"
        print(f"[失败] {summary}")
        outer_ret = str(result.raw.get("iRet", result.raw.get("ret", "")))
        if outer_ret == "101":
            return 2, f"- {display_uin}({nick}): [登录失效] 需重新 auth add"
        if outer_ret == "110001":
            return 1, f"- {display_uin}({nick}): [接口限频110001] 重试10次仍失败"
        return 1, f"- {display_uin}({nick}): [签到失败] {result.message}"

    return 0, f"- {display_uin}({nick}): 本月{status.month_days}天"


def _run_for_session_safe(session: QQSession, do_sign: bool) -> tuple[int, str]:
    """隔离单账号全部异常，确保单个账号报错绝不影响后续账号执行与最终汇总通知."""
    uin = session.uin or session.openid or "未知"
    nick = session.nickName or "未知"
    try:
        return _run_for_session(session, do_sign=do_sign)
    except urllib.error.HTTPError as exc:
        print(f"[异常] QQ {uin} HTTP 错误: {exc.code} {exc.reason}")
        return 1, f"- {uin}({nick}): [HTTP {exc.code}] {exc.reason}"
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        print(f"[异常] QQ {uin} 网络请求异常: {reason}")
        return 1, f"- {uin}({nick}): [网络异常] {reason}"
    except Exception as exc:
        print(f"[异常] QQ {uin} 执行发生未预期错误: {type(exc).__name__}: {exc}")
        return 1, f"- {uin}({nick}): [程序异常] {type(exc).__name__}: {exc}"


# ==================== auth 子命令 ====================

def cmd_auth_ls(_args: argparse.Namespace) -> int:
    sessions = list_sessions()
    if not sessions:
        print("暂无已保存的账号，请先运行: python3 app.py auth add")
        return 0
    print(f"共找到 {len(sessions)} 个已保存账号：")
    for s in sessions:
        exp_dt = datetime.datetime.fromtimestamp(s.expires_time).strftime("%Y-%m-%d %H:%M")
        print(
            f"  - QQ: {s.uin or '-':12s} | 昵称: {s.nickName or '-':12s} "
            f"| 预计过期: {exp_dt} ({_fmt_remaining(s.remaining_seconds)})"
        )
    return 0


def cmd_auth_add(args: argparse.Namespace) -> int:
    if args.cookies is not None:
        cookie_str = args.cookies.strip()
        if not cookie_str:
            print("请粘贴抓包获取的 Cookie 字符串（需包含 openid 和 access_token），回车确认：")
            cookie_str = input().strip()
        try:
            session = import_session_from_cookie_str(cookie_str)
        except AuthError as exc:
            print(f"[导入失败] {exc}")
            return 1

        client = QQSGSignClient(session)
        valid, res = client.verify_login()
        if not valid:
            print(f"[失败] 服务端校验未通过 ({res.get('errorStr')})，请确认 Cookie 是否有效。")
            return 1

        if res.get("nickName"):
            session.nickName = str(res["nickName"])
        if res.get("userUin"):
            session.uin = str(res["userUin"])
    else:
        # 默认使用 --qr 扫码登录
        try:
            session = login_by_qr()
        except AuthError as exc:
            print(f"[登录失败] {exc}")
            return 1

    path = save_session(session)
    total = len(list_sessions())
    print(f"\n[添加成功] QQ: {session.uin or '(未知)'}（当前共 {total} 个已保存账号）")
    print(f"  昵称:   {session.nickName or '(未返回)'}")
    print(f"  OpenID: {session.openid[:8]}...{session.openid[-4:]}")
    print(f"  有效期: {_fmt_remaining(session.remaining_seconds)} (expires_in={session.expires_in}s)")
    print(f"  已保存: {path} (权限 0600)")
    return 0


def cmd_auth_del(args: argparse.Namespace) -> int:
    if delete_session(args.uin):
        print(f"[已删除] QQ {args.uin} 已从 sessions.json 移除。")
        return 0
    print(f"[未找到] sessions.json 中不存在 QQ {args.uin}。")
    return 1


# ==================== sign / status 子命令 ====================

def cmd_sign(args: argparse.Namespace) -> int:
    try:
        sessions = list_sessions()
        if not sessions:
            msg = "暂无已保存的账号，请先运行: python3 app.py auth add"
            print(msg)
            if args.notify:
                notify("无已保存账号", msg, success=False)
            return 2

        exit_code = 0
        ok_count = 0
        fail_count = 0
        lines: list[str] = []

        for session in sessions:
            rc, line = _run_for_session_safe(session, do_sign=True)
            lines.append(line)
            if rc == 0:
                ok_count += 1
            else:
                fail_count += 1
                exit_code = rc

        if args.notify:
            all_ok = fail_count == 0
            if all_ok:
                title = f"全部完成 ({ok_count}/{len(sessions)})"
            else:
                title = f"正常{ok_count} 异常{fail_count}"
            print()
            notify(title, lines, success=all_ok)

        return exit_code
    except Exception as exc:
        err = f"执行签到流程发生未预期异常: {type(exc).__name__}: {exc}"
        print(f"[异常] {err}")
        if args.notify:
            notify("程序异常", err, success=False)
        return 1


def cmd_status(_args: argparse.Namespace) -> int:
    sessions = list_sessions()
    if not sessions:
        print("暂无已保存的账号，请先运行: python3 app.py auth add")
        return 2

    exit_code = 0
    for session in sessions:
        rc, _line = _run_for_session_safe(session, do_sign=False)
        if rc != 0:
            exit_code = rc
    return exit_code


# ==================== systemd 子命令 ====================

def _systemd_paths() -> tuple[Path, list[str]]:
    """根据当前权限决定安装到系统级或用户级 systemd 目录."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return Path("/etc/systemd/system"), ["systemctl"]
    return Path.home() / ".config" / "systemd" / "user", ["systemctl", "--user"]


def _run_systemctl(cmd_prefix: list[str], *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*cmd_prefix, *args],
        text=True,
        capture_output=True,
        check=check,
    )


def cmd_systemd(args: argparse.Namespace) -> int:
    if shutil.which("systemctl") is None:
        print("[错误] 当前系统未检测到 systemctl，systemd 定时任务仅适用于 Linux 环境。")
        return 1

    unit_dir, ctl = _systemd_paths()
    service_path = unit_dir / f"{SYSTEMD_UNIT_NAME}.service"
    timer_path = unit_dir / f"{SYSTEMD_UNIT_NAME}.timer"

    if args.install:
        unit_dir.mkdir(parents=True, exist_ok=True)
        python_bin = sys.executable
        app_py = PROJECT_ROOT / "app.py"

        service_content = f"""[Unit]
Description=QQ三国公众号每日自动签到
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory={PROJECT_ROOT}
ExecStart={python_bin} {app_py} sign --notify
"""
        timer_content = """[Unit]
Description=QQ三国公众号每日自动签到定时器

[Timer]
OnCalendar=*-*-* 10:00:00
RandomizedDelaySec=10min
Persistent=true

[Install]
WantedBy=timers.target
"""
        service_path.write_text(service_content, encoding="utf-8")
        timer_path.write_text(timer_content, encoding="utf-8")

        try:
            _run_systemctl(ctl, "daemon-reload")
            _run_systemctl(ctl, "enable", "--now", f"{SYSTEMD_UNIT_NAME}.timer")
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or exc.stdout or "").strip()
            print(f"[失败] 启用 systemd 定时器失败: {err}")
            return 1

        print("[安装成功] 已安装并启用 systemd 每日定时签到任务：")
        print(f"  Service: {service_path}")
        print(f"  Timer:   {timer_path}")
        print("  计划时间: 每天 10:00（含 0~10 分钟随机延迟，支持关机补跑）")
        print(f"  查看状态: {' '.join(ctl)} status {SYSTEMD_UNIT_NAME}.timer")
        return 0

    if args.remove:
        _run_systemctl(ctl, "disable", "--now", f"{SYSTEMD_UNIT_NAME}.timer", check=False)
        removed = False
        for p in (timer_path, service_path):
            if p.exists():
                p.unlink()
                removed = True
        _run_systemctl(ctl, "daemon-reload", check=False)
        if removed:
            print(f"[删除成功] 已停用并移除 systemd 计划任务 ({SYSTEMD_UNIT_NAME}.service / .timer)。")
        else:
            print(f"[提示] 未发现已安装的计划任务 ({unit_dir})。")
        return 0

    return 1


# ==================== CLI 菜单定义 ====================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.py",
        description="QQ三国公众号签到自动化工具 (sg.qq.com/cp/a20240429gzhqd)",
    )
    sub = parser.add_subparsers(dest="command")

    # auth
    p_auth = sub.add_parser("auth", help="管理 QQ 登录账号 (ls / add / del)")
    auth_sub = p_auth.add_subparsers(dest="auth_command")

    auth_sub.add_parser("ls", help="列出所有已保存的账号")

    p_add = auth_sub.add_parser("add", help="添加或更新 QQ 账号登录态")
    add_mode = p_add.add_mutually_exclusive_group()
    add_mode.add_argument("--qr", action="store_true", help="使用手机 QQ 扫码登录（默认）")
    add_mode.add_argument(
        "--cookies",
        nargs="?",
        const="",
        default=None,
        metavar="COOKIE",
        help="通过 Cookie 字符串导入登录态（留空则交互粘贴）",
    )

    p_del = auth_sub.add_parser("del", help="按 QQ 号删除指定账号")
    p_del.add_argument("uin", help="要删除的 QQ 号")

    # sign
    p_sign = sub.add_parser("sign", help="签到所有已保存账号")
    p_sign.add_argument("-N", "--notify", action="store_true", help="签到后调用 notify 通知")

    # status
    sub.add_parser("status", help="查看所有已保存账号的状态与签到进度")

    # systemd
    p_sysd = sub.add_parser("systemd", help="管理 Linux systemd 每日定时签到任务")
    sysd_mode = p_sysd.add_mutually_exclusive_group(required=True)
    sysd_mode.add_argument("--install", action="store_true", help="安装并启用每日定时 sign 任务")
    sysd_mode.add_argument("--remove", action="store_true", help="停用并删除定时 sign 任务")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "auth":
        if args.auth_command == "ls":
            return cmd_auth_ls(args)
        if args.auth_command == "add":
            return cmd_auth_add(args)
        if args.auth_command == "del":
            return cmd_auth_del(args)
        parser.parse_args(["auth", "--help"])
        return 0

    if args.command == "sign":
        return cmd_sign(args)

    if args.command == "status":
        return cmd_status(args)

    if args.command == "systemd":
        return cmd_systemd(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
