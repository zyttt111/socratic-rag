"""M16 MOBI 转换器与 DRM 探测单元测试（离线，不依赖真实 Calibre）。

用「伪造的 ebook-convert」脚本覆盖成功、失败、超时、取消、DRM 关键字与参数数组调用；
MOBI 字节在测试内构造，仓库不跟踪任何书籍二进制。
"""

import os
import stat
import sys
import time
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, Settings, get_settings
from app.domain.enums import ImportErrorCode
from app.importers.base import BookImportError
from app.importers.epub import sniff_format
from app.importers.mobi import (
    MobiConverter,
    calibre_available,
    configured_converter,
    detect_drm,
    read_converter_version,
)

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


# ---------------------------------------------------------------------------
# 构造最小 MOBI 字节
# ---------------------------------------------------------------------------


def build_mobi(
    *,
    compression: int = 1,
    encryption_type: int = 0,
    mobi_header: bool = True,
    mobi_header_len: int = 0xE8,
    drm_offset: int = 0xFFFFFFFF,
    drm_count: int = 0,
    drm_flags: int = 0,
    exth_encryption: bytes | None = None,
    record0_size: int = 4096,
) -> bytes:
    """构造可被 sniff_format / detect_drm 识别的 Palm Database 文件。"""
    header = bytearray(78)
    header[0:16] = b"test-book.mobi\x00\x00"
    header[60:68] = b"BOOKMOBI"
    header[76:78] = (1).to_bytes(2, "big")  # 1 条记录（记录 0）

    record0 = bytearray(record0_size)
    record0[0:2] = compression.to_bytes(2, "big")
    record0[4:8] = (1024).to_bytes(4, "big")
    record0[8:10] = (1).to_bytes(2, "big")
    record0[10:12] = (4096).to_bytes(2, "big")
    record0[12:14] = encryption_type.to_bytes(2, "big")
    if mobi_header:
        record0[16:20] = b"MOBI"
        record0[20:24] = mobi_header_len.to_bytes(4, "big")
        record0[16 + 0x70 : 16 + 0x74] = (0 if exth_encryption is None else 0x40).to_bytes(
            4, "big"
        )
        record0[16 + 0x98 : 16 + 0x9C] = drm_offset.to_bytes(4, "big")
        record0[16 + 0x9C : 16 + 0xA0] = drm_count.to_bytes(4, "big")
        record0[16 + 0xA4 : 16 + 0xA8] = drm_flags.to_bytes(4, "big")
        if exth_encryption is not None:
            pos = 16 + mobi_header_len
            record0[pos : pos + 4] = b"EXTH"
            record0[pos + 4 : pos + 8] = (12 + 8 + len(exth_encryption)).to_bytes(4, "big")
            record0[pos + 8 : pos + 12] = (1).to_bytes(4, "big")
            record0[pos + 12 : pos + 16] = (406).to_bytes(4, "big")
            record0[pos + 16 : pos + 20] = (8 + len(exth_encryption)).to_bytes(4, "big")
            record0[pos + 20 : pos + 20 + len(exth_encryption)] = exth_encryption

    # 记录表跟在 78 字节头之后；记录 0 的偏移是 78 + 8 + 2（2 字节对齐空隙）。
    record0_offset = 78 + 8 + 2
    entry = record0_offset.to_bytes(4, "big") + b"\x00" + b"\x00\x00\x00"
    return bytes(header) + entry + b"\x00\x00" + bytes(record0)


def write_mobi(path: Path, **kwargs) -> Path:  # noqa: ANN003
    path.write_bytes(build_mobi(**kwargs))
    return path


@pytest.fixture
def mobi_settings(tmp_path: Path) -> Settings:
    settings = Settings(app_data_dir=tmp_path)
    settings.ensure_dirs()
    return settings


# ---------------------------------------------------------------------------
# 格式嗅探与 DRM 探测
# ---------------------------------------------------------------------------


def test_sniff_format_detects_mobi_and_palmdoc(tmp_path: Path) -> None:
    """M16 修复：偏移 60..68 需要至少读到第 68 字节（旧实现只读 64 字节）。"""
    mobi = write_mobi(tmp_path / "book.mobi")
    assert sniff_format(mobi) == "mobi"

    palmdoc = tmp_path / "plain.prc"
    data = bytearray(mobi.read_bytes())
    data[60:68] = b"TEXtREAd"
    palmdoc.write_bytes(data)
    assert sniff_format(palmdoc) == "palmdoc"


