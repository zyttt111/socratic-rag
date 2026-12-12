# Skills 目录

本目录存放 Claude Code 的自定义技能（Skills）。每个技能是一个独立的子目录，包含与该技能相关的配置、提示词或脚本。

## 目录结构

```
.claude/
└── skills/
    ├── README.md              ← 本文件
    └── git-commit/            ← Git 提交信息生成 + 敏感文件门禁
        ├── SKILL.md           ← 技能入口（YAML frontmatter + 工作流）
        └── scripts/
            ├── exclude_check.sh
            └── gen_commit.sh
```

## 如何新增技能

Claude Code 只识别带 YAML frontmatter 的 `SKILL.md`，`skill.yaml` 不会被加载。新增技能：

1. 在 `.claude/skills/` 下创建 kebab-case 目录，如 `code-review`、`rag-eval`
2. 在该目录创建 `SKILL.md`，frontmatter 必填 `name` 与 `description`：

```markdown
---
name: code-review
description: <一句话说明用途，并写明何时应使用>
---

<工作流说明>
```

3. 如需辅助脚本，放在 `scripts/` 子目录中
4. 更新本 README 的"技能列表"表格

## 技能列表

| 技能 | 目录 | 用途 |
|---|---|---|
| `git-commit` | `git-commit/` | 分析 git 变更，先排除书籍、切片、密钥、数据库与个人数据，再生成 Conventional Commits 提交信息并提交 |

## 约定

- `SKILL.md` 的 `name` 必须与目录名一致；`description` 决定自动触发，写清"做什么 + 何时用"
- 技能可在 frontmatter 后使用 `$ARGUMENTS` 接收 `/skill-name` 的参数
- 技能目录下允许的额外文件：`scripts/`、`templates/`、`tests/`、`references/`
- 项目级额外排除规则放 `.claude/git-commit.exclude`，不要写进 SKILL.md
- 不应在 SKILL.md 或脚本中硬编码 API key 或敏感信息
