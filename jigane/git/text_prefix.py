"""開いた通常ファイルの記述子から、必要な UTF-8 の先頭だけを読む。"""

import codecs
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class TextPrefix:
    text: str
    truncated: bool


def read_text_prefix(descriptor: int, max_chars: int) -> TextPrefix:
    """改行を LF にそろえて数え、最大 4 * max_chars + 2 バイトで結果を返す。"""
    if max_chars < 0:
        raise ValueError("文字数の上限は 0 以上で指定してください")
    decoder = codecs.getincrementaldecoder("utf-8")()
    remaining = max_chars
    parts: list[str] = []
    trailing_cr = False
    while remaining:
        # 復号済み文字は今回のバイト数以下。途中まで読んだ文字も完成には 1 バイト以上要る。
        data = os.read(descriptor, remaining)
        if not data:
            decoder.decode(b"", final=True)
            return TextPrefix("".join(parts), truncated=False)
        decoded = decoder.decode(data)
        if not decoded:
            continue
        if trailing_cr and decoded.startswith("\n"):
            decoded = decoded[1:]
        trailing_cr = decoded.endswith("\r")
        normalized = decoded.replace("\r\n", "\n").replace("\r", "\n")
        parts.append(normalized)
        remaining -= len(normalized)

    # 末尾の CR が CRLF の前半なら、その LF も先頭に属する。続きは復号せずに有無だけ確かめる。
    tail = os.read(descriptor, 1)
    if trailing_cr and tail == b"\n":
        tail = os.read(descriptor, 1)
    return TextPrefix("".join(parts), truncated=bool(tail))
