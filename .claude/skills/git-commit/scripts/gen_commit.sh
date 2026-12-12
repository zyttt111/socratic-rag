#!/bin/bash
# git-commit skill 辅助脚本：列出候选文件与 diff 统计（不输出 diff 正文）
#
# 用法:
#   bash gen_commit.sh              → 未暂存的改动
#   bash gen_commit.sh --staged     → 已暂存的改动
#
# 敏感文件过滤请用同目录的 exclude_check.sh。
# 提交信息由 SKILL.md 工作流生成；默认中文，--lang en 由 SKILL.md 处理。

set -euo pipefail

STAGED=false

while [[ $# -gt 0 ]]; do
    case $1 in
        --staged|-s) STAGED=true ;;
        --lang)
            echo "提示: --lang 由 SKILL.md 处理，脚本只输出候选文件" >&2
            shift
            ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
    shift
done

MODE="unstaged"
[ "$STAGED" = true ] && MODE="staged"

echo "=== git-commit 候选文件 (${MODE}) ==="
echo

if $STAGED; then
    git diff --cached --name-status
    echo
    git diff --cached --stat
else
    git diff --name-status
    echo
    git diff --stat
fi
