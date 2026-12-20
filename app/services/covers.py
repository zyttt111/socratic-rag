"""封面派生存储（DEVELOPMENT_SPEC 7.2 封面条款）。

封面属于 Edition 的展示派生数据：从原始 EPUB 里取出封面字节，按
`covers/<file_hash>.<ext>` 落盘（内容寻址，重复导入不重复写）。删除书时清理；
丢失时返回 None，前端回退到书名占位卡——封面永远不是读取正文的前置条件。
"""

import logging
import os
import zipfile
from pathlib import Path

from app.config import Settings
from app.repository.models import Document

logger = logging.getLogger("app.covers")

_EXT_BY_MEDIA_TYPE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tif",
}
_MEDIA_TYPE_BY_EXT = {ext: media for media, ext in _EXT_BY_MEDIA_TYPE.items()}

# 单张封面上限：防止把整本书的图片目录当封面塞进内存（正常封面远小于 4 MB）。
COVER_MAX_BYTES = 4 * 1024 * 1024


def _covers_dir(settings: Settings) -> Path:
    return settings.app_data_dir / "covers"


def _safe_member_path(href: str) -> bool:
    """封面 href 来自 OPF（已被表解析器归一化为 OPF 相对路径），这里再防一层。"""
    return not href.startswith(("/", "\\")) and "\\" not in href and ".." not in Path(href).parts


def store_cover(
    settings: Settings,
    document: Document,
    cover_href: str | None,
    source_path: str,
    *,
    archive_path: Path | None = None,
) -> None:
    """导入成功后调用：把封面字节写到 `covers/<file_hash>.<ext>`。

    无封面、格式不在白名单、条目缺失或解析失败都只是跳过并记日志；
    封面缺失绝不能导致导入失败（spec 7.2）。

    `archive_path` 是包含该封面的 EPUB 文件绝对路径（MOBI 时为转换产物
    `converted/<file_hash>.epub`）；不传时按 `originals/<source_path>` 打开。
    """
    if not cover_href:
        return
    if not _safe_member_path(cover_href):
        logger.warning("unsafe cover href skipped", extra={"document_id": document.id})
        return
    source = archive_path if archive_path is not None else settings.originals_dir / source_path
    target_dir = _covers_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(source) as zf:
            info = zf.getinfo(cover_href)
            if info.file_size > COVER_MAX_BYTES:
                logger.warning(
                    "cover too large, skipped",
                    extra={"document_id": document.id, "size": info.file_size},
                )
                return
            data = zf.read(info)
    except (KeyError, zipfile.BadZipFile, OSError) as exc:
        logger.warning(
            "cover extraction failed", extra={"document_id": document.id, "error": repr(exc)}
        )
        return

    media_type = _detect_media_type(data)
    ext = _EXT_BY_MEDIA_TYPE.get(media_type or "")
    if ext is None:
        logger.warning(
            "unsupported cover media type", extra={"document_id": document.id}
        )
        return

    target = target_dir / f"{document.file_hash}{ext}"
    if target.exists():
        return
    tmp = target.with_suffix(target.suffix + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        logger.warning("cover write failed", extra={"document_id": document.id, "error": repr(exc)})


def _detect_media_type(data: bytes) -> str | None:
    """按文件头识别图片类型；不信任 OPF 声明（声明与实际不一致时以字节为准）。"""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    return None


def cover_file(settings: Settings, document: Document) -> tuple[Path, str] | None:
    """返回（封面路径，media type）；以字节型为准的扩展名查找，找不到返回 None。"""
    directory = _covers_dir(settings)
    name = document.file_hash
    for ext, media_type in _MEDIA_TYPE_BY_EXT.items():
        candidate = directory / f"{name}{ext}"
        if candidate.exists():
            return candidate, media_type
    return None


def delete_cover(settings: Settings, document: Document) -> None:
    """删除文档时清理派生封面；不存在视为成功（幂等）。"""
    directory = _covers_dir(settings)
    for ext in _EXT_BY_MEDIA_TYPE.values():
        (directory / f"{document.file_hash}{ext}").unlink(missing_ok=True)


def purge_orphan_covers(settings: Settings, known_hashes: set[str]) -> int:
    """测试与维护用：删除不属于任何 Document 的封面文件，返回清理数量。"""
    directory = _covers_dir(settings)
    if not directory.exists():
        return 0
    removed = 0
    for path in directory.glob("*"):
        if path.suffix == ".part" or path.name == ".tmp":
            continue
        if path.stem not in known_hashes:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


__all__ = [
    "COVER_MAX_BYTES",
    "cover_file",
    "delete_cover",
    "purge_orphan_covers",
    "store_cover",
]
