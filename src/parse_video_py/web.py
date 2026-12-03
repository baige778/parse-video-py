import dataclasses
import ipaddress
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from fastapi_mcp import FastApiMCP

from parse_video_py import (
    VideoSource,
    douyin_browser,
    parse_video_id,
    parse_video_share_url,
)
from parse_video_py import channels_browser
from parse_video_py.channels_decrypt import (
    DEFAULT_ENC_LIMIT,
    decrypt_bytes,
    parse_decode_key,
)
from parse_video_py.channels_login import get_channels_login_manager
from parse_video_py.douyin_login import get_douyin_login_manager
from parse_video_py.parser.base import VideoInfo
from parse_video_py.utils import (
    close_shared_client,
    create_dedicated_async_client,
    extract_url,
)
from parse_video_py.yuanbao_login import get_yuanbao_login_manager


def _get_templates_dir() -> str:
    # 模板已移入 src/parse_video_py/templates/，与 web.py 同级
    templates_dir = Path(__file__).parent / "templates"
    if templates_dir.is_dir():
        return str(templates_dir)
    raise FileNotFoundError("templates 目录未找到")


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    # 应用退出时关闭抖音登录浏览器，释放内存
    await get_douyin_login_manager().shutdown()
    # 元宝与视频号共用一个常驻浏览器：先关各自的登录页，最后由视频号关浏览器
    await get_yuanbao_login_manager().shutdown()
    await get_channels_login_manager().shutdown()
    # 关闭全局共享 HTTP 客户端连接池
    await close_shared_client()


app = FastAPI(lifespan=lifespan)

mcp = FastApiMCP(app)
mcp.mount_http()

templates = Jinja2Templates(directory=_get_templates_dir())


def _build_auth_dependency() -> list[Depends]:
    """根据环境变量动态构建 Basic Auth 依赖项"""
    basic_auth_username = os.getenv("PARSE_VIDEO_USERNAME")
    basic_auth_password = os.getenv("PARSE_VIDEO_PASSWORD")

    if not (basic_auth_username and basic_auth_password):
        return []

    security = HTTPBasic()

    def verify_credentials(credentials: HTTPBasicCredentials = Depends(security)):
        correct_username = secrets.compare_digest(
            credentials.username, basic_auth_username
        )
        correct_password = secrets.compare_digest(
            credentials.password, basic_auth_password
        )
        if not (correct_username and correct_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password",
                headers={"WWW-Authenticate": "Basic"},
            )
        return credentials

    return [Depends(verify_credentials)]


# 模块加载时构建一次，避免每个路由装饰器重复调用
_auth_dependency = _build_auth_dependency()


# ============ 下载代理（绕过抖音等 CDN 防盗链） ============
_DOWNLOAD_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

# 需要带 Referer 才能下载的防盗链 CDN（域名后缀 -> Referer）
_ANTI_LEECH_REFERERS: tuple[tuple[str, str], ...] = (
    ("douyinvod.com", "https://www.douyin.com/"),
    ("iesdouyin.com", "https://www.douyin.com/"),
    ("douyinpic.com", "https://www.douyin.com/"),
    ("douyinstatic.com", "https://www.douyin.com/"),
    ("amemv.com", "https://www.douyin.com/"),
    ("zjcdn.com", "https://www.douyin.com/"),
    ("pstatp.com", "https://www.douyin.com/"),
    ("byteimg.com", "https://www.douyin.com/"),
    ("bytecdn.cn", "https://www.douyin.com/"),
    ("snssdk.com", "https://www.douyin.com/"),
    ("muscdn.com", "https://www.douyin.com/"),
    ("finder.video.qq.com", "https://channels.weixin.qq.com/"),
    ("finder-preview.video.qq.com", "https://channels.weixin.qq.com/"),
)


def _build_download_headers(url: str) -> dict:
    """为下载请求构造 headers，针对抖音等防盗链 CDN 附带正确 Referer。"""
    host = (urlparse(url).hostname or "").lower()
    headers = {"User-Agent": _DOWNLOAD_UA}
    for suffix, referer in _ANTI_LEECH_REFERERS:
        if host == suffix or host.endswith("." + suffix):
            headers["Referer"] = referer
            break
    return headers


