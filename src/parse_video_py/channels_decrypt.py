# -*- coding: utf-8 -*-
"""微信视频号媒体文件解密（Isaac64 PRNG 密钥流异或）。

视频号 CDN（finder.video.qq.com）返回的 MP4 文件**前 enc_length 字节是加密的**，
算法为 Isaac64（Indirection, Shift, Accumulate, Add, and Count）伪随机数生成器
产生的密钥流，按 8 字节大端序逐字与明文异或；文件其余部分保持原样。

关键约束：
  * 密钥（decodeKey）与加密长度（encLength）来自**同一次** get_feed_info 响应；
  * 视频直链（url + urlToken）每次请求都会重新签发，与 decodeKey 一一对应，
    跨响应混用链接与密钥必然解密失败；
  * 直链有效期为分钟级，解析后要立刻下载。

算法逐行移植自 Go 实现 ltaoo/wx_channels_download
（pkg/scraper/wxchannels/decrypt.go，上游 Hanson/WechatSphDecrypt，MIT 许可）。
"""

from __future__ import annotations

from typing import Any

_MASK64 = 0xFFFFFFFFFFFFFFFF
_GOLDEN = 0x9E3779B97F4A7C13

# 未返回 encLength 时的默认加密长度：微信固定加密视频前 128KB
DEFAULT_ENC_LIMIT = 131072


class RandCtx64:
    """Isaac64 上下文（对应 Go 的 RandCtx64）。"""

    __slots__ = ("rand_cnt", "seed", "mm", "aa", "bb", "cc")

    def __init__(self, enc_key: int) -> None:
        self.rand_cnt: int = 255
        self.seed: list[int] = [0] * 256
        self.mm: list[int] = [0] * 256
        self.aa: int = 0
        self.bb: int = 0
        self.cc: int = 0
        self._init(enc_key & _MASK64)

    # ---- 内部 ----
    @staticmethod
    def _mix(a: int, b: int, c: int, d: int, e: int, f: int, g: int, h: int):
        """严格保持 Go mix() 的语句顺序：后续语句使用的是刚更新过的变量。"""
        a = (a - e) & _MASK64
        f ^= h >> 9
        h = (h + a) & _MASK64
        b = (b - f) & _MASK64
        g ^= (a << 9) & _MASK64
        a = (a + b) & _MASK64
        c = (c - g) & _MASK64
        h ^= b >> 23
        b = (b + c) & _MASK64
        d = (d - h) & _MASK64
        a ^= (c << 15) & _MASK64
        c = (c + d) & _MASK64
        e = (e - a) & _MASK64
        b ^= d >> 14
        d = (d + e) & _MASK64
        f = (f - b) & _MASK64
        c ^= (e << 20) & _MASK64
        e = (e + f) & _MASK64
        g = (g - c) & _MASK64
        d ^= f >> 17
        f = (f + g) & _MASK64
        h = (h - d) & _MASK64
        e ^= (g << 14) & _MASK64
        g = (g + h) & _MASK64
        return a, b, c, d, e, f, g, h

    def _isaac64(self) -> None:
        """一轮填充：写入 seed[0..255]（对应 Go isAAC64）。"""
        self.cc = (self.cc + 1) & _MASK64
        self.bb = (self.bb + self.cc) & _MASK64

        mm = self.mm
        seed = self.seed
        aa = self.aa
        bb = self.bb

        for i in range(256):
            slot = i & 3
            if slot == 0:
                aa = (~(aa ^ ((aa << 21) & _MASK64))) & _MASK64
            elif slot == 1:
                aa ^= aa >> 5
            elif slot == 2:
                aa ^= (aa << 12) & _MASK64
            else:
                aa ^= aa >> 33

            aa = (aa + mm[(i + 128) & 255]) & _MASK64
            x = mm[i]
            y = (mm[(x >> 3) & 255] + aa + bb) & _MASK64
            mm[i] = y
            bb = (mm[(y >> 11) & 255] + x) & _MASK64
            seed[i] = bb

        self.aa = aa
        self.bb = bb

    def _init(self, enc_key: int) -> None:
        """密钥编排（对应 Go rand64Init）：Seed[0]=key，其余为 0，两轮 mix 后填充。"""
        self.seed[0] = enc_key
        for i in range(1, 256):
            self.seed[i] = 0

        a = b = c = d = e = f = g = h = _GOLDEN
        mix = self._mix
        for _ in range(4):
            a, b, c, d, e, f, g, h = mix(a, b, c, d, e, f, g, h)

        mm = self.mm
        seed = self.seed
        for i in range(0, 256, 8):
            a = (a + seed[i]) & _MASK64
            b = (b + seed[i + 1]) & _MASK64
            c = (c + seed[i + 2]) & _MASK64
            d = (d + seed[i + 3]) & _MASK64
            e = (e + seed[i + 4]) & _MASK64
            f = (f + seed[i + 5]) & _MASK64
            g = (g + seed[i + 6]) & _MASK64
            h = (h + seed[i + 7]) & _MASK64
            a, b, c, d, e, f, g, h = mix(a, b, c, d, e, f, g, h)
            mm[i : i + 8] = [a, b, c, d, e, f, g, h]

        for i in range(0, 256, 8):
            a = (a + mm[i]) & _MASK64
            b = (b + mm[i + 1]) & _MASK64
            c = (c + mm[i + 2]) & _MASK64
            d = (d + mm[i + 3]) & _MASK64
            e = (e + mm[i + 4]) & _MASK64
            f = (f + mm[i + 5]) & _MASK64
            g = (g + mm[i + 6]) & _MASK64
            h = (h + mm[i + 7]) & _MASK64
            a, b, c, d, e, f, g, h = mix(a, b, c, d, e, f, g, h)
            mm[i : i + 8] = [a, b, c, d, e, f, g, h]

        self._isaac64()

    # ---- 对外 ----
    def random64(self) -> int:
        """取下一个 64 位随机数（对应 Go ISAacRandom）。"""
        result = self.seed[self.rand_cnt]
        if self.rand_cnt == 0:
            self._isaac64()
            self.rand_cnt = 255
        else:
            self.rand_cnt -= 1
        return result