def test_clean_mobi_is_not_drm(tmp_path: Path) -> None:
    assert detect_drm(write_mobi(tmp_path / "clean.mobi")) is False


def test_palmdoc_encryption_type_marks_drm(tmp_path: Path) -> None:
    assert detect_drm(write_mobi(tmp_path / "drm1.mobi", encryption_type=1)) is True


def test_mobi_drm_offset_marks_drm(tmp_path: Path) -> None:
    assert detect_drm(write_mobi(tmp_path / "drm2.mobi", drm_offset=0x100)) is True


def test_mobi_drm_count_or_flags_mark_drm(tmp_path: Path) -> None:
    assert detect_drm(write_mobi(tmp_path / "drm3.mobi", drm_count=1)) is True
    assert detect_drm(write_mobi(tmp_path / "drm4.mobi", drm_flags=1)) is True


def test_exth_encryption_record_marks_drm(tmp_path: Path) -> None:
    assert detect_drm(write_mobi(tmp_path / "drm5.mobi", exth_encryption=b"\x01\x00")) is True
    assert detect_drm(write_mobi(tmp_path / "clean2.mobi", exth_encryption=b"\x00\x00")) is False


def test_garbage_file_is_not_reported_as_drm(tmp_path: Path) -> None:
    junk = tmp_path / "junk.mobi"
    junk.write_bytes(b"not a mobi")
    assert detect_drm(junk) is False


# ---------------------------------------------------------------------------
# 伪造 ebook-convert
# ---------------------------------------------------------------------------

_FAKE_CONVERTER = """#!{python}
import os, shutil, sys, time
args = sys.argv[1:]
if args and args[0] == "--version":
    print("ebook-convert (calibre 8.5.0)")
    sys.exit(0)
if args and args[0] == "--echo-args":
    print("\\n".join(args))
    sys.exit(0)
source, output = args[0], args[1]
mode = os.environ.get("FAKE_CONVERT_MODE", "success")
if mode == "fail":
    print("Traceback: bad input", file=sys.stderr)
    sys.exit(1)
if mode == "drm":
    print("This file is encrypted and protected by DRM", file=sys.stderr)
    sys.exit(1)
if mode == "sleep":
    time.sleep(30)
    sys.exit(0)
if mode == "empty":
    open(output, "wb").close()
    sys.exit(0)
shutil.copyfile(os.environ["FAKE_CONVERT_EPUB"], output)
"""


def _make_converter(directory: Path, *, executable: bool = True) -> Path:
    script = directory / "ebook-convert"
    script.write_text(_FAKE_CONVERTER.format(python=sys.executable), encoding="utf-8")
    mode = 0o755 if executable else 0o644
    script.chmod(mode | stat.S_IRUSR | stat.S_IWUSR)
    return script


@pytest.fixture
def fake_converter(tmp_path: Path, mobi_settings: Settings, monkeypatch) -> Path:  # noqa: ANN001
    script = _make_converter(tmp_path)
    monkeypatch.setenv("FAKE_CONVERT_EPUB", str(ENGLISH))
    mobi_settings.calibre_converter_path = str(script)
    return script


def test_configured_converter_and_availability(
    tmp_path: Path, mobi_settings: Settings
) -> None:
    assert calibre_available(mobi_settings) is False
    assert configured_converter(mobi_settings) is None

    script = _make_converter(tmp_path, executable=True)
    mobi_settings.calibre_converter_path = str(script)
    assert calibre_available(mobi_settings) is True
    assert configured_converter(mobi_settings) == script

    mobi_settings.calibre_converter_path = str(tmp_path / "missing")
    assert calibre_available(mobi_settings) is False

    non_exec = _make_converter(tmp_path, executable=False)
    mobi_settings.calibre_converter_path = str(non_exec)
    assert calibre_available(mobi_settings) is False


def test_require_path_raises_converter_unavailable(mobi_settings: Settings) -> None:
    with pytest.raises(BookImportError) as exc:
        MobiConverter(mobi_settings).require_path()
    assert exc.value.code == ImportErrorCode.CONVERTER_UNAVAILABLE.value


def test_read_converter_version(fake_converter: Path) -> None:
    assert read_converter_version(fake_converter) == "ebook-convert (calibre 8.5.0)"


def test_read_converter_version_returns_none_on_garbage(tmp_path: Path) -> None:
    bad = tmp_path / "bad"
    bad.write_text("#!/bin/sh\nexit 3\n")
    bad.chmod(0o755)
    assert read_converter_version(bad) is None


