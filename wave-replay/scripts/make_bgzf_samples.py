#!/usr/bin/env python3
"""生成交付用的三套 BGZF 录波样例到挂载目录 ``mount/``。

样例内容完全确定：第 ``o`` 个未压缩字节 = ``fmix32(o) & 0xff``
（与 ``app.sample.expected_bytes`` 同一规则），任意区间都可逐字节核验。

产出：
  normal-cross.bgz(+.gzi+.json)   32 MiB 正常归档，1024 个 32KiB 块，
                                  可试取整段 32MiB 跨块区间；
  middle-bad.bgz(+.gzi+.json)     2 MiB / 64 块，第 32 块（原档起点
                                  1048576）CRC 被故意改坏；其前后区间
                                  照常可回放；
  tail-truncated.bgz(+.gzi+.json) 1 MiB / 32 块，尾块被截去 64 字节，
                                  覆盖尾块的区间报截断并给出尾块原档起点
                                  1015808；前半段区间照常回放。

另写每个归档的 ``<name>.json`` 侧车：登记原档长度、sha256、推荐试取区间。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.bgzf_build import build_archive, truncate_file  # noqa: E402
from app.sample import expected_bytes  # noqa: E402

BLOCK = 32 * 1024  # 32 KiB 未压缩块：对高熵内容也能保证整块 <= 64KiB


def block_contents(total_size: int, block: int = BLOCK) -> list[bytes]:
    blocks: list[bytes] = []
    for uoff in range(0, total_size, block):
        n = min(block, total_size - uoff)
        blocks.append(expected_bytes(uoff, n))
    return blocks


def sha256_blocks(blocks: list[bytes]) -> str:
    h = hashlib.sha256()
    for b in blocks:
        h.update(b)
    return h.hexdigest()


def write_sidecar(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def gen_normal(out_dir: Path) -> dict:
    name = "normal-cross.bgz"
    total = 32 * 1024 * 1024  # 正好 32 MiB
    t0 = time.time()
    blocks = block_contents(total)
    digest = sha256_blocks(blocks)
    built = build_archive(out_dir / name, blocks)
    sidecar = {
        "archive": name,
        "index": Path(built.gzi_path).name,
        "format": "BGZF + GZI",
        "content_rule": "byte(offset) = fmix32(offset) & 0xff",
        "block_uncompressed": BLOCK,
        "block_count": built.block_count,
        "registered_size": built.registered_size,
        "uncompressed_sha256": digest,
        "compressed_size": built.compressed_size,
        "note": "全部块边界/解压长度/CRC 正常；用于正常跨块与 32MiB 取段",
        "cases": [
            {
                "id": "cross-small",
                "label": "跨块小段 [100000, 200000]",
                "start": 100000,
                "end": 200000,
                "expect": "206",
            },
            {
                "id": "cross-mid",
                "label": "跨 8 块中段 [1_000_000, 1_300_000]",
                "start": 1_000_000,
                "end": 1_300_000,
                "expect": "206",
            },
            {
                "id": "full-32m",
                "label": "完整 32MiB 跨 1024 块 [0, 33554431]",
                "start": 0,
                "end": total - 1,
                "expect": "206",
                "memory_check": True,
            },
        ],
    }
    write_sidecar(out_dir / (name + ".json"), sidecar)
    print(f"  {name}: {built.block_count} blocks, uncompressed={total}, "
          f"compressed={built.compressed_size}, {time.time() - t0:.1f}s")
    return sidecar


def gen_middle_bad(out_dir: Path) -> dict:
    name = "middle-bad.bgz"
    total = 2 * 1024 * 1024  # 2 MiB = 64 块
    bad_index = 32
    bad_uoff = bad_index * BLOCK  # 1048576
    blocks = block_contents(total)
    digest = sha256_blocks(blocks)

    def mutate(i: int, block: bytes) -> bytes:
        if i != bad_index:
            return block
        # 只改块尾 CRC32（块长/边界/ISIZE/解压载荷均合法）-> 精确触发 CRC 核验
        patched = bytearray(block)
        crc_pos = len(patched) - 8
        patched[crc_pos:crc_pos + 4] = b"\xde\xad\xbe\xef"
        return bytes(patched)

    built = build_archive(out_dir / name, blocks, block_mutator=mutate)
    sidecar = {
        "archive": name,
        "index": Path(built.gzi_path).name,
        "format": "BGZF + GZI",
        "content_rule": "byte(offset) = fmix32(offset) & 0xff",
        "block_uncompressed": BLOCK,
        "block_count": built.block_count,
        "registered_size": built.registered_size,
        "uncompressed_sha256": digest,
        "compressed_size": built.compressed_size,
        "bad_block": {
            "index": bad_index,
            "block_offset_uncompressed": bad_uoff,
            "corruption": "CRC32 trailer overwritten with 0xdeadbeef",
        },
        "note": "第 32 块为中间坏块；覆盖它的区间整体拒绝且不返回字节，"
                "避开该块的前后区间照常 206",
        "cases": [
            {
                "id": "bad-exact",
                "label": "恰好取坏块 [1048576, 1081343] -> 422 报块起点 1048576",
                "start": bad_uoff,
                "end": bad_uoff + BLOCK - 1,
                "expect": "BLOCK_INVALID",
                "expect_block_offset": bad_uoff,
            },
            {
                "id": "bad-cross",
                "label": "跨坏块区间 [1040000, 1060000] -> 422",
                "start": 1_040_000,
                "end": 1_060_000,
                "expect": "BLOCK_INVALID",
                "expect_block_offset": bad_uoff,
            },
            {
                "id": "safe-before",
                "label": "坏块之前 [0, 1048575]（前 32 块）-> 206",
                "start": 0,
                "end": bad_uoff - 1,
                "expect": "206",
            },
            {
                "id": "safe-after",
                "label": "坏块之后 [1081344, 2097151]（后 32 块）-> 206",
                "start": (bad_index + 1) * BLOCK,
                "end": total - 1,
                "expect": "206",
            },
        ],
    }
    write_sidecar(out_dir / (name + ".json"), sidecar)
    print(f"  {name}: {built.block_count} blocks, bad block#{bad_index} @uoff={bad_uoff}")
    return sidecar


def gen_tail_truncated(out_dir: Path) -> dict:
    name = "tail-truncated.bgz"
    total = 1 * 1024 * 1024  # 1 MiB = 32 块
    last_index = 31
    last_uoff = last_index * BLOCK  # 1015808
    cut = 64
    blocks = block_contents(total)
    digest = sha256_blocks(blocks)
    built = build_archive(out_dir / name, blocks)
    new_size = truncate_file(built.bgzf_path, cut)

    sidecar = {
        "archive": name,
        "index": Path(built.gzi_path).name,
        "format": "BGZF + GZI",
        "content_rule": "byte(offset) = fmix32(offset) & 0xff",
        "block_uncompressed": BLOCK,
        "block_count": built.block_count,
        "registered_size": total,  # 值班员登记的原档长度仍是完整 1MiB
        "uncompressed_sha256": digest,
        "compressed_size_full": built.compressed_size,
        "compressed_size_after_truncate": new_size,
        "truncation": {
            "cut_bytes_from_tail": cut,
            "last_block_index": last_index,
            "last_block_offset_uncompressed": last_uoff,
        },
        "note": "尾块被截去 64 字节（.gzi 仍完整）；覆盖尾块的区间报截断并"
                "给出尾块原档起点 1015808；只取前半段照常 206",
        "cases": [
            {
                "id": "tail-bad",
                "label": "取尾块 [1015808, 1048575] -> 422 截断，报块起点 1015808",
                "start": last_uoff,
                "end": total - 1,
                "expect": "BLOCK_INVALID",
                "expect_block_offset": last_uoff,
            },
            {
                "id": "tail-cross",
                "label": "跨尾块 [1000000, 1048575] -> 422 截断",
                "start": 1_000_000,
                "end": total - 1,
                "expect": "BLOCK_INVALID",
                "expect_block_offset": last_uoff,
            },
            {
                "id": "safe-prefix",
                "label": "前半段 [0, 524287]（前 16 块）-> 206",
                "start": 0,
                "end": 524_287,
                "expect": "206",
            },
        ],
    }
    write_sidecar(out_dir / (name + ".json"), sidecar)
    print(f"  {name}: {built.block_count} blocks, tail cut {cut}B, last block @uoff={last_uoff}, "
          f"size {built.compressed_size} -> {new_size}")
    return sidecar


def gen_canonical_trimmed(out_dir: Path) -> dict:
    """第四样例：BGZF 字节由本项目写入器生成，但 .gzi 采用 htslib/bgzip
    的精简边界写法（省略首条 (0,0)），用于验证服务对业界标准索引变体兼容。"""
    name = "canonical-bgzip-style.bgz"
    total = 1 * 1024 * 1024  # 1 MiB = 32 块
    blocks = block_contents(total)
    digest = sha256_blocks(blocks)
    built = build_archive(out_dir / name, blocks, gzi_convention="boundary")
    sidecar = {
        "archive": name,
        "index": Path(built.gzi_path).name,
        "format": "BGZF + GZI (htslib/bgzip 边界式索引：无显式 (0,0) 首条)",
        "content_rule": "byte(offset) = fmix32(offset) & 0xff",
        "block_uncompressed": BLOCK,
        "block_count": built.block_count,
        "index_convention": "boundary",
        "registered_size": built.registered_size,
        "uncompressed_sha256": digest,
        "compressed_size": built.compressed_size,
        "note": "索引写法与 bgzip -i 产物一致（首条为第 1 块起点）；"
                "服务端会自动补出隐式 (0,0) 边界",
        "cases": [
            {
                "id": "first-block",
                "label": "仅首块 [0, 4095]（依赖隐式 (0,0)）-> 206",
                "start": 0,
                "end": 4095,
                "expect": "206",
            },
            {
                "id": "cross-blocks",
                "label": "跨块 [40000, 100000] -> 206",
                "start": 40_000,
                "end": 100_000,
                "expect": "206",
            },
            {
                "id": "last-block",
                "label": "末块尾部 [1048560, 1048575]（含 EOF 标记对齐）-> 206",
                "start": total - 16,
                "end": total - 1,
                "expect": "206",
            },
        ],
    }
    write_sidecar(out_dir / (name + ".json"), sidecar)
    print(f"  {name}: {built.block_count} blocks, boundary-style gzi ({built.block_count - 1} entries)")
    return sidecar


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 BGZF 回放样例（正常跨块/中间坏块/尾块截断）")
    default_out = Path(os.environ.get("WAVE_MOUNT_DIR", Path(__file__).resolve().parent.parent / "mount"))
    parser.add_argument("--out-dir", type=Path, default=default_out)
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"生成 BGZF 样例到 {out_dir}")
    gen_normal(out_dir)
    gen_middle_bad(out_dir)
    gen_tail_truncated(out_dir)
    gen_canonical_trimmed(out_dir)

    readme = out_dir / "README.md"
    readme.write_text(
        "# 挂载目录：BGZF 录波归档样例\n\n"
        "本目录由 `scripts/make_bgzf_samples.py` 生成，Compose 以只读方式挂载到\n"
        "容器 `/data/archives`。每个归档附带 `.gzi` 索引与 `<归档名>.json` 侧车\n"
        "（登记原档长度与推荐试取区间）：\n\n"
        "- `normal-cross.bgz`：32 MiB 正常跨块归档（1024 个 32KiB 块，全量式 .gzi）。\n"
        "- `middle-bad.bgz`：2 MiB，第 32 块 CRC 损坏；避开该块的区间正常回放。\n"
        "- `tail-truncated.bgz`：1 MiB，尾块截断 64 字节；前段区间正常回放。\n"
        "- `canonical-bgzip-style.bgz`：1 MiB，.gzi 采用 `bgzip -i` 的边界式写法\n"
        "  （省略隐式 (0,0)），验证与业界标准索引变体兼容。\n\n"
        "偏移均为**解压后原档字节坐标**；网页会自动带出侧车中的登记长度与试取区间。\n",
        encoding="utf-8",
    )
    print("done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
