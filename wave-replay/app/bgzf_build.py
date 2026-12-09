"""BGZF 归档 / .gzi 索引的确定性构造器（样例生成与测试共用）。

写入的块与 ``app.bgzf`` 的核验逻辑完全对应：18 字节 BGZF 头 +
raw-deflate 载荷 + CRC32/ISIZE 尾。索引默认按 htslib 习惯写小端 u64，
也可写大端用于验证解析器的端序兼容。
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .bgzf import BGZF_EOF_MARKER, BC_SI1, BC_SI2


def build_bgzf_block(
    uncompressed: bytes,
    *,
    level: int = 6,
    crc_override: Optional[int] = None,
    isize_override: Optional[int] = None,
    payload_mutator: Optional[Callable[[bytearray], None]] = None,
) -> bytes:
    """把一段未压缩字节压成一个合法 BGZF 块（可注入损坏用于样例/测试）。"""
    co = zlib.compressobj(level, zlib.DEFLATED, -zlib.MAX_WBITS)
    payload = bytearray(co.compress(uncompressed) + co.flush())
    if payload_mutator is not None:
        payload_mutator(payload)

    crc = (zlib.crc32(uncompressed) & 0xFFFFFFFF) if crc_override is None else crc_override
    isize = len(uncompressed) & 0xFFFFFFFF if isize_override is None else isize_override

    # 先按真实总长算 BSIZE；头部固定 18 字节，尾部固定 8 字节
    total = 18 + len(payload) + 8
    bsize = total - 1
    if bsize > 0xFFFF:
        raise ValueError(
            f"单个 BGZF 块总长 {total} 超过 65536（BSIZE u16 上限），请减小未压缩分块"
        )

    header = bytearray()
    header += bytes([0x1F, 0x8B, 0x08, 0x04])      # magic / CM=deflate / FLG=FEXTRA
    header += struct.pack("<I", 0)                  # MTIME
    header += bytes([0x00, 0xFF])                   # XFL=0, OS=unknown
    header += struct.pack("<H", 6)                  # XLEN = 6
    header += bytes([BC_SI1, BC_SI2])               # BC
    header += struct.pack("<H", 2)                  # SLEN
    header += struct.pack("<H", bsize)              # BSIZE = 块总长 - 1
    assert len(header) == 18

    return bytes(header) + bytes(payload) + struct.pack("<II", crc & 0xFFFFFFFF, isize)


def write_gzi(
    path: str | Path,
    entries: list[tuple[int, int]],
    *,
    endian: str = "<",
    convention: str = "full",
) -> Path:
    """写 .gzi：u64 条目数 + 每条 (coff, uoff) u64 对。

    convention="full"：写入全部块边界（首条 (0,0)）——本项目默认。
    convention="boundary"：模拟 htslib/``bgzip -i`` 的精简写法，
    省略隐式首边界 (0,0)（调用方应传入 ``entries[1:]``）。
    """
    if endian not in ("<", ">"):
        raise ValueError("endian 必须是 '<' 或 '>'")
    if convention not in ("full", "boundary"):
        raise ValueError("convention 必须是 'full' 或 'boundary'")
    path = Path(path)
    buf = bytearray(struct.pack(endian + "Q", len(entries)))
    for coff, uoff in entries:
        buf += struct.pack(endian + "QQ", coff, uoff)
    path.write_bytes(bytes(buf))
    return path


@dataclass
class BuiltArchive:
    bgzf_path: Path
    gzi_path: Path
    entries: list[tuple[int, int]]
    block_uncompressed: int
    block_count: int
    registered_size: int
    compressed_size: int


def build_archive(
    bgzf_path: str | Path,
    uncompressed_blocks: list[bytes],
    *,
    gzi_path: Optional[str | Path] = None,
    gzi_endian: str = "<",
    gzi_convention: str = "full",
    eof_marker: bool = True,
    block_mutator: Optional[Callable[[int, bytes], bytes]] = None,
) -> BuiltArchive:
    """把若干未压缩块写成 BGZF 归档与配套 .gzi。

    ``block_mutator(i, block_bytes)`` 可返回被篡改的块（用于中间坏块样例）；
    索引仍按未篡改前的块边界生成（就地等长篡改时坐标依然成立）。
    默认在归档末尾追加标准 28 字节 BGZF EOF 标记（不进索引）。
    """
    bgzf_path = Path(bgzf_path)
    gzi_path = Path(gzi_path) if gzi_path is not None else Path(str(bgzf_path) + ".gzi")
    bgzf_path.parent.mkdir(parents=True, exist_ok=True)

    out = bytearray()
    entries: list[tuple[int, int]] = []
    uoff = 0
    for i, raw in enumerate(uncompressed_blocks):
        block = build_bgzf_block(raw)
        if block_mutator is not None:
            block = block_mutator(i, block)
        entries.append((len(out), uoff))
        out += block
        uoff += len(raw)

    if eof_marker:
        out += BGZF_EOF_MARKER

    bgzf_path.write_bytes(bytes(out))
    index_entries = entries if gzi_convention == "full" else entries[1:]
    write_gzi(gzi_path, index_entries, endian=gzi_endian, convention=gzi_convention)

    return BuiltArchive(
        bgzf_path=bgzf_path,
        gzi_path=gzi_path,
        entries=entries,
        block_uncompressed=len(uncompressed_blocks[0]) if uncompressed_blocks else 0,
        block_count=len(uncompressed_blocks),
        registered_size=uoff,
        compressed_size=len(out),
    )


def truncate_file(path: str | Path, cut_bytes: int) -> int:
    """把文件尾部截掉 cut_bytes 字节，返回截断后的大小。"""
    p = Path(path)
    new_size = p.stat().st_size - cut_bytes
    if new_size <= 0:
        raise ValueError("截断长度超过文件大小")
    with open(p, "r+b") as f:
        f.truncate(new_size)
    return new_size
