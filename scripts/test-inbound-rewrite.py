"""``message:inbound`` may rewrite the user text and still let the turn route.

Regression for the 3.5.5 production failure: real Weixin item_list entries
carry the text at `item[type == 1].text_item.text`. The old helper only knew
a flat `{"text": ...}` entry, so the rewritten prompt was inserted as an
entry Core's `_extract_text` ignores and the agent still received the raw
`@原文` command.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _install_gateway_stubs():
    """Run off-gateway: the plugin imports these lazily, so stub them."""
    if "gateway" in sys.modules:
        return sys.modules["gateway.run"]
    gateway = types.ModuleType("gateway")
    gateway.__path__ = []
    platforms = types.ModuleType("gateway.platforms")
    platforms.__path__ = []
    weixin = types.ModuleType("gateway.platforms.weixin")

    def _extract_text(items):
        # Mirror Core's text rule: only type == 1 entries, reading
        # text_item.text and never a top-level "text" key.
        for item in items or ():
            if isinstance(item, dict) and item.get("type") == 1:
                text_item = item.get("text_item")
                if isinstance(text_item, dict):
                    return str(text_item.get("text") or "")
        return ""

    weixin._extract_text = _extract_text
    weixin._guess_chat_type = lambda message, account: (
        "dm",
        str(message.get("from_user_id") or ""),
    )
    run_mod = types.ModuleType("gateway.run")
    run_mod._gateway_runner_ref = lambda: None
    sys.modules.setdefault("gateway", gateway)
    sys.modules.setdefault("gateway.platforms", platforms)
    sys.modules.setdefault("gateway.platforms.weixin", weixin)
    sys.modules.setdefault("gateway.run", run_mod)
    return run_mod


RUN_MOD = _install_gateway_stubs()

PASS = 0
FAIL = 0


def check(label, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print("  ok   " + label)
    else:
        FAIL += 1
        print("  FAIL " + label + ((" :: " + detail) if detail else ""))


class FakeHooks:
    def __init__(self, results):
        self.results = results
        self.contexts = []

    async def emit_collect(self, event, context):
        self.contexts.append(context)
        return list(self.results)


class FakeAdapter:
    name = "weixin"

    def __init__(self):
        self._account_id = "account"
        self.sent = []

    def _is_dm_intake_allowed(self, _sender):
        return True

    def _is_group_allowed(self, _chat):
        return False

    async def send(self, chat_id, content, metadata=None):
        self.sent.append((chat_id, content, metadata))


def message_with_text(value):
    """The real Weixin item shape (not the legacy flat fixture)."""
    return {
        "message_id": "m-1",
        "from_user_id": "peer",
        "context_token": "tok",
        "item_list": [{"type": 1, "text_item": {"text": value}}],
    }


def core_text(message):
    return sys.modules["gateway.platforms.weixin"]._extract_text(message["item_list"])


async def run(M, results, value, message=None):
    hooks = FakeHooks(results)
    adapter = FakeAdapter()
    if message is None:
        message = message_with_text(value)
    normalized = {"text": value, "reference": {"present": False}}
    previous = RUN_MOD._gateway_runner_ref
    RUN_MOD._gateway_runner_ref = lambda: types.SimpleNamespace(hooks=hooks)
    try:
        claimed = await M._emit_inbound_action(adapter, message, normalized)
    finally:
        RUN_MOD._gateway_runner_ref = previous
    return claimed, message, adapter, hooks


async def main():
    from hermes_wechat_enhance import v021_bubble_footer as M

    print("== A. rewrite replaces the text and keeps routing ==")
    claimed, message, adapter, _ = await run(
        M,
        [{"decision": "rewrite", "message": "QUESTION\n\nEMAIL BODY", "source": "hermes-email-watchdog"}],
        "@原文\n这封邮件要我做什么？",
    )
    check("not claimed by the hook", claimed is False)
    check("text rewritten in the real item shape", core_text(message) == "QUESTION\n\nEMAIL BODY")
    check("hook sent nothing", adapter.sent == [])

    print("== B. handled still sends and claims ==")
    claimed, message, adapter, _ = await run(
        M, [{"decision": "handled", "message": "卡片", "source": "hermes-email-watchdog"}], "@原文"
    )
    check("claimed", claimed is True)
    check("reply sent once", len(adapter.sent) == 1)
    check("text untouched", core_text(message) == "@原文")

    print("== C. blank rewrite is ignored ==")
    claimed, message, _adapter, _ = await run(M, [{"decision": "rewrite", "message": "   "}], "@原文\n问题")
    check("not claimed", claimed is False)
    check("text untouched", core_text(message) == "@原文\n问题")

    print("== D. unknown decision falls through ==")
    claimed, _message, adapter, _ = await run(M, [{"decision": "ignore"}], "@原文")
    check("not claimed", claimed is False)
    check("nothing sent", adapter.sent == [])

    print("== E. rewrite then handled in one event ==")
    claimed, message, _adapter, _ = await run(
        M,
        [
            {"decision": "rewrite", "message": "WITH CONTEXT"},
            {"decision": "handled", "message": "card"},
        ],
        "@原文\n问题",
    )
    check("handled still claimed", claimed is True)
    check("rewrite kept", core_text(message) == "WITH CONTEXT")

    print("== F. quoted reference is kept while the text is replaced ==")
    quoted = message_with_text("@原文\n问题")
    quoted["item_list"][0]["ref_msg"] = {"svr_id": "server-1", "title": "### 📬 新邮件"}
    claimed, message, adapter, _ = await run(
        M,
        [{"decision": "rewrite", "message": "QUESTION\nEMAIL BODY", "source": "hermes-email-watchdog"}],
        "@原文\n问题",
        message=quoted,
    )
    check("not claimed", claimed is False)
    check("core sees replacement", core_text(message) == "QUESTION\nEMAIL BODY")
    check("ref_msg kept", message["item_list"][0]["ref_msg"]["svr_id"] == "server-1")

    print("== G. empty or text-less item_list gains a Core-readable text item ==")
    for empty in ([], [{"type": 2, "image_item": {}}]):
        msg = {"item_list": list(empty)}
        M._apply_inbound_rewrite(msg, "HELLO")
        check("core-readable replacement (%d items)" % len(empty), core_text(msg) == "HELLO")

    print("== H. legacy flat text items are still rewritten ==")
    flat = {"item_list": [{"text": "@原文\n问题"}]}
    M._apply_inbound_rewrite(flat, "NEW")
    check("flat shape", flat["item_list"][0]["text"] == "NEW")

    print("== I. context advertises the emitter contract (message-inbound-v1) ==")
    wanted_version = ""
    for line in (ROOT / "plugin.yaml").read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("version:"):
            wanted_version = line.split(":", 1)[1].strip().strip(chr(34) + chr(39))
            break
    claimed, _message, _adapter, hooks = await run(M, [], "@原文\n问题")
    ctx = hooks.contexts[-1] if hooks.contexts else {}
    check("context carries emitter", ctx.get("emitter") == "hermes-wechat-enhance")
    check("context carries contract", ctx.get("contract") == "message-inbound-v1")
    check("emitter_version comes from plugin.yaml", bool(wanted_version) and ctx.get("emitter_version") == wanted_version, repr(ctx.get("emitter_version")))
    legacy_keys = ("platform", "authorized", "authorization_source", "user_id", "chat_id", "chat_type", "message_id", "message", "reference")
    check("legacy context fields retained", all(k in ctx for k in legacy_keys))
    quoted = message_with_text("@原文\n问题")
    quoted["item_list"][0]["ref_msg"] = {"svr_id": "server-identity", "title": "### 📬 新邮件"}
    claimed, _message, _adapter, hooks = await run(M, [], "@原文\n问题", message=quoted)
    ctx2 = hooks.contexts[-1] if hooks.contexts else {}
    check("quoted context carries identity", ctx2.get("emitter") == "hermes-wechat-enhance" and ctx2.get("emitter_version") == wanted_version and ctx2.get("contract") == "message-inbound-v1")

    print()
    print("RESULT pass=%d fail=%d" % (PASS, FAIL))
    if FAIL:
        raise SystemExit(1)
    print("INBOUND_REWRITE_OK")


if __name__ == "__main__":
    asyncio.run(main())
