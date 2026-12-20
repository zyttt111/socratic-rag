"""EPUB 文件级操作：格式嗅探、SHA-256、ZIP 安全检查。

本模块不做书籍结构解析（见 `app/importers/structure.py`），只回答：
"这个文件是什么、安全吗、能否打开"。

安全边界（DEVELOPMENT_SPEC 第 7.3、16.3 节）：
- 拒绝绝对路径、`..` 穿越、反斜杠路径；
- 拒绝条目数或声明解压总量超限的 ZIP（压缩炸弹的常见形态）；
- 拒绝加密条目（WinZip AES 的 compression method 为 99，或 general purpose flag 置位）；
- 解析器不访问 ZIP 之外的任何路径，不访问网络。
"""

import hashlib
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.domain.enums import ImportErrorCode
from app.importers.base import BookImportError

EPUB_MIMETYPE = b"application/epub+zip"
MOBI_MAGIC = {
    b"BOOKMOBI": "mobi",
    b"TEXtREAd": "palmdoc",
}
AES_COMPRESSION_METHOD = 99


@dataclass(frozen=True)
class ZipStats:
    entry_count: int
    total_uncompressed: int
    compressed: bool
    encrypted: bool


def sniff_format(path: Path) -> str:
    """按文件头嗅探格式，不信任扩展名。

    返回 `epub` / `mobi` / `palmdoc` / `zip_unknown` / `unknown`。
    EPUB 判定：ZIP 存在且 `mimetype` 条目未压缩、内容为 `application/epub+zip`。
    """
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                infos = zf.infolist()
                first = infos[0] if infos else None
                if (
                    first is not None
                    and first.filename == "mimetype"
                    and first.compress_type == zipfile.ZIP_STORED
                    and zf.read("mimetype") == EPUB_MIMETYPE
                ):
                    return "epub"
                return "zip_unknown"
    except (zipfile.BadZipFile, OSError):
        pass

    try:
        with open(path, "rb") as fh:
            # MOBI/PalmDOC 的 type/creator 字段位于 Palm 数据库头偏移 60..68，
            # 读取必须覆盖到第 68 字节（曾因只读 64 字节导致 MOBI 永远嗅探为 unknown）。
            header = fh.read(128)
    except OSError:
        return "unknown"

    # MOBI/PalmDOC 的 type/creator 字段位于 Palm 数据库头偏移 60
    return MOBI_MAGIC.get(header[60:68], "unknown")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_unsafe_name(name: str) -> bool:
    if name.startswith(("/", "\\")) or "\\" in name:
        return True
    return any(part == ".." for part in Path(name.replace("\\", "/")).parts)


def _is_encrypted(info: zipfile.ZipInfo) -> bool:
    return info.compress_type == AES_COMPRESSION_METHOD or bool(info.flag_bits & 0x1)


def inspect_zip(
    stream: BinaryIO | Path,
    max_entries: int,
    max_uncompressed: int,
) -> ZipStats:
    """在真正读取内容之前检查 ZIP 结构与体量。

    `stream` 可以是文件路径、已打开的二进制文件或 `UploadFile.file`。
    校验失败抛 `BookImportError`，code 为 ZIP_PATH_TRAVERSAL / ZIP_LIMIT_EXCEEDED /
    INVALID_EPUB / UNSUPPORTED_FORMAT / DRM_PROTECTED。
    """
    try:
        zf = zipfile.ZipFile(stream)
    except zipfile.BadZipFile as exc:
        raise BookImportError(
            ImportErrorCode.UNSUPPORTED_FORMAT, "文件不是有效的 ZIP/EPUB。"
        ) from exc

    with zf:
        infos = zf.infolist()
        if len(infos) <= 1:
            # 只有 mimetype 的 ZIP 必然是空书；直接给出可操作错误
            raise BookImportError(ImportErrorCode.INVALID_EPUB, "EPUB 为空（没有内容条目）。")
        if len(infos) > max_entries:
            raise BookImportError(
                ImportErrorCode.ZIP_LIMIT_EXCEEDED,
                f"EPUB 条目数 {len(infos)} 超过上限 {max_entries}。",
                {"entry_count": len(infos), "max_entries": max_entries},
            )

        total = 0
        compressed_only = True
        encrypted = False
        for info in infos:
            if _is_unsafe_name(info.filename):
                raise BookImportError(
                    ImportErrorCode.ZIP_PATH_TRAVERSAL,
                    f"EPUB 条目路径不安全：{info.filename}",
                    {"entry": info.filename},
                )
            encrypted = encrypted or _is_encrypted(info)
            if info.compress_type != zipfile.ZIP_STORED:
                compressed_only = False
            total += info.file_size

        if total > max_uncompressed:
            raise BookImportError(
                ImportErrorCode.ZIP_LIMIT_EXCEEDED,
                f"EPUB 声明解压总量 {total} 字节，超过上限 {max_uncompressed}。",
                {"total_uncompressed": total, "max_uncompressed": max_uncompressed},
            )
        if encrypted:
            raise BookImportError(
                ImportErrorCode.DRM_PROTECTED, "EPUB 包含加密条目，暂不支持。"
            )

        return ZipStats(
            entry_count=len(infos),
            total_uncompressed=total,
            compressed=not compressed_only,
            encrypted=encrypted,
        )


def extract_to(
    stream: BinaryIO | Path,
    target_dir: Path,
    max_entries: int,
    max_uncompressed: int,
) -> ZipStats:
    """安全解压到 `target_dir`（M3 使用），逐条目再次校验路径与总大小。

    解压时按实际读取字节计数，防止"声明小、实际大"的压缩炸弹。
    符号链接条目会先解压再检查 `lstat()`；命中即删除并拒绝。
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    stats = inspect_zip(stream, max_entries=max_entries, max_uncompressed=max_uncompressed)

    opened_here = isinstance(stream, Path)
    handle = open(stream, "rb") if opened_here else stream  # noqa: SIM115
    try:
        try:
            zf = zipfile.ZipFile(handle)
        except zipfile.BadZipFile as exc:
            raise BookImportError(
                ImportErrorCode.UNSUPPORTED_FORMAT, "文件不是有效的 ZIP/EPUB。"
            ) from exc

        written = 0
        with zf:
            for info in zf.infolist():
                out_path = target_dir / info.filename
                if out_path.is_dir():
                    continue
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(out_path, "wb") as dst:
                    while chunk := src.read(1024 * 1024):
                        written += len(chunk)
                        if written > max_uncompressed:
                            raise BookImportError(
                                ImportErrorCode.ZIP_LIMIT_EXCEEDED,
                                "解压过程中累计字节超过上限，已中止。",
                                {"max_uncompressed": max_uncompressed},
                            )
                        dst.write(chunk)
                if stat.S_ISLNK(out_path.lstat().st_mode):
                    out_path.unlink()
                    raise BookImportError(
                        ImportErrorCode.ZIP_PATH_TRAVERSAL,
                        "EPUB 包含符号链接条目，已拒绝。",
                    )
    finally:
        if opened_here:
            handle.close()
    return stats
