"""First-run production setup. Create a private configuration once, without echoing secrets."""

from __future__ import annotations

import argparse
import base64
import getpass
import os
from pathlib import Path
import re
import secrets
import sys
import warnings

from .validate_ip_env import JOIN_KEYS, _domain, read_env, validate, validate_join


def create_env(root: Path, *, domain: str = "", bot: str, token: str, owner: str = "",
               requirements: dict[str, str] | None = None) -> None:
    if os.name != "posix":
        raise ValueError("服务器配置请在 Linux 或 macOS 中创建。")
    values = read_env(root / ".env.ip.example")
    if any(values.values()):
        raise ValueError("模板含非空设置，请先还原仓库中的空白模板。")
    if domain and not _domain(domain):
        raise ValueError("请填写指向这台服务器的小写域名，不含协议和路径。")
    bot = bot.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot):
        raise ValueError("请填写机器人用户名，不要粘贴邀请链接或令牌。")
    generated = {
        "SITE_DOMAIN": domain,
        "TELEGRAM_WEB_APP_URL": f"https://{domain}" if domain else "",
        "TELEGRAM_BOT_USERNAME": bot,
        "TELEGRAM_BOT_TOKEN": token,
        "PAPERVANE_OWNER_TELEGRAM_ID": owner,
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "REDIS_PASSWORD": secrets.token_urlsafe(32),
        "CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
    }
    if requirements is not None:
        validate_join(requirements, required=True)
        generated.update({k: requirements.get(k, "") for k in JOIN_KEYS})
    if not generated.keys() <= values.keys():
        raise ValueError("配置模板不完整，请恢复原文件。")
    values.update(generated)
    validate(values, https=bool(domain))
    contents = "".join(f"{name}={value}\n" for name, value in values.items())
    # O_EXCL also refuses existing symlinks. Never replace an existing encryption key.
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(root / ".env.ip", flags, 0o600), "w", encoding="utf-8") as out:
        out.write(contents)
        out.flush()
        os.fsync(out.fileno())


def main() -> int:
    parser = argparse.ArgumentParser(description="创建 Telegram Bot 服务器配置，不覆盖已有配置。")
    parser.add_argument("--https", action="store_true", help="另行启用旧版 HTTPS 网页，需提供域名")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    dest = root / ".env.ip"
    try:
        if dest.exists() or dest.is_symlink():
            raise FileExistsError()
        if not sys.stdin.isatty():
            raise ValueError("请在有密码隐藏功能的交互式终端执行，不要从管道传入令牌。")
        domain = ""
        if args.https:
            domain = input("服务器域名（不含协议或路径） ").strip().lower()
            if not _domain(domain):
                raise ValueError("请填写指向这台服务器的域名，不含协议和路径。")
        bot = input("BotFather 给出的机器人用户名 ").strip()
        requirements = {
            JOIN_KEYS[0]: input("首次使用必加的 Telegram 频道 ID（负数） ").strip(),
            JOIN_KEYS[1]: input("首次使用必加的 Telegram 群聊 ID（负数） ").strip(),
        }
        owner = input("本人 Telegram 数字 ID（不确定请留空，启动后在机器人「更多功能」→「我的资料与隐私」查看） ").strip()
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            requirements[JOIN_KEYS[2]] = getpass.getpass("私有频道邀请链接（公开频道直接回车） ").strip()
            requirements[JOIN_KEYS[3]] = getpass.getpass("私有群聊邀请链接（公开群聊直接回车） ").strip()
            validate_join(requirements, required=True)
            token = getpass.getpass("机器人令牌（粘贴后不会显示） ").strip()
        create_env(root, domain=domain, bot=bot, owner=owner, token=token, requirements=requirements)
    except FileExistsError:
        print("已有 .env.ip，未修改。请在原文件中调整配置，保留原加密密钥。", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("已停止。请在支持隐藏输入的终端重试。", file=sys.stderr)
        return 1
    except OSError:
        print("无法安全创建配置，请检查文件权限及磁盘空间。", file=sys.stderr)
        return 1
    print("已创建本机 .env.ip。请安全保管，另行备份加密密钥，不要上传配置。")
    if not owner:
        print("首次授权前，请在 .env.ip 中填入 PAPERVANE_OWNER_TELEGRAM_ID。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
