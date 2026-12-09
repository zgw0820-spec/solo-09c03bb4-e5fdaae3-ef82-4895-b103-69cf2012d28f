"""BGZF 录波归档 + ``.gzi`` 索引的严格按段取数引擎。

坐标约定（与题目一致）
----------------------
HTTP Range / 查询参数里的起止字节，一律是**解压后的原档（未压缩录波）**
字节坐标；BGZF 压缩归档本身的字节坐标只用于定位压缩块与报错。

BGZF 结构
---------
归档由若干 BGZF 块首尾相接组成，每块：

.. code-block:: text

    18 字节 gzip 风格头（含 BC 扩展字段，BSIZE = 块总长 - 1，u16 LE）
    N 字节 raw-deflate 载荷（RFC1951，wbits=-15）
    8 字节尾：CRC32(未压缩数据) u32 LE | ISIZE(未压缩长度 mod 2^32) u32 LE

``.gzi`` 是块边界索引：``u64 条目数`` 后跟 N 对
``(compressed_offset, uncompressed_offset)``（htslib 原生写法为小端；
本引擎同时兼容大端写法，并以“文件长度 == 8 + 16*N”做权威判端）。

取段两阶段（保证“全部核验通过才返回 206”）
-------------------------------------------
1. :func:`plan_range` 用索引把未压缩区间映射为**连续**的压缩块序号区间；
2. :func:`verify_plan` 只 pread 区间涉及的块，逐块核验块边界/头部、
   DEFLATE 解压长度、ISIZE 与 CRC32，并把块链与索引条目、值班员登记的
   原档长度对齐。任一坏块/截断抛 :class:`BlockIntegrityError`，其中携带
   **该块在原档（未压缩坐标）中的起点**；此阶段不向调用方产出录波字节；
3. :func:`read_block_slice` 在响应流式发送时再次只读这些块、逐块解压并
   切出请求子区间。

内存有界：任意时刻只持有单个块的压缩字节与解压字节（标准 BGZF 块
未压缩约 64KiB 以内，另设单块解压上限兜底），不缓存整段解压结果；
32MiB 跨块段按 1024 个块流水处理，单次取段额外内存远低于 8MiB。
"""

from __future__ import annotations

import os
import struct
import zlib
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------- 常量

BGZF_MAGIC = b"\x1f\x8b"
BGZF_CM_DEFLATE = 8
BGZF_FLG_EXTRA = 0x04
BC_SI1 = ord("B")
BC_SI2 = ord("C")
U16_MAX = 0xFFFF
U32_MASK = 0xFFFFFFFF

# BSIZE 是 u16，故单个 BGZF 块总长 <= 65536。
MAX_BLOCK_TOTAL = 1 << 16
# 单块解压长度的兜底上限（标准 BGZF 写器每块 <= 64KiB 未压缩；
# 1MiB 已远超正常块大小，同时确保单块缓冲不可能吃掉 8MiB 预算）。
MAX_BLOCK_UNCOMPRESSED = 1 << 20

INDEX_HEADER_SIZE = 8
INDEX_ENTRY_SIZE = 16  # 两个 u64

# 标准 BGZF EOF 标记：一个 28 字节的空块（多数 bgzip 产物以它结尾，
# 它不属于任何录波数据块，也不写入 .gzi）。按结构构造，避免十六进制笔误。
BGZF_EOF_MARKER = (
    bytes([0x1F, 0x8B, BGZF_CM_DEFLATE, BGZF_FLG_EXTRA])
    + struct.pack("<I", 0)          # MTIME
    + bytes([0x00, 0xFF])           # XFL / OS
    + struct.pack("<H", 6)          # XLEN
    + bytes([BC_SI1, BC_SI2])       # BC
    + struct.pack("<H", 2)          # SLEN
    + struct.pack("<H", 27)         # BSIZE = 28 - 1
    + b"\x03\x00"                   # 空 raw-deflate 终块
    + struct.pack("<II", 0, 0)      # CRC32=0, ISIZE=0
)
BGZF_EOF_MARKER_LEN = len(BGZF_EOF_MARKER)  # 28


