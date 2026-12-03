import ipaddress
import os
import time
from urllib.parse import urlsplit

from .acfun import AcFun
from .base import VideoInfo, VideoSource
from .bilibili import BiliBili
from .cctv import CCTV
from .doupai import DouPai
from .douyin import DouYin
from .haokan import HaoKan
from .huya import HuYa
from .kuaishou import KuaiShou
from .lishipin import LiShiPin
from .lvzhou import LvZhou
from .meipai import MeiPai
from .pipigaoxiao import PiPiGaoXiao
from .pipixia import PiPiXia
from .qqvideo import QQVideo
from .quanmin import QuanMin
from .quanminkge import QuanMinKGe
from .redbook import RedBook
from .sixroom import SixRoom
from .sohu import Sohu
from .twitter import Twitter
from .wechat_channels import WeChatChannels
from .weibo import WeiBo
from .weishi import WeiShi
from .xigua import XiGua
from .xinpianchang import XinPianChang
from .zuiyou import ZuiYou

# 视频来源与解析器的映射关系
video_source_info_mapping = {
    VideoSource.AcFun: {
        "domain_list": ["www.acfun.cn"],
        "parser": AcFun,
    },
    VideoSource.CCTV: {
        "domain_list": ["tv.cctv.cn", "tv.cctv.com"],
        "parser": CCTV,
    },
    VideoSource.DouPai: {
        "domain_list": ["doupai.cc"],
        "parser": DouPai,
    },
    VideoSource.DouYin: {
        "domain_list": ["v.douyin.com", "www.iesdouyin.com", "www.douyin.com"],
        "parser": DouYin,
    },
    VideoSource.HaoKan: {
        "domain_list": [
            "haokan.baidu.com",
            "haokan.hao123.com",
        ],
        "parser": HaoKan,
    },
    VideoSource.BiliBili: {
        "domain_list": [
            "www.bilibili.com",
            "b23.tv",
            "m.bilibili.com",
            "bili2233.cn",
            "bili22.cn",
            "bili23.cn",
        ],
        "parser": BiliBili,
    },
    VideoSource.HuYa: {
        "domain_list": ["v.huya.com"],
        "parser": HuYa,
    },
    VideoSource.KuaiShou: {
        "domain_list": ["v.kuaishou.com"],
        "parser": KuaiShou,
    },
    VideoSource.LiShiPin: {
        "domain_list": ["www.pearvideo.com"],
        "parser": LiShiPin,
    },
    VideoSource.LvZhou: {
        "domain_list": ["weibo.cn"],
        "parser": LvZhou,
    },
    VideoSource.MeiPai: {
        "domain_list": ["meipai.com"],
        "parser": MeiPai,
    },
    VideoSource.PiPiGaoXiao: {
        "domain_list": ["h5.pipigx.com"],
        "parser": PiPiGaoXiao,
    },
    VideoSource.PiPiXia: {
        "domain_list": ["h5.pipix.com"],
        "parser": PiPiXia,
    },
    VideoSource.QuanMin: {
        "domain_list": ["xspshare.baidu.com"],
        "parser": QuanMin,
    },
    VideoSource.QuanMinKGe: {
        "domain_list": ["kg.qq.com"],
        "parser": QuanMinKGe,
    },
    VideoSource.SixRoom: {
        "domain_list": ["6.cn"],
        "parser": SixRoom,
    },
    VideoSource.Sohu: {
        "domain_list": ["tv.sohu.com", "my.tv.sohu.com"],
        "parser": Sohu,
    },
    VideoSource.WeiBo: {
        "domain_list": ["weibo.com"],
        "parser": WeiBo,
    },
    VideoSource.WeiShi: {
        "domain_list": ["isee.weishi.qq.com"],
        "parser": WeiShi,
    },
    VideoSource.XiGua: {
        "domain_list": ["v.ixigua.com", "www.ixigua.com"],
        "parser": XiGua,
    },
    VideoSource.XinPianChang: {
        "domain_list": ["xinpianchang.com"],
        "parser": XinPianChang,
    },
    VideoSource.ZuiYou: {
        "domain_list": ["share.xiaochuankeji.cn"],
        "parser": ZuiYou,
    },
    VideoSource.RedBook: {
        "domain_list": [
            "www.xiaohongshu.com",
            "xhslink.com",
            "xhslink.cn",
        ],
        "parser": RedBook,
    },
    VideoSource.Twitter: {
        "domain_list": [
            "twitter.com",
            "x.com",
            "t.co",
            "mobile.twitter.com",
        ],
        "parser": Twitter,
    },
    VideoSource.QQVideo: {
        "domain_list": ["v.qq.com", "m.v.qq.com"],
        "parser": QQVideo,
    },
    VideoSource.WeChatChannels: {
        "domain_list": [
            "channels.weixin.qq.com",
            "weixin.qq.com",
        ],
        "parser": WeChatChannels,
    },
}


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


