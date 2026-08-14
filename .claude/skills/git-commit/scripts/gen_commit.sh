#!/bin/bash
# git-commit skill 辅助脚本
# 获取 diff 内容并传递给 LLM 生成提交信息
#
# 用法:
#   bash gen_commit.sh              → 未暂存的 diff
#   bash gen_commit.sh --staged     → 已暂存的 diff
#   bash gen_commit.sh --staged --lang en  → 英文 + 已暂存

set -euo pipefail

STAGED=false
LANG="zh"

while [[ $# -gt 0 ]]; do
    case $1 in
        --staged|-s) STAGED=true ;;
        --lang) LANG="$2"; shift ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
    shift
done

# 获取 diff
if $STAGED; then
    DIFF=$(git diff --staged 2>/dev/null || echo "")
    MODE="staged"
else
    DIFF=$(git diff 2>/dev/null || echo "")
    MODE="unstaged"
fi

if [ -z "$DIFF" ]; then
    echo "没有可提交的变更 (${MODE} diff 为空)"
    exit 0
fi

# 统计改动
FILES=$(git diff --stat $($STAGED && echo "--staged" || echo "") 2>/dev/null | tail -1)
echo "=== Git Diff 统计 (${MODE}) ==="
echo "$FILES"
echo ""
echo "=== Diff 内容 ==="
echo "$DIFF"
