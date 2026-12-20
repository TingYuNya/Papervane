#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
export PYTHONUTF8=1
# Finder may start us without the search paths of an interactive login.
# Read macOS path lists as data. Do not execute shell profiles.
for path_list in /etc/paths /etc/paths.d/*; do
    [[ -f "$path_list" && -r "$path_list" ]] || continue
    while IFS= read -r directory || [[ -n "$directory" ]]; do
        if [[ "$directory" == /* && "$directory" != *:* && -d "$directory" ]]; then
            export PATH="$PATH:$directory"
        fi
    done < "$path_list"
done
if ! command -v node >/dev/null 2>&1; then
    for node_bin in "$HOME"/.nvm/versions/node/v*/bin; do
        if [[ -x "$node_bin/node" ]]; then
            export PATH="$node_bin:$PATH"
        fi
    done
fi
for runtime in python3.12 python3.13 python3.14 python3; do
    if command -v "$runtime" >/dev/null 2>&1; then
        exec "$runtime" -X utf8 scripts/start_demo.py "$@"
    fi
done
echo '请先安装 Python 3.12，再双击此文件。'
exit 1
