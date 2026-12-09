"""挂载目录中的 BGZF 归档目录扫描与安全路径解析。

值班员只能在服务端配置的挂载目录（容器内 ``/data/archives``，
本地默认项目下 ``mount/``）里选择归档；``archive`` 参数只接受
目录内的纯文件名，杜绝路径穿越。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .bgzf import GziIndex, IndexInvalid, IndexMissing, load_gzi

ARCHIVE_SUFFIXES = (".bgz", ".bgzf")
SIDECAR_SUFFIX = ".json"


class CatalogError(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


@dataclass
class ArchiveInfo:
    name: str
    path: str
    size_bytes: int
    index_name: Optional[str] = None
    index_present: bool = False
    index_entries: Optional[int] = None
    index_endian: Optional[str] = None
    index_convention: Optional[str] = None
    index_error: Optional[str] = None
    registered_size: Optional[int] = None
    content_rule: Optional[str] = None
    uncompressed_sha256: Optional[str] = None
    cases: list[dict] = field(default_factory=list)
    sidecar: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "index_name": self.index_name,
            "index_present": self.index_present,
            "index_entries": self.index_entries,
            "index_endian": self.index_endian,
            "index_convention": self.index_convention,
            "index_error": self.index_error,
            "registered_size": self.registered_size,
            "content_rule": self.content_rule,
            "uncompressed_sha256": self.uncompressed_sha256,
            "cases": self.cases,
        }


class ArchiveCatalog:
    def __init__(self, mount_dir: str | os.PathLike[str]):
        self.root = Path(mount_dir).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    # ---- 路径安全 ----
    def resolve(self, name: str) -> Path:
        if not name or not isinstance(name, str):
            raise CatalogError(400, "BAD_ARCHIVE", "缺少 archive 参数（挂载目录中的归档文件名）")
        # 只允许纯文件名：拒绝任何目录分隔、盘符、相对穿越
        if name != Path(name).name or name in (".", ".."):
            raise CatalogError(400, "BAD_ARCHIVE", f"archive 必须是挂载目录内的纯文件名：{name!r}")
        if name.startswith("."):
            raise CatalogError(400, "BAD_ARCHIVE", f"不允许选择隐藏文件：{name!r}")
        candidate = (self.root / name).resolve()
        try:
            candidate.is_relative_to(self.root)
        except AttributeError:  # pragma: no cover - py3.8 兜底
            if str(candidate).startswith(str(self.root)):
                pass
            else:
                raise CatalogError(400, "BAD_ARCHIVE", f"archive 路径越界：{name!r}")
        if not candidate.is_file():
            raise CatalogError(404, "ARCHIVE_NOT_FOUND", f"挂载目录中不存在归档：{name}")
        if candidate.suffix.lower() not in ARCHIVE_SUFFIXES:
            raise CatalogError(
                400, "BAD_ARCHIVE",
                f"只支持 BGZF 归档（后缀 { '/'.join(ARCHIVE_SUFFIXES) }）：{name}",
            )
        return candidate

    def index_path_for(self, archive_path: Path) -> Optional[Path]:
        """返回归档附带的 .gzi 路径，支持 ``x.bgz.gzi`` 与 ``x.gzi`` 两种命名。"""
        candidates = [
            Path(str(archive_path) + ".gzi"),
            archive_path.with_suffix(".gzi"),
        ]
        for p in candidates:
            if p.is_file():
                return p
        return None

    def sidecar_path_for(self, archive_path: Path) -> Optional[Path]:
        candidates = [
            Path(str(archive_path) + SIDECAR_SUFFIX),  # x.bgz.json
            archive_path.with_suffix(SIDECAR_SUFFIX),  # x.json
        ]
        for p in candidates:
            if p.is_file():
                return p
        return None

    def load_sidecar(self, archive_path: Path) -> dict:
        p = self.sidecar_path_for(archive_path)
        if p is None:
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def load_index(self, archive_path: Path) -> GziIndex:
        idx_path = self.index_path_for(archive_path)
        if idx_path is None:
            raise IndexMissing(
                f"归档 {archive_path.name} 缺少 .gzi 索引"
                f"（查找过 {archive_path.name}.gzi 与 {archive_path.with_suffix('.gzi').name}）"
            )
        return load_gzi(idx_path, archive_size=archive_path.stat().st_size)

    # ---- 目录列举 ----
    def list_archives(self) -> list[ArchiveInfo]:
        infos: list[ArchiveInfo] = []
        for p in sorted(self.root.iterdir(), key=lambda x: x.name):
            if not p.is_file() or p.suffix.lower() not in ARCHIVE_SUFFIXES:
                continue
            info = ArchiveInfo(name=p.name, path=str(p), size_bytes=p.stat().st_size)
            idx_path = self.index_path_for(p)
            if idx_path is not None:
                info.index_name = idx_path.name
                info.index_present = True
                try:
                    idx = load_gzi(idx_path, archive_size=info.size_bytes)
                    info.index_entries = idx.raw_count
                    info.index_endian = "<" if idx.endian == "<" else ">"
                    info.index_convention = idx.convention
                except (IndexInvalid, IndexMissing) as exc:
                    info.index_error = exc.detail
            sidecar = self.load_sidecar(p)
            info.sidecar = sidecar
            if isinstance(sidecar.get("registered_size"), int):
                info.registered_size = sidecar["registered_size"]
            if isinstance(sidecar.get("content_rule"), str):
                info.content_rule = sidecar["content_rule"]
            if isinstance(sidecar.get("uncompressed_sha256"), str):
                info.uncompressed_sha256 = sidecar["uncompressed_sha256"]
            if isinstance(sidecar.get("cases"), list):
                info.cases = [c for c in sidecar["cases"] if isinstance(c, dict)]
            infos.append(info)
        return infos

    def get_info(self, name: str) -> ArchiveInfo:
        path = self.resolve(name)
        for info in self.list_archives():
            if info.name == name:
                return info
        raise CatalogError(404, "ARCHIVE_NOT_FOUND", f"挂载目录中不存在归档：{name}")