def is_bgzf_eof_marker(buf: bytes) -> bool:
    """判断尾部字节是否为合法的 BGZF 空 EOF 块。"""
    if len(buf) != BGZF_EOF_MARKER_LEN:
        return False
    if buf[0:2] != BGZF_MAGIC or buf[2] != BGZF_CM_DEFLATE or not (buf[3] & BGZF_FLG_EXTRA):
        return False
    if struct.unpack_from("<H", buf, 16)[0] != BGZF_EOF_MARKER_LEN - 1:  # BSIZE=27
        return False
    crc, isize = struct.unpack_from("<II", buf, BGZF_EOF_MARKER_LEN - 8)
    return crc == 0 and isize == 0


# ---------------------------------------------------------------- 异常


class BgzfError(Exception):
    """BGZF 取段相关错误的基类。"""

    code = "BGZF_ERROR"
    status = 422

    def __init__(self, detail: str, *, status: Optional[int] = None, **extra: object):
        super().__init__(detail)
        self.detail = detail
        if status is not None:
            self.status = status
        self.extra = extra

    def to_dict(self) -> dict:
        return {"ok": False, "error": self.code, "detail": self.detail, **self.extra}


class IndexMissing(BgzfError):
    code = "INDEX_MISSING"
    status = 422


class IndexInvalid(BgzfError):
    """``.gzi`` 截断、长度不符、错序或与归档不一致。"""

    code = "INDEX_INVALID"
    status = 422


class BlockIntegrityError(BgzfError):
    """某个涉及的压缩块未通过边界/长度/CRC 核验（或尾部截断）。

    关键坐标：
    - ``block_offset``：该块在**原档（未压缩录波）**中的起点（题目要求报出）；
    - ``block_compressed_offset``：该块在 BGZF 归档文件中的起点。
    """

    code = "BLOCK_INVALID"
    status = 422

    def __init__(
        self,
        *,
        block_index: int,
        block_offset: int,
        block_compressed_offset: int,
        stage: str,
        reason: str,
    ):
        super().__init__(
            reason,
            block_index=block_index,
            block_offset=block_offset,
            block_compressed_offset=block_compressed_offset,
            stage=stage,
            reason=reason,
        )
        self.block_index = block_index
        self.block_offset = block_offset
        self.block_compressed_offset = block_compressed_offset
        self.stage = stage
        self.reason = reason


class OrigSizeMismatch(BgzfError):
    """值班员登记的原档长度与末块链推导的总长度不一致。"""

    code = "ORIG_SIZE_MISMATCH"
    status = 400


class RangeRequestError(BgzfError):
    code = "BAD_RANGE"
    status = 400


# ---------------------------------------------------------------- 索引


@dataclass(frozen=True)
class GziIndex:
    """解析并归一化后的 ``.gzi``。

    ``entries[i] = (块 i 的压缩起点, 未压缩起点)``，**始终包含隐式的
    首块边界 ``(0,0)``**，按物理块序号排列。

    真实世界有两种写法，本引擎都接受：

    - ``full``：每条物理块一个条目且首条为 ``(0,0)``（本项目生成器、
      多数教学/Python 实现采用）；
    - ``boundary``：htslib/``bgzip -i`` 的写法——只记录第 1 块之后的
      边界，省略隐式 ``(0,0)`` 与结尾 EOF 标记块；解析时在前面补 ``(0,0)``。
    """

    entries: tuple[tuple[int, int], ...]
    endian: str          # 索引整数端序 '<' 或 '>'（诊断用）
    convention: str      # 'full' | 'boundary'
    raw_count: int        # .gzi 中原始条目数

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def compressed_offsets(self) -> list[int]:
        return [c for c, _ in self.entries]

    @property
    def uncompressed_offsets(self) -> list[int]:
        return [u for _, u in self.entries]


