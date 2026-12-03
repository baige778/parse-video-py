# -*- coding: utf-8 -*-
"""微信视频号常驻浏览器（Playwright 持久化 profile + 响应嗅探）。

视频号网页端（channels.weixin.qq.com）不提供稳定的免登录取流接口，
真实视频地址只在**已登录**的页面请求里出现。本模块用一套常驻的
持久化 Chromium profile 长期持有登录态（与抖音兜底浏览器同一思路），
打开分享预览页并嗅探网络响应，拿到：

  * ``finder-preview/api/feed/get_feed_info`` 的 JSON —— 标题/作者/封面/
    ``objectDesc.media[0].url + urlToken`` 直链与 ``decodeKey``
  * ``finder.video.qq.com/...stodownload`` 的视频请求 —— 实际播放直链兜底

产物目录（默认 /data，可用 CHANNELS_DATA_DIR 覆盖）：
  channels_profile/       登录态持久化目录
  channels_qrcode.png     扫码登录二维码

环境变量：
  CHANNELS_DATA_DIR                        数据目录（回退 DOUYIN_DATA_DIR → /data）
  PARSE_VIDEO_PY_CHANNELS_PROFILE_DIR      profile 目录（默认 <data>/channels_profile）
  PARSE_VIDEO_PY_CHANNELS_NO_BROWSER       置 1 完全禁用浏览器兜底
  PARSE_VIDEO_PY_CHANNELS_TIMEOUT          单次嗅探超时秒（默认 25）
  PARSE_VIDEO_PY_CHANNELS_BROWSER_CHANNEL  浏览器 channel（chromium 以外的 msedge/chrome）
  PARSE_VIDEO_PY_CHANNELS_HEADLESS         置 0 显示浏览器窗口（调试用）
  PARSE_VIDEO_PY_CHANNELS_LOGIN_COOKIES    登录判定 Cookie 名（逗号分隔，可追加）
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

PREVIEW_PAGE_URL = "https://channels.weixin.qq.com/finder-preview/pages/sph?id={fid}"
# 登录页：二维码渲染在微信开放平台 iframe（open.weixin.qq.com/connect/qrconnect）里
LOGIN_PAGE_URL = "https://channels.weixin.qq.com/login.html"
CHANNELS_HOST = "channels.weixin.qq.com"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)

# 登录成功判定：profile 里出现这些 Cookie 即认为已登录视频号网页端
_DEFAULT_LOGIN_COOKIES = ("sessionid", "sessionid_ss", "wxuin", "bizuin")

# 登录页二维码在微信开放平台 iframe（open.weixin.qq.com/connect/qrconnect）里；
# 未就绪时容器里是一直在动的 loading 圈，元素截图会卡到超时，
# 所以统一用 JS 把 img.src / canvas.toDataURL 取出来再下载
_QR_EXTRACT_JS = """() => {
  const out = {imgs: [], canvases: []};
  document.querySelectorAll('img').forEach((el) => {
    const r = el.getBoundingClientRect();
    const s = el.currentSrc || el.src || '';
    if (s && r.width >= 60 && r.height >= 60) out.imgs.push(s);
  });
  document.querySelectorAll('canvas').forEach((el) => {
    const r = el.getBoundingClientRect();
    if (r.width >= 60) {
      try { out.canvases.push(el.toDataURL('image/png')); } catch (e) {}
    }
  });
  return out;
}"""
# 二维码加载失败时的重试文案（视频号助手登录页实测）
_QR_RETRY_TEXTS = ("点击重试", "刷新二维码", "重新加载")
_QR_MIN_SIZE = 100

_BROWSER_ARGS = (
    # 元宝登录凭证 hy_token 是会话级 Cookie，不加这个参数浏览器一退就丢，
    # 容器重启后会被迫重新扫码
    "--persist-session-cookies",
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--no-first-run",
    "--mute-audio",
)


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _env_flag(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def resolve_data_dir() -> Path:
    """数据目录：CHANNELS_DATA_DIR → DOUYIN_DATA_DIR → /data → ./data → 临时目录。"""
    candidates: list[str] = []
    for key in ("CHANNELS_DATA_DIR", "DOUYIN_DATA_DIR"):
        val = os.environ.get(key)
        if val:
            candidates.append(val)
    candidates.extend(["/data", "./data"])
    for raw in candidates:
        try:
            p = Path(raw)
            p.mkdir(parents=True, exist_ok=True)
            if os.access(p, os.W_OK):
                return p
        except OSError:
            continue
    return Path(tempfile.gettempdir()) / "channels"


def resolve_profile_dir() -> Path:
    env_dir = os.environ.get("PARSE_VIDEO_PY_CHANNELS_PROFILE_DIR")
    p = Path(env_dir) if env_dir else (_DATA_DIR / "channels_profile")
    p.mkdir(parents=True, exist_ok=True)
    return p


_DATA_DIR = resolve_data_dir()
DATA_DIR = _DATA_DIR
PROFILE_DIR = resolve_profile_dir()

_TIMEOUT = _env_int("PARSE_VIDEO_PY_CHANNELS_TIMEOUT", 25)
_CONTEXT_MAX_AGE = _env_int("PARSE_VIDEO_PY_CHANNELS_CONTEXT_MAX_AGE", 1800)
_QR_TIMEOUT = _env_int("PARSE_VIDEO_PY_CHANNELS_QR_TIMEOUT", 30)

_lock = asyncio.Lock()
_pw = None
_context = None
_launched_at = 0.0
_login_cookie_names = _DEFAULT_LOGIN_COOKIES


def _log(tag: str, msg: str) -> None:
    print(f"[parse-video-py][channels][{tag}] {msg}", file=sys.stderr, flush=True)


def browser_enabled() -> bool:
    """浏览器兜底是否可用（未显式关闭且 playwright 可导入）。"""
    if _env_flag("PARSE_VIDEO_PY_CHANNELS_NO_BROWSER"):
        return False
    try:
        import playwright.async_api  # noqa: F401
    except Exception:
        return False
    return True


def login_cookie_names() -> tuple[str, ...]:
    extra = (os.environ.get("PARSE_VIDEO_PY_CHANNELS_LOGIN_COOKIES") or "").strip()
    names = set(_DEFAULT_LOGIN_COOKIES)
    if extra:
        names.update(n.strip() for n in extra.split(",") if n.strip())
    return tuple(names)


async def _launch_context_locked():
    """懒加载持久化 context（调用方需已持有 _lock）。"""
    global _pw, _context, _launched_at

    if _context is not None:
        if _CONTEXT_MAX_AGE > 0 and time.monotonic() - _launched_at > _CONTEXT_MAX_AGE:
            _log("browser", "常驻浏览器已到生命周期，回收重建")
            await _recycle_locked()
        else:
            return _context

    from playwright.async_api import async_playwright

    if _pw is None:
        _pw = await async_playwright().start()

    kwargs = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=_env_flag("PARSE_VIDEO_PY_CHANNELS_HEADLESS", True),
        locale="zh-CN",
        viewport={"width": 1280, "height": 900},
        user_agent=_UA,
        args=list(_BROWSER_ARGS),
    )
    channel = (os.environ.get("PARSE_VIDEO_PY_CHANNELS_BROWSER_CHANNEL") or "").strip()
    if channel:
        kwargs["channel"] = channel

    try:
        _context = await _pw.chromium.launch_persistent_context(**kwargs)
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "ProcessSingleton" in text or "profile is already in use" in text:
            hint = (
                f"profile 已被另一个实例占用（{PROFILE_DIR}）：同一 profile 只能"
                "由一个进程使用，请确认只有一个 parse-video-py 服务在跑，"
                "或删除该目录下的 SingletonLock 后重试"
            )
        else:
            hint = (
                "未安装浏览器或依赖缺失，可执行 `playwright install chromium`，"
                "或设置 PARSE_VIDEO_PY_CHANNELS_BROWSER_CHANNEL=msedge/chrome "
                "复用系统浏览器；不需要浏览器兜底时设置 "
                "PARSE_VIDEO_PY_CHANNELS_NO_BROWSER=1"
            )
        raise RuntimeError(
            f"视频号浏览器启动失败：{type(exc).__name__}: {text[:160]}；{hint}"
        ) from exc

    _launched_at = time.monotonic()
    _log("browser", f"常驻浏览器已启动 profile={PROFILE_DIR}")
    return _context


async def get_context():
    """获取常驻浏览器 context（进程内单例，自动回收过期实例）。"""
    async with _lock:
        return await _launch_context_locked()


async def _recycle_locked() -> None:
    """关闭常驻 context（磁盘 profile 保留，登录态不丢）。"""
    global _context, _launched_at
    if _context is not None:
        try:
            await _context.close()
        except Exception:  # noqa: BLE001
            pass
        _context = None
    _launched_at = 0.0


async def shutdown() -> None:
    """应用退出时释放浏览器与 Playwright 驱动。"""
    global _pw, _context, _launched_at
    async with _lock:
        if _context is not None:
            try:
                await _context.close()
            except Exception:  # noqa: BLE001
                pass
            _context = None
        _launched_at = 0.0
    if _pw is not None:
        try:
            await _pw.stop()
        except Exception:  # noqa: BLE001
            pass
        _pw = None


async def channels_cookies() -> list[dict]:
    """返回 profile 中属于 weixin.qq.com 域的 Cookie。"""
    ctx = await get_context()
    cookies = await ctx.cookies()
    return [
        c
        for c in cookies
        if isinstance(c, dict) and str(c.get("domain", "")).endswith("weixin.qq.com")
    ]


async def is_logged_in_live() -> bool:
    """登录态判定（会启动常驻浏览器）。"""
    if not browser_enabled():
        return False
    ctx = await get_context()
    cookies = await ctx.cookies()
    names = {c.get("name") for c in cookies if isinstance(c, dict)}
    return bool(names & set(login_cookie_names()))


def _profile_cookie_db() -> Optional[Path]:
    """定位 profile 里的 Chromium Cookie 库。"""
    for rel in (
        Path("Default") / "Network" / "Cookies",
        Path("Default") / "Cookies",
    ):
        p = PROFILE_DIR / rel
        if p.is_file():
            return p
    return None


def profile_has_login_cookie() -> bool:
    """只读磁盘 profile 判定登录态（不启动浏览器，供状态轮询接口用）。"""
    db = _profile_cookie_db()
    if db is None:
        return False
    import sqlite3

    sql = (
        "select 1 from cookies where host_key like '%weixin.qq.com' "
        f"and name in ({','.join('?' for _ in login_cookie_names())}) limit 1"
    )
    try:
        uri = f"file:{db.as_posix()}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            return conn.execute(sql, login_cookie_names()).fetchone() is not None
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        _log("login", f"读取磁盘 Cookie 失败（忽略）: {type(exc).__name__}: {exc}")
        return False


async def is_logged_in() -> bool:
    """登录态判定：浏览器已在运行则查内存 Cookie，否则只读磁盘 profile。"""
    if not browser_enabled():
        return False
    if _context is None:
        return profile_has_login_cookie()
    try:
        cookies = await channels_cookies()
    except Exception as exc:  # noqa: BLE001
        _log("login", f"读取 Cookie 失败: {type(exc).__name__}: {exc}")
        return False
    names = {c.get("name") for c in cookies}
    return bool(names & set(login_cookie_names()))


async def login_cookie_expires_at() -> str:
    """登录 Cookie 的最晚过期时间（人类可读），取不到返回空串。"""
    if _context is None:
        return ""
    wanted = set(login_cookie_names())
    latest = 0.0
    try:
        for c in await channels_cookies():
            if c.get("name") in wanted:
                exp = c.get("expires") or 0
                if exp and float(exp) > 0:
                    latest = max(latest, float(exp))
    except Exception:  # noqa: BLE001
        return ""
    if not latest:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(latest))


async def clear_login_state() -> None:
    """退出登录：关闭常驻浏览器并删除 profile 中的 Cookie 库。"""
    global _context, _launched_at
    async with _lock:
        if _context is not None:
            try:
                await _context.clear_cookies()
            except Exception:  # noqa: BLE001
                pass
            try:
                await _context.close()
            except Exception:  # noqa: BLE001
                pass
            _context = None
            _launched_at = 0.0

    db = _profile_cookie_db()
    if db is not None:
        for suffix in ("", "-wal", "-journal", "-shm"):
            target = Path(str(db) + suffix)
            try:
                if target.is_file():
                    target.unlink()
            except OSError:
                pass
    _log("login", "已清除视频号登录态")


async def open_login_page():
    """打开视频号登录页并返回 page（调用方负责关闭；页面必须留着，
    二维码扫码后由页面内 JS 轮询登录结果并写入 Cookie）。"""
    ctx = await get_context()
    page = await ctx.new_page()
    try:
        await page.goto(LOGIN_PAGE_URL, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:  # noqa: BLE001
        _log("qrcode", f"登录页加载异常（继续尝试取二维码）: {type(exc).__name__}")
    return page


async def reload_login_page(page) -> None:
    """刷新登录页（二维码过期时用）。"""
    try:
        await page.reload(wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(2500)
    except Exception as exc:  # noqa: BLE001
        _log("qrcode", f"刷新登录页失败: {type(exc).__name__}: {exc}")


def _decode_data_uri(src: str) -> Optional[bytes]:
    """data:image/png;base64,... → 字节。"""
    import base64

    try:
        _, _, payload = src.partition(",")
        body = base64.b64decode(payload)
        return body if len(body) > 200 else None
    except Exception:  # noqa: BLE001
        return None


async def collect_qr_images(page) -> list[bytes]:
    """从主文档与各 iframe 收集二维码图片字节（开放平台码图优先）。"""
    url_candidates: list[str] = []
    data_uri_candidates: list[str] = []
    for frame in [page] + list(getattr(page, "frames", []) or []):
        try:
            data = await frame.evaluate(_QR_EXTRACT_JS)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        for src in data.get("imgs") or []:
            if not isinstance(src, str):
                continue
            if "/connect/qrcode/" in src:
                url_candidates.insert(0, src)
            elif src.startswith("data:image"):
                data_uri_candidates.append(src)
        for src in data.get("canvases") or []:
            if isinstance(src, str) and src.startswith("data:image"):
                data_uri_candidates.append(src)

    out: list[bytes] = []
    for src in data_uri_candidates:
        png = _decode_data_uri(src)
        if png:
            out.append(png)

    requester = getattr(page, "request", None)
    for src in url_candidates:
        try:
            if requester is not None:
                resp = await requester.get(
                    src, headers={"Referer": LOGIN_PAGE_URL}, timeout=8000
                )
                if resp.ok:
                    body = await resp.body()
                    if len(body) > 200:
                        out.append(body)
                        continue
        except Exception as exc:  # noqa: BLE001
            _log("qrcode", f"下载二维码图片失败: {type(exc).__name__}")
        # 浏览器侧取不到时用 httpx 直连兜底（该码图本身是公开图片）
        try:
            from urllib.parse import urlparse

            import httpx

            host = urlparse(src).hostname or ""
            r = httpx.get(
                src,
                headers={
                    "Referer": f"https://{host}/",
                    "User-Agent": _UA,
                },
                timeout=10.0,
                follow_redirects=True,
            )
            if r.status_code == 200 and len(r.content) > 200:
                out.append(r.content)
        except Exception as exc:  # noqa: BLE001
            _log("qrcode", f"直连下载二维码失败: {type(exc).__name__}")
    return out


async def grab_qrcode(page=None, timeout: Optional[float] = None) -> Optional[bytes]:
    """取登录二维码图片（等 iframe 里的真实码图出现）。

    :param page: 复用已打开的登录页（登录管理器传自己的 page）；
                 为 None 时临时开一个页面并在取完后关闭
    :return: 图片字节，失败返回 None
    """
    wait = timeout if timeout and timeout > 0 else _QR_TIMEOUT
    own_page = page is None
    try:
        if own_page:
            page = await open_login_page()

        deadline = time.monotonic() + wait
        retried = False
        while time.monotonic() < deadline:
            images = await collect_qr_images(page)
            if images:
                return images[0]

            if not retried:  # 页面显示「加载失败，点击重试」时点一次
                for text in _QR_RETRY_TEXTS:
                    try:
                        await page.click(f"text={text}", timeout=1200)
                        retried = True
                        _log("qrcode", f"已点击「{text}」")
                        break
                    except Exception:  # noqa: BLE001
                        continue
            await asyncio.sleep(1.2)

        _log("qrcode", "未取到二维码码图，返回整页截图兜底")
        try:
            return await page.screenshot(timeout=8000)
        except Exception as exc:  # noqa: BLE001
            _log("qrcode", f"整页截图失败: {type(exc).__name__}: {str(exc)[:60]}")
            return None
    except Exception as exc:  # noqa: BLE001
        _log("qrcode", f"截取二维码失败: {type(exc).__name__}: {exc}")
        return None
    finally:
        if own_page and page is not None:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass


def _payload_media_present(payload: dict) -> bool:
    """get_feed_info 响应里是否已有可用直链（供嗅探提前结束等待）。"""
    if not payload:
        return False
    data = payload.get("data") or {}
    for media in (data.get("objectDesc") or {}).get("media") or []:
        if isinstance(media, dict) and media.get("url"):
            return True
    feed = data.get("feedInfo") or {}
    if feed.get("videoUrl"):
        return True
    for key in ("h264VideoInfo", "h265VideoInfo"):
        info = feed.get(key)
        if isinstance(info, dict) and info.get("videoUrl"):
            return True
    return False


async def sniff_feed_payload(
    sph_id: str,
    timeout: Optional[float] = None,
    done_check: Optional[Callable[[dict, str], bool]] = None,
) -> dict:
    """打开分享预览页，嗅探 feed 详情与视频直链。

    :return: ``{"feed_info": dict|None, "media_url": str, "logged_in": bool}``
    """
    if not sph_id:
        raise ValueError("视频号 ID 不能为空")
    if not browser_enabled():
        raise RuntimeError(
            "视频号浏览器兜底已关闭（PARSE_VIDEO_PY_CHANNELS_NO_BROWSER）"
        )

    wait = timeout if timeout and timeout > 0 else _TIMEOUT
    ctx = await get_context()
    page = await ctx.new_page()

    result: dict = {"feed_info": None, "media_url": "", "logged_in": True}
    done = asyncio.Event()

    def _complete() -> bool:
        if done_check is not None:
            try:
                return bool(done_check(result["feed_info"] or {}, result["media_url"]))
            except Exception:  # noqa: BLE001
                return False
        return _payload_media_present(result["feed_info"] or {}) or bool(
            result["media_url"]
        )

    async def _on_response(resp) -> None:
        try:
            url = resp.url
            headers = resp.headers or {}
            ctype = str(headers.get("content-type", ""))
            if "get_feed_info" in url and ("json" in ctype or "text" in ctype):
                try:
                    body = await resp.text()
                    payload = json.loads(body)
                except Exception:  # noqa: BLE001
                    return
                if isinstance(payload, dict):
                    result["feed_info"] = payload
                    if _complete():
                        done.set()
            elif (
                "stodownload" in url
                or (urlparse(url).hostname or "").endswith("finder.video.qq.com")
            ) and ctype.startswith("video/"):
                if not result["media_url"]:
                    result["media_url"] = url
                    if _complete():
                        done.set()
        except Exception:  # noqa: BLE001
            return

    page.on("response", lambda r: asyncio.create_task(_on_response(r)))
    started = time.monotonic()
    try:
        await page.goto(
            PREVIEW_PAGE_URL.format(fid=sph_id),
            wait_until="domcontentloaded",
            timeout=30000,
        )
        # 未登录时预览页只给封面；登录态下点击播放器可触发真实取流请求
        try:
            await page.wait_for_selector("video", timeout=5000)
            await page.click("video", timeout=2000)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(done.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass
    finally:
        try:
            await page.close()
        except Exception:  # noqa: BLE001
            pass

    result["logged_in"] = await is_logged_in()
    _log(
        "sniff",
        f"id={sph_id} 用时={time.monotonic() - started:.1f}s "
        f"feed={'y' if result['feed_info'] else 'n'} "
        f"sniffed_url={'y' if result['media_url'] else 'n'}",
    )
    return result
