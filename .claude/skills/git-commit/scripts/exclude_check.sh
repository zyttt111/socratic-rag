#!/usr/bin/env bash
# git-commit 敏感文件门禁
#
# 用法（在仓库内任意目录运行）：
#   bash .claude/skills/git-commit/scripts/exclude_check.sh            # 已暂存 + 未暂存 + 未跟踪
#   bash .claude/skills/git-commit/scripts/exclude_check.sh --staged   # 仅已暂存（提交前必跑）
#
# 输出每行一个文件，制表符分隔：
#   SENSITIVE <path> <原因>    禁止提交（核心规则或 .claude/git-commit.exclude 命中）
#   WARN      <path> <原因>    普通文件中的疑似密钥字面量，需人工确认
#   SAFE      <path> [allowlist]
#
# 退出码：0 无 SENSITIVE；10 存在 SENSITIVE；2 非 git 仓库或参数错误。
# 只依赖 git、bash 3.2 可用的内建命令与 BSD 工具。

set -uo pipefail

MODE="all"
case "${1:-}" in
    --staged|-s) MODE="staged" ;;
    --all|-a|"") MODE="all" ;;
    --help|-h)
        sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
        exit 0
        ;;
    *)
        echo "Unknown option: $1" >&2
        exit 2
        ;;
esac

ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || {
    echo "不在 git 仓库内" >&2
    exit 2
}
cd "$ROOT" || exit 2

SENSITIVE=0
SAFE=0
WARN=0

# ---- 规则 ------------------------------------------------------------

# 无条件放行：模板文件与占位符，必须早于核心规则（否则 .env.example 会被 .env.* 误杀）。
is_template() {
    case "$1" in
        .env.example|*.example|*.sample|*.template|data/.gitkeep) return 0 ;;
    esac
    return 1
}

# 夹具放行：公共领域测试书。可被 .claude/git-commit.exclude 覆盖。
is_fixture_allowed() {
    case "$1" in
        tests/fixtures/*.epub|tests/fixtures/*.mobi|tests/fixtures/*.pdf) return 0 ;;
    esac
    return 1
}

# 内置敏感规则；打印命中的原因，未命中返回 1。
sensitive_reason() {
    case "$1" in
        .env|.env.*|*.env|*.pem|*.key|*.p12|*.pfx|*.jks|*.keystore|id_rsa*|id_ed25519*|*.npmrc|.netrc|.pypirc)
            echo "密钥/凭据文件"; return 0 ;;
        *.epub|*.mobi|*.azw|*.azw3|*.pdf|*.djvu|*.fb2|*.cbz|*.cbr|*.chm)
            echo "书籍资源"; return 0 ;;
        books/*|library/*|uploads/*|data/originals/*|data/converted/*|data/indexes/*|data/processed/*|data/slices/*|data/chunks/*)
            echo "书籍/切片导入产物"; return 0 ;;
        data/*|*.db|*.db-wal|*.db-shm|*.sqlite|*.sqlite3)
            echo "本地数据库/运行数据"; return 0 ;;
        *credentials*.json|*secret*.json|*secret*.yml|*secret*.yaml|*secret*.txt|service-account*.json|*.ovpn|*apikey*|*api_key*|*api-key*)
            echo "疑似凭据文件"; return 0 ;;
        *.log|logs/*|.DS_Store|*.swp)
            echo "日志/临时文件"; return 0 ;;
    esac
    return 1
}

# 额外排除规则：<pattern> 或 !<pattern>（以 ! 开头表示反向规则，如 !tests/fixtures/*.epub）
exclude_patterns() {
    local f=".claude/git-commit.exclude" line trimmed
    [ -f "$f" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        trimmed=$(printf '%s' "$line" | sed 's/#.*//; s/^[[:space:]]*//; s/[[:space:]]*$//')
        case "$trimmed" in "" ) continue ;; *) printf '%s\n' "$trimmed" ;; esac
    done <"$f"
}

# 依次比对额外规则，按最后一个命中决定；命中排除返回 0 并打印原因。
deny_reason() {
    local p=$1 pat hit=0
    while IFS= read -r pat; do
        case "$pat" in
            "!"*)
                case "$p" in "${pat#!}") hit=0 ;; *) ;; esac
                ;;
            *)
                case "$p" in "$pat") hit=1 ;; *) ;; esac
                ;;
        esac
    done < <(exclude_patterns)
    [ "$hit" -eq 1 ] || return 1
    echo "命中 .claude/git-commit.exclude"
    return 0
}

SECRET_RE='(sk-(ant-)?[A-Za-z0-9_-]{10,})|(wrk-[A-Za-z0-9]{6,})|(gh[pousr]_[A-Za-z0-9]{10,})|(xox[abp]-[A-Za-z0-9-]{10,})|(AIza[A-Za-z0-9_-]{20,})|(BEGIN [A-Z ]*PRIVATE KEY)'

# 扫描普通文本文件中的疑似密钥；二进制文件由 grep -I 跳过。
has_secret_literal() {
    local f=$1 size
    [ -f "$f" ] || return 1
    size=$(wc -c <"$f" 2>/dev/null) || return 1
    [ "$size" -le 1048576 ] || return 1
    LC_ALL=C grep -I -q -E "$SECRET_RE" "$f" 2>/dev/null
}

# ---- 分类 ------------------------------------------------------------

classify() {
    local p=$1 reason
    if is_template "$p"; then
        printf 'SAFE\t%s\tallowlist\n' "$p"
        SAFE=$((SAFE+1))
        return
    fi
    if reason=$(deny_reason "$p"); then
        printf 'SENSITIVE\t%s\t%s\n' "$p" "$reason"
        SENSITIVE=$((SENSITIVE+1))
        return
    fi
    if is_fixture_allowed "$p"; then
        printf 'SAFE\t%s\tallowlist\n' "$p"
        SAFE=$((SAFE+1))
        return
    fi
    if reason=$(sensitive_reason "$p"); then
        printf 'SENSITIVE\t%s\t%s\n' "$p" "$reason"
        SENSITIVE=$((SENSITIVE+1))
        return
    fi
    printf 'SAFE\t%s\n' "$p"
    SAFE=$((SAFE+1))
    if has_secret_literal "$p"; then
        printf 'WARN\t%s\t疑似密钥字面量\n' "$p"
        WARN=$((WARN+1))
    fi
}

echo "=== git-commit 敏感文件检查 (${MODE}) ==="

if [ "$MODE" = "staged" ]; then
    # --diff-filter=d 排除删除项：删除敏感文件本身是合法操作
    while IFS= read -r -d '' p; do
        classify "$p"
    done < <(git diff --cached --diff-filter=d --name-only -z)
elif git rev-parse --verify -q HEAD >/dev/null 2>&1; then
    # 已暂存 + 未暂存 + 未跟踪（统一按工作区路径检查）
    while IFS= read -r -d '' p; do
        classify "$p"
    done < <( { git diff --diff-filter=d --name-only -z HEAD; git ls-files -z --others --exclude-standard; } )
else
    # 尚无首次提交：索引 + 工作区 + 未跟踪
    while IFS= read -r -d '' p; do
        classify "$p"
    done < <( { git diff --cached --diff-filter=d --name-only -z; git diff --diff-filter=d --name-only -z; git ls-files -z --others --exclude-standard; } )
fi

echo
echo "summary: safe=$SAFE sensitive=$SENSITIVE warn=$WARN"

if [ "$SENSITIVE" -gt 0 ]; then
    echo "结果: 存在 SENSITIVE，禁止提交这些路径" >&2
    exit 10
fi
echo "结果: 未发现敏感文件"
exit 0
