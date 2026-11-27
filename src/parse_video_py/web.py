import dataclasses
import ipaddress
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from fastapi_mcp import FastApiMCP

from parse_video_py import VideoSource, douyin_browser, parse_video_id, parse_video_share_url
from parse_video_py.douyin_login import get_douyin_login_manager
from parse_video_py.utils import (
    close_shared_client,
    create_dedicated_async_client,
    extract_url,
)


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
async def share_url_parse(url: str):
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
            "data": dataclasses.asdict(video_info),
        }
    except Exception as err:
        return {
            "code": 500,
            "msg": f"{type(err).__name__}: {err}",
        }


@app.get("/video/id/parse", dependencies=_auth_dependency)
async def video_id_parse(source: VideoSource, video_id: str):
    try:
        video_info = await parse_video_id(source, video_id)
        return {
            "code": 200,
            "msg": "解析成功",
            "data": dataclasses.asdict(video_info),
        }
    except Exception as err:
        return {
            "code": 500,
            "msg": f"{type(err).__name__}: {err}",
        }


@app.get("/download", dependencies=_auth_dependency)
async def download_proxy(url: str):
    """代理下载：由后端带 Referer/UA 拉取资源并流式返回，绕过抖音等 CDN 防盗链。"""
    if not url or not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "无效的下载地址")
    if not _is_safe_download_url(url):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "禁止下载该地址")

    headers = _build_download_headers(url)
    client = create_dedicated_async_client(
        timeout=httpx.Timeout(60.0, connect=15.0),
        follow_redirects=True,
    )
    try:
        upstream = await client.send(
            client.build_request("GET", url, headers=headers), stream=True
        )
        upstream.raise_for_status()

        content_type = upstream.headers.get("content-type", "application/octet-stream")
        content_length = upstream.headers.get("content-length")
        media_type = content_type.split(";")[0].strip() or "application/octet-stream"

        async def stream():
            try:
                async for chunk in upstream.aiter_bytes(1024 * 512):
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        resp_headers = {"Cache-Control": "no-store"}
        if content_length:
            resp_headers["Content-Length"] = content_length

        return StreamingResponse(
            stream(),
            status_code=200,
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



# ============ 账号中心（仅抖音扫码登录） ============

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
        _CACHE_FILE.write_text(_json.dumps(_ACCOUNT_CACHE, ensure_ascii=False), encoding="utf-8")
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
            await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=15000)
            await page.wait_for_timeout(2500)
            data = await page.evaluate(
                "() => { const img=document.querySelector('img[src*=\'aweme-avatar\']');"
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


async def _compute_account(platform: str) -> dict:
    if platform != "douyin":
        raise HTTPException(400, "unknown platform")
    logged_in = False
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
        "status": "success" if logged_in else "idle",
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
        return {"logged_in": False, "name": "", "avatar": "", "expires_at": "",
                "status": "unknown", "loading": True}
    age = int(_time.time()) - int(data.get("updated_at") or 0)
    if age > 300:
        _asyncio.create_task(_refresh_account(platform))
    out = dict(data)
    out["age"] = age
    out["loading"] = False
    return out


@app.get("/accounts/status", dependencies=_auth_dependency)
async def accounts_status():
    return {"code": 200, "data": {"douyin": _quick_status("douyin")}}


async def _start_qr(platform: str) -> None:
    _QR_STATE[platform] = {"status": "loading"}
    try:
        res = await get_douyin_login_manager().start_qrcode()
        data = dict(res.get("data") or {})
        data["status"] = data.get("status") or "pending"
        if res.get("code") != 200:
            data = {"status": "failed", "error": str(res.get("msg") or "")}
    except Exception as exc:  # noqa: BLE001
        data = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    _QR_STATE[platform] = data


@app.get("/accounts/douyin/qrcode", dependencies=_auth_dependency)
async def accounts_qrcode():
    platform = "douyin"
    cur = _QR_STATE.get(platform) or {}
    if cur.get("status") not in ("pending", "success") and not cur.get("_started"):
        cur["_started"] = True
        _QR_STATE[platform] = cur
        _asyncio.create_task(_start_qr(platform))
    return {"code": 200, "data": {"status": "loading"}}


@app.get("/accounts/douyin/status", dependencies=_auth_dependency)
async def accounts_platform_status():
    platform = "douyin"
    data = _quick_status(platform)
    qr = _QR_STATE.get(platform) or {}
    if qr.get("status") == "pending" and qr.get("qrcode_base64"):
        data["qrcode_base64"] = qr["qrcode_base64"]
        data["qr_status"] = "pending"
    elif qr.get("status") == "failed":
        data["qr_status"] = "failed"
        data["qr_error"] = qr.get("error", "")
    else:
        data["qr_status"] = qr.get("status", "idle")
    return {"code": 200, "data": data}


@app.post("/accounts/douyin/logout", dependencies=_auth_dependency)
async def accounts_logout():
    platform = "douyin"
    try:
        await get_douyin_login_manager().cancel()
        try:
            await douyin_browser.shutdown()
        except Exception:
            pass
    finally:
        _QR_STATE.pop(platform, None)
        _load_cache()[platform] = {
            "logged_in": False, "name": "", "avatar": "", "expires_at": "",
            "status": "idle", "updated_at": int(_time.time()),
        }
        _save_cache()
    return {"code": 200, "data": _load_cache()[platform]}


@app.post("/accounts/douyin/refresh", dependencies=_auth_dependency)
async def accounts_refresh():
    data = await _refresh_account("douyin")
    return {"code": 200, "data": data}


mcp.setup_server()
