# -*- coding: utf-8 -*-
"""微信视频号扫码登录管理器。

复用 channels_browser 的持久化 profile：打开 channels.weixin.qq.com 登录页 →
截取二维码（二维码渲染在微信开放平台 iframe 内）→ 后台轮询登录 Cookie →
成功后登录态自动落盘到 profile，后续解析直接复用，无需导出 Cookie。

注意：登录页在扫码期间**必须保持打开**——二维码由页面内 JS 轮询登录结果，
确认登录后才把 sessionid 等 Cookie 写进浏览器；提前关页面等于白扫。
二维码约 2 分钟失效，`start_qrcode()` 在 pending 状态下再次调用会刷新二维码
并返回新图，前端可据此做「点击刷新」。

产物文件（默认 /data，可用 CHANNELS_DATA_DIR 覆盖）：
  channels_qrcode.png   最近一次的登录二维码图片
  channels_profile/     登录态持久化目录

环境变量：
  CHANNELS_LOGIN_TIMEOUT   扫码超时秒数（默认 300）
  其余见 channels_browser 模块文档
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from typing import Optional

from . import channels_browser

_POLL_INTERVAL = 2.0
DEFAULT_TIMEOUT = int(os.environ.get("CHANNELS_LOGIN_TIMEOUT", "300") or 300)

# 落盘文件名：微信开放平台的码图实际是 JPEG，按魔数选扩展名
_QRCODE_FILENAME = "channels_qrcode.jpg"
_QRCODE_PNG_NAME = "channels_qrcode.png"


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


class ChannelsLoginManager:
    """视频号网页端扫码登录状态机（idle / pending / success / expired / failed）。"""

    def __init__(self) -> None:
        self._state = "idle"
        self._started_at = 0.0
        self._last_error = ""
        self._expires_at = ""
        self._lock = asyncio.Lock()
        self._watch: Optional[asyncio.Task] = None
        self._page = None
        self._qrcode_b64 = ""

    # ---------- 对外 ----------
    async def start_qrcode(self) -> dict:
        """发起（或刷新）扫码登录，返回二维码图片（base64 + 落盘路径）。"""
        if not channels_browser.browser_enabled():
            return {
                "code": 500,
                "msg": "视频号浏览器已禁用或缺少 playwright/浏览器（"
                "pip install playwright && playwright install chromium），"
                "无法扫码登录；可改用元宝 Cookie 通道",
                "data": {"status": "failed"},
            }

        async with self._lock:
            self._last_error = ""
            try:
                if self._state == "pending" and self._page is not None:
                    # 二维码过期：刷新同一页面重新出码
                    await channels_browser.reload_login_page(self._page)
                    buf = await channels_browser.grab_qrcode(self._page)
                    if not buf:
                        raise RuntimeError("刷新二维码失败（页面结构可能变化）")
                    return self._pending_result(buf)

                await self._close_page_locked()
                page = await channels_browser.open_login_page()
                self._page = page
                buf = await channels_browser.grab_qrcode(page)
                if not buf:
                    await self._close_page_locked()
                    raise RuntimeError("未定位到登录二维码（页面结构可能变化）")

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
        """查询登录状态（不会为此启动浏览器）。"""
        logged_in = await channels_browser.is_logged_in()
        async with self._lock:
            if logged_in and self._state in ("idle", "expired", "failed"):
                self._state = "success"
                self._last_error = ""

            data: dict = {
                "status": self._state,
                "logged_in": logged_in,
                "profile_dir": str(channels_browser.PROFILE_DIR),
            }
            if self._state == "pending":
                data["qrcode_base64"] = self._qrcode_b64
            if self._started_at:
                data["elapsed"] = int(time.monotonic() - self._started_at)
            if self._expires_at:
                data["expires_at"] = self._expires_at
            if self._last_error:
                data["error"] = self._last_error
            return {"code": 200, "msg": "ok", "data": data}

    async def logged_in(self) -> dict:
        """供插件 UI 显示的轻量登录态查询。"""
        try:
            ok = await channels_browser.is_logged_in()
            err = ""
        except Exception as exc:  # noqa: BLE001
            ok, err = False, f"{type(exc).__name__}: {exc}"
        payload = {"logged_in": ok}
        if err:
            payload["error"] = err
        return {"code": 200, "msg": "ok", "data": payload}

    async def logout(self) -> dict:
        """退出登录：关闭登录页并清空 profile 中的 Cookie。"""
        self._cancel_watch()
        async with self._lock:
            await self._close_page_locked()
        try:
            await channels_browser.clear_login_state()
        except Exception as exc:  # noqa: BLE001
            return {
                "code": 500,
                "msg": f"{type(exc).__name__}: {exc}",
                "data": {"status": self._state},
            }
        async with self._lock:
            self._state = "idle"
            self._expires_at = ""
            self._last_error = ""
            self._qrcode_b64 = ""
        return {"code": 200, "msg": "已退出", "data": {"status": "idle"}}

    async def shutdown(self) -> None:
        """应用退出时停止轮询并释放浏览器。"""
        self._cancel_watch()
        async with self._lock:
            await self._close_page_locked()
        await channels_browser.shutdown()

    # ---------- 内部 ----------
    def _pending_result(self, buf: bytes) -> dict:
        """统一组装 pending 响应，并把二维码落盘方便直接打开图片扫码。"""
        self._qrcode_b64 = base64.b64encode(buf).decode("ascii")
        data: dict = {
            "status": "pending",
            "qrcode_base64": self._qrcode_b64,
            "expires_in": _env_int("CHANNELS_LOGIN_TIMEOUT", DEFAULT_TIMEOUT),
        }
        # 开放平台码图实际是 JPEG，按魔数决定落盘扩展名
        name = _QRCODE_FILENAME if buf[:3] == b"\xff\xd8\xff" else _QRCODE_PNG_NAME
        path = channels_browser.DATA_DIR / name
        try:
            path.write_bytes(buf)
            data["qrcode_path"] = str(path)
        except OSError:
            pass
        return {"code": 200, "msg": "ok", "data": data}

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
        """后台轮询：出现登录 Cookie 即成功，超时置 expired。"""
        timeout = _env_int("CHANNELS_LOGIN_TIMEOUT", DEFAULT_TIMEOUT)
        try:
            while True:
                await asyncio.sleep(_POLL_INTERVAL)
                if await channels_browser.is_logged_in():
                    async with self._lock:
                        self._state = "success"
                        self._started_at = 0.0
                        self._last_error = ""
                        self._expires_at = (
                            await channels_browser.login_cookie_expires_at()
                        )
                        await self._close_page_locked()
                    channels_browser._log("login", "视频号登录成功，登录态已持久化")
                    return
                if time.monotonic() - self._started_at >= timeout:
                    async with self._lock:
                        self._state = "expired"
                        self._last_error = "扫码超时"
                        await self._close_page_locked()
                    channels_browser._log("login", "视频号登录超时")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            async with self._lock:
                if self._state == "pending":
                    self._state = "failed"
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    await self._close_page_locked()


_manager: Optional[ChannelsLoginManager] = None


def get_channels_login_manager() -> ChannelsLoginManager:
    """进程内单例。"""
    global _manager
    if _manager is None:
        _manager = ChannelsLoginManager()
    return _manager
