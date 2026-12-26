#!/usr/bin/env bash
# 离线验证安装流程。只用临时目录、模拟程序和模拟 systemd，无需 sudo 或安装包。
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
box="$(mktemp -d "${TMPDIR:-/tmp}/papervane-test.XXXXXXXX")"
box="$(cd "$box" && pwd -P)"
trap 'rm -rf -- "${box:?}"' EXIT
root="$box/server"
pkg="$box/package"
tools="$box/tools"
app="$root/opt/papervane"
conf="$root/etc/papervane/.env"
data="$root/var/lib/papervane"
backups="$root/var/backups/papervane"
unit="$root/etc/systemd/system/papervane.service"
mkdir -p "$root" "$pkg/bin" "$pkg/web" "$tools"
cp "$here/install.sh" "$here/papervane.service" "$pkg/"
grep -Fq 'ROOT="${PAPERVANE_TEST_ROOT:-}"' "$pkg/install.sh"

# 子进程仅能按名称找到这里列出的命令。不要回退到系统的 systemctl、chown、useradd。
for cmd in basename chmod cp dirname find grep gzip install ls mktemp mv rm rmdir sed tail tar; do
  ln -s "$(type -P "$cmd")" "$tools/$cmd"
done
cat >"$tools/fake" <<'SH'
#!/bin/sh
set -eu
cd "${PAPERVANE_TEST_ROOT:?}"
case "${0##*/}" in
  uname) echo "$ARCH" ;;
  id) test -f account ;;
  useradd) : >account ;;
  chown|sleep) : ;;
  date) echo "20260101-0000$STAMP" ;;
  systemctl)
    echo "$*" >>calls
    case "$1" in
      is-active) test -f active ;;
      stop|disable) rm -f active ;;
      start|restart) : >active ;;
      daemon-reload|enable) : ;;
      *) exit 2 ;;
    esac ;;
  *) exit 2 ;;
esac
SH
chmod +x "$tools/fake"
for cmd in uname id useradd chown sleep date systemctl; do ln -s fake "$tools/$cmd"; done

for arch in x86_64 aarch64; do
  cat >"$pkg/bin/papervane-$arch" <<'SH'
#!/bin/sh
set -eu
cd "${PAPERVANE_TEST_ROOT:?}"
case "$1" in
  check) test ! -f fail-check ;;
  import)
    cp "$2" var/lib/papervane/papervane.sqlite3
    test ! -f fail-import ;;
  *) exit 2 ;;
esac
SH
  echo "# $arch" >>"$pkg/bin/papervane-$arch"
done

arch=amd64
stamp=00
run() {
  env -i PATH="$tools" HOME="$box" TMPDIR="$box" ARCH="$arch" STAMP="$stamp" \
    PAPERVANE_TEST_ROOT="$root" /bin/bash "$pkg/install.sh" "$@" >"$box/result" 2>&1
}
reject() {
  if run "$@"; then echo "本应失败：$*" >&2; exit 1; fi
}
trap 'echo "安装回归失败，第 $LINENO 行" >&2; cat "$box/result" >&2' ERR

echo v1 >"$pkg/web/index.html"
token="12345:$(printf '%024d' 0)"
printf '%s\n' invalid "$token" invalid 42 1 | run
cmp "$pkg/bin/papervane-x86_64" "$app/papervane"
cmp "$pkg/papervane.service" "$unit"
grep -qx 'PAPERVANE_OWNER_TELEGRAM_ID=42' "$conf"
grep -qx 'PAPERVANE_WEB_DIR=' "$conf"
test -f "$root/active"
test ! -e "$backups"
echo '通过：首次安装与输入纠错'

# 从真实投递配置和安装后的服务文件取值，避免单独调整一边导致停机时提前强杀。
delivery="$(sed -nE 's/^const DELIVERY_TIMEOUT: Duration = Duration::from_secs\(([0-9]+)\);$/\1/p' "$here/../server/src/app.rs")"
grace="$(sed -nE 's/^TimeoutStopSec=([0-9]+)s?$/\1/p' "$unit")"
if ! [[ "$delivery" =~ ^[0-9]+$ && "$grace" =~ ^[0-9]+$ ]]; then
  echo '无法确认 DELIVERY_TIMEOUT 或 TimeoutStopSec，请核对时限及测试读取方式。' >&2
  exit 1
