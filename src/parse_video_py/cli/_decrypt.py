"""CLI decrypt 命令核心逻辑（视频号等平台加密文件本地解密）"""

from pathlib import Path

import typer

from parse_video_py.channels_decrypt import (
    DEFAULT_ENC_LIMIT,
    decrypt_file,
    parse_decode_key,
)


def run_decrypt(input: str, output: str, key: str, enc: int) -> None:
    """就地解密一个已下载的加密视频文件。"""
    src = Path(input)
    if not src.is_file():
        typer.echo(f"输入文件不存在: {src}", err=True)
        raise typer.Exit(code=1)

    enc_key = parse_decode_key(key)
    if enc_key is None:
        typer.echo(f"无效的解密密钥: {key}", err=True)
        raise typer.Exit(code=1)

    enc_limit = enc if enc > 0 else DEFAULT_ENC_LIMIT
    try:
        decrypted = decrypt_file(str(src), output, enc_key, enc_limit)
    except OSError as exc:
        typer.echo(f"解密失败: {exc}", err=True)
        raise typer.Exit(code=1)

    typer.echo(f"已解密 {decrypted} 字节（密钥流覆盖前 {enc_limit} 字节）→ {output}")
