# QQ三国公众号自动签到工具 (`sg.qq.com/cp/a20240429gzhqd`)

零第三方依赖（纯 Python 3 标准库实现），完整复现腾讯官方 **Milo-Next SDK** 与 **QQ 互联 OAuth 2.0 扫码登录**协议，支持终端直接渲染高清二维码扫码、持久化保存登录态、多账号自动签到及个人微信/Webhook 消息推送。

---

## 一、目标网站深度逆向分析

目标地址：`https://sg.qq.com/cp/a20240429gzhqd/`（标题：《QQ三国 - 小乔送福利 签到送好礼》）

### 1. 前端架构与限制机制
- 页面基于腾讯游戏官方 **Milo-Next SDK**（`milo.gbk.min.js`）与业务逻辑脚本 `js/act.js` 构建。
- 页面仅在前端检测 `navigator.userAgent`（`isMobileApp()`），若是 PC 浏览器会弹出二维码遮罩；实际后端接口完全开放标准 HTTPS 调用，且活动配置中 `iCaptcha = "0"`（**无图形/滑块验证码**）。
- 活动实时配置文件位于公开地址：`https://sg.qq.com/comm-htdocs/js/ams/actDesc/986/638986/gmi_act.desc.js`
  - 活动 ID (`actId`)：`638986`（业务代号 `sg`，有效期 `2024-05-23 ~ 2026-12-31`）
  - 规则：绑定角色 ≥ 49 级，每月 1 日重置签到天数，累计 1 / 3 / 5 / 7 / 10 / 15 天自动发奖至游戏邮箱。

### 2. 登录鉴权机制（关键发现）
与旧版腾讯活动使用传统 `uin + skey` 不同，该活动显式启用了 **QQ 互联 OAuth 2.0 (`iUseQQConnect: true`)**：
- `appId`：`101491592`（腾讯游戏官方 Milo 统一 QQ 互联应用）
- `redirect_uri`：`https://milo.qq.com/comm-htdocs/login/qc_redirect.html`
- 后端鉴权 Cookie 字段（通过 `withCredentials: true` 发送至 `ams.game.qq.com`）：
  ```
  acctype=qc; appid=101491592; openid=<OPENID>; access_token=<ACCESS_TOKEN>
  ```
- 票据换取接口：`GET https://ams.game.qq.com/ams/userLoginSvr?a=qcCodeToOpenId&qc_code=<CODE>&appid=101491592&redirect_uri=...`
- 登录态校验接口：`GET https://ams.game.qq.com/ams/userLoginSvr?acctype=qc&appid=101491592&openid=...&access_token=...`

### 3. 核心业务接口清单

| 功能 | 后端网关 | 协议参数 | 说明 |
| :--- | :--- | :--- | :--- |
| 查询绑定大区 | `POST https://x8m8.ams.game.qq.com/ams/ame/amesvr` | `iActivityId=638986`, `iFlowId=1035202`, `sSDID=1d027a5da7ec7edea26e5dfff6243ff2`, `g_tk=1842395457`, `query=true` | 返回已绑定的大区名与角色名 |
| 初始化查询 | `POST https://comm.ams.game.qq.com/ide/` | `iChartId=288091`, `iSubChartId=288091`, `sIdeToken=tZP91Q` | 返回当月天数 `ticket`、今日是否已签 `hold.sign.iUsedNum`、各档奖励领取状态 |
| 执行签到 | `POST https://comm.ams.game.qq.com/ide/` | `iChartId=288092`, `iSubChartId=288092`, `sIdeToken=IlzTIB` | 每日签到；触发里程碑时直接返回 `packageName` 与 `day` |
| 领取累计奖励 | `POST https://comm.ams.game.qq.com/ide/` | `iChartId=288093`, `iSubChartId=288093`, `sIdeToken=GD0kcM` | 兜底补领接口（通常签到时会自动发放） |

> **关键细节**：AMS 接口校验的 `g_tk` 在无 `skey` 时（QQ 互联场景）由 Milo SDK 对默认字符串 `"a1b2c3"` 计算得出，固定值为 `1842395457`，缺少或填错会返回 `ret=-3, msg="no g_tk"`。

---

## 二、QQ 登录态实现方案调研对比