def keystream(enc_key: int, nbytes: int) -> bytes:
    """生成 nbytes 长的 Isaac64 密钥流（8 字节大端序逐字拼接后截断）。"""
    if nbytes <= 0:
        return b""
    ctx = RandCtx64(enc_key)
    words = (nbytes + 7) // 8
    out = bytearray()
    for _ in range(words):
        out += ctx.random64().to_bytes(8, "big")
    return bytes(out[:nbytes])


def decrypt_bytes(
    data: bytes,
    enc_key: int,
    enc_limit: int = DEFAULT_ENC_LIMIT,
    offset: int = 0,
) -> bytes:
    """解密一段文件内容。

    :param data: 密文分片（绝对起始位置为 offset）
    :param enc_key: Isaac64 种子（响应里的 decodeKey）
    :param enc_limit: 被加密的字节数（响应里的 encLength，默认前 128KB）
    :param offset: 该分片在**整个文件**中的绝对偏移（支持 Range 分段请求）
    """
    if not data or enc_limit <= 0 or offset < 0 or offset >= enc_limit:
        return data

    n = min(len(data), enc_limit - offset)
    if n <= 0:
        return data

    # 密钥流从 0 开始生成（Isaac64 无 seek 能力），再取本分片对应的区间
    stream = keystream(enc_key, offset + n)[offset : offset + n]
    buf = bytearray(data)
    head = int.from_bytes(memoryview(buf)[:n], "big") ^ int.from_bytes(stream, "big")
    buf[:n] = head.to_bytes(n, "big")
    return bytes(buf)


def parse_decode_key(raw: Any) -> int | None:
    """把响应里的 decodeKey（数字/字符串/空）解析为 uint64 种子。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw & _MASK64 if raw else None
    text = str(raw).strip()
    if not text or text in ("0", "null", "None"):
        return None
    try:
        return int(text, 10) & _MASK64
    except ValueError:
        return None


def is_encrypted(decode_key: Any, enc_limit: Any = 0) -> bool:
    """判断这条直链是否需要解密（有 decodeKey 即为加密流）。"""
    key = parse_decode_key(decode_key)
    if key is None:
        return False
    try:
        limit = int(enc_limit or 0)
    except (TypeError, ValueError):
        limit = 0
    return (limit or DEFAULT_ENC_LIMIT) > 0


def decrypt_file(
    input_path: str, output_path: str, enc_key: int, enc_limit: int = DEFAULT_ENC_LIMIT
) -> int:
    """整文件解密（本地校验/修复已下载的视频用），返回解密的字节数。"""
    decrypted = 0
    with open(input_path, "rb") as fin, open(output_path, "wb") as fout:
        pos = 0
        while True:
            chunk = fin.read(1024 * 1024)
            if not chunk:
                break
            if pos < enc_limit:
                out = decrypt_bytes(chunk, enc_key, enc_limit, pos)
                decrypted += min(len(chunk), max(0, enc_limit - pos))
            else:
                out = chunk
            fout.write(out)
            pos += len(chunk)
    return decrypted
