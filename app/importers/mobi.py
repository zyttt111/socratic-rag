"""MOBI 转换器（DEVELOPMENT_SPEC 7.5，M16）。

职责边界：本模块只负责安全调用 Calibre `ebook-convert` 并返回转换后的 EPUB 路径；
真正的书籍结构解析只能由 `EpubImporter` 负责，不复制第二套正文解析逻辑。

安全边界（spec 7.5、16.3）：
- 子进程使用参数数组调用，禁止 shell 拼接用户文件名；
- 转换超时与取消都终止整个进程组（Calibre 会派生子进程，单杀父进程会留孤儿）；
- DRM 文件只读文件头做确定性探测，明确拒绝、不尝试解密或绕过；
- 输出写到临时名，成功后原子替换为 `converted/<file_hash>.epub`，失败不留半成品。
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.config import Settings
from app.domain.enums import ImportErrorCode
from app.importers.base import BookImportError
from app.importers.epub import sniff_format

# 源格式的落盘扩展名：不信任上传文件名，MOBI/PalmDOC 统一保存为 .mobi，
# Calibre 靠扩展名识别输入格式。
SOURCE_EXT = ".mobi"
MOBI_FORMATS = frozenset({"mobi", "palmdoc"})

# 派生的转换链形状（spec 7.5 / 附录 A.18 D104）。PalmDOC 同走 mobi 读取器。
CONVERSION_CHAIN = [{"from": "mobi", "to": "epub"}]

# 轮询子进程的间隔；取消/超时按此粒度响应。
_POLL_SECONDS = 0.1
_KILL_GRACE_SECONDS = 2.0
_VERSION_TIMEOUT_SECONDS = 10.0

# 转换器 stderr 命中这些关键词时按 DRM 拒绝，而不是普通转换失败。
_DRM_HINTS = re.compile(r"(?i)(\bdrm\b|encrypted|encryption|locked by|protected by)")

# EXTH 记录类型：Encryption（kindle:encryption）。存在且非全零即视为 DRM 信号。
_EXTH_ENCRYPTION = 406


class ConversionCancelledError(Exception):
    """转换被用户取消；ImportService 据此把 Job 置为 cancelled。"""


@dataclass(frozen=True)
class ConversionResult:
    epub_path: Path
    converter: str
    converter_version: str | None
    warnings: list[str] = field(default_factory=list)

    def chain_payload(self) -> dict:
        return {
            "converter": self.converter,
            "converter_version": self.converter_version,
            "chain": [dict(item) for item in CONVERSION_CHAIN],
            "warnings": list(self.warnings),
        }


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def configured_converter(settings: Settings) -> Path | None:
    raw = (settings.calibre_converter_path or "").strip()
    return Path(raw).expanduser() if raw else None


def calibre_available(settings: Settings) -> bool:
    """`capabilities.mobi` 的真实口径：路径存在且可执行。"""
    path = configured_converter(settings)
    return path is not None and _is_executable(path)


def read_converter_version(path: Path) -> str | None:
    """`ebook-convert --version`；失败返回 None（调用方记 warning，不阻断转换）。"""
    try:
        completed = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=_VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    for line in (completed.stdout or "").splitlines():
        text = line.strip()
        if text:
            return text[:128]
    return None


def _be16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 2], "big")


def _be32(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "big")


def _exth_encryption_flag(record0: bytes, mobi_header_len: int) -> bool:
    """EXTH flags 置位时扫描 EXTH 记录，命中加密记录即返回 True。"""
    if mobi_header_len < 0x74 or len(record0) < 16 + 0x74:
        return False
    exth_flags = _be32(record0, 16 + 0x70)
    if not (exth_flags & 0x40):
        return False
    pos = 16 + mobi_header_len
    if record0[pos : pos + 4] != b"EXTH":
        return False
    if len(record0) < pos + 12:
        return False
    count = _be32(record0, pos + 8)
    cursor = pos + 12
    for _ in range(min(count, 1024)):
        if len(record0) < cursor + 8:
            break
        rec_type = _be32(record0, cursor)
        rec_len = _be32(record0, cursor + 4)
        if rec_len < 8 or len(record0) < cursor + rec_len:
            break
        payload = record0[cursor + 8 : cursor + rec_len]
        if rec_type == _EXTH_ENCRYPTION and any(payload):
            return True
        cursor += rec_len
    return False


def detect_drm(path: Path) -> bool:
    """读取 Palm Database 记录 0 的头部，判断 MOBI/PalmDOC 是否带 DRM。

    确定性信号（任一命中即视为 DRM）：
    - PalmDOC 头 `encryption_type`（记录 0 偏移 12）非 0；
    - MOBI 头存在且 `drm_offset`（MOBI 头 0x98）不是 0xFFFFFFFF，或 `drm_count` /
      `drm_flags` 非 0；
    - EXTH 加密记录（type 406）存在且非全零。

    只读文件头，不尝试解密；文件过短或不是 Palm Database 时返回 False，
    由后续转换/解析阶段给出对应错误。
    """
    try:
        with open(path, "rb") as fh:
            pdb = fh.read(78)
            if len(pdb) < 78:
                return False
            record_count = _be16(pdb, 76)
            if record_count < 1:
                return False
            entry = fh.read(8)
            if len(entry) < 8:
                return False
            record0_offset = _be32(entry, 0)
            fh.seek(record0_offset)
            # PalmDOC(16) + 常见 MOBI 头(0xE8)：一次读够 drm 字段与 EXTH 起点。
            record0 = fh.read(16 + 0xE8 + 4096)
    except OSError:
        return False

    if len(record0) < 16:
        return False
    if _be16(record0, 12) != 0:  # PalmDOC encryption_type
        return True

    if len(record0) >= 24 and record0[16:20] == b"MOBI":
        header_len = _be32(record0, 20)
        # 无 DRM 时 drm_offset 为 0xFFFFFFFF、count/flags 为 0；
        # DRM 字段位于 MOBI 头 0x98–0xA8，要求声明长度覆盖它们。
        if header_len >= 0xA8 and len(record0) >= 16 + 0xA8:
            drm_offset = _be32(record0, 16 + 0x98)
            drm_count = _be32(record0, 16 + 0x9C)
            drm_flags = _be32(record0, 16 + 0xA4)
            if drm_offset != 0xFFFFFFFF or drm_count != 0 or drm_flags != 0:
                return True
        if _exth_encryption_flag(record0, header_len):
            return True
    return False


def assert_not_drm(path: Path) -> None:
    if detect_drm(path):
        raise BookImportError(
            ImportErrorCode.DRM_PROTECTED,
            "该 MOBI 文件带 DRM 保护，已拒绝导入；不支持也不尝试破解 DRM。",
        )


def _terminate_process_group(proc: subprocess.Popen) -> None:
    """先 SIGTERM 进程组，宽限后 SIGKILL；Windows 用 taskkill /T 兜底。"""
    if proc.poll() is not None:
        return
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
    else:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=_KILL_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_KILL_GRACE_SECONDS)


def _read_tail(path: Path, limit: int = 4000) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return data[-limit:].decode("utf-8", errors="replace").strip()


class MobiConverter:
    """安全调用 Calibre 的 `ebook-convert` 把 MOBI 转成 EPUB。

    `is_cancelled` 在转换期间被轮询；返回 True 时终止进程组并抛
    `ConversionCancelled`。
    """

    def __init__(self, settings: Settings):
        self._settings = settings

    def require_path(self) -> Path:
        path = configured_converter(self._settings)
        if path is None or not _is_executable(path):
            raise BookImportError(
                ImportErrorCode.CONVERTER_UNAVAILABLE,
                "MOBI 导入需要 Calibre：请安装 Calibre 并在配置中设置 "
                "CALIBRE_CONVERTER_PATH 为 ebook-convert 的路径。",
                {"configured": bool(path)},
            )
        return path

    def convert(
        self,
        source: Path,
        file_hash: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ConversionResult:
        assert_not_drm(source)
        converter = self.require_path()

        warnings: list[str] = []
        version = read_converter_version(converter)
        if version is None:
            warnings.append("未能读取转换器版本（--version 失败）。")

        out_dir = self._settings.converted_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        final_path = out_dir / f"{file_hash}.epub"
        # 临时名保留 .epub 后缀：Calibre 按输出扩展名推断目标格式。
        stamp = time.time_ns()
        temp_out = out_dir / f".{file_hash}.{stamp}.tmp.epub"
        err_path = out_dir / f".{file_hash}.{stamp}.stderr"
        cmd = [str(converter), str(source), str(temp_out)]
        timeout = float(self._settings.conversion_timeout_seconds)

        proc: subprocess.Popen | None = None
        try:
            with open(err_path, "wb") as err_file:
                popen_kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": err_file}
                if os.name == "posix":
                    popen_kwargs["start_new_session"] = True
                else:
                    popen_kwargs["creationflags"] = getattr(
                        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                    )
                try:
                    # 参数数组、无 shell：用户文件名不会被 shell 解释（spec 7.5）。
                    proc = subprocess.Popen(cmd, **popen_kwargs)  # noqa: S603
                except OSError as exc:
                    raise BookImportError(
                        ImportErrorCode.CONVERTER_UNAVAILABLE,
                        "无法启动 Calibre 转换器，请检查 CALIBRE_CONVERTER_PATH 是否可执行。",
                        {"reason": type(exc).__name__},
                    ) from exc

                deadline = time.monotonic() + timeout
                while proc.poll() is None:
                    if is_cancelled is not None and is_cancelled():
                        _terminate_process_group(proc)
                        raise ConversionCancelledError()
                    if time.monotonic() >= deadline:
                        _terminate_process_group(proc)
                        raise BookImportError(
                            ImportErrorCode.CONVERSION_FAILED,
                            f"MOBI 转换超时（超过 {timeout:g} 秒），已终止转换器进程。",
                            {"reason": "timeout", "timeout_seconds": timeout},
                        )
                    time.sleep(_POLL_SECONDS)

            stderr_text = _read_tail(err_path)
            if proc.returncode != 0:
                if _DRM_HINTS.search(stderr_text):
                    raise BookImportError(
                        ImportErrorCode.DRM_PROTECTED,
                        "该 MOBI 文件受 DRM 保护，转换器无法转换；不支持也不尝试破解 DRM。",
                        {"returncode": proc.returncode},
                    )
                raise BookImportError(
                    ImportErrorCode.CONVERSION_FAILED,
                    f"Calibre 转换失败（退出码 {proc.returncode}）。请确认文件是未损坏的 MOBI。",
                    {"returncode": proc.returncode, "stderr_tail": stderr_text[-500:]},
                )
            if not temp_out.exists() or temp_out.stat().st_size == 0:
                raise BookImportError(
                    ImportErrorCode.CONVERSION_FAILED,
                    "Calibre 未生成有效的 EPUB 输出。",
                    {"reason": "missing_output"},
                )
            if sniff_format(temp_out) != "epub":
                raise BookImportError(
                    ImportErrorCode.CONVERSION_FAILED,
                    "Calibre 输出不是有效的 EPUB 文件。",
                    {"reason": "invalid_output"},
                )
            os.replace(temp_out, final_path)
        finally:
            temp_out.unlink(missing_ok=True)
            err_path.unlink(missing_ok=True)

        return ConversionResult(
            epub_path=final_path,
            converter="calibre",
            converter_version=version,
            warnings=warnings,
        )


def cleanup_converted(settings: Settings, file_hash: str) -> None:
    """删除派生转换产物（文档删除时调用）；不存在视为成功。"""
    path = settings.converted_dir / f"{file_hash}.epub"
    path.unlink(missing_ok=True)
