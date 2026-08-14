# Skills 目录

本目录存放 Claude Code 的自定义技能（Skills）。每个技能是一个独立的子目录，包含与该技能相关的配置、提示词或脚本。

## 目录结构

```
.claude/skills/
├── README.md              ← 本文件
├── git-commit/            ← Git 提交信息生成
│   ├── skill.yaml         ← skill 元数据与 prompt
│   └── scripts/
│       └── gen_commit.sh  ← 辅助脚本
└── (future-skill)/        ← 未来新增的技能
    └── skill.yaml
```

## 如何新增技能

1. 在 `.claude/skills/` 下创建一个新目录（使用 kebab-case 命名，如 `code-review`、`pdf-extract`）
2. 在目录中创建 `skill.yaml`，包含以下必填字段：

```yaml
name: <skill-name>          # 技能标识（kebab-case）
description: <简述用途>      # 一行描述
version: "1.0"
prompts:
  zh:
    system: |
      ...
    user: |
      ...
```

3. 如需辅助脚本，放在 `scripts/` 子目录中
4. 更新本 README 的"技能列表"表格

## 技能列表

| 技能 | 目录 | 用途 |
|---|---|---|
| `git-commit` | `git-commit/` | 分析 git diff 自动生成 Conventional Commits 规范的提交信息 |

## 约定

- 技能名称使用 kebab-case（如 `git-commit`、`rag-eval`）
- Prompt 模板支持双语（`zh` / `en`），`zh` 为必填项
- 技能目录下允许的额外文件：`scripts/`、`templates/`、`tests/`
- 不应在 skill.yaml 中硬编码 API key 或敏感信息
