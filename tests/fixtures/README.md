# Gate A 测试用 EPUB Fixture

两本 Fixture 只包含公共领域原文，随仓库提交，供 M1/M2/M3 解析与坐标测试使用。
二进制由 `build_fixtures.py` 生成；脚本仅使用标准库与 EbookLib，不访问网络，
并固定 mtime，重复生成得到字节一致的输出。

| 文件 | 来源与许可 | 结构特征 |
|---|---|---|
| `plato_republic_jowett_excerpt.epub` | Plato, *The Republic*, Jowett 英译（1892，公共领域）；节选 Book I 与 Book VII 洞穴寓言 | 多级目录（Book VII 下两个子章节）；**目录顺序与 Spine 阅读顺序不同**；正文含脚注引用，`Notes` 章节内有链接对；**EPUB2 封面**（`<meta name="cover">` + `images/cover.png`） |
| `zhuangzi_inner_chapters_excerpt.epub` | 庄周，《庄子·内篇》原文（公共领域，仅取《逍遥游》《齐物论》节选） | 中文正文；**缺 NCX、仅有 Nav**；含一个空章节（`yangsheng.xhtml`）用于质量报告；**EPUB3 封面**（manifest `properties="cover-image"`） |

封面为纯色占位图（由 `_solid_png` 用标准库 zlib 生成），仅用于验证封面提取链路，
不含任何真实图像素材；像素内容不影响测试。两本书分别覆盖 EPUB2 与 EPUB3
两种封面声明方式。

字体、排版与标点保持原文；正文段落被有意拆分，以便 M2 验证 CJK 块边界、
HTML 实体和脚注链接。不要对 Fixture 文本做繁简转换或"修正"；解析器的保守规范化
规则要在这两本书上验证，而不是靠手工改文本让测试通过。