def _is_safe_download_url(url: str) -> bool:
    """拦截内网/本地/保留地址，避免被当作 SSRF 代理滥用。"""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # 域名，放行
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


# ============ 加密直链（视频号）改写与解密参数 ============
def _download_base_url(request: Request) -> str:
    """解密代理的公网基址：显式配置优先，其次按请求的 Host 推导。

    服务常跑在 Docker/反代后面，Host 头可能不可达，生产环境建议显式设置
    PARSE_VIDEO_PY_PUBLIC_BASE_URL=https://your-domain.com
    """
    base = (os.getenv("PARSE_VIDEO_PY_PUBLIC_BASE_URL") or "").strip()
    if base:
        return base.rstrip("/")
    forwarded_host = (
        (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    )
    host = forwarded_host or (request.headers.get("host") or "").strip()
    if host:
        scheme = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        return f"{scheme or request.url.scheme}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _video_info_to_dict(video_info: VideoInfo, request: Request) -> dict:
    """VideoInfo → API 响应；带 decodeKey 的加密直链改写成本服务的解密代理。"""
    data = dataclasses.asdict(video_info)
    decode_key = str(data.get("decode_key") or "")
    video_url = str(data.get("video_url") or "")

    def _proxy(raw_url: str) -> str:
        query = urlencode(
            {
                "url": raw_url,
                "dk": decode_key,
                "enc": int(data.get("enc_limit") or 0) or DEFAULT_ENC_LIMIT,
            }
        )
        return f"{_download_base_url(request)}/download?{query}"

    if decode_key:
        if video_url:
            data["video_url"] = _proxy(video_url)
        data["video_url_list"] = [
            _proxy(u) for u in (data.get("video_url_list") or []) if u
        ]
    return data


@app.get("/", response_class=HTMLResponse, dependencies=_auth_dependency)
async def read_item(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "title": "github.com/baige778/parse-video-py Demo",
        },
    )


@app.get("/video/share/url/parse", dependencies=_auth_dependency)
async def share_url_parse(url: str, request: Request):
    video_share_url = extract_url(url)
    if video_share_url is None:
        return {
            "code": 400,
            "msg": "未检测到有效的分享链接",
        }

    try:
        video_info = await parse_video_share_url(video_share_url)
        return {
            "code": 200,
            "msg": "解析成功",
            "data": _video_info_to_dict(video_info, request),
        }
    except Exception as err:
        return {
            "code": 500,
            "msg": f"{type(err).__name__}: {err}",
        }


@app.get("/video/id/parse", dependencies=_auth_dependency)
async def video_id_parse(source: VideoSource, video_id: str, request: Request):
    try:
        video_info = await parse_video_id(source, video_id)
        return {
            "code": 200,
            "msg": "解析成功",
            "data": _video_info_to_dict(video_info, request),
        }
    except Exception as err:
        return {
            "code": 500,
            "msg": f"{type(err).__name__}: {err}",
        }