def parse_gzi_bytes(data: bytes, *, archive_size: Optional[int] = None) -> GziIndex:
    """解析 ``.gzi`` 字节，严格校验截断/错序/越界，并归一化两种条目约定。

    判端优先用“文件长度恰好等于 8 + 16*N”这一强约束；两种端序都不满足
    时按截断/损坏报错。
    """
    if len(data) < INDEX_HEADER_SIZE:
        raise IndexInvalid(
            f".gzi 索引截断：只有 {len(data)} 字节，连 8 字节条目计数都不完整",
            truncated=True,
            index_bytes=len(data),
        )

    n_le = struct.unpack_from("<Q", data, 0)[0]
    n_be = struct.unpack_from(">Q", data, 0)[0]
    len_le = INDEX_HEADER_SIZE + INDEX_ENTRY_SIZE * n_le
    len_be = INDEX_HEADER_SIZE + INDEX_ENTRY_SIZE * n_be

    if len_le == len(data):
        endian, n = "<", n_le
    elif len_be == len(data):
        endian, n = ">", n_be
    else:
        declared = min(len_le, len_be)
        raise IndexInvalid(
            f".gzi 索引截断或损坏：条目计数声明至少需要 {declared} 字节，"
            f"实际只有 {len(data)} 字节",
            truncated=len(data) < max(len_le, len_be),
            index_bytes=len(data),
            declared_bytes=max(len_le, len_be),
            entries_le=n_le,
            entries_be=n_be,
        )

    if n == 0:
        raise IndexInvalid(".gzi 索引不含任何块条目（BGZF 归档至少有一个数据块）")

    raw: list[tuple[int, int]] = []
    off = INDEX_HEADER_SIZE
    prev_c = prev_u = -1
    for i in range(n):
        coff, uoff = struct.unpack_from(endian + "QQ", data, off)
        off += INDEX_ENTRY_SIZE
        if i > 0:
            if coff <= prev_c:
                raise IndexInvalid(
                    f".gzi 压缩偏移在第 {i} 条处错序/重复：{prev_c} -> {coff}",
                    bad_entry=i,
                )
            if uoff <= prev_u:
                raise IndexInvalid(
                    f".gzi 未压缩偏移在第 {i} 条处错序/重复：{prev_u} -> {uoff}",
                    bad_entry=i,
                )
        if archive_size is not None and coff >= archive_size:
            raise IndexInvalid(
                f".gzi 第 {i} 条压缩偏移 {coff} 超出归档大小 {archive_size}",
                bad_entry=i,
            )
        raw.append((coff, uoff))
        prev_c, prev_u = coff, uoff

    # 归一化：识别 htslib/bgzip 的 boundary 写法（首条是第 1 块起点，
    # 两个坐标都应 >0），在前面补隐式 (0,0)。
    first_c, first_u = raw[0]
    if first_c == 0 and first_u == 0:
        entries = tuple(raw)
        convention = "full"
    elif first_c > 0 and first_u > 0:
        entries = ((0, 0),) + tuple(raw)
        convention = "boundary"
    else:
        raise IndexInvalid(
            f".gzi 首条索引坐标非法：({first_c},{first_u})；"
            "首条必须是 (0,0)（全量写法）或第 1 块的非零起点（bgzip 边界写法）"
        )

    return GziIndex(
        entries=entries, endian=endian, convention=convention, raw_count=n
    )


def load_gzi(index_path: str | os.PathLike[str], *, archive_size: Optional[int] = None) -> GziIndex:
    try:
        with open(index_path, "rb") as f:
            data = f.read()
    except FileNotFoundError as exc:
        raise IndexMissing(f"缺少 BGZF 索引文件：{os.fspath(index_path)}（需要同名 .gzi）") from exc
    except OSError as exc:  # pragma: no cover - 权限等
        raise IndexInvalid(f"无法读取 .gzi 索引 {index_path}: {exc}") from exc
    return parse_gzi_bytes(data, archive_size=archive_size)


# ---------------------------------------------------------------- 区间映射


@dataclass(frozen=True)
class BlockRef:
    """计划中一个涉及的压缩块。"""

    index: int          # 块序号（与 .gzi 条目序号一致）
    coff: int           # 块在 BGZF 归档中的起点（压缩坐标）
    uoff: int           # 块在原档中的起点（未压缩坐标）


@dataclass(frozen=True)
class SegmentPlan:
    archive: str
    orig_size: int       # 值班员登记的原档总长度（未压缩字节）
    start: int           # 左闭
    end: int             # 右开（HTTP end  inclusive 已在路由层 +1）
    blocks: tuple[BlockRef, ...]

    @property
    def length(self) -> int:
        return self.end - self.start


