#!/usr/bin/env bash
# 打出 Linux 安装包，放在 package/dist。需要 Node.js、Rust 和 cargo-zigbuild（pip install ziglang cargo-zigbuild）。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${CARGO_TARGET_DIR:-$HERE/../server/target}"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
OUT="$STAGE/papervane"
mkdir -p "$OUT/bin" "$HERE/dist"

(cd "$HERE/../web" && npm ci --no-audit --no-fund && npm run build)

# 编译时抹去本机路径，成品里不留用户名。
REPO="$(cd "$HERE/.." && pwd)"
CRATES="${CARGO_HOME:-$HOME/.cargo}"
export CARGO_ENCODED_RUSTFLAGS="--remap-path-prefix=$REPO=/src"$'\x1f'"--remap-path-prefix=$CRATES=/cargo"
export CFLAGS="-ffile-prefix-map=$REPO=/src -ffile-prefix-map=$CRATES=/cargo"
(cd "$REPO/server" && cargo zigbuild --release --locked \
  --target x86_64-unknown-linux-musl --target aarch64-unknown-linux-musl)
for arch in x86_64 aarch64; do
  install -m 755 "$TARGET/$arch-unknown-linux-musl/release/papervane" "$OUT/bin/papervane-$arch"
  if LC_ALL=C grep -aqF "$HOME" "$OUT/bin/papervane-$arch"; then
    echo "成品里还有本机路径，已停止打包。" >&2
    exit 1
  fi
done
cp -R "$HERE/../web/dist" "$OUT/web"
cp "$HERE"/{install.sh,papervane.service,Caddyfile.example,安装说明.md} "$HERE/../LICENSE" "$OUT/"

# 不带本机用户名和扩展属性。
export COPYFILE_DISABLE=1
owner=(--no-xattrs --uid 0 --gid 0 --uname root --gname root)
tar --version | grep -q GNU && owner=(--owner=root:0 --group=root:0)
tar -C "$STAGE" "${owner[@]}" -czf "$HERE/dist/papervane-linux.tar.gz" papervane
(cd "$HERE/dist" && shasum -a 256 papervane-linux.tar.gz | tee papervane-linux.tar.gz.sha256)
