# Gate A 测试用 EPUB Fixture

前两本 Fixture 只包含公共领域原文，随仓库提交，供 M1/M2/M3 解析与坐标测试使用；
第三本为 N1.5 评测用的用户提供 EPUB（**受版权保护，不入库**，需本地自备，见下文）。
二进制由 `build_fixtures.py` 生成；脚本仅使用标准库与 EbookLib，不访问网络，
并固定 mtime，重复生成得到字节一致的输出。

| 文件 | 来源与许可 | 结构特征 |
|---|---|---|
| `plato_republic_jowett_excerpt.epub` | Plato, *The Republic*, Jowett 英译（1892，公共领域）；节选 Book I 与 Book VII 洞穴寓言 | 多级目录（Book VII 下两个子章节）；**目录顺序与 Spine 阅读顺序不同**；正文含脚注引用，`Notes` 章节内有链接对；**EPUB2 封面**（`<meta name="cover">` + `images/cover.png`） |
| `zhuangzi_inner_chapters_excerpt.epub` | 庄周，《庄子·内篇》原文（公共领域，仅取《逍遥游》《齐物论》节选） | 中文正文；**缺 NCX、仅有 Nav**；含一个空章节（`yangsheng.xhtml`）用于质量报告；**EPUB3 封面**（manifest `properties="cover-image"`） |
| `kant_prolegomena_excerpt.epub`（**本地自备，不入库**） | 康德《任何一种能够作为科学出现的未来形而上学导论》（商务印书馆 2011，韦卓民 译；受版权保护，不提交 Git；原样复制、不重打包，**不经过 `build_fixtures.py` 生成**，字节不可由脚本复现） | 中文正文 1391 Block / 12 Section（导言、前言、总问题、先验的主要问题、总问题的解决、附录、译后记、术语对照、主题索引）；作者 `【德】康德` → `author_key=德康德`；无脚注块；带 `META-INF/encryption.xml` 字体混淆条目（仅字体，正文可读） |

封面为纯色占位图（由 `_solid_png` 用标准库 zlib 生成），仅用于验证封面提取链路，
不含任何真实图像素材；像素内容不影响测试。前两本书分别覆盖 EPUB2 与 EPUB3
两种封面声明方式。

字体、排版与标点保持原文；正文段落被有意拆分，以便 M2 验证 CJK 块边界、
HTML 实体和脚注链接。不要对 Fixture 文本做繁简转换或"修正"；解析器的保守规范化
规则要在这两本书上验证，而不是靠手工改文本让测试通过。

## 第三本（N1.5 评测）

`kant_prolegomena_excerpt.epub` 来自用户提供的 `docs/books/` 目录（商务印书馆 2011 韦卓民译本），
为 N1.5「3 本以上书、≥50 题」补足第三本西方哲学原著；只读解析、不改字节。

**该文件受版权保护，已在 `.gitignore` 中排除、不进入 Git**。本地自备方法：把 EPUB 放到
`tests/fixtures/kant_prolegomena_excerpt.epub`（文件名固定）。缺失时：
- `evals/cases/*.yaml` 中 16 条康德 Case 仍会被 `load_cases()` 解析（schema 校验不依赖文件）；
- `validate_case_set` / `run_eval` 自动跳过依赖该书的 Case（`runtime.skipped_cases_unavailable_fixtures` 记录）；
- 相关单测（`test_kant_fixture_*`、`test_golden_set_validates_against_all_three_fixtures`、`test_verify_case_with_precomputed_span_resolution_matches`）自动 skip。

其 `author_key` 由 OPF `dc:creator=【德】康德` 规范化为 `德康德`，黄金 Case 与 compare 的 `author_keys` 以此为准。