@app.api_route("/download", methods=["GET", "HEAD"], dependencies=_auth_dependency)
async def download_proxy(
    url: str,
    request: Request,
    dk: str = "",
    enc: int = 0,
):
    """代理下载：由后端带 Referer/UA 拉取资源并流式返回，绕过 CDN 防盗链。

    视频号等平台的直链是**加密流**（文件前 enc 字节被 Isaac64 密钥流异或），
    传入 ``dk``（decodeKey）与 ``enc``（加密字节数）时，后端边下边解密，
    调用方拿到的就是可直接播放的 MP4。
    """
    if not url or not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "无效的下载地址")
    if not _is_safe_download_url(url):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "禁止下载该地址")

    enc_key = parse_decode_key(dk)
    enc_limit = max(0, int(enc or 0))
    if enc_key is not None and enc_limit <= 0:
        enc_limit = DEFAULT_ENC_LIMIT

    headers = _build_download_headers(url)
    range_header = (request.headers.get("range") or "").strip()
    if range_header:
        headers["Range"] = range_header

    client = create_dedicated_async_client(
        timeout=httpx.Timeout(60.0, connect=15.0),
        follow_redirects=True,
    )
    try:
        upstream = await client.send(
            client.build_request("GET", url, headers=headers), stream=True
        )
        upstream.raise_for_status()

        # 带 Range 时按上游实际起始偏移解密，避免密钥流错位
        position = 0
        content_range = upstream.headers.get("content-range", "")
        if enc_key is not None and " " in content_range:
            try:
                position = int(content_range.split(" ", 1)[1].split("-")[0])
            except (ValueError, IndexError):
                position = 0

        content_type = upstream.headers.get("content-type", "application/octet-stream")
        content_length = upstream.headers.get("content-length")
        media_type = content_type.split(";")[0].strip() or "application/octet-stream"

        async def stream():
            nonlocal position
            try:
                async for chunk in upstream.aiter_bytes(1024 * 512):
                    if enc_key is not None and position < enc_limit and chunk:
                        decrypted = decrypt_bytes(chunk, enc_key, enc_limit, position)
                        position += len(chunk)
                        yield decrypted
                        continue
                    position += len(chunk)
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        resp_headers = {"Cache-Control": "no-store"}
        if content_length:
            resp_headers["Content-Length"] = content_length

        # HEAD 只回头部：必须提前收尾，否则流式响应会一直写满整个文件（实测卡 45s），
        # 插件用 HEAD 探测文件大小时会白白超时一次
        if request.method.upper() == "HEAD":
            await upstream.aclose()
            await client.aclose()
            return Response(
                status_code=upstream.status_code,
                headers=resp_headers,
                media_type=media_type,
            )

        return StreamingResponse(
            stream(),
            status_code=upstream.status_code,
            media_type=media_type,
            headers=resp_headers,
        )
    except httpx.HTTPStatusError as err:
        await client.aclose()
        raise HTTPException(
            err.response.status_code,
            f"上游下载失败: HTTP {err.response.status_code}",
        )
    except Exception as err:
        await client.aclose()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"下载失败: {err}")


@app.get("/douyin/login/qrcode", dependencies=_auth_dependency)
async def douyin_login_qrcode():
    """发起抖音扫码登录，返回二维码图片（文件路径 + base64）。"""
    return await get_douyin_login_manager().start_qrcode()


@app.get("/douyin/login/status", dependencies=_auth_dependency)
async def douyin_login_status():
    """查询抖音扫码登录状态。"""
    return await get_douyin_login_manager().status()


@app.get("/douyin/login/cancel", dependencies=_auth_dependency)
async def douyin_login_cancel():
    """取消当前抖音扫码登录并关闭浏览器。"""
    return await get_douyin_login_manager().cancel()


@app.get("/douyin/login/logged_in", dependencies=_auth_dependency)
async def douyin_login_logged_in():
    """查询常驻浏览器 profile 当前是否已登录抖音（供插件 UI 显示登录状态）。"""
    try:
        logged_in = await douyin_browser.is_logged_in()
    except Exception as exc:
        return {
            "code": 200,
            "msg": "error",
            "data": {"logged_in": False, "error": f"{type(exc).__name__}: {exc}"},
        }
    return {"code": 200, "msg": "ok", "data": {"logged_in": logged_in}}


# ============ 账号中心（抖音 / 视频号 / 元宝 扫码登录） ============

import asyncio as _asyncio
import json as _json
import pathlib as _pathlib
import time as _time

_CACHE_FILE = _pathlib.Path("/data/account_cache.json")
_ACCOUNT_CACHE: dict = {}
_QR_STATE: dict = {}


def _load_cache() -> dict:
    global _ACCOUNT_CACHE
    if _ACCOUNT_CACHE:
        return _ACCOUNT_CACHE
    try:
        _ACCOUNT_CACHE = _json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        _ACCOUNT_CACHE = {}
    return _ACCOUNT_CACHE