def test_convert_success_produces_chain_and_epub(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path, monkeypatch
) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_CONVERT_MODE", "success")
    source = write_mobi(tmp_path / "book.mobi")
    result = MobiConverter(mobi_settings).convert(source, "abc123")

    assert result.epub_path == mobi_settings.converted_dir / "abc123.epub"
    assert result.epub_path.exists()
    assert sniff_format(result.epub_path) == "epub"
    chain = result.chain_payload()
    assert chain == {
        "converter": "calibre",
        "converter_version": "ebook-convert (calibre 8.5.0)",
        "chain": [{"from": "mobi", "to": "epub"}],
        "warnings": [],
    }
    # 失败/临时文件不留痕
    leftovers = [
        p for p in mobi_settings.converted_dir.iterdir() if p.name.startswith(".")
    ]
    assert leftovers == []


def test_convert_failure_maps_to_conversion_failed(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path, monkeypatch
) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_CONVERT_MODE", "fail")
    source = write_mobi(tmp_path / "book.mobi")
    with pytest.raises(BookImportError) as exc:
        MobiConverter(mobi_settings).convert(source, "abc123")
    assert exc.value.code == ImportErrorCode.CONVERSION_FAILED.value


def test_converter_drm_message_maps_to_drm_protected(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path, monkeypatch
) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_CONVERT_MODE", "drm")
    source = write_mobi(tmp_path / "book.mobi")
    with pytest.raises(BookImportError) as exc:
        MobiConverter(mobi_settings).convert(source, "abc123")
    assert exc.value.code == ImportErrorCode.DRM_PROTECTED.value


def test_convert_refuses_drm_input_before_calling_converter(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path
) -> None:
    source = write_mobi(tmp_path / "drm.mobi", encryption_type=2)
    with pytest.raises(BookImportError) as exc:
        MobiConverter(mobi_settings).convert(source, "abc123")
    assert exc.value.code == ImportErrorCode.DRM_PROTECTED.value


def test_convert_empty_output_is_conversion_failed(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path, monkeypatch
) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_CONVERT_MODE", "empty")
    source = write_mobi(tmp_path / "book.mobi")
    with pytest.raises(BookImportError) as exc:
        MobiConverter(mobi_settings).convert(source, "abc123")
    assert exc.value.code == ImportErrorCode.CONVERSION_FAILED.value


def test_convert_timeout_terminates_process(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path, monkeypatch
) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_CONVERT_MODE", "sleep")
    mobi_settings.conversion_timeout_seconds = 0.5
    source = write_mobi(tmp_path / "book.mobi")
    started = time.monotonic()
    with pytest.raises(BookImportError) as exc:
        MobiConverter(mobi_settings).convert(source, "abc123")
    elapsed = time.monotonic() - started
    assert exc.value.code == ImportErrorCode.CONVERSION_FAILED.value
    assert "timeout" in exc.value.details.get("reason", "")
    assert elapsed < 5.0


def test_convert_cancel_raises_cancelled(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path, monkeypatch
) -> None:  # noqa: ANN001
    from app.importers.mobi import ConversionCancelledError

    monkeypatch.setenv("FAKE_CONVERT_MODE", "sleep")
    source = write_mobi(tmp_path / "book.mobi")
    calls = {"n": 0}

    def is_cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] >= 3

    with pytest.raises(ConversionCancelledError):
        MobiConverter(mobi_settings).convert(source, "abc123", is_cancelled=is_cancelled)


def test_convert_uses_argument_array_not_shell(
    tmp_path: Path, mobi_settings: Settings, fake_converter: Path, monkeypatch
) -> None:  # noqa: ANN001
    """带空格、引号、分号的文件名不会被 shell 解释（参数数组调用）。"""
    monkeypatch.setenv("FAKE_CONVERT_MODE", "success")
    weird = tmp_path / "my 'book'; $(echo pwned).mobi"
    source = write_mobi(weird)
    result = MobiConverter(mobi_settings).convert(source, "abc123")
    assert result.epub_path.exists()
    assert not (tmp_path / "pwned").exists()


def test_default_timeout_setting_is_120() -> None:
    get_settings.cache_clear()
    assert Settings().conversion_timeout_seconds == 120
    assert os.path.exists(PROJECT_ROOT / "app" / "importers" / "mobi.py")
