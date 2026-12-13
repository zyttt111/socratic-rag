"""封面提取与派生存储（M4，DEVELOPMENT_SPEC 7.2 / 7.4.1）。

EPUB 样本在运行时由 `tests.epub_samples.EpubBuilder` 生成（仓库不跟踪书籍二进制），
两种封面声明方式各用一本样本覆盖；无封面书、源文件丢失等边界同样覆盖。
"""

import zipfile
from pathlib import Path

import pytest

from app.config import Settings
from app.importers.epub_importer import EpubImporter
from app.repository.models import Document
from app.services import covers
from tests.epub_samples import EpubBuilder


@pytest.fixture
def importer(tmp_path: Path) -> EpubImporter:
    return EpubImporter(Settings(app_data_dir=tmp_path))


@pytest.fixture
def samples(epub_builder: EpubBuilder) -> dict[str, Path]:
    return {
        "epub2": epub_builder.build(cover="epub2"),
        "epub3": epub_builder.build(cover="epub3"),
        "none": epub_builder.build(cover=None),
    }


def test_epub2_meta_cover_is_resolved(importer: EpubImporter, samples: dict[str, Path]) -> None:
    parsed = importer.parse(samples["epub2"])
    assert parsed.cover_href == "EPUB/images/cover.png"


def test_epub3_cover_image_property_is_resolved(importer: EpubImporter, samples: dict[str, Path]) -> None:
    parsed = importer.parse(samples["epub3"])
    assert parsed.cover_href == "EPUB/images/cover.png"


def test_cover_contents_are_valid_png(importer: EpubImporter, samples: dict[str, Path]) -> None:
    for kind in ("epub2", "epub3"):
        parsed = importer.parse(samples[kind])
        with zipfile.ZipFile(samples[kind]) as zf:
            assert zf.read(parsed.cover_href)[:8] == b"\x89PNG\r\n\x1a\n"


def test_book_without_cover_gets_none(importer: EpubImporter, samples: dict[str, Path]) -> None:
    """没有封面元数据的书：cover_href 为 None，前端回退占位卡。"""
    parsed = importer.parse(samples["none"])
    assert parsed.cover_href is None


def _zip_with_cover(target: Path, source: Path) -> bytes:
    """把样本的封面条目复制到一个新 ZIP，返回封面字节。"""
    with zipfile.ZipFile(source) as zin:
        cover_bytes = zin.read("EPUB/images/cover.png")
    with zipfile.ZipFile(target, "w") as zout:
        zout.writestr("EPUB/images/cover.png", cover_bytes)
    return cover_bytes


def test_store_cover_writes_content_addressed_file(
    tmp_data_dir: Path, samples: dict[str, Path]
) -> None:
    settings = Settings()
    source_path = "abc.epub"
    target = settings.originals_dir / source_path
    target.parent.mkdir(parents=True, exist_ok=True)
    cover_bytes = _zip_with_cover(target, samples["epub2"])

    document = Document(id="doc_x", file_hash="hash123", source_path=source_path)
    covers.store_cover(settings, document, "EPUB/images/cover.png", source_path)

    assert (settings.app_data_dir / "covers" / "hash123.png").read_bytes() == cover_bytes


def test_store_cover_is_idempotent_and_deletes_cleanly(
    tmp_data_dir: Path, samples: dict[str, Path]
) -> None:
    settings = Settings()
    source_path = "abc.epub"
    target = settings.originals_dir / source_path
    target.parent.mkdir(parents=True, exist_ok=True)
    _zip_with_cover(target, samples["epub3"])

    document = Document(id="doc_x", file_hash="hash123", source_path=source_path)
    covers.store_cover(settings, document, "EPUB/images/cover.png", source_path)
    covers.store_cover(settings, document, "EPUB/images/cover.png", source_path)  # 第二次不报错

    found = covers.cover_file(settings, document)
    assert found is not None
    assert found[1] == "image/png"

    covers.delete_cover(settings, document)
    assert covers.cover_file(settings, document) is None


def test_missing_source_file_only_skips_cover(tmp_data_dir: Path) -> None:
    """源文件丢失（例如被用户手动删除）时封面派生跳过，不抛异常。"""
    settings = Settings()
    document = Document(id="doc_x", file_hash="hash404", source_path="gone.epub")
    covers.store_cover(settings, document, "EPUB/images/cover.png", "gone.epub")
    assert covers.cover_file(settings, document) is None