fi
if (( grace < delivery + 30 )); then
  echo "停机等待仅 $grace 秒，需在投递时限 $delivery 秒之外再留至少 30 秒收尾。" >&2
  exit 1
fi
echo "通过：投递时限 $delivery 秒，停机等待 $grace 秒"

echo 'X_RSS_URL_TEMPLATE=https://rss.invalid/{username}' >>"$conf"
cp "$conf" "$box/saved"
echo v2 >"$pkg/web/index.html"
arch=arm64
for stamp in 01 02 03 04; do
  echo "$stamp" >"$data/papervane.sqlite3"
  run </dev/null
  cmp "$conf" "$box/saved"
  cmp "$pkg/bin/papervane-aarch64" "$app/papervane"
  cmp "$pkg/web/index.html" "$app/web/index.html"
  tar -xOzf "$backups/20260101-0000$stamp"*.tar.gz ./papervane.sqlite3 | cmp - "$data/papervane.sqlite3"
done
test -z "$(find "$backups" -name '20260101-000001*' -print -quit)"
test "$(find "$backups" -name '*.tar.gz' | wc -l)" -eq 3
echo '通过：升级保留配置与数据、双架构选择、备份内容与轮换'

mkdir "$backups/before-import-old"
echo saved >"$backups/before-import-old/archive.tar.gz"
stamp=05
printf '%s\n' "$token" 42 2 http://wrong.invalid https://web.invalid | run config
grep -qxF 'PAPERVANE_WEB_DIR=/opt/papervane/web' "$conf"
grep -qxF 'TELEGRAM_WEB_APP_URL=https://web.invalid' "$conf"
grep -qxF 'X_RSS_URL_TEMPLATE=https://rss.invalid/{username}' "$conf"
cp "$conf" "$box/saved"
echo '通过：切换网页模式，保留自选来源'

mv "$pkg/papervane.service" "$pkg/incomplete"
: >"$root/calls"
reject </dev/null
test -f "$root/active"
test ! -s "$root/calls"
mv "$pkg/incomplete" "$pkg/papervane.service"
stamp=06
mv "$tools/tar" "$tools/tar-real"
ln -s fake "$tools/tar"
reject </dev/null
test -f "$root/active"
test -z "$(find "$backups" -name '20260101-000006*' -print -quit)"
mv -f "$tools/tar-real" "$tools/tar"
echo '通过：残缺包与备份失败均不影响原服务，未留下损坏备份'

echo previous >"$box/old db"
rm "$root/active"
printf 'no\n' | reject import "$box/old db"
test ! -e "$root/active"
touch "$root/fail-import"
printf 'yes\n' | reject import "$box/old db"
test ! -e "$root/active"
grep -qx '04' "$data/papervane.sqlite3"
echo '通过：原已停机，取消或导入失败都不会启动服务'

touch "$root/active"
printf 'yes\n' | reject import "$box/old db"
grep -qx '04' "$data/papervane.sqlite3"
test -f "$root/active"
rm "$root/fail-import"
stamp=07
printf 'yes\n' | run import "$box/old db"
cmp "$box/old db" "$data/papervane.sqlite3"
touch "$root/fail-import"
echo next >"$box/new db"
printf 'yes\n' | reject import "$box/new db"
cmp "$box/old db" "$data/papervane.sqlite3"
test -f "$root/active"
test ! -d "$data/papervane"
test "$(find "$backups" -name '20260101-000007*.tar.gz' | wc -l)" -eq 2
grep -qx saved "$backups/before-import-old/archive.tar.gz"
echo '通过：导入失败回滚、恢复服务，同秒重试保留正确数据与独立备份'

printf 'no\n' | reject remove
test -f "$root/active"
test -f "$unit"
printf 'yes\n' | run remove
test ! -e "$root/active"
test ! -e "$app"
test ! -e "$unit"
cmp "$conf" "$box/saved"
cmp "$box/old db" "$data/papervane.sqlite3"
echo '通过：取消卸载、卸载后保留配置与数据'

stamp=08
touch "$root/fail-check"
reject </dev/null
test ! -e "$root/active"
cmp "$conf" "$box/saved"
cmp "$box/old db" "$data/papervane.sqlite3"
echo '通过：重新安装时配置检查失败，服务保持停止'