| 方案 | 原理 / 代表项目 | 优点 | 缺点与限制 | 适用结论 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 官方 QQ 互联 OAuth 2.0 + `ptlogin2` 扫码（本项目主方案）** | 复用官方 `graph.qq.com/oauth2.0/authorize` 内嵌 `ptqrshow/ptqrlogin` 扫码，获取 `code` 后调官方 `userLoginSvr?a=qcCodeToOpenId` 换取 `openid/access_token` | **完全走官方标准流程**；零浏览器/第三方依赖；不会触发账密风控；OAuth `access_token` 有效期远长于传统 `skey`（常见可达数天至数周，具体以接口返回 `expires_in` 为准） | 到期后仍需手机 QQ 重新扫码一次（可配合通知提醒） | **最推荐（已内置）** |
| **2. 传统账密模拟登录** | 模拟 `ptlogin2` 密码加密提交 | 理论上可自动重登 | 腾讯风控极严，极易触发滑块/短信/设备锁甚至冻结风险 | 不推荐 |
| **3. 浏览器自动化（Playwright / Selenium）** | 模拟移动端 UA 打开页面，驱动真实浏览器完成登录并保存 `storage_state` | 抗前端加密变更能力强；参考 `fzls/djc_helper` 等开源项目 | 体积重（需 Chromium）、内存占用高，且仍需手动扫码 | 备选方案 |
| **4. QQ 客户端协议库（`icqq` / NapCat / Lagrange）** | 伪装官方 QQ 客户端保持长连接，动态签发业务票据 | 可长期保活 | 维护成本高、依赖外部协议端且存在账号风控隐患 | 杀鸡用牛刀，不推荐 |
| **5. 抓包导入 Cookie（本项目兜底方案）** | 从抓包工具或浏览器开发者工具复制 `openid` + `access_token` | 无需扫码流程即可直接运行 | 每次过期需手动重新抓包 | **已内置作为兜底** |

---

## 三、快速上手

本项目仅使用 Python 3 标准库（无需 `pip install` 任何依赖，macOS 自带或 Homebrew Python 3 均可直接运行）。

### 1. 账号管理 (`auth`)

```bash
# 查看已保存账号
python3 app.py auth ls

# 添加账号（默认使用 --qr 手机 QQ 扫码登录，临时二维码保存为 qr.png；
# 直接以 QQ 号作为唯一主键，连续执行可添加多个 QQ 号不覆盖）
python3 app.py auth add
python3 app.py auth add --qr

# 通过 Cookie 导入账号（留空则交互粘贴，避免留在终端历史记录）
python3 app.py auth add --cookies "openid=你的OPENID; access_token=你的TOKEN"
python3 app.py auth add --cookies

# 按 QQ 号删除账号
python3 app.py auth del 123456789
```

- 登录成功后，凭证保存在 `sessions.json`（自动设置 `0600` 权限，已在 `.gitignore` 中排除）。
- **注意**：如果该 QQ 号从未在此活动页面绑定过《QQ三国》角色，请先在手机 QQ 打开一次活动页绑定角色（角色需 ≥ 49 级），之后即可长期自动签到。

### 2. 查看状态与执行签到 (`status` / `sign`)

```bash
# 查看所有已保存账号的登录态、绑定角色、本月累计天数与奖励进度
python3 app.py status

# 为所有已保存账号执行每日签到
python3 app.py sign

# 签到并触发微信公众平台测试号汇总通知（需配置 .env）
python3 app.py sign -N
python3 app.py sign --notify
```

`.env` 配置说明（用于微信测试号模板消息推送，已加入 `.gitignore`）：
```env
WX_APPID=你的测试号appID
WX_APPSecret=你的测试号appsecret
WX_Template_Success=成功通知模板ID
WX_Template_Failure=失败/异常通知模板ID
# WX_OpenID=接收人的openid（可选，留空默认推送给测试号全部关注者）
```

微信测试号后台模板内容（成功 / 失败两个模板均使用同一单变量格式）：
```text
详情：{{data.DATA}}
```

### 3. Linux systemd 定时签到 (`systemd`)

```bash
# 安装并启用 systemd 每日定时签到任务（qqsg-sign.service / qqsg-sign.timer，每天 10:00，含 0~10 分钟随机延迟）
python3 app.py systemd --install

# 停用并删除 systemd 定时任务（qqsg-sign.service / qqsg-sign.timer）
python3 app.py systemd --remove
```

---

## 四、项目结构

```text
.
├── app.py                   # CLI 入口（auth / sign / status / systemd）
├── api.py                   # 腾讯 AMS / Milo-IDE 业务接口封装
├── auth.py                  # QQ 互联 OAuth 2.0 扫码登录 & 票据换取 & 登录态校验
├── config.py                # 活动常量与 0600 权限本地会话存储 (sessions.json)
├── notify.py                # 通知模块（留空待按需实现）
├── qr.py                    # 纯 Python PNG 解码与终端 Unicode 二维码渲染
├── sessions.json            # 本地持久化登录态（自动生成，已加入 .gitignore）
└── README.md
```
