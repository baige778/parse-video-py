# -*- coding: utf-8 -*-
"""微信视频号（WeChat Channels / 微信频道）解析。

与其他平台不同，视频号**没有稳定的免登录取流接口**，本解析器按三级策略降级：

  1. **元宝通道（纯 HTTP，需元宝登录 Cookie）**
     `POST yuanbao.tencent.com/api/weixin/get_parse_result` 把分享链接换成
     `playable_url`，其中的 `token`（generalToken）与 `eid`（exportId）是
     腾讯签发的临时预览凭证；再用凭证请求
     `channels.weixin.qq.com/finder-preview/api/feed/get_feed_info` 拿完整
     feed 详情（含视频直链与 decodeKey）。最稳、最快，无需浏览器。
  2. **免登录预览（纯 HTTP，通常只有封面/文案）**
     直接用分享短链的 id 作为 `shortUri` 调同一个预览接口，能拿到标题/作者/
     封面/图集；视频直链是否下发取决于腾讯侧策略，多数情况不下发。
  3. **常驻登录态浏览器嗅探（Playwright）**
     扫码登录 channels.weixin.qq.com 后打开分享预览页，嗅探
     `get_feed_info` 响应与 `finder.video.qq.com` 播放请求，拿到真实直链。

视频号 CDN 的 MP4 前 128KB 被 Isaac64 密钥流加密，响应里的 `decodeKey` 是
解密种子：`video_url` 会由 Web 层自动改写成本服务的 `/download` 解密代理，
调用方直接下载即得可播放文件（详见 channels_decrypt / web.py）。

环境变量：
  PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE      元宝（yuanbao.tencent.com）登录 Cookie
  PARSE_VIDEO_PY_CHANNELS_YUANBAO_HEADERS     追加/覆盖元宝请求头（JSON 字符串）
  PARSE_VIDEO_PY_CHANNELS_PREFER_BROWSER      置 1 优先走登录浏览器嗅探
  PARSE_VIDEO_PY_CHANNELS_NO_BROWSER          置 1 禁用浏览器兜底
  PARSE_VIDEO_PY_CHANNELS_TIMEOUT             浏览器嗅探超时秒（默认 25）
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import time
from urllib.parse import parse_qs, quote, urlparse

from ..channels_decrypt import DEFAULT_ENC_LIMIT, parse_decode_key
from ..utils import create_async_client
from .base import BaseParser, ImgInfo, VideoAuthor, VideoInfo

# 分享短链：https://weixin.qq.com/sph/<id>
_SPH_ID_RE = re.compile(r"/sph/([A-Za-z0-9_\-]+)", re.I)
_SPH_RAW_RE = re.compile(r"(?:^|\s)([A-Za-z0-9_\-]{8,})(?:\s|$)")
_PLAIN_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{4,}$")

YUANBAO_PARSE_URL = "https://yuanbao.tencent.com/api/weixin/get_parse_result"
FEED_INFO_URL = "https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info"
FEED_PREVIEW_PAGE = "https://channels.weixin.qq.com/finder-preview/pages/feed"
SPH_SHORT_HOST = "https://weixin.qq.com/sph/"

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def extract_sph_id(text: str) -> str:
    """从分享文案 / 分享链接 / 预览链接中提取视频号 feed id。"""
    if not text:
        return ""
    text = text.strip()

    m = _SPH_ID_RE.search(text)
    if m:
        return m.group(1)

    if text.startswith("http"):
        qs = parse_qs(urlparse(text).query, keep_blank_values=True)
        for key in ("id", "eid", "exportId"):
            vals = qs.get(key) or []
            if vals and vals[0]:
                return vals[0]
        return ""

    if _PLAIN_ID_RE.match(text):
        return text

    m = _SPH_RAW_RE.search(f" {text} ")
    return m.group(1) if m else ""


def _plain_text(value: str) -> str:
    """腾讯侧 errMsg 带 HTML 标签与实体，清洗成一行纯文本。"""
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", "", value)
    return " ".join(html.unescape(text).split())


def _build_feed_error(payload: dict, raw_text: str = "") -> Exception | None:
    """按腾讯侧错误约定（errCode / data.errMsg）构造异常，无错误返回 None。"""
    if not isinstance(payload, dict):
        return Exception(f"视频号接口返回非预期内容: {raw_text[:200]}")

    err_code = payload.get("errCode", payload.get("errcode", 0))
    try:
        err_code = int(err_code or 0)
    except (TypeError, ValueError):
        err_code = 0

    if err_code:
        msg = _plain_text(str(payload.get("errMsg") or ""))
        return Exception(f"视频号接口返回错误 errCode={err_code}: {msg or '未知错误'}")

    data = payload.get("data") or {}
    err_msg = data.get("errMsg") if isinstance(data, dict) else None
    if isinstance(err_msg, dict):
        if err_msg.get("type") or err_msg.get("title") or err_msg.get("content"):
            parts = [
                _plain_text(str(err_msg.get("title") or "")),
                _plain_text(str(err_msg.get("content") or "")),
            ]
            msg = ": ".join(p for p in parts if p)
            return Exception(
                f"视频号内容不可用: {msg or '可能已删除、仅 App 可见或需要权限'}"
            )
    return None


def _pick_video_media(media_list: list) -> dict | None:
    """从 objectDesc.media 中挑出视频条目（含直链，密钥/时长/规格越全越优先）。"""
    candidates = [m for m in media_list if isinstance(m, dict) and m.get("url")]
    if not candidates:
        return None

    def _score(m: dict) -> tuple:
        return (
            1 if parse_decode_key(m.get("decodeKey")) is not None else 0,
            1 if (m.get("videoPlayLen") or m.get("totalDuration")) else 0,
            1 if m.get("spec") else 0,
            1 if m.get("coverUrl") or m.get("thumbUrl") else 0,
        )

    return sorted(candidates, key=_score, reverse=True)[0]


def extract_playable(data: dict) -> tuple[str, str, int]:
    """从 get_feed_info 的 ``data`` 里取（视频直链, decodeKey, 加密字节数）。

    优先 objectDesc.media（原始无水印流，可能带 decodeKey 加密），
    其次 feedInfo.h264VideoInfo / h265VideoInfo / videoUrl（预览流）。
    """
    if not isinstance(data, dict):
        return "", "", 0

    object_desc = data.get("objectDesc") or {}
    media = _pick_video_media(list(object_desc.get("media") or []))
    if media:
        url = str(media.get("url") or "") + str(media.get("urlToken") or "")
        key = str(media.get("decodeKey") or "").strip()
        try:
            limit = int(media.get("encLength") or media.get("enc_length") or 0)
        except (TypeError, ValueError):
            limit = 0
        if key and limit <= 0:
            limit = DEFAULT_ENC_LIMIT
        if url:
            return url, key, limit

    feed = data.get("feedInfo") or {}
    for key_name in ("h264VideoInfo", "h265VideoInfo"):
        info = feed.get(key_name)
        if isinstance(info, dict) and info.get("videoUrl"):
            return str(info["videoUrl"]), "", 0
    if feed.get("videoUrl"):
        return str(feed["videoUrl"]), "", 0
    return "", "", 0


def build_video_info(payload: dict, fallback: dict | None = None) -> VideoInfo:
    """把 get_feed_info 响应拼成 VideoInfo（fallback 为元宝返回的元信息）。"""
    data = (payload or {}).get("data") or {}
    if not isinstance(data, dict):
        data = {}

    feed = data.get("feedInfo") or {}
    author_info = data.get("authorInfo") or {}
    object_desc = data.get("objectDesc") or {}
    fallback = fallback or {}

    video_url, decode_key, enc_limit = extract_playable(data)

    media = _pick_video_media(list(object_desc.get("media") or [])) or {}
    cover = (
        media.get("coverUrl")
        or media.get("thumbUrl")
        or feed.get("coverUrl")
        or fallback.get("cover_url")
        or ""
    )
    title = (
        feed.get("description")
        or object_desc.get("description")
        or fallback.get("desc")
        or ""
    )
    music_url = ""
    bgm = feed.get("bgmInfo")
    if isinstance(bgm, dict):
        music_url = str(bgm.get("bgmUrl") or bgm.get("mediaStreamingUrl") or "")

    images: list[ImgInfo] = []
    for pic in list(feed.get("picInfo") or []):
        if isinstance(pic, dict) and pic.get("url"):
            images.append(ImgInfo(url=str(pic["url"])))

    author = VideoAuthor(
        uid=str(
            author_info.get("username")
            or author_info.get("finderUsername")
            or data.get("objectNonceId")
            or ""
        ),
        name=str(author_info.get("nickname") or fallback.get("author") or ""),
        avatar=str(
            author_info.get("headImgUrl")
            or author_info.get("headUrl")
            or fallback.get("author_icon")
            or ""
        ),
    )

    return VideoInfo(
        video_url=str(video_url or ""),
        cover_url=str(cover or ""),
        title=str(title or ""),
        music_url=music_url,
        images=images,
        author=author,
        decode_key=decode_key,
        enc_limit=enc_limit,
    )


class WeChatChannels(BaseParser):
    """微信视频号。"""

    # ---------- 对外接口 ----------
    async def parse_share_url(self, share_url: str) -> VideoInfo:
        sph_id = extract_sph_id(share_url)
        if not sph_id:
            raise ValueError(f"无法从分享链接中解析视频号 ID: {share_url}")
        return await self._parse(sph_id, share_url)

    async def parse_video_id(self, video_id: str) -> VideoInfo:
        sph_id = extract_sph_id(video_id)
        if not sph_id:
            raise ValueError("视频号 ID 不能为空")
        return await self._parse(sph_id, "")

    # ---------- 策略编排 ----------
    async def _parse(self, sph_id: str, share_url: str) -> VideoInfo:
        from ..yuanbao_login import resolve_cookie

        share_url = share_url or f"{SPH_SHORT_HOST}{sph_id}"
        # 环境变量 > 落盘文件 > 常驻浏览器 profile（/yuanbao/login/qrcode 扫码所得）
        cookie = await resolve_cookie()

        plan: list[str] = []
        if _env_flag("PARSE_VIDEO_PY_CHANNELS_PREFER_BROWSER"):
            plan.append("browser")
        if cookie:
            plan.append("yuanbao")
        plan.append("anon")
        if "browser" not in plan:
            plan.append("browser")

        errors: list[str] = []
        best: VideoInfo | None = None  # 只拿到元信息时留着，用于最终报错

        for step in plan:
            try:
                if step == "yuanbao":
                    info = await self._via_yuanbao(share_url, sph_id, cookie)
                elif step == "anon":
                    info = await self._via_short_uri(sph_id)
                else:
                    info = await self._via_browser(sph_id)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{step}: {type(exc).__name__}: {exc}")
                continue

            if info.video_url:
                return info
            if best is None and (info.title or info.cover_url or info.images):
                best = info

        if best is not None:
            raise Exception(
                "视频号仅解析到封面/文案，未取到视频直链：请先调用 "
                "/yuanbao/login/qrcode 扫码登录元宝（纯 HTTP，推荐），"
                "或调用 /channels/login/qrcode 扫码登录视频号网页端；"
                "也可直接设置环境变量 PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE。"
                f" 已尝试: {' | '.join(errors)}"
            )
        raise Exception("视频号解析失败: " + (" | ".join(errors) or "无可用策略"))

    # ---------- 策略 1：元宝通道 ----------
    async def _via_yuanbao(self, share_url: str, sph_id: str, cookie: str) -> VideoInfo:
        if not cookie:
            raise ValueError("未配置 PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE")

        payload = {"type": "video_channel_url", "url": share_url, "scene": 1}
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Content-Type": "application/json",
            "Origin": "https://yuanbao.tencent.com",
            "Referer": "https://yuanbao.tencent.com/",
            "User-Agent": _DESKTOP_UA,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "X-Requested-With": "XMLHttpRequest",
            "x-language": "zh-CN",
            "x-platform": "windows",
            "x-source": "web",
            "x-webdriver": "0",
            "cookie": cookie,
        }
        extra = (os.getenv("PARSE_VIDEO_PY_CHANNELS_YUANBAO_HEADERS") or "").strip()
        if extra:
            try:
                override = json.loads(extra)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "PARSE_VIDEO_PY_CHANNELS_YUANBAO_HEADERS 不是合法 JSON 字符串"
                ) from exc
            if isinstance(override, dict):
                headers.update({str(k): str(v) for k, v in override.items()})

        async with create_async_client() as client:
            resp = await client.post(
                YUANBAO_PARSE_URL, json=payload, headers=headers, timeout=20.0
            )
            if resp.status_code in (401, 403):
                raise Exception(
                    f"元宝登录态无效（HTTP {resp.status_code}），"
                    "请调用 /yuanbao/login/qrcode 重新扫码，"
                    "或更新 PARSE_VIDEO_PY_CHANNELS_YUANBAO_COOKIE"
                )
            if resp.status_code >= 400:
                raise Exception(
                    f"元宝解析接口 HTTP {resp.status_code}: {resp.text[:200]}"
                )
            try:
                body = resp.json()
            except ValueError:
                raise Exception(f"元宝解析接口返回非 JSON: {resp.text[:200]}")

        code = body.get("code")
        if code not in (0, 200, None):
            raise Exception(
                f"元宝解析接口返回 code={code}: {body.get('msg') or '未知错误'}"
            )

        data = body.get("data") or {}
        if not isinstance(data, dict):
            raise Exception("元宝解析接口未返回 data")

        playable_url = str(data.get("playable_url") or "")
        general_token, export_id = "", ""
        if playable_url:
            q = parse_qs(urlparse(playable_url).query, keep_blank_values=True)
            general_token = (q.get("token") or [""])[0]
            export_id = (q.get("eid") or [""])[0]

        fallback = {
            "cover_url": str(data.get("cover_url") or ""),
            "author": str(data.get("author") or ""),
            "author_icon": str(data.get("author_icon") or ""),
            "desc": str(data.get("desc") or ""),
        }

        if export_id or general_token:
            detail = await self._request_feed_info(
                export_id=export_id, general_token=general_token
            )
        elif sph_id:
            # 元宝只回了元信息：退回短链凭证继续取详情
            detail = await self._request_feed_info(short_uri=sph_id)
        else:
            raise Exception("元宝未返回 playable_url，无法换取预览凭证")

        info = build_video_info(detail, fallback)
        if not info.title:
            info.title = fallback["desc"]
        if not info.cover_url:
            info.cover_url = fallback["cover_url"]
        if not info.author.name:
            info.author.name = fallback["author"]
        if not info.author.avatar:
            info.author.avatar = fallback["author_icon"]
        return info

    # ---------- 策略 2：免登录预览 ----------
    async def _via_short_uri(self, sph_id: str) -> VideoInfo:
        payload = await self._request_feed_info(short_uri=sph_id)
        return build_video_info(payload)

    async def _request_feed_info(
        self,
        export_id: str = "",
        general_token: str = "",
        short_uri: str = "",
    ) -> dict:
        """调用 finder-preview 预览详情接口（腾讯自有端点，无需 Cookie）。"""
        if not (export_id or short_uri):
            raise ValueError("exportId 与 shortUri 至少提供一个")

        body: dict = {"baseReq": {"generalToken": general_token}}
        if export_id:
            body["exportId"] = export_id
        else:
            body["shortUri"] = short_uri

        page_url = (
            f"{FEED_PREVIEW_PAGE}?entry_card_type=48&comment_scene=39&appid=0"
            f"&token={quote(general_token, safe='')}"
            f"&entry_scene=0&eid={quote(export_id or short_uri, safe='')}"
        )
        url = f"{FEED_INFO_URL}?_rid={_make_rid()}&_pageUrl={quote(page_url, safe='')}"
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Content-Type": "application/json",
            "Origin": "https://channels.weixin.qq.com",
            "Referer": page_url,
            "User-Agent": _DESKTOP_UA,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "sec-ch-ua": '"Chromium";v="135", "Not(A:Brand";v="24", '
            '"Google Chrome";v="135"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        }

        async with create_async_client() as client:
            resp = await client.post(url, json=body, headers=headers, timeout=20.0)
            text = resp.text
            # 腾讯侧错误也用 2xx（见过 201）返回，只拦 4xx/5xx
            if resp.status_code >= 400:
                raise Exception(f"视频号预览接口 HTTP {resp.status_code}: {text[:200]}")

        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            raise Exception(f"视频号预览接口返回非 JSON: {text[:200]}")

        err = _build_feed_error(payload if isinstance(payload, dict) else {}, text)
        if err is not None:
            raise err
        return payload if isinstance(payload, dict) else {}

    # ---------- 策略 3：登录态浏览器嗅探 ----------
    async def _via_browser(self, sph_id: str) -> VideoInfo:
        from .. import channels_browser

        if not channels_browser.browser_enabled():
            import importlib.util

            reason = (
                "PARSE_VIDEO_PY_CHANNELS_NO_BROWSER=1"
                if importlib.util.find_spec("playwright") is not None
                else "未安装 playwright/Chromium"
                "（pip install playwright && playwright install chromium）"
            )
            raise Exception(f"浏览器兜底不可用：{reason}")
        if not await channels_browser.is_logged_in():
            raise Exception("视频号未登录，请先调用 /channels/login/qrcode 扫码登录")

        sniffed = await channels_browser.sniff_feed_payload(
            sph_id,
            done_check=lambda payload, _url: bool(extract_playable(payload or {})),
        )

        payload = sniffed.get("feed_info") or {}
        if payload:
            err = _build_feed_error(payload)
            if err is not None:
                raise err
            info = build_video_info(payload)
            if info.video_url:
                return info

        sniffed_url = str(sniffed.get("media_url") or "")
        if sniffed_url:
            # 播放器实际请求的地址：没有 decodeKey 时按明文流处理
            return VideoInfo(video_url=sniffed_url)

        raise Exception(
            "未从预览页嗅探到视频地址（该视频可能禁止下载、仅 App 可见或登录态已失效）"
        )


def _make_rid() -> str:
    """腾讯侧日志用的请求 id：十六进制时间戳 + '-' + 8 位随机十六进制。"""
    return f"{int(time.time()):x}-{random.randrange(1 << 32):08x}"
