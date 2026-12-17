#!/usr/bin/env bash
set -euo pipefail
files=(-f docker-compose.yml)
if [[ -f docker-compose.override.yml ]]; then files+=(-f docker-compose.override.yml); fi
files+=(-f deploy/watch-limits.yml)
case "${1:-run}" in
  check) exec docker compose "${files[@]}" config -q ;;
  run) exec docker compose "${files[@]}" run --no-deps --rm -T --name sms-work-watch app python -B app.py watch-work ;;
  *) exit 2 ;;
esac
