# -*- coding: utf-8 -*-
"""微信视频号解析：路由注册、ID 提取、响应拼装、Isaac64 解密、直链改写。"""

import os

import pytest

from parse_video_py.channels_decrypt import (
    DEFAULT_ENC_LIMIT,
    decrypt_bytes,
    is_encrypted,
    keystream,
    parse_decode_key,
)
from parse_video_py.parser import video_source_info_mapping
from parse_video_py.parser.base import VideoInfo, VideoSource
from parse_video_py.parser.wechat_channels import (
    WeChatChannels,
    _build_feed_error,
    build_video_info,
    extract_playable,
    extract_sph_id,
)


class TestWeChatChannelsRouting:
    def test_registered(self):
        assert VideoSource.WeChatChannels in video_source_info_mapping

    def test_domains(self):
        info = video_source_info_mapping[VideoSource.WeChatChannels]
        assert "weixin.qq.com" in info["domain_list"]
        assert "channels.weixin.qq.com" in info["domain_list"]

    def test_parser_class(self):
        info = video_source_info_mapping[VideoSource.WeChatChannels]
        assert info["parser"] is WeChatChannels

    def test_share_url_matches_channels_source(self):
        """分享短链必须命中视频号，而不是被其它 qq.com 域名抢走。"""
        share_url = "https://weixin.qq.com/sph/AbCd1234Ef"
        matched = None
        for source, item in video_source_info_mapping.items():
            if any(domain in share_url for domain in item["domain_list"]):
                matched = source
                break
        assert matched is VideoSource.WeChatChannels


class TestExtractSphId:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("https://weixin.qq.com/sph/AbCd1234Ef", "AbCd1234Ef"),
            ("https://weixin.qq.com/sph/AbCd1234Ef/", "AbCd1234Ef"),
            (
                "复制此链接，打开《微信》看一眼 https://weixin.qq.com/sph/Xy9_zk3 内容即将播放",
                "Xy9_zk3",
            ),
            (
                "https://channels.weixin.qq.com/finder-preview/pages/sph?id=QwErTy7890",
                "QwErTy7890",
            ),
            (
                "https://channels.weixin.qq.com/web/pages/feed?eid=export%2FAA",
                "export/AA",
            ),
            ("AbCd1234Ef", "AbCd1234Ef"),
            ("", ""),
            ("没有链接", ""),
        ],
    )
    def test_extract(self, text, expected):
        assert extract_sph_id(text) == expected


_MEDIA_URL = "https://finder.video.qq.com/251/20304/stodownload"


def _feed_payload(**overrides):
    data = {
        "objectDesc": {
            "description": "测试标题",
            "media": [
                {
                    "url": f"{_MEDIA_URL}?encfilekey=abc",
                    "urlToken": "&token=CgQxxx",
                    "decodeKey": "1234567890123456789",
                    "encLength": 131072,
                    "coverUrl": "https://finder.video.qq.com/cover.jpg",
                    "videoPlayLen": 15,
                    "mediaType": 1,
                }
            ],
        },
        "feedInfo": {
            "description": "测试标题",
            "coverUrl": "https://finder.video.qq.com/cover.jpg",
            "bgmInfo": {"bgmUrl": "https://finder.video.qq.com/bgm.mp3"},
            "picInfo": [{"url": "https://p.jpg", "width": 1080, "height": 1920}],
        },
        "authorInfo": {
            "nickname": "测试号",
            "headImgUrl": "https://avatar.jpg",
            "username": "v2_060000231002b20@example@finder",
        },
    }
    data.update(overrides)
    return {"errCode": 0, "errMsg": "", "data": data}


class TestExtractPlayable:
    def test_media_url_with_token_and_key(self):
        url, key, limit = extract_playable(_feed_payload()["data"])
        assert url.endswith("stodownload?encfilekey=abc&token=CgQxxx")
        assert key == "1234567890123456789"
        assert limit == DEFAULT_ENC_LIMIT

    def test_default_enc_limit_when_missing(self):
        payload = _feed_payload()
        del payload["data"]["objectDesc"]["media"][0]["encLength"]
        _url, key, limit = extract_playable(payload["data"])
        assert key and limit == DEFAULT_ENC_LIMIT

    def test_h264_fallback(self):
        payload = {
            "feedInfo": {
                "videoUrl": "",
                "h264VideoInfo": {"videoUrl": "https://cdn/preview.mp4"},
            }
        }
        url, key, limit = extract_playable(payload)
        assert url == "https://cdn/preview.mp4"
        assert key == "" and limit == 0

    def test_empty(self):
        assert extract_playable({}) == ("", "", 0)


class TestBuildVideoInfo:
    def test_full_payload(self):
        info = build_video_info(_feed_payload())
        assert info.title == "测试标题"
        assert info.author.name == "测试号"
        assert info.author.avatar == "https://avatar.jpg"
        assert info.cover_url == "https://finder.video.qq.com/cover.jpg"
        assert info.music_url == "https://finder.video.qq.com/bgm.mp3"
        assert info.decode_key == "1234567890123456789"
        assert info.enc_limit == DEFAULT_ENC_LIMIT
        assert info.images and info.images[0].url == "https://p.jpg"

    def test_fallback_meta_used_when_missing(self):
        info = build_video_info(
            {"data": {}},
            {
                "cover_url": "https://c.jpg",
                "author": "元宝作者",
                "author_icon": "https://a.jpg",
                "desc": "元宝文案",
            },
        )
        assert info.cover_url == "https://c.jpg"
        assert info.author.name == "元宝作者"
        assert info.author.avatar == "https://a.jpg"
        assert info.title == "元宝文案"
        assert info.video_url == ""

    def test_meta_only_payload(self):
        """免登录预览通常只有封面/文案，没有直链。"""
        info = build_video_info({"data": {"feedInfo": {"description": "只有文案"}}})
        assert info.video_url == ""
        assert info.title == "只有文案"