def _save_cache() -> None:
    try:
        _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_FILE.write_text(
            _json.dumps(_ACCOUNT_CACHE, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        pass


async def _douyin_profile() -> dict:
    """读取抖音昵称/头像/有效期（可能较慢，只在后台刷新时调用）。"""
    info = {"name": "", "avatar": "", "expires_at": ""}
    getter = getattr(douyin_browser, "get_profile", None)
    if callable(getter):
        try:
            got = await getter()
            name = (got.get("name") or "").strip()
            if name in ("搜索", "登录", "注册", "首页"):
                name = ""
            got["name"] = name
            return got
        except Exception:
            return info

    async def _read(ctx):
        import time as _time

        try:
            cookies = await ctx.cookies()
            for c in cookies:
                if c.get("name") in ("sessionid", "sid_tt") and c.get("expires"):
                    info["expires_at"] = _time.strftime(
                        "%Y-%m-%d %H:%M", _time.localtime(float(c["expires"]))
                    )
                    break
        except Exception:
            pass
        page = await ctx.new_page()
        try:
            await page.goto(
                "https://www.douyin.com/", wait_until="domcontentloaded", timeout=15000
            )
            await page.wait_for_timeout(2500)
            data = await page.evaluate(
                "() => { const img=document.querySelector('img[src*='aweme-avatar']');"
                " return {avatar: img?img.src:'', name: img&&img.alt?img.alt.trim():''}; }"
            )
            name = (data.get("name") or "").strip()
            if name in ("搜索", "登录", "注册", "首页"):
                name = ""
            info["avatar"] = data.get("avatar", "")
            info["name"] = name
        except Exception:
            pass
        finally:
            try:
                await page.close()
            except Exception:
                pass
        return info

    try:
        return await douyin_browser.with_context(_read)
    except Exception:
        return info


_ACCOUNT_PLATFORMS = ("douyin", "channels", "yuanbao")
_QR_REFRESH_AFTER = 60  # 二维码约 2 分钟失效，pending 超过该秒数再请求就重新出码


def _sniff_mime(base64_text: str) -> str:
    """按 base64 首字节猜图片 MIME，供前端 data URI 使用。"""
    if not base64_text:
        return "image/png"
    head = base64_text[:12]
    if head.startswith("/9j/"):
        return "image/jpeg"
    if head.startswith("iVBOR"):
        return "image/png"
    if head.startswith("R0lGOD"):
        return "image/gif"
    if head.startswith("UklGR"):
        return "image/webp"
    return "image/png"


async def _douyin_account() -> dict:
    try:
        logged_in = await douyin_browser.is_logged_in()
    except Exception:
        logged_in = False
    profile = await _douyin_profile() if logged_in else {}
    return {
        "logged_in": logged_in,
        "name": profile.get("name", ""),
        "avatar": profile.get("avatar", ""),
        "expires_at": profile.get("expires_at", ""),
        "note": "扫码登录抖音网页版",
    }


async def _channels_account() -> dict:
    """视频号（channels.weixin.qq.com）登录态；不启动浏览器，读 profile Cookie。"""
    try:
        logged_in = await channels_browser.is_logged_in()
    except Exception:
        logged_in = False
    expires_at = ""
    if logged_in:
        try:
            expires_at = await channels_browser.login_cookie_expires_at()
        except Exception:
            expires_at = ""
    return {
        "logged_in": logged_in,
        "name": "",
        "avatar": "",
        "expires_at": expires_at,
        "note": "扫码登录视频号网页端（可解析视频直链）",
    }


async def _yuanbao_account() -> dict:
    """元宝登录态（视频号「元宝通道」所需 Cookie）。"""
    mgr = get_yuanbao_login_manager()
    try:
        res = await mgr.logged_in()
        data = res.get("data") or {}
    except Exception:
        data = {}
    logged_in = bool(data.get("logged_in"))
    source = str(data.get("cookie_source") or "none")
    note = {
        "env": "Cookie 来源：环境变量",
        "file": "Cookie 来源：扫码落盘",
    }.get(source, "未登录元宝")
    return {
        "logged_in": logged_in,
        "name": "",
        "avatar": "",
        "expires_at": "",
        "note": note,
    }


_ACCOUNT_CALCULATORS = {
    "douyin": _douyin_account,
    "channels": _channels_account,
    "yuanbao": _yuanbao_account,
}


async def _compute_account(platform: str) -> dict:
    calculator = _ACCOUNT_CALCULATORS.get(platform)
    if calculator is None:
        raise HTTPException(400, f"unknown platform: {platform}")
    info = await calculator()
    return {
        "logged_in": info["logged_in"],
        "name": info.get("name", ""),
        "avatar": info.get("avatar", ""),
        "expires_at": info.get("expires_at", ""),
        "note": info.get("note", ""),
        "status": "success" if info["logged_in"] else "idle",
        "updated_at": int(_time.time()),
    }


async def _refresh_account(platform: str) -> dict:
    data = await _compute_account(platform)
    _load_cache()[platform] = data
    _save_cache()
    return data


def _quick_status(platform: str) -> dict:
    cache = _load_cache()
    data = cache.get(platform)
    if data is None:
        _asyncio.create_task(_refresh_account(platform))
        return {
            "logged_in": False,
            "name": "",
            "avatar": "",
            "expires_at": "",
            "note": "",
            "status": "unknown",
            "loading": True,
        }
    age = int(_time.time()) - int(data.get("updated_at") or 0)
    if age > 300:
        _asyncio.create_task(_refresh_account(platform))
    out = dict(data)
    out["age"] = age
    out["loading"] = False
    return out


def _login_manager(platform: str):
    if platform == "douyin":
        return get_douyin_login_manager()
    if platform == "channels":
        return get_channels_login_manager()
    if platform == "yuanbao":
        return get_yuanbao_login_manager()
    return None


def _check_platform(platform: str) -> str:
    if platform not in _ACCOUNT_PLATFORMS:
        raise HTTPException(400, f"unknown platform: {platform}")
    return platform


@app.get("/accounts/status", dependencies=_auth_dependency)
async def accounts_status():
    return {"code": 200, "data": {p: _quick_status(p) for p in _ACCOUNT_PLATFORMS}}


async def _start_qr(platform: str) -> None:
    _QR_STATE[platform] = {"status": "loading", "started_at": _time.time()}
    try:
        manager = _login_manager(platform)
        if manager is None:
            raise RuntimeError(f"平台 {platform} 无扫码登录实现")
        res = await manager.start_qrcode()
        if res.get("code") != 200:
            data = {
                "status": "failed",
                "error": str(res.get("msg") or ""),
                "started_at": _time.time(),
            }
        else:
            data = dict(res.get("data") or {})
            data["status"] = data.get("status") or "pending"
            data["qrcode_mime"] = _sniff_mime(data.get("qrcode_base64") or "")
            data["started_at"] = _time.time()
    except Exception as exc:  # noqa: BLE001
        data = {
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "started_at": _time.time(),
        }
    _QR_STATE[platform] = data


@app.get("/accounts/{platform}/qrcode", dependencies=_auth_dependency)
async def accounts_qrcode(platform: str):
    """取该平台登录二维码（后台生成，前端轮询 /accounts/{platform}/status 拿图）。

    pending 状态下再次请求会在超过 60 秒后刷新二维码，避免二维码过期后卡住。
    """
    _check_platform(platform)
    cur = _QR_STATE.get(platform) or {}
    status = cur.get("status")
    started_at = float(cur.get("started_at") or 0)
    expired = (_time.time() - started_at) > _QR_REFRESH_AFTER if started_at else True
    need = (
        status in (None, "failed", "idle", "success", "expired")
        or (status == "pending" and not cur.get("qrcode_base64"))
        or (status == "pending" and expired)
    )
    if need and not cur.get("_starting"):
        cur["_starting"] = True
        _QR_STATE[platform] = dict(cur)
        _asyncio.create_task(_start_qr(platform))
    return {"code": 200, "data": {"status": "loading"}}


async def _live_logged_in(platform: str) -> bool:
    """实时登录态探测（轻量，不抓昵称头像）：扫码轮询期间不能依赖 5 分钟缓存。"""
    try:
        if platform == "douyin":
            return bool(await douyin_browser.is_logged_in())
        if platform == "channels":
            return bool(await channels_browser.is_logged_in())
        if platform == "yuanbao":
            res = await get_yuanbao_login_manager().logged_in()
            return bool((res.get("data") or {}).get("logged_in"))
    except Exception:
        return False
    return False


@app.get("/accounts/{platform}/status", dependencies=_auth_dependency)
async def accounts_platform_status(platform: str):
    _check_platform(platform)
    qr = _QR_STATE.get(platform) or {}

    # 二维码挂着时：实时判定登录结果，成功立刻刷新缓存，前端 poll 一次即可收尾
    if qr.get("status") == "pending" and await _live_logged_in(platform):
        _QR_STATE[platform] = {
            "status": "success",
            "started_at": float(qr.get("started_at") or _time.time()),
        }
        qr = _QR_STATE[platform]
        try:
            await _refresh_account(platform)
        except Exception:
            pass

    data = _quick_status(platform)
    if qr.get("status") == "pending" and qr.get("qrcode_base64"):
        data["qrcode_base64"] = qr["qrcode_base64"]
        data["qrcode_mime"] = qr.get("qrcode_mime") or "image/png"
        data["qr_status"] = "pending"
    elif qr.get("status") == "loading":
        data["qr_status"] = "loading"
    elif qr.get("status") == "failed":
        data["qr_status"] = "failed"
        data["qr_error"] = qr.get("error", "")
    else:
        data["qr_status"] = qr.get("status", "idle")
    return {"code": 200, "data": data}


@app.post("/accounts/{platform}/logout", dependencies=_auth_dependency)
async def accounts_logout(platform: str):
    _check_platform(platform)
    try:
        manager = _login_manager(platform)
        logout = getattr(manager, "logout", None)
        if callable(logout):
            await logout()
        else:
            cancel = getattr(manager, "cancel", None)
            if callable(cancel):
                await cancel()
        if platform == "douyin":
            try:
                await douyin_browser.shutdown()
            except Exception:
                pass
    finally:
        _QR_STATE.pop(platform, None)
        _load_cache()[platform] = {
            "logged_in": False,
            "name": "",
            "avatar": "",
            "expires_at": "",
            "note": "",
            "status": "idle",
            "updated_at": int(_time.time()),
        }
        _save_cache()
    return {"code": 200, "data": _load_cache()[platform]}


@app.post("/accounts/{platform}/refresh", dependencies=_auth_dependency)
async def accounts_refresh(platform: str):
    _check_platform(platform)
    data = await _refresh_account(platform)
    return {"code": 200, "data": data}


# ============ 视频号（微信）扫码登录 ============
@app.get("/channels/login/qrcode", dependencies=_auth_dependency)
async def channels_login_qrcode():
    """发起视频号扫码登录，返回二维码图片（base64 + 落盘路径）。"""
    return await get_channels_login_manager().start_qrcode()


@app.get("/channels/login/status", dependencies=_auth_dependency)
async def channels_login_status():
    """查询视频号扫码登录状态。"""
    return await get_channels_login_manager().status()


@app.get("/channels/login/logged_in", dependencies=_auth_dependency)
async def channels_login_logged_in():
    """轻量查询常驻 profile 是否已有视频号登录态（不启动浏览器）。"""
    return await get_channels_login_manager().logged_in()


@app.get("/channels/login/logout", dependencies=_auth_dependency)
async def channels_login_logout():
    """退出视频号登录：清空 profile Cookie 并回收常驻浏览器。"""
    return await get_channels_login_manager().logout()


# ============ 元宝（yuanbao.tencent.com）扫码登录 ============
@app.get("/yuanbao/login/qrcode", dependencies=_auth_dependency)
async def yuanbao_login_qrcode():
    """发起元宝扫码登录（视频号「元宝通道」所需），返回二维码。"""
    return await get_yuanbao_login_manager().start_qrcode()


@app.get("/yuanbao/login/status", dependencies=_auth_dependency)
async def yuanbao_login_status():
    """查询元宝登录状态与 Cookie 来源（env / file / none）。"""
    return await get_yuanbao_login_manager().status()


@app.get("/yuanbao/login/logged_in", dependencies=_auth_dependency)
async def yuanbao_login_logged_in():
    """轻量查询元宝登录态。"""
    return await get_yuanbao_login_manager().logged_in()


@app.get("/yuanbao/login/debug", dependencies=_auth_dependency)
async def yuanbao_login_debug():
    """诊断元宝登录态：Cookie 清单与元宝接口连通性。"""
    return await get_yuanbao_login_manager().debug()


@app.get("/yuanbao/login/logout", dependencies=_auth_dependency)
async def yuanbao_login_logout():
    """退出元宝登录：清空 Cookie 与落盘文件。"""
    return await get_yuanbao_login_manager().logout()


mcp.setup_server()
