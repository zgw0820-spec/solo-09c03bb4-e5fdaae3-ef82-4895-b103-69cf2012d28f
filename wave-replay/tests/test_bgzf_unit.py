#!/usr/bin/env python3
"""BGZF + .gzi 取段引擎的离线单元测试（不依赖网络/服务）。

覆盖：
- .gzi 两种条目约定（full / bgzip boundary）与大端端序；
- 索引截断、错序、短文件、非法首条；
- 未压缩区间 → 块映射与越界；
- 正常归档任意区间逐字节正确；
- 坏 CRC / 压缩载荷损坏 / 尾截断 / 索引链不一致 / 登记长度不符；
- EOF 标记兼容；
- 32MiB 跨块取段的 Python 分配峰值 < 8MiB（有界内存）；
- 挂载目录扫描与路径穿越防护。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import struct
import sys
import tempfile
import tracemalloc
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.bgzf import (  # noqa: E402
    BGZF_EOF_MARKER,
    BlockIntegrityError,
    GziIndex,
    IndexInvalid,
    OrigSizeMismatch,
    RangeRequestError,
    compressed_bytes_of,
    load_gzi,
    parse_gzi_bytes,
    plan_range,
    read_block_slice,
    verify_plan,
)
from app.bgzf_build import build_archive, write_gzi  # noqa: E402
from app.catalog import ArchiveCatalog, CatalogError  # noqa: E402
from app.sample import expected_bytes  # noqa: E402

fails: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def make_small_archive(tmp: Path, *, blocks: int = 8, block: int = 4096,
                       gzi_convention: str = "full", gzi_endian: str = "<",
                       eof: bool = True, mutator=None):
    raw_blocks = [expected_bytes(i * block, block) for i in range(blocks)]
    bgz = tmp / "small.bgz"
    built = build_archive(
        bgz, raw_blocks, gzi_convention=gzi_convention, gzi_endian=gzi_endian,
        eof_marker=eof, block_mutator=mutator,
    )
    return raw_blocks, built


def fetch_range(bgz_path: Path, gzi_path: Path, orig: int, start: int, end_excl: int):
    """引擎完整两阶段取段，返回 (body, verified, idx, fsize)。"""
    fd = os.open(bgz_path, os.O_RDONLY)
    try:
        fsize = os.fstat(fd).st_size
        idx = load_gzi(gzi_path, archive_size=fsize)
        plan = plan_range(idx, orig, start, end_excl)
        verified = verify_plan(fd, idx, plan, fsize)
        body = b"".join(
            read_block_slice(fd, ref, plan.start, plan.end, fsize) for ref in plan.blocks
        )
        return body, verified, idx, fsize, plan
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 索引解析

def test_gzi_formats(tmp: Path) -> None:
    print("== .gzi 格式与归一化 ==")
    raw_blocks, built = make_small_archive(tmp / "full")
    idx = parse_gzi_bytes((tmp / "full" / "small.bgz.gzi").read_bytes(),
                          archive_size=built.compressed_size)
    check("full 约定解析为 full", idx.convention == "full", idx.convention)
    check("full 归一化后块数=8 且首条 (0,0)",
          idx.count == 8 and idx.entries[0] == (0, 0), str(idx.entries[:2]))
    check("full raw_count=8", idx.raw_count == 8)
    check("小端识别", idx.endian == "<")

    raw_blocks2, built2 = make_small_archive(tmp / "boundary", gzi_convention="boundary")
    g2 = (tmp / "boundary" / "small.bgz.gzi").read_bytes()
    idx2 = parse_gzi_bytes(g2, archive_size=built2.compressed_size)
    check("boundary 约定识别", idx2.convention == "boundary", idx2.convention)
    check("boundary 补 (0,0) 后块数=8", idx2.count == 8 and idx2.entries[0] == (0, 0))
    check("boundary raw_count=7（省略首边界）", idx2.raw_count == 7)
    check("boundary 归一化第 1 块坐标与实际块一致",
          idx2.entries[1] == built2.entries[1], f"{idx2.entries[1]} vs {built2.entries[1]}")

    # 大端 full 索引
    be_gzi = tmp / "be.gzi"
    write_gzi(be_gzi, built.entries, endian=">")
    idx_be = parse_gzi_bytes(be_gzi.read_bytes())
    check("大端索引端序识别为 >", idx_be.endian == ">" and idx_be.count == 8)

    # 截断：砍掉尾部 10 字节
    truncated = g2[:-10]
    try:
        parse_gzi_bytes(truncated)
        check("截断索引报错", False)
    except IndexInvalid as e:
        check("截断索引报 INDEX_INVALID", e.code == "INDEX_INVALID", e.detail[:60])

    # 过短
    try:
        parse_gzi_bytes(b"\x01\x02")
        check("过短索引报错", False)
    except IndexInvalid:
        check("不足 8 字节计数头报错", True)

    # 错序：把第 2 条的压缩偏移改小
    bad = bytearray((tmp / "full" / "small.bgz.gzi").read_bytes())
    struct.pack_into("<Q", bad, 8 + 16 + 0, 0)  # 第 1 条（index=1）coff 改成 0
    try:
        parse_gzi_bytes(bytes(bad))
        check("错序索引报错", False)
    except IndexInvalid as e:
        check("压缩偏移错序报错", "错序" in e.detail or "重复" in e.detail, e.detail[:60])

    # 长度声明与文件不符（计数巨大）
    try:
        parse_gzi_bytes(struct.pack("<Q", 9999) + b"\x00" * 32)
        check("长度不符索引报错", False)
    except IndexInvalid:
        check("条目数与长度不符按截断/损坏报错", True)


# ---------------------------------------------------------------- 映射与取段

def test_mapping_and_roundtrip(tmp: Path) -> None:
    print("== 区间映射与逐字节往返 ==")
    _, built = make_small_archive(tmp / "rt", blocks=10, block=4096)
    orig = 10 * 4096
    gzi = tmp / "rt" / "small.bgz.gzi"
    bgz = tmp / "rt" / "small.bgz"

    cases = [
        (0, 1),          # 首字节
        (0, 4096),       # 恰好首块
        (10, 5000),      # 跨第 0/1 块
        (4096, 4097),    # 块边界首字节
        (4000, 12000),   # 跨多块
        (orig - 1, orig),# 末字节
        (30000, orig),   # 到末尾
    ]
    for s, e in cases:
        body, verified, idx, fsize, plan = fetch_range(bgz, gzi, orig, s, e)
        want = expected_bytes(s, e - s)
        check(f"区间 [{s},{e}) 长度与字节正确", body == want and len(body) == e - s,
              f"blocks={len(verified)}")
        check(f"  涉及块数与映射一致 [{s},{e})",
              len(verified) == len(plan.blocks) and all(v.clen > 0 for v in verified))

    # 越界
    try:
        fd = os.open(bgz, os.O_RDONLY)
        idx = load_gzi(gzi)
        plan_range(idx, orig, 0, orig + 1)
        os.close(fd)
        check("end > 登记长度抛 416", False)
    except RangeRequestError as e:
        check("end > 登记长度抛 RangeRequestError(416)", e.status == 416)

    # 非法区间
    idx = load_gzi(gzi)
    for s, e in [(5, 5), (10, 3), (-1, 10), (0, -1)]:
        try:
            plan_range(idx, orig, s, e)
            check(f"非法区间 {s},{e} 拒绝", False)
        except RangeRequestError:
            check(f"非法区间 {s},{e} 拒绝", True)

    # 登记长度与索引矛盾（小于末块起点）
    try:
        plan_range(idx, 100, 0, 100)
        check("登记长度小于索引末块起点报错", False)
    except IndexInvalid:
        check("登记长度与索引矛盾报 IndexInvalid", True)


# ---------------------------------------------------------------- 坏块路径

def test_corruption_paths(tmp: Path) -> None:
    print("== 坏块 / 截断 / 链不一致 ==")
    block = 4096
    blocks_n = 8
    orig = blocks_n * block
    bad_index = 3
    bad_uoff = bad_index * block

    # 1) CRC 坏块
    def crc_mutator(i: int, b: bytes) -> bytes:
        if i != bad_index:
            return b
        p = bytearray(b)
        p[-8:-4] = b"\xef\xbe\xad\xde"
        return bytes(p)

    d = tmp / "crc"
    _, built = make_small_archive(d, blocks=blocks_n, block=block, mutator=crc_mutator)
    bgz, gzi = d / "small.bgz", d / "small.bgz.gzi"
    fd = os.open(bgz, os.O_RDONLY)
    fsize = os.fstat(fd).st_size
    idx = load_gzi(gzi, archive_size=fsize)
    plan = plan_range(idx, orig, bad_uoff, bad_uoff + block)
    try:
        verify_plan(fd, idx, plan, fsize)
        check("CRC 坏块必须报错", False)
    except BlockIntegrityError as e:
        check("CRC 坏块报 BLOCK_INVALID", e.code == "BLOCK_INVALID" and e.stage == "crc",
              e.reason[:70])
        check("  错误携带原档起点 block_offset", e.block_offset == bad_uoff,
              f"got {e.block_offset}")
        check("  错误携带归档内压缩起点", e.block_compressed_offset == built.entries[bad_index][0],
              f"got {e.block_compressed_offset}")
    os.close(fd)

    # 避开坏块的区间仍成功（前 / 后）
    body, *_ = fetch_range(bgz, gzi, orig, 0, bad_uoff)
    check("坏块之前区间照常 206 且字节正确", body == expected_bytes(0, bad_uoff))
    after_start = (bad_index + 1) * block
    body, *_ = fetch_range(bgz, gzi, orig, after_start, orig)
    check("坏块之后区间照常 206 且字节正确",
          body == expected_bytes(after_start, orig - after_start))

    # 2) 压缩载荷翻转 -> deflate 或 CRC 失败，仍带块坐标
    def payload_mutator_factory(target: int):
        def mut(i: int, b: bytes) -> bytes:
            if i != target:
                return b
            p = bytearray(b)
            # 载荷起点=18，翻转载荷中部一个字节
            pos = 18 + len(p) // 2
            p[pos] ^= 0xFF
            return bytes(p)
        return mut

    d2 = tmp / "payload"
    _, built2 = make_small_archive(d2, blocks=blocks_n, block=block,
                                   mutator=payload_mutator_factory(5))
    try:
        fetch_range(d2 / "small.bgz", d2 / "small.bgz.gzi", orig, 5 * block, 6 * block)
        check("载荷损坏必须报错", False)
    except BlockIntegrityError as e:
        check("载荷损坏报 BlockIntegrityError（deflate/length/crc）",
              e.block_index == 5 and e.block_offset == 5 * block, f"stage={e.stage}")

    # 3) 尾截断：重建正常归档后砍掉尾块一部分（含/不含 EOF 两种）
    d3 = tmp / "tailcut"
    _, built3 = make_small_archive(d3, blocks=blocks_n, block=block)
    bgz3 = d3 / "small.bgz"
    full = bgz3.read_bytes()
    bgz3.write_bytes(full[:-40])  # 砍掉尾部 40 字节（EOF 28 + 末块 12）
    try:
        fetch_range(bgz3, d3 / "small.bgz.gzi", orig, (blocks_n - 1) * block, orig)
        check("尾截断必须报错", False)
    except BlockIntegrityError as e:
        check("尾截断报边界/截断错误并给末块原档起点",
              e.block_index == blocks_n - 1 and e.block_offset == (blocks_n - 1) * block,
              f"stage={e.stage} reason={e.reason[:60]}")
    # 前半段不受影响
    body, *_ = fetch_range(bgz3, d3 / "small.bgz.gzi", orig, 0, 4 * block)
    check("截断档前半段区间照常正确", body == expected_bytes(0, 4 * block))

    # 4) 索引链不一致：篡改索引中某条 coff（等长改值，长度仍合法）
    d4 = tmp / "idxchain"
    _, built4 = make_small_archive(d4, blocks=blocks_n, block=block)
    g4 = d4 / "small.bgz.gzi"
    raw_g = bytearray(g4.read_bytes())
    # 第 4 个条目（物理块 4，索引内 offset = 8 + 16*4）的 coff 加 1
    struct.pack_into("<Q", raw_g, 8 + 16 * 4, built4.entries[4][0] + 1)
    g4.write_bytes(bytes(raw_g))
    try:
        fetch_range(d4 / "small.bgz", g4, orig, 4 * block, 5 * block)
        check("索引与块边界不符必须报错", False)
    except BlockIntegrityError as e:
        check("索引链不一致报块边界错误", e.stage == "boundary", e.reason[:70])

    # 5) 登记原档长度与末块不符（取到末块时）
    d5 = tmp / "origsize"
    _, built5 = make_small_archive(d5, blocks=blocks_n, block=block)
    try:
        fetch_range(d5 / "small.bgz", d5 / "small.bgz.gzi", orig + 123,
                    (blocks_n - 1) * block, orig)
        check("登记长度错误必须报错", False)
    except OrigSizeMismatch as e:
        check("末块链推导长度 != 登记长度报 ORIG_SIZE_MISMATCH",
              e.code == "ORIG_SIZE_MISMATCH" and e.extra.get("derived_size") == orig)

    # 6) 尾部多余垃圾（非 EOF 标记）
    d6 = tmp / "garbage"
    _, built6 = make_small_archive(d6, blocks=4, block=block, eof=False)
    bgz6 = d6 / "small.bgz"
    bgz6.write_bytes(bgz6.read_bytes() + b"\x00" * 28)
    try:
        fetch_range(bgz6, d6 / "small.bgz.gzi", 4 * block, 3 * block, 4 * block)
        check("尾部非 EOF 垃圾报错", False)
    except BlockIntegrityError as e:
        check("尾部多余字节报边界错误", e.stage == "boundary")


# ---------------------------------------------------------------- EOF 标记

def test_eof_marker() -> None:
    print("== EOF 标记 ==")
    check("标准 EOF 标记为 28 字节且自检通过",
          len(BGZF_EOF_MARKER) == 28 and BGZF_EOF_MARKER[:2] == b"\x1f\x8b")
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        _, built = make_small_archive(d, blocks=4, block=2048, eof=True)
        body, verified, *_ = fetch_range(d / "small.bgz", d / "small.bgz.gzi",
                                         4 * 2048, 0, 4 * 2048)
        check("带 EOF 标记归档整段核验通过", len(body) == 4 * 2048 and len(verified) == 4)


# ---------------------------------------------------------------- 内存上限

def test_memory_bound_on_32m(mount: Path) -> None:
    print("== 32MiB 跨块取段内存上限（shipped normal-cross） ==")
    bgz = mount / "normal-cross.bgz"
    gzi = mount / "normal-cross.bgz.gzi"
    if not bgz.exists():
        check("normal-cross.bgz 存在", False, f"missing {bgz}")
        return
    orig = 32 * 1024 * 1024
    fd = os.open(bgz, os.O_RDONLY)
    try:
        fsize = os.fstat(fd).st_size
        idx = load_gzi(gzi, archive_size=fsize)
        plan = plan_range(idx, orig, 0, orig)
        tracemalloc.start(25)
        try:
            verified = verify_plan(fd, idx, plan, fsize)
            h = hashlib.sha256()
            total = 0
            for ref in plan.blocks:
                chunk = read_block_slice(fd, ref, plan.start, plan.end, fsize)
                h.update(chunk)
                total += len(chunk)
            cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        cb = compressed_bytes_of(verified)
        check("32MiB 段取回字节数正确", total == orig, f"total={total}")
        check("32MiB 跨 1024 块全部核验", len(verified) == 1024, f"blocks={len(verified)}")
        check("压缩字节数 = 全部数据块总长", cb == fsize - 28, f"compressed={cb} file={fsize}")
        limit = 8 * 1024 * 1024
        check(f"单次取段 Python 分配峰值 {peak / 1024 / 1024:.2f}MiB < 8MiB",
              peak < limit, f"peak={peak}")
        print(f"    tracemalloc peak={peak} bytes ({peak/1048576:.2f} MiB), "
              f"compressed_bytes={cb}")
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 目录扫描

def test_catalog(mount: Path) -> None:
    print("== 挂载目录扫描与路径安全 ==")
    cat = ArchiveCatalog(mount)
    infos = cat.list_archives()
    names = {i.name for i in infos}
    for required in ["normal-cross.bgz", "middle-bad.bgz", "tail-truncated.bgz",
                     "canonical-bgzip-style.bgz"]:
        check(f"目录列出 {required}", required in names, f"found={sorted(names)}")
    by = {i.name: i for i in infos}
    check("normal 索引 1024 条 full",
          by["normal-cross.bgz"].index_entries == 1024
          and by["normal-cross.bgz"].index_convention == "full")
    check("canonical 索引 31 条 boundary",
          by["canonical-bgzip-style.bgz"].index_entries == 31
          and by["canonical-bgzip-style.bgz"].index_convention == "boundary")
    check("侧车登记长度被读取", by["normal-cross.bgz"].registered_size == 33554432)
    check("侧车带推荐区间", len(by["middle-bad.bgz"].cases) == 4)

    p = cat.resolve("normal-cross.bgz")
    check("纯文件名解析到挂载目录内", p.is_file() and p.parent == cat.root)
    for evil in ["../etc/passwd", "/etc/passwd", "..", "sub/../../x.bgz", ".hidden.bgz"]:
        try:
            cat.resolve(evil)
            check(f"穿越/非法归档名拒绝: {evil!r}", False)
        except CatalogError:
            check(f"穿越/非法归档名拒绝: {evil!r}", True)
    try:
        cat.resolve("nonexistent.bgz")
        check("不存在归档 404", False)
    except CatalogError as e:
        check("不存在归档报 ARCHIVE_NOT_FOUND(404)", e.status == 404 and e.code == "ARCHIVE_NOT_FOUND")


def main() -> int:
    mount = Path(os.environ.get("WAVE_MOUNT_DIR", ROOT / "mount"))
    with tempfile.TemporaryDirectory(prefix="bgzf-unit-") as td:
        tmp = Path(td)
        test_gzi_formats(tmp)
        test_mapping_and_roundtrip(tmp)
        test_corruption_paths(tmp)
        test_eof_marker()
    test_memory_bound_on_32m(mount)
    test_catalog(mount)
    print(f"\n单元测试失败 {len(fails)} 项: {fails if fails else '无'}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