class TestFeedErrors:
    def test_err_code(self):
        err = _build_feed_error(
            {"errCode": 301001, "errMsg": "内容<span>已删除</span>"}
        )
        assert err is not None and "已删除" in str(err)

    def test_data_err_msg(self):
        err = _build_feed_error(
            {"errCode": 0, "data": {"errMsg": {"type": 3, "title": "无法观看"}}}
        )
        assert err is not None and "无法观看" in str(err)

    def test_no_error(self):
        assert (
            _build_feed_error({"errCode": 0, "data": {"errMsg": {"type": 0}}}) is None
        )


class TestIsaac64Decrypt:
    def test_keystream_deterministic(self):
        assert keystream(12345, 64) == keystream(12345, 64)
        assert keystream(12345, 64) != keystream(12346, 64)

    def test_keystream_lengths_and_prefix(self):
        assert len(keystream(7, 100)) == 100
        assert keystream(7, 20)[:8] == keystream(7, 8)

    def test_roundtrip_xor(self):
        plain = bytes(range(256)) * 8  # 2048 字节
        key = 9876543210987
        cipher = decrypt_bytes(plain, key, 1024)
        assert cipher[:1024] != plain[:1024]
        assert cipher[1024:] == plain[1024:]  # 超出加密长度的部分原样保留
        assert decrypt_bytes(cipher, key, 1024) == plain

    def test_offset_slices_match_whole_file(self):
        key = 42424242424242
        limit = 1024
        cipher = decrypt_bytes(bytes(range(256)) * 16, key, limit)
        chunk = 300
        out = bytearray()
        pos = 0
        while pos < len(cipher):
            out += decrypt_bytes(cipher[pos : pos + chunk], key, limit, pos)
            pos += chunk
        assert bytes(out) == decrypt_bytes(cipher, key, limit, 0)

    def test_partial_last_word(self):
        key = 99991
        cipher = decrypt_bytes(b"A" * 13, key, 13)
        assert decrypt_bytes(cipher, key, 13) == b"A" * 13

    def test_no_key_passthrough(self):
        assert decrypt_bytes(b"12345", 0, 0) == b"12345"
        assert decrypt_bytes(b"12345", 7, 0) == b"12345"
        assert decrypt_bytes(b"", 7, 128) == b""

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("1234567890123456789", 1234567890123456789),
            (123456789, 123456789),
            ("0", None),
            ("", None),
            (None, None),
            ("  ", None),
            ("abc", None),
        ],
    )
    def test_parse_decode_key(self, raw, expected):
        assert parse_decode_key(raw) == expected

    def test_is_encrypted(self):
        assert is_encrypted("123456789", 131072)
        assert not is_encrypted("", 131072)
        assert not is_encrypted(None, 0)


class TestDownloadUrlRewrite:
    def _request(self, headers=None):
        from starlette.requests import Request

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/video/share/url/parse",
            "query_string": b"",
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
            "headers": headers or [(b"host", b"parse.example.com")],
        }
        return Request(scope)

    def test_encrypted_url_rewritten_to_proxy(self, monkeypatch):
        from parse_video_py.web import _video_info_to_dict

        monkeypatch.delenv("PARSE_VIDEO_PY_PUBLIC_BASE_URL", raising=False)
        info = VideoInfo(
            video_url="https://finder.video.qq.com/a.mp4?token=x",
            cover_url="https://c.jpg",
            decode_key="123456789",
            enc_limit=131072,
        )
        data = _video_info_to_dict(info, self._request())
        assert data["video_url"].startswith("http://parse.example.com/download?")
        assert "dk=123456789" in data["video_url"]
        assert "enc=131072" in data["video_url"]
        assert "token%3Dx" in data["video_url"]
        assert data["decode_key"] == "123456789"

    def test_plain_url_untouched(self, monkeypatch):
        from parse_video_py.web import _video_info_to_dict

        monkeypatch.delenv("PARSE_VIDEO_PY_PUBLIC_BASE_URL", raising=False)
        info = VideoInfo(video_url="https://cdn/plain.mp4", cover_url="")
        data = _video_info_to_dict(info, self._request())
        assert data["video_url"] == "https://cdn/plain.mp4"

    def test_public_base_env_wins(self, monkeypatch):
        from parse_video_py.web import _video_info_to_dict

        monkeypatch.setenv("PARSE_VIDEO_PY_PUBLIC_BASE_URL", "https://pub.example.com/")
        info = VideoInfo(
            video_url="https://finder.video.qq.com/a.mp4",
            cover_url="",
            decode_key="42",
            enc_limit=0,
        )
        data = _video_info_to_dict(info, self._request())
        assert data["video_url"].startswith("https://pub.example.com/download?")
        assert "enc=131072" in data["video_url"]  # enc 缺省时回退 128KB


@pytest.mark.live
@pytest.mark.skipif(
    not os.getenv("CHANNELS_LIVE_URL"),
    reason="需设置 CHANNELS_LIVE_URL 与元宝 Cookie / 视频号登录态后跑真实链路",
)
async def test_live_parse_channels_share_url():
    """真实链路自检：export CHANNELS_LIVE_URL='https://weixin.qq.com/sph/xxx' pytest -m live"""
    from parse_video_py import parse_video_share_url

    info = await parse_video_share_url(os.environ["CHANNELS_LIVE_URL"])
    assert info.video_url
    assert info.title or info.cover_url
