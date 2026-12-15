#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
    check|run) ;;
    *) echo 'Usage: builder-cache.sh check|run' >&2; exit 2 ;;
esac

# Recent Docker forwards builder prune to Buildx and hides --keep-storage.
help=$(docker builder prune --help)
case "$help" in
    *--max-used-space*) flag=--max-used-space ;;
    *--keep-storage*) flag=--keep-storage ;;
    *) echo 'Docker 缺少带容量限制的缓存清理参数，已停止' >&2; exit 1 ;;
esac
echo "Docker builder cache: $flag 4GB"
if [[ $1 == run ]]; then
    exec docker builder prune -af "$flag" 4GB
fi
