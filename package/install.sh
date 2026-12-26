#!/usr/bin/env bash
# Papervane 安装脚本。再次运行就是升级，配置和数据都会保留。
#
#   sudo bash install.sh           安装或升级
#   sudo bash install.sh config    重新填写配置
#   sudo bash install.sh import 旧数据.db    装好并搬入旧版数据
#   sudo bash install.sh remove    卸载程序，保留配置和数据

set -euo pipefail
export LC_ALL=C.UTF-8

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 仅供测试：把所有文件装到指定目录下面。
ROOT="${PAPERVANE_TEST_ROOT:-}"
APP="$ROOT/opt/papervane"
CONF="$ROOT/etc/papervane"
DATA="$ROOT/var/lib/papervane"
UNIT="$ROOT/etc/systemd/system/papervane.service"
ENV_FILE="$CONF/.env"

say() { printf '%s\n' "$@"; }
fail() { printf '没有完成：%s\n' "$*" >&2; exit 1; }

require_server() {
  [[ -n "$ROOT" ]] && return
  [[ "$(uname -s)" == Linux ]] || fail "只能装在 Linux 服务器上。"
  [[ $EUID -eq 0 ]] || fail "需要管理员权限，请在命令前加 sudo。"
  command -v systemctl >/dev/null || fail "这台服务器没有 systemd，无法开机自启。"
  [[ -e /etc/ssl/certs/ca-certificates.crt || -e /etc/pki/tls/certs/ca-bundle.crt || -e /etc/ssl/cert.pem ]] ||
    fail "缺少系统根证书，请先安装 ca-certificates。"
}

pick_binary() {
  case "$(uname -m)" in
    x86_64 | amd64) echo "$HERE/bin/papervane-x86_64" ;;
    aarch64 | arm64) echo "$HERE/bin/papervane-aarch64" ;;
    *) fail "暂不支持这种处理器：$(uname -m)" ;;
  esac
}

# 读出已有配置里的一项，没有就是空。
current() {
  [[ -f "$ENV_FILE" ]] || return 0
  sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1
}

# 改写或追加一项，其余内容原样保留。
put() {
  local name="$1" value="$2" temp
  temp="$(mktemp "$CONF/.env.XXXXXX")"
  if [[ -f "$ENV_FILE" ]]; then grep -v "^$name=" "$ENV_FILE" >"$temp" || true; fi
  printf '%s=%s\n' "$name" "$value" >>"$temp"
  chmod 640 "$temp"
  mv "$temp" "$ENV_FILE"
}

ask() {
  local answer
  read -r -p "$1" answer || fail "没有读到输入，请在终端里直接运行。"
  printf '%s' "${answer//[[:space:]]/}"
}

ask_token() {
  local token
  while true; do
    read -r -s -p "机器人令牌（向 @BotFather 要，输入时不显示）：" token || fail "没有读到输入，请在终端里直接运行。"
    printf '\n' >&2
    token="${token//[[:space:]]/}"
    [[ "$token" =~ ^[0-9]{5,}:[A-Za-z0-9_-]{20,}$ ]] && break
    say "格式不对，请重新复制。" >&2
  done
  printf '%s' "$token"
}

configure() {
  local token owner mode address
  install -d -m 750 "$CONF"
  say "" "一、机器人"
  token="$(ask_token)"
  while true; do
    owner="$(ask "你的 Telegram 数字编号（向 @userinfobot 要）：")"
    [[ "$owner" =~ ^[1-9][0-9]{0,18}$ ]] && break
    say "只能是数字，不是用户名。"
  done

  say "" "二、管理方式" "  1. 只用机器人私聊（最省内存）" "  2. 机器人私聊，再加网页"
  while true; do
    mode="$(ask "选 1 或 2：")"
    [[ "$mode" == 1 || "$mode" == 2 ]] && break
  done
  address=""
  if [[ "$mode" == 2 ]]; then
    while true; do
      address="$(ask "网页网址，例如 https://papervane.example.com ：")"
      [[ "$address" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?/?$ ]] && break
      say "必须以 https:// 开头，后面只写域名。"
    done
  fi

  put TELEGRAM_BOT_TOKEN "$token"
  put PAPERVANE_OWNER_TELEGRAM_ID "$owner"
  put PAPERVANE_DATA_DIR "/var/lib/papervane"
  put TELEGRAM_WEB_APP_URL "$address"
  put PAPERVANE_WEB_DIR "$([[ "$mode" == 2 ]] && echo /opt/papervane/web || true)"
}

install_files() {
  local binary="$1"
  if ! id papervane >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/papervane --shell /usr/sbin/nologin papervane
  fi
  install -d -m 755 "$APP"
  # 先放新文件再改名，中途断电也不会留下半个程序。
  install -m 755 "$binary" "$APP/papervane.new"
  mv -f "$APP/papervane.new" "$APP/papervane"
  rm -rf "$APP/web.new"
  cp -R "$HERE/web" "$APP/web.new"
  chmod -R u=rwX,go=rX "$APP/web.new"
  rm -rf "$APP/web"
  mv "$APP/web.new" "$APP/web"
  install -d -m 755 "$(dirname "$UNIT")"
  install -m 644 "$HERE/papervane.service" "$UNIT"
  install -d -m 700 "$DATA"
  chown papervane:papervane "$DATA"
  chown -R root:papervane "$CONF"
}