def plan_range(
    index: GziIndex,
    orig_size: int,
    start: int,
    end: int,
    *,
    archive: str = "",
) -> SegmentPlan:
    """把未压缩半开区间 [start, end) 映射到连续块区间。

    块 i 的未压缩覆盖范围以索引 ``uoff[i]`` 为起点、以下一条目
    ``uoff[i+1]``（末块为登记的 ``orig_size``）为界。
    """
    if not isinstance(orig_size, int) or orig_size <= 0:
        raise RangeRequestError(f"登记的原档长度非法：{orig_size!r}（需要正整数）")
    if not isinstance(start, int) or not isinstance(end, int):
        raise RangeRequestError("起止偏移必须是整数")
    if start < 0 or end <= start:
        raise RangeRequestError(f"区间非法：start={start}, end={end}（需要 0 <= start < end）")
    if end > orig_size:
        raise RangeRequestError(
            f"区间 [{start},{end - 1}] 超出登记原档长度 {orig_size}（未压缩字节坐标）",
            status=416,
        )

    uoffs = index.uncompressed_offsets
    if uoffs[-1] >= orig_size:
        raise IndexInvalid(
            f".gzi 末块未压缩起点 {uoffs[-1]} 不小于登记原档长度 {orig_size}，"
            "索引与登记长度矛盾（请核对值班员填写的原档长度）"
        )

    # 包含 start 的块：最后一个 uoff <= start 的条目
    a = bisect_right(uoffs, start) - 1
    # 与 [start,end) 相交的最后一块：第一个 uoff >= end 的条目之前
    b = bisect_left(uoffs, end) - 1
    n = index.count
    a = max(0, min(a, n - 1))
    b = max(0, min(b, n - 1))
    if a > b:  # 理论上不会发生（end>start 且 end<=orig_size）
        raise RangeRequestError("区间未映射到任何 BGZF 块")

    blocks = tuple(
        BlockRef(index=i, coff=index.entries[i][0], uoff=index.entries[i][1])
        for i in range(a, b + 1)
    )
    return SegmentPlan(archive=archive, orig_size=orig_size, start=start, end=end, blocks=blocks)


# ---------------------------------------------------------------- 块读取与核验


