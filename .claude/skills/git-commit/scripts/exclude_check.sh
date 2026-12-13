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

# 书籍与切片资源：默认一律禁止。不设全局路径例外（tests/fixtures 也不例外），
# 仅允许 .claude/git-commit.exclude 逐个列出放行的公共领域夹具。
is_book_asset() {
    case "$1" in
        .env|.env.*|*.env|*.pem|*.key|*.p12|*.pfx|*.jks|*.keystore|id_rsa*|id_ed25519*|*.npmrc|.netrc|.pypirc)
            echo "密钥/凭据文件"; return 0 ;;
        *.epub|*.mobi|*.azw|*.azw3|*.pdf|*.djvu|*.fb2|*.cbz|*.cbr|*.chm)
            echo "书籍原文"; return 0 ;;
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

# 依次比对额外规则，按最后一个命中决定；返回 0 = 放行，1 = 排除，2 = 未命中。
# 放行规则（`!pattern`）必须能在内置书籍/凭据规则之前生效，否则公共领域夹具无法放行。
exclude_verdict() {
    local p=$1 pat verdict=2
    while IFS= read -r pat; do
        case "$pat" in
            "!"*)
                case "$p" in "${pat#!}") verdict=0 ;; *) ;; esac
                ;;
            *)
                case "$p" in "$pat") verdict=1 ;; *) ;; esac
                ;;
        esac
    done < <(exclude_patterns)
    return "$verdict"
}

# 兼容旧接口：仅在命中排除规则时返回 0。
deny_reason() {
    local p=$1
    exclude_verdict "$p"
    case $? in
        0) return 1 ;;
        1) echo "命中 .claude/git-commit.exclude"; return 0 ;;
        *) return 1 ;;
    esac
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
    exclude_verdict "$p"
    case $? in
        0)
            # 显式放行：逐文件列出的公共领域夹具或已知安全的配置文件
            printf 'SAFE\t%s\tallowlist\n' "$p"
            SAFE=$((SAFE+1))
            if has_secret_literal "$p"; then
                printf 'WARN\t%s\t疑似密钥字面量\n' "$p"
                WARN=$((WARN+1))
            fi
            return
            ;;
        1)
            printf 'SENSITIVE\t%s\t%s\n' "$p" "命中 .claude/git-commit.exclude"
            SENSITIVE=$((SENSITIVE+1))
            return
            ;;
    esac
    if reason=$(is_book_asset "$p"); then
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