# 全平台解析结果缓存（进程内，TTL 过期自动失效；降低重复解析耗时）
_CACHE_TTL = _env_int("PARSE_VIDEO_PY_CACHE_TTL", 300)
_info_cache: dict = {}


def _cache_get(key: str):
    if not key or _CACHE_TTL <= 0:
        return None
    item = _info_cache.get(key)
    if item and time.monotonic() - item[0] < _CACHE_TTL:
        return item[1]
    return None


def _cache_set(key: str, info: VideoInfo) -> None:
    if key and _CACHE_TTL > 0:
        _info_cache[key] = (time.monotonic(), info)



def _is_blocked_host(host: str) -> bool:
    """内网/回环地址不跟跳转，避免被当作跳板。"""
    if not host:
        return True
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return (literal.is_private or literal.is_loopback or literal.is_link_local
                or literal.is_reserved or literal.is_multicast or literal.is_unspecified)
    return False


async def _resolve_redirect(url: str, timeout: float = 5.0) -> str:
    """跟随跳转返回最终地址；失败返回空串。"""
    from ..utils import create_async_client

    host = (urlsplit(url).hostname or "").lower()
    if _is_blocked_host(host):
        return ""
    try:
        async with create_async_client(follow_redirects=True) as client:
            resp = await client.get(url, timeout=timeout)
            final = str(resp.url)
    except Exception:
        return ""
    return final if final and final != url else ""


async def parse_video_share_url(share_url: str) -> VideoInfo:
    """
    解析分享链接, 获取视频信息
    :param share_url: 视频分享链接
    :return:
    """
    cached = _cache_get(share_url)
    if cached is not None:
        return cached

    source = ""
    for item_source, item_source_info in video_source_info_mapping.items():
        for item_url_domain in item_source_info["domain_list"]:
            if item_url_domain in share_url:
                source = item_source
                break
        if source:
            break

    if not source:
        # 未识别的域名：可能是平台的新短链域名，跟随跳转后再匹配一次
        resolved = await _resolve_redirect(share_url)
        if resolved and resolved != share_url:
            for item_source, item_source_info in video_source_info_mapping.items():
                if any(d in resolved for d in item_source_info["domain_list"]):
                    source = item_source
                    share_url = resolved
                    break
    if not source:
        raise ValueError(f"share url [{share_url}] does not have source config")

    url_parser = video_source_info_mapping[source]["parser"]
    if not url_parser:
        raise ValueError(f"source {source} has no video parser")

    _obj = url_parser()
    video_info = await _obj.parse_share_url(share_url)

    _cache_set(share_url, video_info)
    return video_info


async def parse_video_id(source: VideoSource, video_id: str) -> VideoInfo:
    """
    解析视频ID, 获取视频信息
    :param source: 视频来源
    :param video_id: 视频id
    :return:
    """
    if not video_id or not source:
        raise ValueError("video_id or source is empty")

    cache_key = f"{source.value}:{video_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    id_parser = video_source_info_mapping[source]["parser"]
    if not id_parser:
        raise ValueError(f"source {source} has no video parser")

    _obj = id_parser()
    video_info = await _obj.parse_video_id(video_id)

    _cache_set(cache_key, video_info)
    return video_info
