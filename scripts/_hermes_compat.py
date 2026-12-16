"""Compatibility helpers for running the regression suites on Hermes 0.21, 0.22.x and 1.0+.

Hermes 0.21 exposed the Weixin adapter as gateway.platforms.weixin. Hermes 0.22.x
ships the same adapter as the bundled platform plugin plugins.platforms.weixin;
Hermes 1.0+ moves it to the official Weixin platform plugin. Only tests import
modules by path; the plugin itself binds whatever module defines the live
adapter instance.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path


def _bind_weixin_module(module):
    import gateway.platforms as gateway_platforms
    sys.modules["gateway.platforms.weixin"] = module
    setattr(gateway_platforms, "weixin", module)
    return module


def weixin_module():
    """Return the Weixin adapter module for the loaded Hermes Core, and bind the legacy path."""
    current = sys.modules.get("gateway.platforms.weixin")
    if current is not None and hasattr(current, "_send_message"):
        return current
    try:
        from gateway.platforms import weixin as current
        if hasattr(current, "_send_message"):
            return _bind_weixin_module(current)
    except ImportError:
        pass
    for name in ("plugins.platforms.weixin.adapter",):
        try:
            current = importlib.import_module(name)
            if hasattr(current, "_send_message"):
                return _bind_weixin_module(current)
        except ImportError:
            pass
    parent = os.environ.get("HERMES_WECHAT_WEIXIN_PLUGIN_PARENT", "").strip()
    if parent:
        if parent not in sys.path:
            sys.path.insert(0, parent)
        try:
            current = importlib.import_module("weixin.adapter")
            if hasattr(current, "_send_message"):
                return _bind_weixin_module(current)
        except ImportError:
            pass
    raise ImportError(
        "no Weixin adapter module: need gateway.platforms.weixin (0.21) or "
        "plugins.platforms.weixin.adapter (0.22) or HERMES_WECHAT_WEIXIN_PLUGIN_PARENT (1.0+)"
    )


def register_weixin_platform(module=None):
    """Core 1.0+ platforms are dynamic; register the official plugin entry for tests."""
    module = module or weixin_module()
    from gateway.config import Platform
    if hasattr(Platform, "WEIXIN"):
        return
    from gateway.platform_registry import PlatformEntry, platform_registry
    if not platform_registry.is_registered("weixin") and hasattr(module, "platform_kwargs"):
        platform_registry.register(PlatformEntry(**module.platform_kwargs(), source="plugin"))


def platform_weixin():
    """Return the Platform member for Weixin on 0.21/0.22/1.0+."""
    register_weixin_platform()
    from gateway.config import Platform
    return getattr(Platform, "WEIXIN", None) or Platform("weixin")
