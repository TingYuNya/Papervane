"""Replay the private Bot scenarios and fail on untested menu actions.

Count action handlers, not the number of rows, users or argument combinations.
No message text, button arguments, callback IDs or credentials are recorded.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from apps.bot.access import CHECK, MembershipGate
from apps.bot.console import PrivateConsole
from apps.bot.flood import FloodGuard
from apps.bot.service import BOT_MENU, BotService


def declared_actions() -> set[str]:
    """Include literal callbacks even if a regression makes their page unreachable."""
    result = set()
    for path in Path("apps/bot").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "btn" and len(node.args) >= 2):
                continue
            label, action = node.args[:2]
            if isinstance(label, ast.Constant) and not label.value:
                continue  # Empty labels are prompts or internal navigation.
            if isinstance(action, ast.Constant):
                result.add(action.value)
    return result


def main() -> int:
    tests = Path("apps/api/tests")
    files = sorted(tests.glob("test_buttons_*.py"))
    files.extend(tests / f"test_{name}.py" for name in (
        "private_console", "bot_service", "channel_alerts", "privacy",
    ))
    navigation = dict(item for row in BOT_MENU for item in row)
    bottom = set()
    expected = declared_actions() | {CHECK, "guard.answer"}
    clicked = set()
    handle, save, run = BotService._handle_message, PrivateConsole._save, PrivateConsole._run

    allow = MembershipGate.allow
    answer = FloodGuard._answer

    def challenge(self, bot, visitor, callback, now):
        result = answer(self, bot, visitor, callback, now)
        if result is not None:
            clicked.add("guard.answer")
        return result

    def check(self, bot, sender, callback=None):
        if self.enabled and callback and callback.get("data") == CHECK:
            clicked.add(CHECK)
        return allow(self, bot, sender, callback)

    def dispatch(self, message):
        label = message.get("text")
        if self.gate.enabled and isinstance(label, str) and label in navigation:
            bottom.add(navigation[label])
        return handle(self, message)

    def publish(self, sender_id, view):
        expected.update(button.action for button in view.choices.values())
        return save(self, sender_id, view)

    def activate(self, message, choice, **kwargs):
        if choice.label and not kwargs.get("start") and kwargs.get("text") is None:
            clicked.add(choice.action)
        return run(self, message, choice, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(FloodGuard, "_answer", challenge)
        patch.setattr(MembershipGate, "allow", check)
        patch.setattr(BotService, "_handle_message", dispatch)
        patch.setattr(PrivateConsole, "_save", publish)
        patch.setattr(PrivateConsole, "_run", activate)
        status = pytest.main(["-q", "--tb=short", *map(str, files)])
    missing = expected - clicked
    shortcuts = set(navigation.values()) - bottom
    print(f"底部菜单 {len(bottom)}/{len(navigation)}，回调动作 {len(expected & clicked)}/{len(expected)}")
    if missing or shortcuts:
        print("未触发的回调动作", sorted(missing), "未触发的底部入口", sorted(shortcuts))
    return int(status) or int(bool(missing or shortcuts))


if __name__ == "__main__":
    raise SystemExit(main())
