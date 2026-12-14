"""运行时构造的测试 EPUB（不含任何书籍二进制）。

仓库不跟踪 EPUB/MOBI 等书籍资源（含 `tests/fixtures/` 下的夹具），
需要真实 EPUB 的测试在临时目录用本模块生成：结构最小的 OPF + nav + 正文 +
按需封面声明（EPUB2 `<meta name=cover>` 或 EPUB3 `properties=cover-image`）。

封面为纯色 PNG，由标准库 zlib 生成，不含真实图像素材。
"""

import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

MIMETYPE = b"application/epub+zip"

_XHTML = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>{title}</title></head>
<body><h1>{title}</h1><p>{text}</p></body>
</html>"""

_OPF = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:identifier id="id">{identifier}</dc:identifier>
    <dc:title>{title}</dc:title>
    <dc:language>{language}</dc:language>
    <dc:creator>{author}</dc:creator>
{extra_meta}  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
{cover_item}  </manifest>
  <spine>
    <itemref idref="nav"/>
    <itemref idref="ch1"/>
  </spine>
</package>"""

_NAV = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>目录</title></head>
<body><nav epub:type="toc"><ol><li><a href="text/ch1.xhtml">{title}</a></li></ol></nav></body>
</html>"""


def solid_png(width: int = 240, height: int = 320, rgb: tuple[int, int, int] = (200, 180, 150)) -> bytes:
    """生成纯色 PNG（标准库实现，无 Pillow 依赖）。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    raw = (b"\x00" + bytes(rgb) * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


@dataclass
class EpubBuilder:
    """在 `root` 下按需生成 EPUB；返回值是可直接读的 Path。"""

    root: Path
    _count: int = field(default=0, init=False)

    def build(
        self,
        *,
        title: str = "Test Book",
        author: str = "Plato",
        language: str = "en",
        identifier: str = "test-book",
        text: str = "The unexamined life is not worth living.",
        cover: str | None = None,          # None / "epub2" / "epub3"
        cover_bytes: bytes | None = None,
    ) -> Path:
        self._count += 1
        path = self.root / f"synthetic-{self._count}.epub"

        if cover == "epub2":
            extra_meta = '    <meta name="cover" content="cover-image"></meta>\n'
            cover_item = '    <item id="cover-image" href="images/cover.png" media-type="image/png"/>\n'
        elif cover == "epub3":
            extra_meta = ""
            cover_item = (
                '    <item id="cover-image" href="images/cover.png" '
                'media-type="image/png" properties="cover-image"/>\n'
            )
        elif cover in (None, "none"):
            extra_meta = ""
            cover_item = ""
        else:
            raise ValueError(f"unknown cover kind: {cover}")

        body = _XHTML.format(title=title, text=text)
        opf = _OPF.format(
            identifier=identifier,
            title=title,
            language=language,
            author=author,
            extra_meta=extra_meta,
            cover_item=cover_item,
        )
        nav = _NAV.format(title=title)

        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr(zipfile.ZipInfo("mimetype"), MIMETYPE, compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", _container())
            zf.writestr("EPUB/content.opf", opf)
            zf.writestr("EPUB/nav.xhtml", nav)
            zf.writestr("EPUB/text/ch1.xhtml", body)
            if cover in ("epub2", "epub3"):
                zf.writestr("EPUB/images/cover.png", cover_bytes or solid_png())
        return path


def _container() -> str:
    return """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="EPUB/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""
