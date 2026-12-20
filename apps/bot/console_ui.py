"""Private Bot pages. Only short random references cross the Telegram callback boundary."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class MenuError(Exception):
    """Safe, user-facing error. Never wrap a raw exception or a response body."""


def clean(value: Any, limit: int = 60) -> str:
    line = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value or "")).split())
    return line if len(line) <= limit else line[:max(0, limit - 1)] + "…"


@dataclass(frozen=True)
class Button:
    label: str
    action: str
    data: dict = field(default_factory=dict)


def btn(label: str, action: str, **data) -> Button:
    return Button(label, action, data)


@dataclass
class Page:
    text: str
    rows: list[list[Button]] = field(default_factory=list)
    prompt: Button | None = None
    copy_text: str | None = field(default=None, repr=False)


def paginate(items: list, page: int, action: str, *, size=6, **data) -> tuple[list, list[list[Button]]]:
    page = min(max(0, page), max(0, (len(items) - 1) // size))
    start = page * size
    nav = []
    if page:
        nav.append(btn("上一页", action, page=page - 1, **data))
    if start + size < len(items):
        nav.append(btn("下一页", action, page=page + 1, **data))
    return items[start:start + size], [nav] if nav else []


@dataclass
class Console:
    user: dict
    spaces: list[dict]
    space: dict | None
    request: Callable[..., Any] = field(repr=False)
    guided: bool = False
    destinations: dict[str, int] = field(default_factory=dict, repr=False)
    publisher_check: Callable[[int, int], None] | None = field(default=None, repr=False)
    authority: str | None = field(default=None, repr=False)

    def can_target(self, channel_id: str) -> bool:
        return not self.guided or channel_id in self.destinations

    def require_target(self, channel_id: str) -> None:
        if not self.guided:
            return
        if not self.can_target(channel_id) or self.publisher_check is None:
            raise MenuError("请在「频道管理」重新绑定你有发布权限的频道。")
        self.publisher_check(self.user["telegram_id"], self.destinations[channel_id])

    @property
    def owner(self) -> bool:
        return bool(self.space and self.space["role"] == "owner")

    @property
    def manager(self) -> bool:
        return self.owner or bool(self.space and self.space["role"] == "admin")

    @property
    def admin(self) -> bool:
        return self.user.get("is_platform_admin") is True

    def select(self, space_id: str) -> None:
        selected = next((space for space in self.spaces if space["id"] == space_id), None)
        if selected is None:
            raise MenuError("空间已不可用或你已不再是成员，请重新选择。")
        self.space = selected

    def api(self, method: str, path: str, payload=None, *, params=None):
        result = self.request(method, path, payload, params=params)
        if method == "POST" and path in {"/invitations/accept", "/workspace-codes/redeem"}:
            self.spaces = result["workspaces"]
            self.space = result["current_workspace"]
        return result

    def ws(self, method: str, path: str, payload=None, *, params=None):
        if not self.space:
            raise MenuError("请先选择工作空间。")
        return self.api(method, f"/workspaces/{self.space['id']}{path}", payload, params=params)