# 停机后整份复制，保留最近 3 份。
backup() {
  [[ -d "$DATA" ]] || return 0
  local folder="$ROOT/var/backups/papervane" old first temp file count
  first="$(find "$DATA" -maxdepth 1 -type f -size +0 -print -quit)" || return 1
  [[ -n "$first" ]] || return 0
  install -d -m 700 "$folder" || return 1
  # 同一秒内重试也不能覆盖上次备份。打包完整后才改名，按写入时间轮换。
  temp="$(mktemp "$folder/$(date +%Y%m%d-%H%M%S).XXXXXXXX")" || return 1
  if ! tar -C "$DATA" -czf "$temp" . || ! mv -n "$temp" "$temp.tar.gz" || [[ -e "$temp" ]]; then
    rm -f "$temp"
    return 1
  fi
  # 只清理本目录的常规归档，不进入导入前的备份目录，也不拆分文件名。
  while :; do
    count=0
    old=""
    for file in "$folder"/*.tar.gz; do
      [[ -f "$file" && ! -L "$file" && "$file" != "$temp.tar.gz" ]] || continue
      count=$((count + 1))
      if [[ -z "$old" || "$file" -ot "$old" ]]; then old="$file"; fi
    done
    [[ "$count" -le 2 ]] && break
    rm -f "$old" || return 1
  done
  say "已备份数据到 $folder"
}

# 仅恢复本次安装停掉的服务，不能启动原本停机的机器人。
abort_deploy() {
  local was_active="$1" reason="$2"
  if [[ "$was_active" == 1 ]] && ! systemctl start papervane; then
    fail "$reason 服务未能恢复，请查看：journalctl -u papervane -n 50"
  fi
  fail "$reason"
}

# 搬入旧版导出的数据。现有数据先挪到备份目录，没搬成就原样放回。
import_old() {
  local old="$1" was_active="$2" aside="" folder="$ROOT/var/backups/papervane"
  if [[ -n "$(ls -A "$DATA")" ]]; then
    say "新程序里已经有数据，会先挪到备份目录，再换成旧版的数据。"
    if [[ "$(ask "输入 yes 继续：")" != yes ]]; then
      abort_deploy "$was_active" "已取消，原来的数据没有动。"
    fi
    install -d -m 700 "$folder" || abort_deploy "$was_active" "无法创建备份目录。"
    aside="$(mktemp -d "$folder/before-import-$(date +%Y%m%d-%H%M%S).XXXXXXXX")" ||
      abort_deploy "$was_active" "无法创建导入前备份目录。"
    mv "$DATA" "$aside/data"
    install -d -m 700 "$DATA"
  fi
  if ! (cd "$CONF" && "$APP/papervane" import "$old"); then
    if [[ -n "$aside" ]]; then
      rm -rf "$DATA"
      mv "$aside/data" "$DATA"
      rmdir "$aside"
      abort_deploy "$was_active" "旧数据没有搬进来，原来的数据已放回。"
    fi
    fail "旧数据没有搬进来，请按上面的提示处理后再试。"
  fi
  chown -R papervane:papervane "$DATA"
}

start() {
  systemctl daemon-reload
  if ! (cd "$CONF" && "$APP/papervane" check); then
    fail "配置有问题，服务没有启动。改好后运行：sudo bash install.sh config"
  fi
  systemctl enable papervane >/dev/null 2>&1
  systemctl restart papervane
  sleep 2
  systemctl is-active --quiet papervane || fail "服务没有启动，请查看：journalctl -u papervane -n 50"
}

finish() {
  local address
  address="$(current TELEGRAM_WEB_APP_URL)"
  say "" "装好了。去 Telegram 给你的机器人发送 /start 就能开始。"
  if [[ -n "$address" ]]; then
    say "" "网页还差一步：让 $address 指向本机 8000 端口。" "用 Caddy 最省事，照着安装包里的 Caddyfile.example 改一行域名即可。"
  fi
  say "" "查看状态：systemctl status papervane" "查看日志：journalctl -u papervane -f"
}

deploy() {
  local binary old="" was_active=0
  require_server
  if [[ "${1:-}" == import ]]; then
    [[ -f "${2:-}" ]] || fail "找不到旧数据文件，请写上它的位置。"
    old="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"
  fi
  binary="$(pick_binary)"
  [[ -f "$binary" && -f "$HERE/web/index.html" && -f "$HERE/papervane.service" ]] ||
    fail "安装包不完整，请重新下载解压。"
  if [[ "${1:-}" == config || ! -f "$ENV_FILE" ]]; then configure; fi
  if systemctl is-active --quiet papervane; then
    systemctl stop papervane
    was_active=1
  fi
  backup || abort_deploy "$was_active" "备份失败，已停止安装，请检查磁盘空间和目录权限。"
  install_files "$binary"
  if [[ -n "$old" ]]; then import_old "$old" "$was_active"; fi
  start
  finish
}

remove() {
  require_server
  [[ "$(ask "卸载 Papervane？配置和数据会保留。输入 yes 确认：")" == yes ]] || fail "已取消。"
  systemctl disable --now papervane >/dev/null 2>&1 || true
  rm -f "$UNIT"
  rm -rf "$APP"
  systemctl daemon-reload
  say "已卸载。配置在 ${CONF}，数据在 ${DATA}。"
}

case "${1:-}" in
  "" | config | import) deploy "$@" ;;
  remove) remove ;;
  *) fail "用法：sudo bash install.sh [config | import 旧数据.db | remove]" ;;
esac