def read_full(fd: int, offset: int, n: int) -> bytes:
    """从 fd 的绝对偏移读满 n 字节；遇到 EOF 返回短字节串。"""
    chunks: list[bytes] = []
    got = 0
    while got < n:
        chunk = os.pread(fd, n - got, offset + got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    if got == n:
        return b"".join(chunks)
    return b"".join(chunks)


@dataclass
class DecodedBlock:
    ref: BlockRef
    clen: int          # 块在归档中的总压缩字节数（BSIZE+1）
    header_len: int
    ulen: int          # 解压后字节数
    data: bytes       # 解压结果（仅流式切片阶段需要；核验阶段会立即释放）


def _fail(ref: BlockRef, stage: str, reason: str) -> BlockIntegrityError:
    return BlockIntegrityError(
        block_index=ref.index,
        block_offset=ref.uoff,
        block_compressed_offset=ref.coff,
        stage=stage,
        reason=reason,
    )


def parse_block_header(head: bytes, ref: BlockRef) -> tuple[int, int]:
    """解析 BGZF 头，返回 ``(块总长 clen, 头部长度 header_len)``。

    核验魔数、CM、FEXTRA、BC 子字段与 BSIZE；任何异常都带块坐标抛出。
    """
    if len(head) < 12:
        raise _fail(ref, "boundary", f"块头不足 12 字节（实际 {len(head)}），块被截断")
    if head[0:2] != BGZF_MAGIC:
        raise _fail(ref, "boundary", f"块魔数错误：{head[0:2].hex()}（应为 1f8b），块边界损坏")
    if head[2] != BGZF_CM_DEFLATE:
        raise _fail(ref, "boundary", f"压缩方法 CM={head[2]}（应为 8=DEFLATE）")
    if not (head[3] & BGZF_FLG_EXTRA):
        raise _fail(ref, "boundary", "FLG 未置 FEXTRA(0x04)，不是合法 BGZF 块")

    xlen = struct.unpack_from("<H", head, 10)[0]
    header_len = 12 + xlen
    if header_len < 18:
        raise _fail(ref, "boundary", f"XLEN={xlen} 导致头部长度 {header_len} 异常")
    if header_len > len(head):
        # 调用方只预读了 18 字节；这里要求调用方按 header_len 补读。
        return -header_len, header_len  # 负值信号：需要补读头部

    # 遍历 extra 子字段寻找 BC
    pos = 12
    bsize: Optional[int] = None
    while pos + 4 <= header_len:
        si1, si2 = head[pos], head[pos + 1]
        slen = struct.unpack_from("<H", head, pos + 2)[0]
        data_pos = pos + 4
        if data_pos + slen > header_len:
            raise _fail(ref, "boundary", "extra 字段长度超出头部范围，块边界损坏")
        if si1 == BC_SI1 and si2 == BC_SI2:
            if slen < 2:
                raise _fail(ref, "boundary", "BC 子字段 SLEN<2，BSIZE 缺失")
            bsize = struct.unpack_from("<H", head, data_pos)[0]
        pos = data_pos + slen

    if bsize is None:
        raise _fail(ref, "boundary", "BGZF 头缺少 BC 扩展字段（无法确定块边界）")
    clen = bsize + 1
    if clen < header_len + 10:
        raise _fail(ref, "boundary", f"BSIZE 声明块长 {clen} 过小，容纳不下头部+DEFLATE+尾部")
    if clen > MAX_BLOCK_TOTAL:
        raise _fail(ref, "boundary", f"BSIZE 声明块长 {clen} 超过 BGZF 上限 {MAX_BLOCK_TOTAL}")
    return clen, header_len


def decode_block(fd: int, ref: BlockRef, file_size: int) -> DecodedBlock:
    """读取并完整核验一个块：边界 → 头部 → 解压长度 → ISIZE → CRC32。"""
    head18 = read_full(fd, ref.coff, 18)
    clen, header_len = parse_block_header(head18, ref)
    if clen < 0:  # 头部 XLEN 超出预读的 18 字节，补读完整头部
        header_len = -clen
        head = read_full(fd, ref.coff, header_len)
        clen2, header_len2 = parse_block_header(head, ref)
        if clen2 < 0:
            raise _fail(ref, "boundary", "BGZF 头部仍不完整，块被截断")
        clen, header_len = clen2, header_len2
        head = head[:header_len]
    else:
        head = head18[:header_len]

    # 块边界（文件侧）：声明的整块必须落在归档内，否则即尾部/块截断
    if ref.coff + clen > file_size:
        raise _fail(
            ref,
            "boundary",
            f"块声明总长 {clen} 字节，而归档从该块起点仅剩 {file_size - ref.coff} 字节"
            "（块被截断或 BSIZE 损坏）",
        )

    block = read_full(fd, ref.coff, clen)
    if len(block) < clen:
        raise _fail(ref, "truncated", f"读取块时短读：期望 {clen} 字节，实际 {len(block)}（归档截断）")

    crc_stored = struct.unpack_from("<I", block, clen - 8)[0]
    isize_stored = struct.unpack_from("<I", block, clen - 4)[0]
    payload = block[header_len : clen - 8]

    try:
        dec = zlib.decompressobj(-zlib.MAX_WBITS)
        data = dec.decompress(payload)
        data += dec.flush()
    except zlib.error as exc:
        raise _fail(ref, "deflate", f"DEFLATE 解压失败（压缩载荷损坏）：{exc}") from exc

    if len(data) > MAX_BLOCK_UNCOMPRESSED:
        raise _fail(
            ref,
            "length",
            f"解压长度 {len(data)} 超过单块兜底上限 {MAX_BLOCK_UNCOMPRESSED}，拒绝处理",
        )
    if len(data) != isize_stored:
        raise _fail(
            ref,
            "length",
            f"解压长度 {len(data)} 与块尾 ISIZE {isize_stored} 不一致",
        )
    crc_calc = zlib.crc32(data) & U32_MASK
    if crc_calc != crc_stored:
        raise _fail(
            ref,
            "crc",
            f"CRC32 核验失败：块尾记录 {crc_stored:08x}，实际计算 {crc_calc:08x}",
        )

    return DecodedBlock(ref=ref, clen=clen, header_len=header_len, ulen=len(data), data=data)


@dataclass(frozen=True)
class VerifiedBlock:
    index: int
    coff: int
    uoff: int
    clen: int   # 压缩字节数（整块）
    ulen: int   # 解压字节数


def verify_plan(fd: int, index: GziIndex, plan: SegmentPlan, file_size: int) -> list[VerifiedBlock]:
    """核验计划内全部块并做块链对齐；任一失败抛 :class:`BlockIntegrityError`。

    核验通过后只返回元数据（不保留解压字节），使核验阶段内存保持 O(单块)。
    """
    verified: list[VerifiedBlock] = []
    n = index.count
    for ref in plan.blocks:
        dec = decode_block(fd, ref, file_size)
        # 块链对齐：与索引中的下一条目互相印证（压缩边界 + 未压缩长度链）
        if ref.index + 1 < n:
            next_coff, next_uoff = index.entries[ref.index + 1]
            if ref.coff + dec.clen != next_coff:
                raise _fail(
                    ref,
                    "boundary",
                    f"块边界与 .gzi 不符：本块结束于压缩偏移 {ref.coff + dec.clen}，"
                    f"下一条目起点为 {next_coff}（索引错序或块边界损坏）",
                )
            if ref.uoff + dec.ulen != next_uoff:
                raise _fail(
                    ref,
                    "length",
                    f"未压缩块链不连续：{ref.uoff}+{dec.ulen}={ref.uoff + dec.ulen}，"
                    f"但 .gzi 下一条未压缩偏移为 {next_uoff}",
                )
        else:
            # 归一化索引的最后一个条目 = 最后一个数据块。压缩侧应对齐文件尾，
            # 或其后紧跟标准 28 字节 BGZF EOF 标记；未压缩侧应对齐登记长度。
            block_end = ref.coff + dec.clen
            tail_gap = file_size - block_end
            if tail_gap == 0:
                pass
            elif tail_gap == BGZF_EOF_MARKER_LEN:
                tail = read_full(fd, block_end, BGZF_EOF_MARKER_LEN)
                if not is_bgzf_eof_marker(tail):
                    raise _fail(
                        ref, "boundary",
                        f"最后数据块之后有 {BGZF_EOF_MARKER_LEN} 字节但不是合法 BGZF EOF 标记"
                        "（尾部损坏或存在多余字节）",
                    )
            else:
                raise _fail(
                    ref,
                    "boundary",
                    f"尾块结束于 {block_end}，与归档文件大小 {file_size} 相差 {tail_gap} 字节"
                    "（尾部截断、缺少 EOF 标记或存在多余字节）",
                )
            if ref.uoff + dec.ulen != plan.orig_size:
                raise OrigSizeMismatch(
                    f"值班员登记原档长度 {plan.orig_size} 与末块链推导长度 "
                    f"{ref.uoff + dec.ulen} 不一致，请核对登记长度",
                    registered_size=plan.orig_size,
                    derived_size=ref.uoff + dec.ulen,
                    last_block_offset=ref.uoff,
                )
        vb = VerifiedBlock(
            index=ref.index, coff=ref.coff, uoff=ref.uoff,
            clen=dec.clen, ulen=dec.ulen,
        )
        verified.append(vb)
        # 立即释放解压缓冲
        dec.data = b""  # type: ignore[attr-defined]
    return verified


def compressed_bytes_of(verified: list[VerifiedBlock]) -> int:
    """本次取段涉及块的压缩字节总数（即区间在归档中的压缩足迹）。"""
    return sum(v.clen for v in verified)


def read_block_slice(fd: int, ref: BlockRef, seg_start: int, seg_end: int, file_size: int) -> bytes:
    """第二遍：解码单个块并切出与请求区间相交的未压缩子字节。"""
    dec = decode_block(fd, ref, file_size)
    block_u_start = ref.uoff
    block_u_end = ref.uoff + dec.ulen
    lo = max(seg_start, block_u_start) - block_u_start
    hi = min(seg_end, block_u_end) - block_u_start
    if hi <= lo:
        return b""
    return bytes(dec.data[lo:hi])


def expected_segment_length(plan: SegmentPlan) -> int:
    return plan.length
