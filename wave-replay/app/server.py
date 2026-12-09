"""BGZF 录波归档按未压缩字节单段取数服务（FastAPI）。

值班员在回放页选择挂载目录里的 BGZF 归档（``*.bgz`` / ``*.bgzf``），
填写登记的原档长度（未压缩总字节），按故障记录上的起止字节取段。

坐标约定
--------
``GET /bgzf/wave?archive=NAME&orig_size=N`` 配合
``Range: bytes=start-end``（或 ``start/end`` 查询参数，闭区间）中的偏移
一律按**解压后原档字节**计。服务端：

1. 解析并严格校验同名 ``.gzi``（截断/错序即 422）；
2. 把未压缩区间映射到涉及的连续 BGZF 块；
3. 只读取这些块，逐块核验块边界、解压长度/ISIZE、CRC32，并与索引链、
   登记原档长度对齐——**全部通过后才构造 206 响应**；
4. 任一坏块/截断返回 422 JSON，其中 ``block_offset`` 是该块在原档中的
   起点，且响应中不含任何录波字节；同档避开坏块的区间不受影响；
5. 206 流式发送时第二遍只读这些块、逐块解压切片，内存按块有界。

响应头 ``X-Compressed-Bytes`` 给出本次取段涉及块的压缩字节总数。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .bgzf import (
    BgzfError,
    BlockIntegrityError,
    IndexInvalid,
    IndexMissing,
    RangeRequestError,
    compressed_bytes_of,
    load_gzi,
    plan_range,
    read_block_slice,
    verify_plan,
)
from .catalog import ArchiveCatalog, CatalogError

log = logging.getLogger("wave.bgzf")

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MOUNT = ROOT_DIR / "mount"
MOUNT_DIR = os.environ.get("WAVE_MOUNT_DIR", str(DEFAULT_MOUNT))
SEGMENT_HISTORY = int(os.environ.get("WAVE_SEGMENT_HISTORY", "100"))


# ---------------------------------------------------------------- 取段登记


@dataclass
class SegmentRecord:
    request_id: str
    ts: float
    archive: str
    orig_size: int
    start: int            # 左闭（未压缩）
    end_inclusive: int    # 右闭（未压缩）
    status: str           # "206" | "error"
    blocks: int = 0
    compressed_bytes: int = 0
    bytes_sent: int = 0
    error_code: Optional[str] = None
    block_index: Optional[int] = None
    block_offset: Optional[int] = None          # 坏块在原档（未压缩）中的起点
    block_compressed_offset: Optional[int] = None
    stage: Optional[str] = None
    reason: Optional[str] = None
    finished_at: Optional[float] = None

    def to_dict(self) -> dict:
        return asdict(self)


class SegmentLog:
    def __init__(self, maxlen: int = SEGMENT_HISTORY):
        self._items: deque[SegmentRecord] = deque(maxlen=maxlen)

    def add(self, rec: SegmentRecord) -> None:
        self._items.append(rec)

    def snapshot(self) -> list[dict]:
        return [r.to_dict() for r in reversed(self._items)]


# ---------------------------------------------------------------- 生命周期


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    catalog = ArchiveCatalog(MOUNT_DIR)
    app.state.catalog = catalog
    app.state.segments = SegmentLog()
    archives = catalog.list_archives()
    log.info(
        "BGZF 回放服务就绪 pid=%d mount=%s archives=%d",
        os.getpid(), catalog.root, len(archives),
    )
    for info in archives:
        log.info(
            "  archive=%s size=%d index=%s entries=%s convention=%s%s",
            info.name, info.size_bytes, info.index_name,
            info.index_entries, info.index_convention,
            f" index_error={info.index_error}" if info.index_error else "",
        )
    yield


app = FastAPI(title="wave-replay-bgzf", lifespan=lifespan)


# ---------------------------------------------------------------- Range 解析


def parse_single_range_header(raw: str, size: int) -> tuple[int, int]:
    """只接受 ``bytes=start-end`` 单段；偏移按未压缩字节计，size=登记原档长度。

    返回左闭右开 ``(start, end_exclusive)``。
    """
    if not raw.startswith("bytes="):
        raise RangeRequestError("仅支持 bytes= 单位的 Range")
    spec = raw[len("bytes="):].strip()
    if "," in spec:
        raise RangeRequestError("仅支持单段 Range，不支持多段")
    if spec.startswith("-") or spec.endswith("-"):
        raise RangeRequestError("仅支持显式起止字节 bytes=start-end（不支持后缀/开放范围）")
    parts = [p.strip() for p in spec.split("-")]
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise RangeRequestError(f"无法解析 Range: {raw!r}")
    start, end_inclusive = int(parts[0]), int(parts[1])
    if start > end_inclusive:
        raise RangeRequestError("Range 起始字节大于结束字节")
    if start >= size:
        raise RangeRequestError(
            f"起始字节 {start} 超出登记原档长度 {size}（未压缩坐标）", status=416
        )
    if end_inclusive >= size:
        raise RangeRequestError(
            f"结束字节 {end_inclusive} 超出登记原档长度 {size - 1}（未压缩坐标）",
            status=416,
        )
    return start, end_inclusive + 1


class RangeError(Exception):
    """旧版（平台基线）Range 解析异常的兼容类型，带 HTTP 状态与中文 detail。"""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def parse_single_range(raw: str, size: int) -> tuple[int, int]:
    """兼容旧测试/旧调用的 Range 解析：语义同 :func:`parse_single_range_header`。"""
    try:
        return parse_single_range_header(raw, size)
    except RangeRequestError as exc:
        raise RangeError(exc.status, exc.detail) from exc


def resolve_uncompressed_range(request: Request, orig_size: int) -> tuple[int, int, str]:
    """返回 (start, end_exclusive, 坐标来源)。

    查询参数 start/end 为闭区间（与故障记录写法一致）；否则解析 Range 头。
    """
    q = request.query_params
    if "start" in q or "end" in q:
        s, e = q.get("start"), q.get("end")
        if s is None or e is None or not s.isdigit() or not e.isdigit():
            raise RangeRequestError("查询参数需要同时提供非负整数 start 与 end（闭区间）")
        start, end_inclusive = int(s), int(e)
        if start > end_inclusive:
            raise RangeRequestError("start 大于 end")
        if end_inclusive >= orig_size:
            raise RangeRequestError(
                f"区间 [{start},{end_inclusive}] 超出登记原档 [0,{orig_size - 1}]",
                status=416,
            )
        return start, end_inclusive + 1, "query"
    raw = request.headers.get("range")
    if raw is None:
        raise RangeRequestError("缺少 Range: bytes=start-end 请求头，或 start/end 查询参数")
    start, end_excl = parse_single_range_header(raw, orig_size)
    return start, end_excl, "header"


def parse_orig_size(request: Request) -> int:
    raw = request.query_params.get("orig_size") or request.query_params.get("registered_size")
    if raw is None or not raw.strip().isdigit() or int(raw) <= 0:
        raise RangeRequestError(
            "必须填写登记的原档长度 orig_size（解压后未压缩总字节，正整数）",
            status=400,
        )
    return int(raw)


def error_json(exc: BgzfError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.to_dict())


# ---------------------------------------------------------------- 路由


@app.get("/healthz")
async def healthz():
    return {"ok": True, "service": "wave-replay-bgzf", "pid": os.getpid()}


@app.get("/state")
async def state(request: Request):
    catalog: ArchiveCatalog = request.app.state.catalog
    seg_log: SegmentLog = request.app.state.segments
    infos = catalog.list_archives()
    snap = seg_log.snapshot()
    return {
        "pid": os.getpid(),
        "mount_dir": str(catalog.root),
        "archive_count": len(infos),
        "archives": [i.to_dict() for i in infos],
        "segment_count": len(snap),
        "recent": snap[:20],
    }


@app.get("/archives")
async def list_archives(request: Request):
    catalog: ArchiveCatalog = request.app.state.catalog
    infos = catalog.list_archives()
    return {"mount_dir": str(catalog.root), "archives": [i.to_dict() for i in infos]}


@app.get("/archives/{name}")
async def get_archive(name: str, request: Request):
    catalog: ArchiveCatalog = request.app.state.catalog
    try:
        info = catalog.get_info(name)
    except CatalogError as exc:
        return JSONResponse(status_code=exc.status,
                            content={"ok": False, "error": exc.code, "detail": exc.detail})
    data = info.to_dict()
    idx_path = catalog.index_path_for(catalog.resolve(name))
    if idx_path is not None and info.index_error is None:
        try:
            idx = load_gzi(idx_path, archive_size=info.size_bytes)
            data["index_entries_detail"] = [
                {"block_index": i, "compressed_offset": c, "uncompressed_offset": u}
                for i, (c, u) in enumerate(idx.entries)
            ]
        except BgzfError as exc:
            data["index_error"] = exc.detail
    return data


@app.get("/segments")
async def list_segments(request: Request):
    return {"segments": request.app.state.segments.snapshot()}


async def _prepare(request: Request):
    """公共准备：解析归档/登记长度/区间，完成索引与全块核验。

    成功返回 (catalog, seg_log, archive_path, idx, plan, verified, fsize,
    orig_size, start, end_excl, rid)；失败返回 JSONResponse。
    """
    catalog: ArchiveCatalog = request.app.state.catalog
    seg_log: SegmentLog = request.app.state.segments
    rid = uuid.uuid4().hex[:12]
    name = request.query_params.get("archive", "")
    try:
        archive_path = catalog.resolve(name)
    except CatalogError as exc:
        return JSONResponse(status_code=exc.status,
                            content={"ok": False, "error": exc.code, "detail": exc.detail}), None

    try:
        orig_size = parse_orig_size(request)
        start, end_excl, _source = resolve_uncompressed_range(request, orig_size)
    except RangeRequestError as exc:
        return error_json(exc), None

    try:
        idx = catalog.load_index(archive_path)
    except (IndexMissing, IndexInvalid) as exc:
        rec = SegmentRecord(
            request_id=rid, ts=time.time(), archive=name, orig_size=orig_size,
            start=0, end_inclusive=0, status="error",
            error_code=exc.code, reason=exc.detail, finished_at=time.time(),
        )
        seg_log.add(rec)
        return error_json(exc), None

    fd = os.open(archive_path, os.O_RDONLY)
    try:
        fsize = os.fstat(fd).st_size
        try:
            plan = plan_range(idx, orig_size, start, end_excl, archive=name)
            loop = asyncio.get_running_loop()
            verified = await loop.run_in_executor(
                None, verify_plan, fd, idx, plan, fsize
            )
        except BgzfError as exc:
            os.close(fd)
            rec = SegmentRecord(
                request_id=rid, ts=time.time(), archive=name, orig_size=orig_size,
                start=start, end_inclusive=end_excl - 1, status="error",
                error_code=exc.code,
                block_index=exc.extra.get("block_index"),
                block_offset=exc.extra.get("block_offset"),
                block_compressed_offset=exc.extra.get("block_compressed_offset"),
                stage=exc.extra.get("stage"),
                reason=exc.detail,
                finished_at=time.time(),
            )
            seg_log.add(rec)
            return error_json(exc), None
    except OSError as exc:  # pragma: no cover
        os.close(fd)
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": "IO_ERROR", "detail": str(exc)}), None

    ctx = {
        "catalog": catalog, "seg_log": seg_log, "rid": rid, "name": name,
        "archive_path": archive_path, "fd": fd, "idx": idx, "plan": plan,
        "verified": verified, "fsize": fsize, "orig_size": orig_size,
        "start": start, "end_excl": end_excl,
    }
    return None, ctx


@app.get("/bgzf/check")
async def bgzf_check(request: Request):
    """只做索引映射与全块核验，不返回录波字节（网页“预检”按钮用）。"""
    err, ctx = await _prepare(request)
    if err is not None:
        return err
    fd = ctx["fd"]
    try:
        cb = compressed_bytes_of(ctx["verified"])
        return {
            "ok": True,
            "request_id": ctx["rid"],
            "archive": ctx["name"],
            "orig_size": ctx["orig_size"],
            "start": ctx["start"],
            "end": ctx["end_excl"] - 1,
            "uncompressed_bytes": ctx["end_excl"] - ctx["start"],
            "index_convention": ctx["idx"].convention,
            "block_count": len(ctx["verified"]),
            "compressed_bytes": cb,
            "blocks": [
                {
                    "block_index": v.index,
                    "block_offset": v.uoff,
                    "block_compressed_offset": v.coff,
                    "compressed_len": v.clen,
                    "uncompressed_len": v.ulen,
                }
                for v in ctx["verified"]
            ],
        }
    finally:
        os.close(fd)


@app.get("/wave")
@app.get("/bgzf/wave")
async def bgzf_wave(request: Request):
    """单段 HTTP Range 取段（偏移按未压缩字节）；核验全过才返回 206。

    ``/wave`` 为沿用本项目旧路径的别名，与 ``/bgzf/wave`` 行为完全一致。
    """
    err, ctx = await _prepare(request)
    if err is not None:
        return err

    seg_log: SegmentLog = ctx["seg_log"]
    plan = ctx["plan"]
    verified = ctx["verified"]
    fd = ctx["fd"]
    compressed_bytes = compressed_bytes_of(verified)
    length = plan.length
    end_inclusive = ctx["end_excl"] - 1

    rec = SegmentRecord(
        request_id=ctx["rid"], ts=time.time(), archive=ctx["name"],
        orig_size=ctx["orig_size"], start=ctx["start"], end_inclusive=end_inclusive,
        status="206", blocks=len(verified), compressed_bytes=compressed_bytes,
    )
    seg_log.add(rec)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Range": f"bytes {ctx['start']}-{end_inclusive}/{ctx['orig_size']}",
        "Content-Length": str(length),
        "X-Request-Id": rec.request_id,
        "X-Archive": ctx["name"],
        "X-Orig-Size": str(ctx["orig_size"]),
        "X-Block-Count": str(len(verified)),
        "X-Compressed-Bytes": str(compressed_bytes),
        "X-Index-Convention": ctx["idx"].convention,
        "X-Verification": "blocks:boundary+length+crc:all-pass",
    }

    loop = asyncio.get_running_loop()

    async def stream():
        sent = 0
        try:
            for ref in plan.blocks:
                chunk = await loop.run_in_executor(
                    None, read_block_slice, fd, ref,
                    plan.start, plan.end, ctx["fsize"],
                )
                if chunk:
                    sent += len(chunk)
                    yield chunk
            rec.bytes_sent = sent
            rec.finished_at = time.time()
            log.info(
                "segment ok rid=%s archive=%s range=%d-%d blocks=%d "
                "compressed=%d sent=%d",
                rec.request_id, rec.archive, rec.start, rec.end_inclusive,
                rec.blocks, rec.compressed_bytes, sent,
            )
        except Exception:
            rec.status = "error"
            rec.finished_at = time.time()
            log.exception("segment stream failed rid=%s", rec.request_id)
            raise
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    return StreamingResponse(
        stream(),
        status_code=206,
        media_type="application/octet-stream",
        headers=headers,
    )


# 静态回放页最后挂载，避免覆盖 API 路由
_WEB_DIR = ROOT_DIR / "web"
app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
