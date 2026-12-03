# -*- coding: utf-8 -*-
"""元宝（yuanbao.tencent.com）登录态管理与 Cookie 导出。

视频号解析器的「元宝通道」需要一个元宝网页登录态：
`POST yuanbao.tencent.com/api/weixin/get_parse_result` 用分享链接换取
`playable_url`，其中的 `token`（generalToken）与 `eid`（exportId）是腾讯签发的
临时预览凭证，凭它才能从 `finder-preview` 接口取到视频直链与 decodeKey。
未登录时该接口直接返回 HTTP 401 `{"error":{"code":"20000"}}`。

本模块让这件事不需要人工去 F12 复制 Cookie：
  1. 复用 channels_browser 的常驻浏览器（同一个持久化 profile，域名互不干扰，
     省一个 Chromium 的内存——路由器上很重要）打开元宝首页；
  2. 抓取登录二维码（与视频号一样，二维码在微信开放平台 iframe 内）给用户扫；
  3. 轮询到 `pkg_access_uid` / `pkg_access_token` 即视为登录成功；
  4. 把 `*.tencent.com` 的 Cookie 拼成请求头格式，落盘到
     `<data>/yuanbao_cookies.txt`，重启服务后继续复用，无需重扫。

Cookie 读取优先级（解析器侧）：
  环境变量 `PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE` > 落盘文件。

环境变量：
  PARSE_VIDEO_PY_YUANBAO_COOKIE_FILE   Cookie 落盘路径（默认 <data>/yuanbao_cookies.txt）
  YUANBAO_LOGIN_TIMEOUT                扫码超时秒（默认 300）
  PARSE_VIDEO_PY_CHANNELS_NO_BROWSER   置 1 时元宝扫码不可用（仍可用环境变量 Cookie）
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Optional

from . import channels_browser

LOGIN_URL = "https://yuanbao.tencent.com/chat"
# 实测（2026-12）：元宝网页端登录凭证是 .tencent.com 域的 hy_user / hy_token / hy_source。
# 早期版本与部分环境用 pkg_access_*，一并保留兼容。
AUTH_COOKIE_NAMES = (
    "hy_token",
    "hy_user",
    "pkg_access_uid",
    "pkg_access_token",
    "pkg_access_refresh_uid",
    "pkg_access_refresh_token",
)
_COOKIE_DOMAIN_SUFFIX = "tencent.com"
DEFAULT_TIMEOUT = int(os.environ.get("YUANBAO_LOGIN_TIMEOUT", "300") or 300)
_POLL_INTERVAL = 2.0


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def cookie_file_path():
    env = (os.environ.get("PARSE_VIDEO_PY_YUANBAO_COOKIE_FILE") or "").strip()
    return (
        channels_browser.DATA_DIR / env
        if env
        else (channels_browser.DATA_DIR / "yuanbao_cookies.txt")
    )


# ---------------- Cookie 存取 ----------------
async def collect_tencent_cookies() -> str:
    """从常驻浏览器导出 `*.tencent.com` Cookie，拼成 `k=v; k2=v2` 请求头。"""
    ctx = await channels_browser.get_context()
    cookies = await ctx.cookies()
    pairs = []
    for c in cookies:
        if not isinstance(c, dict):
            continue
        if str(c.get("domain", "")).lstrip(".").endswith(_COOKIE_DOMAIN_SUFFIX):
            name, value = c.get("name"), c.get("value")
            if name and value:
                pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def read_saved_cookie() -> str:
    """读取落盘 Cookie（无则空串）。"""
    try:
        path = cookie_file_path()
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def save_cookie(cookie: str) -> Optional[str]:
    """落盘 Cookie，返回路径（写失败返回 None）。"""
    try:
        path = cookie_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(cookie.strip(), encoding="utf-8")
        return str(path)
    except OSError:
        return None


def get_yuanbao_cookie() -> str:
    """解析器用的 Cookie（同步）：环境变量优先，其次落盘文件。"""
    env = (os.environ.get("PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE") or "").strip()
    if env:
        return env
    return read_saved_cookie()


_PROFILE_CACHE_TTL = 60
_profile_cache: dict = {"cookie": "", "at": 0.0}


async def resolve_cookie() -> str:
    """解析器用的 Cookie（异步）：环境变量 > 落盘文件 > 常驻浏览器 profile。

    扫码登录成功后 Cookie 只在浏览器 profile 里，服务重启前不一定落过盘；
    这里按需导出并落盘，避免用户白扫一次。结果缓存 60 秒。
    """
    env = (os.environ.get("PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE") or "").strip()
    if env:
        return env
    saved = read_saved_cookie()
    if saved:
        return saved
    now = time.monotonic()
    if _profile_cache["cookie"] and now - _profile_cache["at"] < _PROFILE_CACHE_TTL:
        return _profile_cache["cookie"]
    try:
        cookie = await collect_tencent_cookies()
    except Exception:  # noqa: BLE001
        cookie = ""
    if cookie and has_auth_markers(cookie):
        _profile_cache["cookie"], _profile_cache["at"] = cookie, now
        save_cookie(cookie)
        channels_browser._log(
            "yuanbao", f"已从浏览器 profile 导出 Cookie（{len(cookie)} 字节）"
        )
        return cookie
    return ""


def has_auth_markers(cookie: str) -> bool:
    """Cookie 串里是否含登录凭证名。"""
    if not cookie:
        return False
    names = {part.split("=", 1)[0].strip() for part in cookie.split(";") if "=" in part}
    return bool(names & set(AUTH_COOKIE_NAMES))


async def _tencent_cookie_names_async() -> set:
    try:
        ctx = await channels_browser.get_context()
        cookies = await ctx.cookies()
    except Exception:  # noqa: BLE001
        return set()
    names = set()
    for c in cookies:
        if not isinstance(c, dict):
            continue
        if str(c.get("domain", "")).lstrip(".").endswith(_COOKIE_DOMAIN_SUFFIX):
            names.add(c.get("name"))
    return names


async def has_auth_cookie(baseline: Optional[set] = None) -> bool:
    """是否出现元宝登录凭证。

    元宝网页端的凭证 Cookie 名并不可靠（版本会变），因此采用两条判定：
      1. 命中已知凭证名（`AUTH_COOKIE_NAMES`）；
      2. 相比登录前的基线，出现了**新的** `*.tencent.com` Cookie。
    命中后仍需 `verify_cookie()` 真打一次元宝接口确认，避免误判。
    """
    names = await _tencent_cookie_names_async()
    if not names:
        return False
    if names & set(AUTH_COOKIE_NAMES):
        return True
    if baseline:
        return bool(names - set(baseline))
    return False


async def verify_cookie(cookie: str) -> bool:
    """真打一次元宝解析接口验证 Cookie 是否可用（未登录会返回 HTTP 401）。"""
    if not cookie:
        return False
    probe = (
        os.environ.get("PARSE_VIDEO_PY_YUANBAO_PROBE_URL") or ""
    ).strip() or "https://weixin.qq.com/sph/AN7kQD5Piw"
    try:
        import httpx

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.post(
                "https://yuanbao.tencent.com/api/weixin/get_parse_result",
                json={"type": "video_channel_url", "url": probe, "scene": 1},
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Content-Type": "application/json",
                    "Origin": "https://yuanbao.tencent.com",
                    "Referer": "https://yuanbao.tencent.com/",
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
                    ),
                    "x-source": "web",
                    "x-platform": "windows",
                    "cookie": cookie,
                },
            )
        if resp.status_code in (401, 403):
            return False
        if resp.status_code >= 400:
            return False
        body = resp.json()
        return bool(isinstance(body, dict) and body.get("data"))
    except Exception as exc:  # noqa: BLE001
        channels_browser._log("yuanbao", f"Cookie 验证请求异常: {type(exc).__name__}")
        return False


# ---------------- 登录管理器 ----------------
class YuanbaoLoginManager:
    """元宝网页扫码登录状态机（idle / pending / success / expired / failed）。"""

    def __init__(self) -> None:
        self._state = "idle"
        self._started_at = 0.0
        self._last_error = ""
        self._cookie_path = ""
        self._cookie_len = 0
        self._lock = asyncio.Lock()
        self._watch: Optional[asyncio.Task] = None
        self._page = None
        self._qrcode_b64 = ""
        self._baseline: set = set()

    async def start_qrcode(self) -> dict:
        """发起（或刷新）元宝扫码登录，返回二维码图片。"""
        if not channels_browser.browser_enabled():
            return {
                "code": 500,
                "msg": "浏览器不可用（缺 playwright/Chromium 或已用 "
                "PARSE_VIDEO_PY_CHANNELS_NO_BROWSER 关闭），"
                "请改用环境变量 PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE",
                "data": {"status": "failed"},
            }

        async with self._lock:
            self._last_error = ""
            try:
                if self._state == "pending" and self._page is not None:
                    await self._page.reload(
                        wait_until="domcontentloaded", timeout=45000
                    )
                    await self._page.wait_for_timeout(2500)
                    buf = await channels_browser.grab_qrcode(self._page)
                    if not buf:
                        raise RuntimeError("刷新元宝二维码失败（页面结构可能变化）")
                    return self._pending_result(buf)

                await self._close_page_locked()
                ctx = await channels_browser.get_context()
                # 记录登录前 Cookie 基线：扫码后出现的新 Cookie 才算凭证
                self._baseline = await _tencent_cookie_names_async()
                page = await ctx.new_page()
                self._page = page
                try:
                    await page.goto(
                        LOGIN_URL, wait_until="domcontentloaded", timeout=60000
                    )
                except Exception as exc:  # noqa: BLE001
                    channels_browser._log(
                        "yuanbao", f"元宝页面加载异常（继续取码）: {type(exc).__name__}"
                    )
                buf = await channels_browser.grab_qrcode(page)
                if not buf:
                    await self._close_page_locked()
                    raise RuntimeError("未定位到元宝登录二维码（页面结构可能变化）")

                self._state = "pending"
                self._started_at = time.monotonic()
                result = self._pending_result(buf)
                self._watch = asyncio.create_task(self._watch_loop())
                return result
            except Exception as exc:  # noqa: BLE001
                self._state = "failed"
                self._last_error = f"{type(exc).__name__}: {exc}"
                await self._close_page_locked()
                return {
                    "code": 500,
                    "msg": self._last_error,
                    "data": {"status": "failed"},
                }

    async def status(self) -> dict:
        """查询登录状态；已登录时会同步一次 Cookie 落盘。"""
        logged = await self._probe_logged_in()
        async with self._lock:
            if logged and self._state in ("idle", "expired", "failed"):
                self._state = "success"
                await self._persist_cookie_locked()

            data: dict = {
                "status": self._state,
                "logged_in": logged,
                "cookie_source": self._cookie_source(),
                "cookie_length": self._cookie_len or len(get_yuanbao_cookie()),
            }
            if self._cookie_path:
                data["cookie_path"] = self._cookie_path
            if self._state == "pending":
                data["qrcode_base64"] = self._qrcode_b64
            if self._started_at:
                data["elapsed"] = int(time.monotonic() - self._started_at)
            if self._last_error:
                data["error"] = self._last_error
            return {"code": 200, "msg": "ok", "data": data}

    async def logged_in(self) -> dict:
        logged = await self._probe_logged_in()
        return {
            "code": 200,
            "msg": "ok",
            "data": {
                "logged_in": logged,
                "cookie_source": self._cookie_source(),
            },
        }

    async def logout(self) -> dict:
        """退出元宝登录：清 Cookie 与落盘文件（注意会一并清掉同 profile 的视频号登录态）。"""
        self._cancel_watch()
        async with self._lock:
            await self._close_page_locked()
        try:
            ctx = await channels_browser.get_context()
            await ctx.clear_cookies()
        except Exception as exc:  # noqa: BLE001
            return {
                "code": 500,
                "msg": f"{type(exc).__name__}: {exc}",
                "data": {"status": self._state},
            }
        try:
            path = cookie_file_path()
            if path.is_file():
                path.unlink()
        except OSError:
            pass
        async with self._lock:
            self._state = "idle"
            self._cookie_path = ""
            self._cookie_len = 0
            self._last_error = ""
        return {"code": 200, "msg": "已退出", "data": {"status": "idle"}}

    async def debug(self) -> dict:
        """诊断用：Cookie 清单 + 页面内真调元宝接口 + 服务端带 Cookie 直调结果。"""
        ctx = await channels_browser.get_context()
        cookies = await ctx.cookies()
        listing = [
            {
                "domain": c.get("domain", ""),
                "name": c.get("name", ""),
                "value_head": str(c.get("value", ""))[:10],
            }
            for c in cookies
            if isinstance(c, dict)
        ]
        cookie_str = await collect_tencent_cookies()

        page, own = self._page, False
        if page is None:
            page, own = await ctx.new_page(), True
            try:
                await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(3000)
            except Exception:  # noqa: BLE001
                pass

        probe: dict = {}
        page_text = ""
        if page is not None:
            try:
                probe = await page.evaluate(
                    """async (args) => {
                      try {
                        const r = await fetch(
                          'https://yuanbao.tencent.com/api/weixin/get_parse_result',
                          {method:'POST',
                           headers:{'Content-Type':'application/json'},
                           credentials:'include',
                           body: JSON.stringify({type:'video_channel_url',
                                                 url: args.u, scene: 1})});
                        let j = {};
                        try { j = await r.json(); } catch (e) { j = {}; }
                        return {status: r.status, code: j.code, msg: j.msg,
                                hasData: !!j.data,
                                playable: !!(j.data && j.data.playable_url),
                                exportId: j.data ? j.data.wx_export_id : null};
                      } catch (e) { return {error: String(e)}; }
                    }""",
                    {"u": "https://weixin.qq.com/sph/AN7kQD5Piw"},
                )
            except Exception as exc:  # noqa: BLE001
                probe = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                page_text = (await page.inner_text("body"))[:400]
            except Exception:  # noqa: BLE001
                page_text = ""

        if own:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass

        return {
            "code": 200,
            "msg": "ok",
            "data": {
                "cookie_count": len(listing),
                "tencent_cookie_length": len(cookie_str),
                "cookies": listing,
                "in_page_fetch": probe,
                "httpx_with_saved_cookie": await verify_cookie(cookie_str),
                "page_shows_logged_out": "未登录" in page_text,
                "state": self._state,
            },
        }

    async def shutdown(self) -> None:
        self._cancel_watch()
        async with self._lock:
            await self._close_page_locked()

    # ---------- 内部 ----------
    def _cookie_source(self) -> str:
        if (os.environ.get("PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE") or "").strip():
            return "env"
        if read_saved_cookie():
            return "file"
        return "none"

    async def _probe_logged_in(self) -> bool:
        """判定：Cookie 里有登录凭证标记（环境变量 / 落盘 / 浏览器 profile）。"""
        try:
            return has_auth_markers(await resolve_cookie())
        except Exception:  # noqa: BLE001
            return False

    async def _persist_cookie_locked(self) -> None:
        cookie = await collect_tencent_cookies()
        if cookie:
            self._cookie_path = save_cookie(cookie) or ""
            self._cookie_len = len(cookie)

    def _pending_result(self, buf: bytes) -> dict:
        import base64

        self._qrcode_b64 = base64.b64encode(buf).decode("ascii")
        return {
            "code": 200,
            "msg": "ok",
            "data": {
                "status": "pending",
                "qrcode_base64": self._qrcode_b64,
                "expires_in": _env_int("YUANBAO_LOGIN_TIMEOUT", DEFAULT_TIMEOUT),
            },
        }

    def _cancel_watch(self) -> None:
        if self._watch is not None and self._watch is not asyncio.current_task():
            if not self._watch.done():
                self._watch.cancel()
        self._watch = None

    async def _close_page_locked(self) -> None:
        if self._page is not None:
            try:
                await self._page.close()
            except Exception:  # noqa: BLE001
                pass
            self._page = None

    async def _watch_loop(self) -> None:
        """轮询登录凭证 Cookie，出现即导出落盘。"""
        timeout = _env_int("YUANBAO_LOGIN_TIMEOUT", DEFAULT_TIMEOUT)
        try:
            while True:
                await asyncio.sleep(_POLL_INTERVAL)
                if await has_auth_cookie(self._baseline):
                    cookie = await collect_tencent_cookies()
                    if not await verify_cookie(cookie):
                        # Cookie 变了但接口仍不认：可能只是埋点 Cookie，继续等真正登录
                        channels_browser._log(
                            "yuanbao", "检测到新 Cookie 但元宝接口未通过验证，继续等待"
                        )
                        await asyncio.sleep(_POLL_INTERVAL)
                        continue
                    async with self._lock:
                        self._state = "success"
                        self._started_at = 0.0
                        self._last_error = ""
                        await self._persist_cookie_locked()
                        await self._close_page_locked()
                    channels_browser._log(
                        "yuanbao",
                        f"元宝登录成功，Cookie 已导出（{self._cookie_len} 字节）"
                        f"→ {self._cookie_path or '内存'}",
                    )
                    return
                if time.monotonic() - self._started_at >= timeout:
                    async with self._lock:
                        self._state = "expired"
                        self._last_error = "扫码超时"
                        await self._close_page_locked()
                    channels_browser._log("yuanbao", "元宝登录超时")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            async with self._lock:
                if self._state == "pending":
                    self._state = "failed"
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    await self._close_page_locked()


_manager: Optional[YuanbaoLoginManager] = None


def get_yuanbao_login_manager() -> YuanbaoLoginManager:
    global _manager
    if _manager is None:
        _manager = YuanbaoLoginManager()
    return _manager
