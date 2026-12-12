---
name: git-commit
description: 分析当前 git 变更，先排除书籍、切片、密钥、数据库与个人数据等敏感文件，再生成 Conventional Commits 提交信息并提交。用户要求提交代码、写 commit message、暂存或使用 /git-commit 时使用。
---

# git-commit

受控提交技能：先做敏感文件门禁，再按 Conventional Commits 生成提交信息。默认中文，`$ARGUMENTS` 含 `--lang en` 时输出英文。

## 触发条件

用户明确要求"提交 / commit / 写提交信息 / 暂存"时执行。未被要求时不要主动 commit 或 push（项目 CLAUDE.md 第 7 条）。

## 硬性规则

1. 只 stage 明确路径，禁止 `git add -A`、`git add .`、`git commit -a`、`git commit .`。
2. 敏感文件一律不入库：书籍与切片资源、`.env` 与密钥、API key、数据库、日志、个人数据。提交前必须运行第 2 步的检查脚本。
3. 不 amend、不 rebase、不 force push；push 需要用户当次明确要求。
4. 提交信息按下方规范生成；不加 emoji，subject 不加句号。
5. 不为"顺手修复"而改动无关文件；发现无关改动时建议拆分并等待确认。
6. 检查失败或 pre-commit hook 失败时如实报告，不绕过、不静默重试。

## 工作流

### 1. 盘点改动

```bash
git status --porcelain=v1
git diff --stat
git diff --cached --stat
```

### 2. 敏感文件门禁（必做）

```bash
bash .claude/skills/git-commit/scripts/exclude_check.sh --staged   # 检查已暂存内容
bash .claude/skills/git-commit/scripts/exclude_check.sh            # 检查已暂存 + 未暂存 + 未跟踪
```

输出分类如下（退出码 0 = 干净，10 = 存在 SENSITIVE）：

| 标记 | 含义 | 处理方式 |
|---|---|---|
| `SENSITIVE` | 命中书籍、切片、凭据、数据库或个人数据规则 | **禁止提交**。已暂存的用 `git restore --staged -- <path>` 撤出；未跟踪的不要 add |
| `WARN` | 普通文件里出现疑似密钥字面量（如 `sk-ant-`、`BEGIN ... PRIVATE KEY`、带值的 `API_KEY=`） | 打开文件确认；真实凭据必须从变更中移除并告知用户 |
| `SAFE` | 其余文件，可作为候选；带 `allowlist` 的是模板文件。注意：书籍原文即使出现在 `tests/fixtures/` 也不算 allowlist | 按用户意图与拆分判断选择 |

规则细节：

- **书籍原文（EPUB/MOBI/AZW/AZW3/PDF/DJVU/FB2/CBZ/CHM 等）默认全部禁止**，无论路径在哪，
  包括新增或重新生成的 `tests/fixtures/` 夹具；确需放行时经用户确认后，在
  `.claude/git-commit.exclude` 里用 `!<path>` 逐文件列出，不要按目录或扩展名放行。
- `.env` 一律禁止；`.env.example`、`*.example`、`*.sample`、`*.template` 允许，但其中只能有空值占位，不得含真实密钥。
- `data/`、`data/originals/`、`data/converted/`、`data/indexes/`、`data/processed/`、`data/slices/`、`data/chunks/`、数据库文件与日志均为本地运行产物，不提交。
- 项目特定规则写在 `.claude/git-commit.exclude`：每行一个 glob，`!` 前缀为反向规则（按最后一个命中生效），可用来覆盖书籍默认禁止。
- 用户点名要提交一个 SENSITIVE 文件时，拒绝并说明原因；可建议把它加入 `.gitignore` 或 `.claude/git-commit.exclude`。

### 3. 读取 diff

- 逐文件读取：已暂存用 `git diff --cached -- <path>`，未暂存用 `git diff -- <path>`。
- 二进制文件（EPUB、图片、数据库）只读 `--stat`，不要把二进制内容带入上下文。
- 以改动的目的（WHY）为主，不要罗列文件清单。

### 4. 判断拆分

若候选文件包含互不相关的主题（例如 importer 与 CI 配置、功能与格式化），先给出拆分建议和每个 commit 的文件分组，等用户确认；步骤简单、主题一致时直接继续。

### 5. 精确暂存

```bash
git add -- <path> [<path> ...]
git diff --cached --stat
```

再次确认暂存列表不含 SENSITIVE / GITIGNORED 文件。

### 6. 提交信息规范

格式：

```text
<type>(<scope>): <subject>

[optional body]

[optional footer]
```

- type：`feat` / `fix` / `docs` / `style` / `refactor` / `perf` / `test` / `chore` / `revert`
- scope：从路径推断，项目常用 `importer`、`retrieval`、`agent`、`api`、`domain`、`repository`、`harness`、`services`、`frontend`、`migrations`、`scripts`、`docs`、`ci`、`deps`
- subject：中文祈使语气（"添加"而非"添加了"），不超过 50 字符，不以句号结尾；破坏性变更在 type/scope 后加 `!`
- body：说明动机与取舍，每行不超过 72 字符；单个简单改动可省略
- footer：破坏性变更写 `BREAKING CHANGE: <说明>`；若仓库最近提交带 `Co-Authored-By` trailer，沿用同样格式（模型名以当前会话为准，不确定时省略）

示例：

```text
feat(importer): 添加 EPUB 结构解析与质量报告

按 DEVELOPMENT_SPEC 第 5.5 节解析 TOC、Spine 与正文块，
目录顺序与阅读顺序不一致时以 Spine 为准，并输出缺 NCX 的质量告警。

Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
```

提交：

```bash
git commit -F - <<'EOF'
type(scope): subject

body
EOF
```

### 7. 结果回报

向用户报告：

- commit hash 与完整的 subject；
- 实际提交的文件列表；
- 被排除的敏感文件（没有则写"无"）；
- push 状态：默认"未 push"，仅当用户当次明确要求才执行 `git push`。

## 失败处理

- 门禁脚本退出码 10：停止提交，先处理 SENSITIVE 文件。
- pre-commit hook 失败：报告 hook 输出；修复范围限于本次变更，且需符合用户意图；不得用 `--no-verify` 绕过。
- 无改动可提交：直接说明"没有可提交的变更"，不要创建空提交。
