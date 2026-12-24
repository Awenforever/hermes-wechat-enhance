"""Hermes v0.21 Weixin bubble counters and runtime-model footers.

The v0.21 adapter owns transport retries and durable delivery obligations.  This
module decorates physical text bubbles at the final adapter boundary and counts
successful media bubbles even though media intentionally has no textual footer.
Counters are committed only after the adapter reports a successful send.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
import contextvars
import functools
import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from types import MethodType
from typing import Any, Dict, Iterable, Optional

logger = logging.getLogger(__name__)

MARKER = "HERMES_WECHAT_V021_BUBBLE_FOOTER_V5"
DELIVERY_MARKER = "HERMES_WECHAT_V021_FIFO_CONTEXT_REFRESH_V3"
INBOUND_EMITTER = "hermes-wechat-enhance"
INBOUND_CONTRACT = "message-inbound-v1"
FOOTER_RESERVE = 160

_ACTIVE_MODEL: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hermes_wechat_v021_active_model", default="hermes"
)
_TRANSPORT_BINDING = contextvars.ContextVar('hermes_wechat_transport_binding', default=None)


def _is_delivery_uncertain_error(exc: BaseException) -> bool:
    """weixin 2.0.3+ marks sends whose outcome may already have reached iLink.

    Such a bubble must never be auto-retried: iLink returns no delivery receipt and a new
    client_id cannot be de-duplicated.  Surface Core's delivery_uncertain contract instead.
    """
    return any(cls.__name__ == "_DeliveryUnknownError" for cls in type(exc).__mro__) or bool(
        getattr(exc, "delivery_uncertain", False)
    )

# /btw (side question) is generated outside TurnRunner/stream-consumer
# provenance.  Core sends the model-authored answer with reply-only metadata,
# so the footer would fail closed to "hermes".  Scope the resolved session
# model to the exact side-question task; drop it again when generation fails so
# control/error text never borrows a model label.
_BTW_RAIL_TOKEN: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "hermes_wechat_btw_rail_token", default=None
)
_BTW_MODEL_BY_TOKEN: Dict[str, str] = {}
_BTW_MODEL_LOCK = threading.Lock()
_BTW_MODEL_MAX_ENTRIES = 32
_BG_RAIL_TOKEN: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "hermes_wechat_bg_rail_token", default=None
)


def _btw_model_set(token: str, model: str) -> None:
    if not token or not model:
        return
    with _BTW_MODEL_LOCK:
        if token not in _BTW_MODEL_BY_TOKEN and len(_BTW_MODEL_BY_TOKEN) >= _BTW_MODEL_MAX_ENTRIES:
            _BTW_MODEL_BY_TOKEN.pop(next(iter(_BTW_MODEL_BY_TOKEN)), None)
        _BTW_MODEL_BY_TOKEN[token] = model


def _btw_model_get(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    with _BTW_MODEL_LOCK:
        return _BTW_MODEL_BY_TOKEN.get(token)


def _btw_model_drop(token: Optional[str]) -> None:
    if not token:
        return
    with _BTW_MODEL_LOCK:
        _BTW_MODEL_BY_TOKEN.pop(token, None)


def patch_side_question_provenance(
    *,
    slash_cls: Any = None,
    turn_cls: Any = None,
    answer_module: Any = None,
    runner: Any = None,
) -> bool:
    """Bind the /btw side-question model to its background send rail.

    patch_gateway_runner installs _resolve_session_agent_runtime as an INSTANCE
    attribute, which shadows a class-level wrapper.  Wrap that instance
    attribute too, or the /btw scope never records a model.
    """
    if slash_cls is None or turn_cls is None:
        try:
            from gateway.slash_commands import GatewaySlashCommandsMixin as slash_cls
            from gateway.run_turn import GatewayTurnMixin as turn_cls
        except Exception as exc:
            logger.error("Hermes WeChat Enhance: /btw provenance patch unavailable: %s", exc)
            return False
    if answer_module is None:
        try:
            from agent import side_question as answer_module
        except Exception as exc:
            logger.error("Hermes WeChat Enhance: /btw answer module unavailable: %s", exc)
            return False

    if getattr(slash_cls, "_hermes_wechat_btw_originals", None) is None:
        original_btw = getattr(slash_cls, "_handle_btw_command", None)
        original_resolve = getattr(turn_cls, "_resolve_session_agent_runtime", None)
        if not callable(original_btw) or not callable(original_resolve):
            return False

        @functools.wraps(original_btw)
        async def _handle_btw_command(self, event):
            token = secrets.token_hex(8)
            scope_token = _BTW_RAIL_TOKEN.set(token)
            try:
                return await original_btw(self, event)
            finally:
                _BTW_RAIL_TOKEN.reset(scope_token)

        @functools.wraps(original_resolve)
        def _resolve_session_agent_runtime(self, *args, **kwargs):
            model, runtime = original_resolve(self, *args, **kwargs)
            token = _BTW_RAIL_TOKEN.get()
            if token:
                _btw_model_set(token, str(model or ""))
            return model, runtime

        slash_cls._handle_btw_command = _handle_btw_command
        turn_cls._resolve_session_agent_runtime = _resolve_session_agent_runtime
        slash_cls._hermes_wechat_btw_originals = {
            "btw": original_btw,
            "resolve": original_resolve,
        }

    if getattr(answer_module, "_hermes_wechat_btw_answer_original", None) is None:
        original_answer = getattr(answer_module, "answer_side_question", None)
        if callable(original_answer):
            @functools.wraps(original_answer)
            def _answer_side_question(*args, **kwargs):
                token = _BTW_RAIL_TOKEN.get()
                try:
                    return original_answer(*args, **kwargs)
                except Exception:
                    _btw_model_drop(token)
                    raise

            answer_module._hermes_wechat_btw_answer_original = original_answer
            answer_module.answer_side_question = _answer_side_question

    if runner is not None and callable(runner.__dict__.get("_resolve_session_agent_runtime")):
        instance_resolve = runner.__dict__["_resolve_session_agent_runtime"]

        @functools.wraps(instance_resolve)
        def _instance_resolve(*args, **kwargs):
            model, runtime = instance_resolve(*args, **kwargs)
            token = _BTW_RAIL_TOKEN.get()
            if token:
                _btw_model_set(token, str(model or ""))
            return model, runtime

        runner._resolve_session_agent_runtime = _instance_resolve
    return True


def patch_background_task_provenance(*, turn_cls: Any = None, agent_cls: Any = None) -> bool:
    """Bind the completed /bg run's model to its delivery rail."""
    if turn_cls is None:
        try:
            from gateway.run_turn import GatewayTurnMixin as turn_cls
        except Exception as exc:
            logger.error("Hermes WeChat Enhance: /bg turn patch unavailable: %s", exc)
            return False
    if agent_cls is None:
        try:
            from run_agent import AIAgent as agent_cls
        except Exception as exc:
            logger.error("Hermes WeChat Enhance: /bg agent class unavailable: %s", exc)
            return False
    if getattr(turn_cls, "_hermes_wechat_bg_originals", None) is not None:
        return True
    original_task = getattr(turn_cls, "_run_background_task_inner", None)
    original_run = getattr(agent_cls, "run_conversation", None)
    if not callable(original_task) or not callable(original_run):
        return False

    @functools.wraps(original_task)
    async def _run_background_task_inner(self, *args, **kwargs):
        token = secrets.token_hex(8)
        scope_token = _BG_RAIL_TOKEN.set(token)
        try:
            return await original_task(self, *args, **kwargs)
        finally:
            _BG_RAIL_TOKEN.reset(scope_token)

    @functools.wraps(original_run)
    def _run_conversation(self, *args, **kwargs):
        result = original_run(self, *args, **kwargs)
        token = _BG_RAIL_TOKEN.get()
        if token and isinstance(result, dict):
            final = str(result.get("final_response") or "")
            if final and not result.get("failed"):
                _btw_model_set(token, str(getattr(self, "model", "") or ""))
        return result

    turn_cls._run_background_task_inner = _run_background_task_inner
    agent_cls.run_conversation = _run_conversation
    turn_cls._hermes_wechat_bg_originals = {"task": original_task, "run": original_run}
    return True


def _transport_binding(metadata: Optional[Dict[str, Any]]) -> Optional[str]:
    value = (metadata or {}).get('_hermes_transport_binding_v1')
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('invalid opaque transport observation binding')
    return value


def _owned_transport_binding(adapter: Any, chat_id: str) -> Optional[str]:
    scope = _TRANSPORT_BINDING.get()
    if scope is not None and scope[:3] == (asyncio.current_task(), adapter, str(chat_id)):
        return scope[3]
    return None
_STREAM_BOUNDARY_MODEL: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "hermes_wechat_v021_stream_boundary_model", default=None
)
_TURN_MODELS: Dict[str, tuple[str, float, bool, str]] = {}
_TURN_MODELS_LOCK = threading.RLock()
TURN_MODEL_TTL_SECONDS = 6 * 3600
# Final results are immutable evidence, not a mutable per-chat "last model".
# The account/peer/body digest survives a queued follow-up replacing turn state.
# No response text or credential is retained here. All access shares the lock.
_FINAL_ORIGINS: Dict[tuple[str, str, str], tuple[frozenset[str], float]] = {}
FINAL_ORIGIN_TTL_SECONDS = 300
FINAL_ORIGIN_LIMIT = 256


def _final_origin_key(adapter: Any, chat_id: str, content: Any) -> Optional[tuple[str, str, str]]:
    account = str(getattr(adapter, '_account_id', '') or '')
    body = str(content or '').strip()
    if not account or not chat_id or not body:
        return None
    return (hashlib.sha256(account.encode('utf-8',errors='surrogatepass')).hexdigest(), str(chat_id),
        hashlib.sha256(body.encode('utf-8',errors='surrogatepass')).hexdigest())


def _record_final_origin(adapter: Any, chat_id: str, model: Any, response: Any) -> None:
    key = _final_origin_key(adapter, chat_id, response)
    normalized = _safe_model(model)
    if key is None or normalized == 'hermes':
        return
    now = time.monotonic()
    with _TURN_MODELS_LOCK:
        for old in [k for k, value in _FINAL_ORIGINS.items() if now-value[1] > FINAL_ORIGIN_TTL_SECONDS]:
            _FINAL_ORIGINS.pop(old, None)
        previous = _FINAL_ORIGINS.get(key)
        models = (previous[0] if previous else frozenset()) | {normalized}
        _FINAL_ORIGINS[key] = (frozenset(models), now)
        while len(_FINAL_ORIGINS) > FINAL_ORIGIN_LIMIT:
            _FINAL_ORIGINS.pop(next(iter(_FINAL_ORIGINS)))


def _final_origin(adapter: Any, chat_id: str, content: str) -> Optional[str]:
    key = _final_origin_key(adapter, chat_id, content)
    if key is None:
        return None
    with _TURN_MODELS_LOCK:
        entry = _FINAL_ORIGINS.get(key)
        if entry is None:
            return None
        if time.monotonic()-entry[1] > FINAL_ORIGIN_TTL_SECONDS:
            _FINAL_ORIGINS.pop(key, None)
            return None
        if len(entry[0]) != 1:
            logger.error('Hermes WeChat Enhance: ambiguous final model evidence; refusing last-model inference')
            return 'unknown-model'
        return next(iter(entry[0]))


def _record_final_delivery_shapes(adapter: Any, chat_id: str, model: Any, response: Any) -> None:
    _record_final_origin(adapter, chat_id, model, response)
    if adapter is not None and isinstance(response, str):
        try:
            from gateway.run import _strip_response_attachments_for_direct_send
            visible = _strip_response_attachments_for_direct_send(response, adapter)
        except (ImportError, AttributeError):
            return
        _record_final_origin(adapter, chat_id, model, visible)
MAX_TRANSIENT_DRAIN_RETRIES = 4  # first sustained-failure alert, not a stop
DRAIN_PROBE_DELAY_SECONDS = 45.0  # cadence for errors outside the transient set
DRAIN_REVIVE_DELAY_SECONDS = 2.0  # revive a dead worker soon after enqueue/inbound
DRAIN_BACKOFF_CEILING_SECONDS = 60.0  # hard cap for every retry cadence
# iLink accepts at most this many sends per Weixin Context Token. The send that
# would exceed it is rejected, and retrying cannot fix it: only a fresh inbound
# token (which every inbound message carries, /continue included) can. Counting
# without enforcing this is how one token reached an eleventh send in production.
TOKEN_USE_BUDGET = 10
COOLDOWN_RESUME_JITTER_SECONDS = 0.05

# Per-chat context-window fill captured from the turn result at the runner
# boundary (``last_prompt_tokens`` / ``context_length``), rendered as a compact
# horizontal progress bar in the bubble footer.  The filled part uses Block
# Elements (U+2588 full, U+258F..U+2589 eighth partials) and the unused part is
# plain spaces; a single Unicode range for the fill keeps monospace glyph metrics
# uniform in WeChat inline code.  No trailing cap glyph: the thinnest ``▏``
# stretched the inline-code gray background past the track, so it read as extra
# fill.  The fill is persisted to ``context-fill.json`` so a gateway restart does
# not blank the indicator until a turn re-warms it.  8 cells x 8 eighths = 64
# levels at a constant 8-char width.  HERMES_WECHAT_FOOTER_CONTEXT_BAR=0 disables.
_CONTEXT_FILL: Dict[str, tuple[int, int, float]] = {}
_CONTEXT_FILL_LOCK = threading.RLock()
_CONTEXT_FILL_LOADED = False
_CONTEXT_FILL_SCOPE: "Optional[str]" = None
CONTEXT_FILL_MAX_CHATS = 200
CONTEXT_BAR_CELLS = 8
CONTEXT_BAR_FULL = "█"
CONTEXT_BAR_BLANK = " "
CONTEXT_BAR_PARTIALS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")


def _hermes_home_root() -> Path:
    "Effective Hermes home for THIS context, not for the whole process."
    # Hermes multiplexes profiles through a ContextVar
    # (hermes_constants.set_hermes_home_override) and deliberately does not touch
    # os.environ, which is shared by every thread. Reading the environment alone
    # made every profile read and write the same state file.
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).expanduser()
    except Exception:
        return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()


def _hermes_home_scope() -> str:
    "Stable identity of the current profile home, for cache invalidation."
    try:
        from hermes_constants import get_hermes_home, hermes_home_key
        return str(hermes_home_key(get_hermes_home()) or "")
    except Exception:
        return str(_hermes_home_root())


def _context_fill_path() -> Path:
    root = _hermes_home_root()
    return root / "plugin-data" / "hermes-wechat-enhance" / "context-fill.json"


@contextlib.contextmanager
def _state_file_lock(path: Path):
    "Serialise writers that share one home, best effort and never fatal.",
    # Atomic replace stops torn reads but not last-writer-wins between two writers,
    # so a reader that has not loaded yet can still drop the other side rows.
    # Core runs one gateway per home, so this is defence in depth: a failure to lock
    # must degrade to the previous behaviour instead of losing the update.
    handle = None
    try:
        import fcntl  # POSIX only; Windows keeps the atomic-replace guarantee
    except Exception:
        fcntl = None
    try:
        if fcntl is not None:
            lock_path = path.with_name(path.name + ".lock")
            handle = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    except Exception:
        yield
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


def _load_context_fill() -> None:
    """Restore the last-known per-chat fill so restarts keep the bar visible."""
    global _CONTEXT_FILL_LOADED, _CONTEXT_FILL_SCOPE
    scope = _hermes_home_scope()
    with _CONTEXT_FILL_LOCK:
        if _CONTEXT_FILL_LOADED and _CONTEXT_FILL_SCOPE == scope:
            return
        _CONTEXT_FILL_LOADED = True
        _CONTEXT_FILL_SCOPE = scope
        # Each profile owns its own file, so the map must be rebuilt when the
        # scope changes; otherwise one profile reads another conversation into
        # its own file on the next save.
        _CONTEXT_FILL.clear()
        try:
            raw = json.loads(_context_fill_path().read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        if raw:
            for chat, entry in (raw or {}).items():
                try:
                    used, limit, ts = (list(entry) + [0, 0, 0.0])[:3]
                    used, limit = int(used or 0), int(limit or 0)
                except (TypeError, ValueError):
                    continue
                # Age is not staleness of the reading: context fill does not decay
                # while a chat is idle. Pruning by TTL here blanked the bar for any
                # chat untouched for six hours before the restart, which is the
                # opposite of what persisting the value is for.
                if used > 0 and limit > 0:
                    _CONTEXT_FILL[str(chat)] = (used, limit, float(ts))
                    # The stale mark survives a restart: the reading it describes
                    # did not become current just because the process restarted.
                    stale_flag = 0
                    try:
                        extra = list(entry)[3:4]
                        stale_flag = int(extra[0]) if extra else 0
                    except (TypeError, ValueError):
                        stale_flag = 0
                    if stale_flag:
                        _CONTEXT_FILL_STALE.add(str(chat))


def _save_context_fill() -> None:
    "Persist atomically: a torn file loses every chat reading at once."
    try:
        path = _context_fill_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _CONTEXT_FILL_LOCK, _state_file_lock(path):
            snapshot = {
                k: list(v) + [1 if k in _CONTEXT_FILL_STALE else 0]
                for k, v in _CONTEXT_FILL.items()
            }
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(snapshot), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, path)
    except Exception as exc:
        logger.warning(
            "Hermes WeChat Enhance: could not persist the context bar state (%r); "
            "the footer keeps the in-memory reading", exc,
        )


# Chats whose latest turn produced no reading. Age alone is not staleness: an
# idle conversation keeps the same context, so the only thing worth telling the
# operator is "this number is not from the turn you just had".
_CONTEXT_FILL_STALE: set = set()


def _set_context_fill_stale(chat_id: Any, stale: bool) -> None:
    key = str(chat_id or "")
    if not key:
        return
    with _CONTEXT_FILL_LOCK:
        if stale:
            _CONTEXT_FILL_STALE.add(key)
        else:
            _CONTEXT_FILL_STALE.discard(key)


def context_bar_is_stale(chat_id: str) -> bool:
    "True when the bar shows a value the latest turn could not refresh."
    with _CONTEXT_FILL_LOCK:
        return str(chat_id) in _CONTEXT_FILL_STALE


_CONTEXT_FILL_WARNED: set = set()


def _warn_context_fill_once(chat_id: str, reason: str) -> None:
    """Report each chat's capture failure once per process.

    Silence here is why "the bar disappeared" took three rounds to diagnose: the
    capture returned early and nothing anywhere said so.
    """
    key = (chat_id, reason.split(":", 1)[0])
    if key in _CONTEXT_FILL_WARNED:
        return
    _CONTEXT_FILL_WARNED.add(key)
    # Peer ids are personal identifiers; every other log line in this module
    # writes a digest, so this one must not be the exception.
    peer = hashlib.sha256(chat_id.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    logger.warning(
        "Hermes WeChat Enhance: context bar has no reading for peer=%s (%s); the "
        "footer keeps the last known reading marked with ~ until a turn reports usage",
        peer, reason,
    )


def _resolve_context_reading(result: Any, comp: Any):
    "Return (used, limit) from the turn result and the context engine."
    limit = 0
    if isinstance(result, dict):
        # A dict has no attributes: getattr() here would silently never see
        # result['context_length'], which is exactly the turn where the cache
        # was evicted by a provider fallback and the result is the only source.
        try:
            limit = int(result.get("context_length") or 0)
        except (TypeError, ValueError):
            limit = 0
    if limit <= 0:
        try:
            limit = int(getattr(comp, "context_length", 0) or 0)
        except (TypeError, ValueError):
            limit = 0
    if limit <= 0:
        return None
    candidates = []
    if isinstance(result, dict):
        candidates.append(result.get("last_prompt_tokens"))
    candidates.append(getattr(comp, "last_real_prompt_tokens", 0))
    candidates.append(getattr(comp, "last_prompt_tokens", 0))
    for candidate in candidates:
        try:
            used = int(candidate or 0)
        except (TypeError, ValueError):
            continue
        if used > 0:
            return used, limit
    return None

def _remember_context_fill(chat_id: str, used: Any, limit: Any) -> bool:
    "Store one reading; True when a value was written."
    # The map is loaded lazily for rendering. A process that captures before it
    # ever renders would otherwise save a one-entry snapshot and delete every
    # other chat reading on disk.
    _load_context_fill()
    try:
        used_i = int(used or 0)
        limit_i = int(limit or 0)
    except (TypeError, ValueError):
        return False
    if used_i <= 0 or limit_i <= 0:
        return False
    with _CONTEXT_FILL_LOCK:
        _CONTEXT_FILL[str(chat_id)] = (used_i, limit_i, time.time())
        _prune_context_fill()
    _save_context_fill()
    return True


def _forget_context_fill(chat_id: str) -> bool:
    "Withdraw one chat reading, in memory and on disk. True when one existed."
    _load_context_fill()
    with _CONTEXT_FILL_LOCK:
        if str(chat_id) not in _CONTEXT_FILL:
            _CONTEXT_FILL_STALE.discard(str(chat_id))
            return False
        _CONTEXT_FILL.pop(str(chat_id), None)
        _CONTEXT_FILL_STALE.discard(str(chat_id))
    _save_context_fill()
    return True

def _prune_context_fill() -> None:
    "Bound the map by chat count. Age is never a reason to drop a reading."
    overflow = len(_CONTEXT_FILL) - CONTEXT_FILL_MAX_CHATS
    if overflow <= 0:
        return
    oldest = sorted(_CONTEXT_FILL.items(), key=lambda item: item[1][2])[:overflow]
    for key, _entry in oldest:
        _CONTEXT_FILL.pop(key, None)


def _capture_turn_context_fill(runner: Any, source: Any, session_key: Any, result: Any, chat_id: str) -> None:
    "Record the fill for this turn, and say so once when no reading exists."
    comp = _cached_context_engine(runner, session_key)
    sentinel = 0
    try:
        sentinel = int(getattr(comp, "last_prompt_tokens", 0) or 0)
    except (TypeError, ValueError):
        sentinel = 0
    if sentinel < 0:
        # Compression invalidated the reading. last_real_prompt_tokens still
        # holds the pre-compression fill, so resolving it here would repaint
        # the old ~90% bar on the very bubble that announced the compression.
        # The turn-start path withdraws for the same reason; keep them identical.
        _forget_context_fill(chat_id)
        return
    reading = _resolve_context_reading(result, comp)
    if reading is not None and _remember_context_fill(chat_id, reading[0], reading[1]):
        _set_context_fill_stale(chat_id, False)
        return
    # Hermes persists the real reading on the SessionEntry every turn, so the fill
    # survives a build that reports no usage in the turn result AND a cold agent
    # cache (a provider fallback evicts it). The context window rarely changes, so
    # the last known limit is a safe denominator for that reading.
    entry_tokens = _session_entry_prompt_tokens(runner, session_key)
    if entry_tokens is not None and entry_tokens > 0:
        limit = _known_context_limit(chat_id)
        if limit and _remember_context_fill(chat_id, entry_tokens, limit):
            _set_context_fill_stale(chat_id, False)
            return
    # The turn happened and produced no reading: what the bar shows is now a
    # leftover from an earlier turn, which the operator cannot see from the glyphs.
    _set_context_fill_stale(chat_id, True)
    _warn_context_fill_once(str(chat_id), "no usable reading from the turn result, the engine or the session entry")


def _known_context_limit(chat_id: str) -> int:
    "Return the last known context window for this chat, or 0."
    _load_context_fill()
    with _CONTEXT_FILL_LOCK:
        entry = _CONTEXT_FILL.get(str(chat_id))
    if not entry:
        return 0
    try:
        return int(entry[1] or 0)
    except (TypeError, ValueError, IndexError):
        return 0


def _cached_context_engine(runner: Any, session_key: Any) -> Any:
    "Return the cached agent context engine, or None when it is not reachable."
    try:
        key = str(session_key or "")
        cache = getattr(runner, "_agent_cache", None)
        if not key or not cache:
            return None
        lock = getattr(runner, "_agent_cache_lock", None)
        if lock is not None:
            with lock:
                entry = cache.get(key)
        else:
            entry = cache.get(key)
        agent = entry[0] if isinstance(entry, (tuple, list)) and entry else entry
        return getattr(agent, "context_compressor", None)
    except Exception:
        return None

def _session_entry_prompt_tokens(runner: Any, session_key: Any) -> Any:
    "Return the persisted session-entry reading, or None when unreachable."
    # Core keeps this on the persisted SessionEntry: every completed turn writes
    # the real reading (gateway/run_turn.py:1751), and /compress sets it to 0
    # because the transcript was truncated (slash_commands_session.py:423,444,626).
    # A restart restores the persisted value, so 0 means invalidated rather than
    # lost. None means "cannot tell", which must never trigger a withdrawal.
    try:
        key = str(session_key or "")
        if not key:
            return None
        store = getattr(runner, "session_store", None)
        entries = getattr(store, "_entries", None)
        if not isinstance(entries, dict):
            return None
        lock = getattr(store, "_lock", None)
        if lock is not None:
            with lock:
                entry = entries.get(key)
        else:
            entry = entries.get(key)
        if entry is None:
            return None
        value = getattr(entry, "last_prompt_tokens", None)
        return None if value is None else int(value)
    except Exception:
        return None

def _refresh_context_fill_from_cached_agent(runner: Any, source: Any, session_key: Optional[str] = None) -> None:
    """Seed the footer fill from the live cached agent BEFORE the turn runs.

    ``_remember_context_fill`` only fires at turn end, so an abrupt shrink such
    as ``/compress`` leaves the next turn's bubbles showing the pre-compress
    value.  The cached agent's context compressor already holds the post-
    compress reading (the same one ``/status`` renders), so sample it at turn
    start. SessionSource does not own a session_key: the runner call does.
    A negative usage sentinel invalidates the old snapshot: compression made
    that reading obsolete and no new provider usage is available yet.
    """
    try:
        chat_id = str(getattr(source, "chat_id", "") or "")
        session_key = str(session_key or getattr(source, "session_key", "") or "")
        if not chat_id or not session_key:
            return
        entry_tokens = _session_entry_prompt_tokens(runner, session_key)
        if entry_tokens is not None and entry_tokens <= 0:
            # /compress truncated the transcript or /new reset the session. The
            # stored reading describes a context that no longer exists, and the
            # agent cache is cold in both cases, so this has to be decided before
            # the cache lookup or the bar keeps the pre-reset fill.
            _forget_context_fill(chat_id)
            return
        cache = getattr(runner, "_agent_cache", None)
        if not cache:
            return
        lock = getattr(runner, "_agent_cache_lock", None)
        if lock is not None:
            with lock:
                entry = cache.get(session_key)
        else:
            entry = cache.get(session_key)
        agent = entry[0] if isinstance(entry, tuple) and entry else entry
        comp = getattr(agent, "context_compressor", None)
        if comp is None:
            return
        sentinel = 0
        try:
            sentinel = int(getattr(comp, "last_prompt_tokens", 0) or 0)
        except (TypeError, ValueError):
            sentinel = 0
        if sentinel < 0:
            # Kept contract: a negative reading means the API usage is unknown
            # (compression), and the indicator is withdrawn rather than showing
            # a value the engine just invalidated. tests/test-context-fill-*
            # pin this, so widening it is a product decision, not a bug fix.
            _forget_context_fill(chat_id)
            return
        reading = _resolve_context_reading(None, comp)
        if reading is None:
            return
        if _remember_context_fill(chat_id, reading[0], reading[1]):
            _set_context_fill_stale(chat_id, False)
    except Exception:
        return


def context_bar(chat_id: str) -> str:
    """Return the constant-width context-fill progress bar, or "" when unknown."""
    env = os.environ.get(
        "HERMES_WECHAT_FOOTER_CONTEXT_BAR",
        os.environ.get("HERMES_WECHAT_FOOTER_CONTEXT_PIE", "1"),
    )
    if env.strip().lower() in {"0", "false", "no", "off"}:
        return ""
    _load_context_fill()
    with _CONTEXT_FILL_LOCK:
        entry = _CONTEXT_FILL.get(str(chat_id))
    if not entry:
        return ""
    used, limit, _ts = entry
    ratio = max(0.0, min(1.0, used / limit)) if limit else 0.0
    total = ratio * CONTEXT_BAR_CELLS
    full = int(total)
    sub = round((total - full) * 8)
    if sub >= 8:
        full += 1
        sub = 0
    partial = CONTEXT_BAR_PARTIALS[sub]
    blanks = CONTEXT_BAR_CELLS - full - (1 if partial else 0)
    return CONTEXT_BAR_FULL * full + partial + CONTEXT_BAR_BLANK * blanks


def _decorate_footer(chunk: str, count: int, model: str, chat_id: str) -> str:
    """Assemble the bubble footer: count, model, and optional context bar.

    Every token is wrapped in its own inline-code span, matching the existing
    count/model presentation the user asked to preserve.
    """
    footer = f"`{count}` `{model}`"
    bar = context_bar(chat_id)
    # A very low fill renders as blanks. Appending it would emit an empty
    # inline-code span, which reads as a rendering glitch rather than as
    # "nearly empty", so the bar is omitted until there is something to show.
    if bar.strip():
        if context_bar_is_stale(chat_id):
            # Prefix, not a suffix: the eight cells keep their own width and the
            # marker cannot be mistaken for a glyph inside the track.
            bar = "~" + bar
        footer = f"{footer} `{bar}`"
    return f"{chunk}\n\n---\n\n{footer}"


def normalize_weixin_inbound_reference(
    message: Dict[str, Any],
    *,
    quote_store: Optional["OutboundQuoteStore"] = None,
    account_id: str = "",
    chat_id: str = "",
) -> Dict[str, Any]:
    """Return current text and quoted-message metadata without concatenating them.

    Tencent places the user's newly typed text in ``text_item.text``.  Older
    clients include the quoted bubble in ``ref_msg.message_item``; newer ones
    may send only ``ref_msg.svr_id`` plus a display ``title``.  Both forms are
    real references and must reach optional plugins as structured metadata.
    """
    item_list = message.get("item_list") or []
    for item in item_list:
        if not isinstance(item, dict) or not isinstance(item.get("text_item"), dict):
            continue
        current_text = str((item.get("text_item") or {}).get("text") or "")
        ref = item.get("ref_msg") if isinstance(item.get("ref_msg"), dict) else {}
        ref_item = ref.get("message_item") if isinstance(ref.get("message_item"), dict) else {}
        ref_text = ""
        if ref_item:
            try:
                from gateway.platforms.weixin import _extract_text

                ref_text = str(_extract_text([ref_item]) or "")
            except Exception:
                nested = ref_item.get("text_item") if isinstance(ref_item.get("text_item"), dict) else {}
                ref_text = str(nested.get("text") or "")
        ref_id = str(
            ref_item.get("msg_id")
            or ref_item.get("message_id")
            or ref.get("svr_id")
            or ref.get("message_id")
            or ""
        )
        title = str(ref.get("title") or "")
        cache_hit = False
        if not ref_text and ref_id and quote_store is not None:
            cached = quote_store.get(account_id, chat_id, ref_id)
            if cached:
                ref_text = cached
                cache_hit = True
        return {
            "text": current_text,
            "reference": {
                "present": bool(ref_item or ref_id or title),
                "message_id": ref_id,
                # A title-only quote is a truncated preview, but retaining it
                # is strictly better than downgrading a real quote to a normal
                # chat message. Consumers must require a unique safe match.
                "text": ref_text or title,
                "title": title,
                "type": ref_item.get("type"),
                "cache_hit": cache_hit,
            },
        }
    return {"text": "", "reference": {"present": False, "message_id": "", "text": "", "title": "", "type": None}}


def _apply_inbound_rewrite(message: Dict[str, Any], text: str) -> bool:
    """Replace the user text of an inbound message before core routes it.

    Core's weixin adapter reads the user's text from
    `item["text_item"]["text"]` on entries whose `type` is the text item
    type (1).  Rewrite that field in place; a flat `{"text": ...}` entry is
    still honoured for older fixtures, and a missing text entry is added in
    the shape the adapter actually reads.
    """
    items = message.get("item_list")
    if not isinstance(items, list) or not items:
        message["item_list"] = [{"type": 1, "text_item": {"text": text}}]
        return True
    for item in items:
        if not isinstance(item, dict):
            continue
        text_item = item.get("text_item")
        if item.get("type") == 1 and isinstance(text_item, dict):
            text_item["text"] = text
            return True
    for item in items:
        if isinstance(item, dict) and "text" in item:
            item["text"] = text
            return True
    items.insert(0, {"type": 1, "text_item": {"text": text}})
    return True


async def _emit_inbound_action(adapter: Any, message: Dict[str, Any], normalized: Dict[str, Any]) -> bool:
    """Offer an authorized inbound message to independent optional plugins."""
    reference = normalized.get("reference") if isinstance(normalized.get("reference"), dict) else {}
    current_text = str(normalized.get("text") or "")
    # References are always offered as structured events.  Leading @ commands
    # are also offered so an independently installed plugin can claim its own
    # namespace before the conversational agent sees it. Unknown @ commands
    # deliberately fall through unchanged.
    if not reference.get("present") and not current_text.lstrip().startswith("@"):
        return False
    try:
        from gateway.platforms.weixin import _guess_chat_type
        from gateway.run import _gateway_runner_ref

        sender_id = str(message.get("from_user_id") or "").strip()
        chat_type, chat_id = _guess_chat_type(message, getattr(adapter, "_account_id", ""))
        allowed = adapter._is_group_allowed(chat_id) if chat_type == "group" else adapter._is_dm_intake_allowed(sender_id)
        if not allowed:
            return False
        runner = _gateway_runner_ref()
        hooks = getattr(runner, "hooks", None) if runner is not None else None
        if hooks is None:
            return False
        emitter_version = str(_package_identity().get("version") or "")
        context = {
            "platform": "weixin",
            "authorized": True,
            "authorization_source": "weixin-adapter-allowlist",
            "user_id": sender_id,
            "chat_id": str(chat_id),
            "chat_type": str(chat_type),
            "message_id": str(message.get("message_id") or ""),
            "message": current_text,
            "reference": dict(reference),
            "emitter": INBOUND_EMITTER,
            "emitter_version": emitter_version,
            "contract": INBOUND_CONTRACT,
        }
        results = await hooks.emit_collect("message:inbound", context)
        rewritten = False
        for result in results:
            if not isinstance(result, dict):
                continue
            decision = str(result.get("decision") or "").lower()
            if decision == "rewrite":
                # A plugin may replace the user text with one that carries its
                # own context (an email body, a document) and still let the turn
                # reach the agent, keeping tools and session history.
                replacement = str(result.get("message") or "").strip()
                if replacement and _apply_inbound_rewrite(message, replacement):
                    rewritten = True
                    logger.warning(
                        "Hermes WeChat Enhance: inbound rewritten by %s before routing",
                        str(result.get("source") or "plugin"),
                    )
                continue
            if decision != "handled":
                continue
            response = str(result.get("message") or "").strip()
            if response:
                metadata = {
                    "is_system": True,
                    "model_name": "hermes",
                    "source": str(result.get("source") or "inbound-action"),
                }
                if result.get("delivery_id"):
                    metadata["_delivery_id"] = str(result["delivery_id"])
                await adapter.send(
                    str(chat_id),
                    response,
                    metadata=metadata,
                )
            return True
        if rewritten:
            return False
    except Exception:
        logger.exception("Hermes WeChat Enhance: optional inbound action dispatch failed")
    return False


async def _set_context_token(store: Any, account_id: str, chat_id: str, token: str) -> None:
    """Support both synchronous and asynchronous Hermes token stores."""
    result = store.set(account_id, chat_id, token)
    if inspect.isawaitable(result):
        await result


def _safe_model(value: Any) -> str:
    text = str(value or "").strip().replace("`", "").replace("\r", " ").replace("\n", " ")
    return text[:96] or "hermes"


def _chat_key(account_id: str, chat_id: str) -> str:
    raw = f"{account_id}\0{chat_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _token_fingerprint(context_token: Optional[str]) -> str:
    raw = str(context_token or "<tokenless>").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


_BUDGET_EXHAUSTED_RE = re.compile(r"context token budget exhausted", re.IGNORECASE)
_SESSION_EXPIRED_RE = re.compile(
    r"(?:ret|errcode)\s*=\s*-14\b|session[ _-]?expired|context[ _-]?token[^.]{0,40}(?:expired|invalid)",
    re.IGNORECASE,
)


def _token_blocked_error(error: Any) -> bool:
    """True only for a proven dead context-token session (iLink errcode -14).

    A missing cached token is NOT blocking: core deliberately retries without
    ``context_token`` and iLink accepts tokenless sends (group replies have no
    room-scoped token at all, because core stores tokens under the sender id).
    Only an explicit session expiry pauses the FIFO until a fresh inbound token.
    """
    text = str(error or "")
    return bool(_SESSION_EXPIRED_RE.search(text) or _BUDGET_EXHAUSTED_RE.search(text))


def _budget_guard_reason(next_number: int) -> str:
    """Reason to hold a bubble instead of sending it, or an empty string."""
    try:
        number = int(next_number)
    except (TypeError, ValueError):
        return ""
    if number <= TOKEN_USE_BUDGET:
        return ""
    return "context token budget exhausted (%d used of %d)" % (number - 1, TOKEN_USE_BUDGET)


def _transient_retry_delay(adapter: Any, error: Any, attempt: int) -> Optional[float]:
    """Return a bounded retry delay for transport failures that can self-heal.

    A fresh Weixin Context Token does not clear the adapter's process-wide
    cooldown.  Treating the first cooldown exception as a terminal drain made
    a silent ``/continue`` look ineffective until another inbound message
    happened to arrive.  None only means "not recognised as transient"; the
    caller turns that into a probe cadence instead of a terminal stop.
    """
    message = str(error or "")
    folded = message.casefold()
    transient = any(
        marker in folded
        for marker in (
            "cooldown", "rate limit", "rate-limit", "429", "temporar",
            "timeout", "timed out", "connection reset", "connection aborted",
            # Connectivity / DNS / TLS-connect failures self-heal once the
            # network blip passes.  Production stranded a 5-bubble backlog for
            # ~21 minutes because "Cannot connect to host ... ssl:default"
            # matched none of the markers above and schedule_retry no-opped.
            "cannot connect", "connect to host", "connector", "server disconnected",
            "name or service", "dns", "unreachable", "connection refused",
            "ssl", "eof occurred", "socket", "network",
        )
    )
    if not transient:
        return None
    remaining = 0.0
    getter = getattr(adapter, "_rate_limit_cooldown_remaining", None)
    if callable(getter):
        with suppress(Exception):
            remaining = max(0.0, float(getter() or 0.0))
    match = re.search(r"(?:cooldown[^0-9]*|retry(?:ing)?[^0-9]*)([0-9]+(?:\.[0-9]+)?)\s*s", folded)
    if match:
        remaining = max(remaining, float(match.group(1)))
    if remaining > 0:
        # An explicit cooldown IS the server-mandated backoff; resume right
        # when it expires.  Stacking the exponential floor on top made a
        # 0.01s cooldown wait ~2s, so a silent /continue looked dead.
        return remaining + COOLDOWN_RESUME_JITTER_SECONDS
    # Cap the exponent before the float conversion: 2 ** 1273 raises
    # OverflowError and killed the retry worker, stranding the whole backlog.
    exponent = min(max(0, int(attempt) - 1), 10)
    backoff = min(DRAIN_BACKOFF_CEILING_SECONDS, 2.0 * (2 ** exponent))
    return max(0.05, backoff)


def _drain_delay(adapter: Any, error: Any, attempt: int) -> Optional[float]:
    """Return the delay before the next deferred FIFO drain attempt.

    The queue owns one invariant: while it holds rows it keeps draining, so an
    unrecognised or "permanent"-looking error only changes the cadence, never
    stops the loop.  Production stranded a backlog because a connect failure
    fell outside the classifier and ``schedule_retry`` no-opped.  None is
    reserved for a proven dead session, where only a fresh inbound token helps.
    """
    if _token_blocked_error(error):
        return None
    delay = _transient_retry_delay(adapter, error, attempt)
    if delay is None:
        delay = DRAIN_PROBE_DELAY_SECONDS
    return min(delay, DRAIN_BACKOFF_CEILING_SECONDS)


class BubbleCounterStore:
    """Small atomic JSON store; it never persists raw account, peer, or token values."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._loaded = False
        self._entries: Dict[str, Dict[str, Any]] = {}

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            entries = value.get("entries") if isinstance(value, dict) else None
            if isinstance(entries, dict):
                self._entries = {
                    str(key): dict(entry)
                    for key, entry in entries.items()
                    if isinstance(entry, dict)
                }
        except FileNotFoundError:
            return
        except Exception as exc:
            logger.warning("Hermes WeChat Enhance: bubble counter state unreadable: %s", exc)

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"schema_version": 1, "entries": self._entries}, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def preview(self, account_id: str, chat_id: str, context_token: Optional[str]) -> tuple[int, str]:
        key = _chat_key(account_id, chat_id)
        fingerprint = _token_fingerprint(context_token)
        with self._lock:
            self._load()
            entry = self._entries.get(key)
            if not entry or entry.get("context") != fingerprint:
                entry = {"context": fingerprint, "count": 0}
                self._entries[key] = entry
                self._persist()
            return int(entry.get("count", 0) or 0) + 1, fingerprint

    def commit(
        self,
        account_id: str,
        chat_id: str,
        expected_context: str,
        count: int,
    ) -> bool:
        key = _chat_key(account_id, chat_id)
        with self._lock:
            self._load()
            entry = self._entries.get(key)
            if not entry or entry.get("context") != expected_context:
                return False
            entry["count"] = max(int(entry.get("count", 0) or 0), int(count))
            self._persist()
            return True


class PendingBubbleStore:
    """Durable FIFO of physical Weixin bubbles.

    Queueing at this boundary prevents a partially delivered multi-bubble reply
    from being replayed as one large duplicate.  Raw account and peer IDs are
    hashed in queue rows. A separate private route table retains destination IDs
    for autonomous restart recovery; it contains no credentials or tokens.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.receipts_available = True
        self._initialize()

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS pending_bubbles (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_key TEXT NOT NULL,
                    chat_key TEXT NOT NULL,
                    client_id TEXT NOT NULL UNIQUE,
                    chunk TEXT NOT NULL,
                    model TEXT NOT NULL,
                    enqueued_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS pending_bubbles_fifo
                ON pending_bubbles(account_key, chat_key, seq);
                CREATE TABLE IF NOT EXISTS transport_receipts_v1 (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurrence_id TEXT NOT NULL UNIQUE,
                    account_key TEXT NOT NULL,
                    chat_key TEXT NOT NULL,
                    binding TEXT NOT NULL,
                    client_reference TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    observed_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS transport_receipts_binding
                ON transport_receipts_v1(account_key,chat_key,binding,seq);
                CREATE TABLE IF NOT EXISTS transport_receipt_meta_v1 (
                    name TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transport_withdrawals_v1 (
                    account_key TEXT NOT NULL,
                    chat_key TEXT NOT NULL,
                    binding TEXT NOT NULL,
                    requested_at REAL NOT NULL,
                    PRIMARY KEY(account_key,chat_key,binding)
                );
                CREATE TABLE IF NOT EXISTS pending_routes_v1 (
                    account_key TEXT NOT NULL,
                    chat_key TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    PRIMARY KEY(account_key,chat_key)
                );
                CREATE TABLE IF NOT EXISTS delivery_uncertain_v1 (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_seq INTEGER NOT NULL,
                    account_key TEXT NOT NULL,
                    chat_key TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    chunk TEXT NOT NULL,
                    model TEXT NOT NULL,
                    enqueued_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    observed_at REAL NOT NULL,
                    error TEXT NOT NULL DEFAULT ''
                );
                """
            )
            connection.execute('INSERT OR IGNORE INTO transport_receipt_meta_v1(name,value) VALUES(?,?)',('epoch',secrets.token_hex(32)))
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(pending_bubbles)')}
            if 'transport_binding' not in columns:
                connection.execute('ALTER TABLE pending_bubbles ADD COLUMN transport_binding TEXT')
        with suppress(OSError):
            os.chmod(self.path, 0o600)

    @staticmethod
    def _keys(account_id: str, chat_id: str) -> tuple[str, str]:
        return (_chat_key(account_id, "<account>"), _chat_key(account_id, chat_id))

    def enqueue(self, account_id: str, chat_id: str, client_id: str, chunk: str, model: str, error: str = "", *, binding: Optional[str] = None) -> int:
        account_key, chat_key = self._keys(account_id, chat_id)
        with self._lock, self._connect() as connection:
            pending = connection.execute(
                "SELECT COUNT(*) FROM pending_bubbles WHERE account_key=? AND chat_key=?",
                (account_key, chat_key),
            ).fetchone()[0]
            if int(pending) >= 500:
                raise RuntimeError("durable Weixin queue capacity reached (500)")
            connection.execute(
                "INSERT OR IGNORE INTO pending_bubbles(account_key,chat_key,client_id,chunk,model,enqueued_at,last_error,transport_binding) VALUES(?,?,?,?,?,?,?,?)",
                (account_key, chat_key, str(client_id), str(chunk), _safe_model(model), time.time(), str(error)[:500], binding),
            )
            connection.execute('INSERT OR REPLACE INTO pending_routes_v1 VALUES(?,?,?)',
                               (account_key, chat_key, str(chat_id)))
            owned = connection.execute('SELECT account_key,chat_key,transport_binding FROM pending_bubbles WHERE client_id=?', (str(client_id),)).fetchone()
            if owned and tuple(owned) == (account_key, chat_key, binding):
                self._record_receipt(connection, account_id, chat_id, client_id, binding, 'queued')
            elif binding is not None:
                self.receipts_available = False
            row = connection.execute(
                "SELECT COUNT(*) FROM pending_bubbles WHERE account_key=? AND chat_key=?",
                (account_key, chat_key),
            ).fetchone()
            return int(row[0])

    def _record_receipt(self, connection, account_id, chat_id, client_id, binding, phase):
        if binding is None:
            return
        try:
            if not re.fullmatch(r'[0-9a-f]{64}', binding) or phase not in ('queued','acknowledged','withdrawn'):
                raise ValueError('invalid receipt binding/phase')
            account_key, chat_key = self._keys(account_id, chat_id)
            reference = hashlib.sha256(json.dumps([binding,account_key,chat_key,str(client_id)], separators=(',', ':')).encode()).hexdigest()
            occurrence = hashlib.sha256((reference + ':' + phase).encode()).hexdigest()
            connection.execute('INSERT OR IGNORE INTO transport_receipts_v1(occurrence_id,account_key,chat_key,binding,client_reference,phase,observed_at) VALUES(?,?,?,?,?,?,?)',
                (occurrence,account_key,chat_key,binding,reference,phase,time.time()))
            # This is bounded telemetry, not a complete eternal delivery inventory.
            connection.execute('DELETE FROM transport_receipts_v1 WHERE observed_at < ?', (time.time() - 7 * 86400,))
            connection.execute('DELETE FROM transport_receipts_v1 WHERE seq NOT IN (SELECT seq FROM transport_receipts_v1 ORDER BY seq DESC LIMIT 10000)')
        except Exception:
            # A metadata failure must never retry or replace physical delivery.
            self.receipts_available = False

    def recover_routes(self, account_id, trusted_candidates=()):
        """Recover exact owned routes only; never infer a peer from text/hash.

        Legacy DM candidates come from Core's restored token keys, not tokens.
        Missing legacy group destinations remain visible as unresolved counts.
        """
        account_key = self._keys(account_id, '')[0]
        with self._lock, self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            for chat_id in trusted_candidates:
                keys = self._keys(account_id, chat_id)
                exists = connection.execute('SELECT 1 FROM pending_bubbles WHERE account_key=? AND chat_key=? LIMIT 1', keys).fetchone()
                if exists:
                    connection.execute('INSERT OR IGNORE INTO pending_routes_v1 VALUES(?,?,?)', (*keys, str(chat_id)))
            # Route retention follows pending ownership, not an eternal roster.
            connection.execute('DELETE FROM pending_routes_v1 WHERE NOT EXISTS (SELECT 1 FROM pending_bubbles p WHERE p.account_key=pending_routes_v1.account_key AND p.chat_key=pending_routes_v1.chat_key)')
            rows = connection.execute('SELECT DISTINCT p.chat_key, r.chat_id FROM pending_bubbles p LEFT JOIN pending_routes_v1 r ON p.account_key=r.account_key AND p.chat_key=r.chat_key WHERE p.account_key=?', (account_key,)).fetchall()
            routes, unresolved = [], 0
            for row in rows:
                chat = row['chat_id']
                if isinstance(chat, str) and chat and self._keys(account_id, chat)[1] == row['chat_key']:
                    routes.append(chat)
                else:
                    unresolved += 1
            return routes, unresolved

    def request_withdrawal(self, account_id, chat_id, binding):
        """Trusted host request, not a grant. Preserve the deny across restart."""
        if not isinstance(binding,str) or not re.fullmatch(r'[0-9a-f]{64}',binding):
            raise ValueError('invalid withdrawal binding')
        keys = self._keys(account_id,chat_id)
        with self._lock,self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            exists = connection.execute('SELECT 1 FROM transport_withdrawals_v1 WHERE account_key=? AND chat_key=? AND binding=?',(*keys,binding)).fetchone()
            if exists is None:
                if connection.execute('SELECT COUNT(*) FROM transport_withdrawals_v1').fetchone()[0] >= 10000:
                    raise RuntimeError('withdrawal retention capacity reached; explicit reconciliation required')
                connection.execute('INSERT INTO transport_withdrawals_v1 VALUES(?,?,?,?)',(*keys,binding,time.time()))

    def withdrawal_requested(self, account_id, chat_id, binding):
        if binding is None:
            return False
        with self._lock,self._connect() as connection:
            return connection.execute('SELECT 1 FROM transport_withdrawals_v1 WHERE account_key=? AND chat_key=? AND binding=?',(*self._keys(account_id,chat_id),binding)).fetchone() is not None

    def record_suppressed(self, account_id, chat_id, client_id, binding):
        with self._lock, self._connect() as connection:
            self._record_receipt(connection, account_id, chat_id, client_id, binding, 'withdrawn')

    def withdraw_pending(self, account_id, chat_id, binding):
        keys = self._keys(account_id,chat_id)
        with self._lock,self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if not connection.execute('SELECT 1 FROM transport_withdrawals_v1 WHERE account_key=? AND chat_key=? AND binding=?',(*keys,binding)).fetchone():
                raise RuntimeError('durable withdrawal request required')
            rows = connection.execute('SELECT seq,client_id FROM pending_bubbles WHERE account_key=? AND chat_key=? AND transport_binding=? ORDER BY seq',(*keys,binding)).fetchall()
            for row in rows:
                self._record_receipt(connection,account_id,chat_id,row['client_id'],binding,'withdrawn')
                connection.execute('DELETE FROM pending_bubbles WHERE seq=?',(row['seq'],))
            return len(rows)

    def record_acknowledgement(self, account_id, chat_id, client_id, binding, *, queued_seq=None):
        if binding is None and queued_seq is None:
            return
        try:
            with self._lock, self._connect() as connection:
                self._record_receipt(connection, account_id, chat_id, client_id, binding, 'acknowledged')
                if queued_seq is not None:
                    connection.execute('DELETE FROM pending_bubbles WHERE seq=?', (int(queued_seq),))
        except Exception:
            self.receipts_available = False
            if queued_seq is not None:
                # Preserve the pre-existing drain's queue-removal behavior.
                self.remove(queued_seq)

    @property
    def publisher_epoch(self):
        with self._lock, self._connect() as connection:
            row = connection.execute('SELECT value FROM transport_receipt_meta_v1 WHERE name=?',('epoch',)).fetchone()
        if row is None or not re.fullmatch(r'[0-9a-f]{64}',row['value']):
            raise RuntimeError('transport ledger epoch unavailable')
        return row['value']

    def read_receipts(self, account_id, chat_id, binding, *, after_sequence=0, limit=128):
        if not isinstance(binding, str) or not re.fullmatch(r'[0-9a-f]{64}', binding):
            raise ValueError('invalid receipt binding')
        if type(after_sequence) is not int or after_sequence < 0 or type(limit) is not int or not 1 <= limit <= 1024:
            raise ValueError('invalid receipt page')
        account_key, chat_key = self._keys(account_id, chat_id)
        with self._lock, self._connect() as connection:
            connection.execute('BEGIN')
            epoch = connection.execute('SELECT value FROM transport_receipt_meta_v1 WHERE name=?',('epoch',)).fetchone()
            high_water = connection.execute('SELECT seq FROM sqlite_sequence WHERE name=?',('transport_receipts_v1',)).fetchone()
            rows = connection.execute('SELECT seq,occurrence_id,client_reference,phase,observed_at FROM transport_receipts_v1 WHERE account_key=? AND chat_key=? AND binding=? AND seq>? ORDER BY seq LIMIT ?',
                (account_key,chat_key,binding,after_sequence,limit)).fetchall()
        return {'version':1, 'records':[dict(row) for row in rows],
                'publisher_epoch':epoch['value'] if epoch else None,
                'high_water_sequence':int(high_water['seq']) if high_water else 0,
                'available':self.receipts_available, 'complete_inventory_proven':False,
                'external_delivery_proven':False, 'canonical_quote_mapping_proven':False}

    def peek(self, account_id: str, chat_id: str) -> Optional[Dict[str, Any]]:
        account_key, chat_key = self._keys(account_id, chat_id)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM pending_bubbles WHERE account_key=? AND chat_key=? ORDER BY seq LIMIT 1",
                (account_key, chat_key),
            ).fetchone()
            return dict(row) if row else None

    def remove(self, seq: int) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM pending_bubbles WHERE seq=?", (int(seq),))

    def record_delivery_uncertain(self, account_id: str, chat_id: str, seq: int, error: str) -> bool:
        """Move a bubble whose delivery outcome is unknown to a terminal audit ledger.

        weixin >=2.0.3 distinguishes delivery-unknown from refused sends. The bubble may already
        be in the chat, so it must never be re-sent automatically; keep a bounded audit row for
        explicit operator reconciliation and remove it from the active FIFO.
        """
        account_key, chat_key = self._keys(account_id, chat_id)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM pending_bubbles WHERE seq=? AND account_key=? AND chat_key=?",
                (int(seq), account_key, chat_key),
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                "INSERT INTO delivery_uncertain_v1(original_seq,account_key,chat_key,client_id,chunk,model,enqueued_at,attempts,observed_at,error) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    int(row["seq"]), account_key, chat_key, row["client_id"], row["chunk"],
                    row["model"], row["enqueued_at"], row["attempts"], time.time(), str(error)[:500],
                ),
            )
            connection.execute("DELETE FROM pending_bubbles WHERE seq=?", (int(row["seq"]),))
            connection.execute(
                "DELETE FROM delivery_uncertain_v1 WHERE seq NOT IN (SELECT seq FROM delivery_uncertain_v1 ORDER BY seq DESC LIMIT 1000)"
            )
            return True

    def record_failure(self, seq: int, error: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE pending_bubbles SET attempts=attempts+1,last_error=? WHERE seq=?",
                (str(error)[:500], int(seq)),
            )

    def count(self, account_id: str, chat_id: str) -> int:
        account_key, chat_key = self._keys(account_id, chat_id)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM pending_bubbles WHERE account_key=? AND chat_key=?",
                (account_key, chat_key),
            ).fetchone()
            return int(row[0])

    def total(self) -> int:
        with self._lock, self._connect() as connection:
            return int(connection.execute("SELECT COUNT(*) FROM pending_bubbles").fetchone()[0])


class OutboundQuoteStore:
    """Bounded restart-safe lookup for iLink references that contain only an ID.

    Recent Weixin clients may omit the quoted body and send only ``svr_id``.
    The ID is assigned by the server after an outbound bubble succeeds, so the
    mapping must be captured at the low-level transport response boundary.
    Raw account and conversation identifiers are never persisted.
    """

    RETENTION_SECONDS = 30 * 24 * 3600
    MAX_ROWS_PER_ACCOUNT = 10_000

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._writes = 0
        self._initialize()

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS outbound_quotes (
                    account_key TEXT NOT NULL,
                    chat_key TEXT NOT NULL,
                    server_message_id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(account_key, chat_key, server_message_id)
                );
                CREATE INDEX IF NOT EXISTS outbound_quotes_retention
                ON outbound_quotes(account_key, created_at);
                """
            )
            self._prune(connection)
        with suppress(OSError):
            os.chmod(self.path, 0o600)

    @staticmethod
    def _keys(account_id: str, chat_id: str) -> tuple[str, str]:
        return (_chat_key(account_id, "<account>"), _chat_key(account_id, chat_id))

    def _prune(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            "DELETE FROM outbound_quotes WHERE created_at < ?",
            (time.time() - self.RETENTION_SECONDS,),
        )
        accounts = connection.execute(
            "SELECT DISTINCT account_key FROM outbound_quotes"
        ).fetchall()
        for row in accounts:
            connection.execute(
                """
                DELETE FROM outbound_quotes
                WHERE account_key=? AND rowid NOT IN (
                    SELECT rowid FROM outbound_quotes WHERE account_key=?
                    ORDER BY created_at DESC LIMIT ?
                )
                """,
                (row[0], row[0], self.MAX_ROWS_PER_ACCOUNT),
            )

    def put(self, account_id: str, chat_id: str, server_message_id: str, body: str) -> None:
        if not account_id or not chat_id or not server_message_id or not body:
            return
        account_key, chat_key = self._keys(account_id, chat_id)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO outbound_quotes(account_key,chat_key,server_message_id,body,created_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(account_key,chat_key,server_message_id)
                DO UPDATE SET body=excluded.body,created_at=excluded.created_at
                """,
                (account_key, chat_key, str(server_message_id), str(body), time.time()),
            )
            self._writes += 1
            if self._writes % 100 == 0:
                self._prune(connection)

    def get(self, account_id: str, chat_id: str, server_message_id: str) -> str:
        if not account_id or not chat_id or not server_message_id:
            return ""
        account_key, chat_key = self._keys(account_id, chat_id)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT body FROM outbound_quotes
                WHERE account_key=? AND chat_key=? AND server_message_id=?
                  AND created_at>=?
                """,
                (account_key, chat_key, str(server_message_id), time.time() - self.RETENTION_SECONDS),
            ).fetchone()
            return str(row[0]) if row else ""


def _install_outbound_quote_capture(adapter: Any, store: OutboundQuoteStore) -> bool:
    """Capture server-assigned iLink IDs without patching Hermes source files."""
    try:
        import gateway.platforms.weixin as weixin_module
    except ImportError:
        return False
    low_level = getattr(weixin_module, "_send_message", None)
    if not callable(low_level):
        return False

    registry = getattr(weixin_module, "_hermes_wechat_quote_registry", None)
    if not isinstance(registry, dict):
        registry = {}
        setattr(weixin_module, "_hermes_wechat_quote_registry", registry)
    token = str(getattr(adapter, "_token", "") or "")
    if token:
        registry[hashlib.sha256(token.encode()).hexdigest()] = (
            str(getattr(adapter, "_account_id", "")), store
        )

    if getattr(weixin_module, "_hermes_wechat_quote_capture_installed", False):
        return True
    original = low_level
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def captured_send_message(*args: Any, **kwargs: Any):
        response = await original(*args, **kwargs)
        try:
            bound = signature.bind_partial(*args, **kwargs)
            token_value = str(bound.arguments.get("token") or "")
            chat_id = str(bound.arguments.get("to") or "")
            body = str(bound.arguments.get("text") or "")
            server_id = ""
            if isinstance(response, dict):
                server_id = str(response.get("message_id") or response.get("msg_id") or "")
            else:
                server_id = str(getattr(response, "message_id", "") or "")
            owner = registry.get(hashlib.sha256(token_value.encode()).hexdigest())
            if owner and server_id:
                owner[1].put(owner[0], chat_id, server_id, body)
        except Exception:
            logger.exception("Hermes WeChat Enhance: outbound quote cache write failed")
        return response

    setattr(weixin_module, "_send_message", captured_send_message)
    setattr(weixin_module, "_hermes_wechat_quote_capture_installed", True)
    setattr(weixin_module, "_hermes_wechat_quote_capture_original", original)
    return True


def _response_signature(value: Any) -> str:
    """Stable prefix used only to bind an agent:end result to its final send."""
    return str(value or "").strip()[:500]


def _delivery_shaped_response(platform_obj: Any, response: Any) -> Any:
    """Return ``response`` as the platform will physically deliver it.

    Weixin does not surface raw agent text: core rewrites secrets and provider
    errors before send (``_gateway_surface_passes_raw_text`` is False), so the
    provenance signature recorded at the runner boundary must be the sanitized
    body that actually reaches the footer.  Recording the raw text instead made
    the prefix match fail whenever redaction altered the first 500 chars, and the
    genuine model final fell back to ``hermes``.  Falls back to the raw value if
    the core sanitizer is unavailable so provenance still binds on prefix match.
    """
    try:
        from gateway.run import _sanitize_gateway_final_response
    except (ImportError, AttributeError):
        return response
    try:
        return _sanitize_gateway_final_response(platform_obj, response)
    except Exception:
        return response


def _remember_model(
    chat_id: str,
    model: Any,
    *,
    completed: bool = False,
    response: Any = "",
) -> None:
    normalized = _safe_model(model)
    if not chat_id or normalized == "hermes":
        return
    with _TURN_MODELS_LOCK:
        _TURN_MODELS[str(chat_id)] = (
            normalized,
            time.time(),
            completed,
            _response_signature(response) if completed else "",
        )


def register_turn_model(context: Dict[str, Any]) -> None:
    """Refresh the actual model at ``agent:end`` (including provider fallback)."""
    if str(context.get("platform") or "").lower() != "weixin":
        return
    chat_id = str(context.get("chat_id") or "").strip()
    model = (
        context.get("model_name")
        or context.get("model")
        or context.get("resolved_model")
        or context.get("routed_model")
    )
    response = (
        context.get("response")
        or context.get("final_response")
        or context.get("content")
        or ""
    )
    _remember_model(chat_id, model, completed=True, response=response)


def _peek_turn_model(chat_id: str) -> Optional[tuple[str, bool, str]]:
    with _TURN_MODELS_LOCK:
        entry = _TURN_MODELS.get(str(chat_id))
        if not entry:
            return None
        model, updated_at, completed, response = entry
        if time.time() - updated_at > TURN_MODEL_TTL_SECONDS:
            _TURN_MODELS.pop(str(chat_id), None)
            return None
        return model, completed, response


def _is_system(metadata: Dict[str, Any]) -> bool:
    if metadata.get("is_system") is True:
        return True
    actor = str(metadata.get("actor") or "").strip().lower()
    if actor in {"system", "hermes"}:
        return True
    source = str(metadata.get("source") or metadata.get("_delivery_source") or "").lower()
    return any(tag in source for tag in ("startup-ready", "system", "lifecycle"))


def _matches_completed_response(content: str, signature: str) -> bool:
    candidate = str(content or "").strip()
    signature = str(signature or "").strip()
    if not candidate or not signature:
        return False
    return candidate.startswith(signature) or signature.startswith(candidate)


def _resolve_model(
    chat_id: str,
    content: str,
    metadata: Optional[Dict[str, Any]],
    *, adapter: Any = None,
) -> tuple[str, bool]:
    meta = dict(metadata or {})
    if _is_system(meta):
        return "hermes", False
    explicit = next(
        (
            meta.get(key)
            for key in ("model_name", "resolved_model", "routed_model", "model")
            if meta.get(key)
        ),
        None,
    )
    if explicit:
        return _safe_model(explicit), False
    rail_token = _BTW_RAIL_TOKEN.get() or _BG_RAIL_TOKEN.get()
    if rail_token:
        rail_model = _btw_model_get(rail_token)
        if rail_model:
            return _safe_model(rail_model), False
    # Hermes' stream consumer has one exceptional fallback rail for text that
    # precedes an approval/clarification prompt.  That rail calls adapter.send
    # without forwarding the consumer metadata.  patch_stream_consumer scopes
    # the already-proven model origin across that exact call, avoiding both a
    # false ``hermes`` footer and the unsafe chat-wide model inference that used
    # to mislabel approval/progress/lifecycle messages.
    boundary_model = _STREAM_BOUNDARY_MODEL.get()
    if boundary_model:
        return _safe_model(boundary_model), False
    final_model = _final_origin(adapter, chat_id, content)
    if final_model is not None:
        return final_model, True
    if str(meta.get('actor') or '').lower() == 'model':
        logger.error('Hermes WeChat Enhance: model output has no model provenance')
        return 'unknown-model', False
    # Unmarked sends are Hermes-owned control traffic by default.  The sole
    # exception is the completed agent result: agent:end supplies both the
    # actual fallback-aware model and a response prefix, which must match the
    # outgoing body.  This prevents approvals, progress heartbeats, command
    # confirmations, errors, and lifecycle notices from borrowing a chat-wide
    # model merely because an agent turn happens to be active.
    pending = _peek_turn_model(chat_id)
    if pending and pending[1] and _matches_completed_response(content, pending[2]):
        return _safe_model(pending[0]), True
    return "hermes", False


def patch_stream_consumer() -> bool:
    """Attach the routed model only to Hermes' model-output transport.

    ``GatewayStreamConsumer`` is the structural boundary for streamed model
    deltas and interim assistant commentary.  Gateway approvals, busy/progress
    notices, command acknowledgements, errors, and lifecycle messages bypass
    this constructor, so they remain conservatively Hermes-owned.
    """
    try:
        from gateway.stream_consumer import GatewayStreamConsumer
    except (ImportError, AttributeError):
        return False
    installed = False

    def bind_origin(consumer: Any, model: Any) -> None:
        """Bind proven model provenance to one concrete stream consumer.

        The consumer is the stable delivery object for a turn, including a
        mid-run ``/steer``.  Keep the provenance on that object instead of
        relying on the mutable per-chat registry at send time.  Re-applying it
        to metadata also survives core paths that rebuild the metadata dict.
        """
        normalized = _safe_model(model)
        if normalized == "hermes":
            return
        setattr(consumer, "_hermes_wechat_model_origin", normalized)
        metadata = dict(getattr(consumer, "metadata", None) or {})
        metadata.update({"actor": "model", "model_name": normalized})
        consumer.metadata = metadata

    if not getattr(GatewayStreamConsumer, "_hermes_wechat_model_origin_v1", False):
        original_init = GatewayStreamConsumer.__init__

        @functools.wraps(original_init)
        def wrapped(self: Any, *args: Any, **kwargs: Any) -> None:
            adapter = kwargs.get("adapter") or (args[0] if args else None)
            chat_id = kwargs.get("chat_id") or (args[1] if len(args) > 1 else "")
            name = str(getattr(adapter, "name", "") or "").lower()
            pending = None
            if "weixin" in name:
                pending = _peek_turn_model(str(chat_id))
                if pending and not pending[1]:
                    metadata = dict(kwargs.get("metadata") or {})
                    metadata.update({"actor": "model", "model_name": pending[0]})
                    kwargs["metadata"] = metadata
            original_init(self, *args, **kwargs)
            if "weixin" in name and pending and not pending[1]:
                bind_origin(self, pending[0])

        GatewayStreamConsumer.__init__ = wrapped
        GatewayStreamConsumer._hermes_wechat_model_origin_v1 = True
        installed = True

    # Every ordinary/fallback/final stream rail obtains its metadata through
    # this method.  Make the consumer-owned provenance authoritative here so a
    # steer, boundary transition, or core metadata rebuild cannot silently
    # downgrade model prose to the fail-closed ``hermes`` label.
    metadata_method = getattr(GatewayStreamConsumer, "_metadata_for_send", None)
    if (
        callable(metadata_method)
        and not getattr(GatewayStreamConsumer, "_hermes_wechat_send_origin_v1", False)
    ):
        @functools.wraps(metadata_method)
        def wrapped_metadata(self: Any, *args: Any, **kwargs: Any) -> Any:
            value = metadata_method(self, *args, **kwargs)
            model = getattr(self, "_hermes_wechat_model_origin", None)
            if not model:
                return value
            metadata = dict(value or {})
            metadata.update({"actor": "model", "model_name": _safe_model(model)})
            return metadata

        GatewayStreamConsumer._metadata_for_send = wrapped_metadata
        GatewayStreamConsumer._hermes_wechat_send_origin_v1 = True
        installed = True

    # Hermes v0.21's approval/clarification boundary has a fallback send rail
    # that intentionally lives outside the ordinary _send_or_edit path.  Core
    # currently omits metadata on that one adapter.send call.  Carry provenance
    # in a task-local scope around the boundary rather than guessing from text
    # or borrowing the last model for the whole chat.
    boundary_method = getattr(GatewayStreamConsumer, "_finalize_boundary_stream", None)
    if (
        callable(boundary_method)
        and not getattr(GatewayStreamConsumer, "_hermes_wechat_boundary_origin_v2", False)
    ):
        @functools.wraps(boundary_method)
        async def wrapped_boundary(self: Any, *args: Any, **kwargs: Any) -> Any:
            metadata = dict(getattr(self, "metadata", None) or {})
            actor = str(metadata.get("actor") or "").strip().lower()
            model = next(
                (
                    metadata.get(key)
                    for key in ("model_name", "resolved_model", "routed_model", "model")
                    if metadata.get(key)
                ),
                None,
            )
            if actor != "model" or not model:
                return await boundary_method(self, *args, **kwargs)
            token = _STREAM_BOUNDARY_MODEL.set(_safe_model(model))
            try:
                return await boundary_method(self, *args, **kwargs)
            finally:
                _STREAM_BOUNDARY_MODEL.reset(token)

        GatewayStreamConsumer._finalize_boundary_stream = wrapped_boundary
        GatewayStreamConsumer._hermes_wechat_boundary_origin_v2 = True
        installed = True

    return installed


def _iter_context_adapters(context: Optional[Dict[str, Any]]) -> Iterable[Any]:
    if not isinstance(context, dict):
        return []
    seen: set[int] = set()
    result = []
    for collection in (context.get("adapters"), context.get("_profile_adapters")):
        if not isinstance(collection, dict):
            continue
        for key, adapter in collection.items():
            key_value = str(getattr(key, "value", key) or "").lower()
            name = str(getattr(adapter, "name", "") or "").lower()
            if key_value != "weixin" and "weixin" not in name:
                continue
            if id(adapter) not in seen:
                seen.add(id(adapter))
                result.append(adapter)
    return result


def patch_gateway_runner(runner: Any) -> bool:
    """Capture the selected turn model before any interim Weixin bubble is sent.

    ``agent:end`` is too late for commentary/tool-boundary bubbles.  The gateway
    resolves the effective per-session model before creating its stream consumer,
    so this boundary is both early enough and aware of /model and channel routes.
    The final hook refreshes the value if provider fallback changed the model.
    """
    if runner is None or getattr(runner, "_hermes_wechat_model_route_v4", False):
        return False
    original_resolve = getattr(runner, "_resolve_session_agent_runtime", None)
    original_run = getattr(runner, "_run_agent_inner", None)
    if not callable(original_resolve):
        logger.warning(
            "Hermes WeChat Enhance: gateway runner has no _resolve_session_agent_runtime; "
            "model provenance and the context bar stay off for this runner"
        )
        return False
    if not callable(original_run):
        # The model tag survives through _resolve_session_agent_runtime, so this
        # only kills the per-turn boundaries (context fill). Failing silently here
        # is what made the missing bar look like a rendering bug.
        logger.warning(
            "Hermes WeChat Enhance: gateway runner has no _run_agent_inner; "
            "the context bar cannot capture usage on this runner (model tags still work)"
        )

    @functools.wraps(original_resolve)
    def wrapped(*args: Any, **kwargs: Any):
        resolved = original_resolve(*args, **kwargs)
        source = kwargs.get("source")
        if source is None:
            source = next(
                (value for value in args if hasattr(value, "chat_id") and hasattr(value, "platform")),
                None,
            )
        platform_obj = getattr(source, "platform", "")
        platform = str(getattr(platform_obj, "value", platform_obj) or "").lower()
        if platform == "weixin" and isinstance(resolved, tuple) and resolved:
            _remember_model(str(getattr(source, "chat_id", "") or ""), resolved[0])
        return resolved

    runner._resolve_session_agent_runtime = wrapped
    # ``agent:end`` is emitted from the worker thread and scheduled onto the
    # gateway loop. On a fast non-streaming Weixin turn, the normal final send
    # can beat that hook and arrive without model metadata. Record the completed
    # result synchronously at the runner boundary instead. The result contains
    # the actual post-fallback model selected by Hermes, so this is provenance,
    # not a chat-wide last-model guess.
    if callable(original_run):
        @functools.wraps(original_run)
        async def wrapped_run(*args: Any, **kwargs: Any):
            # original_run is already bound to runner. args[0] is the message,
            # never self. Bind its actual signature for keyword/positional calls.
            try:
                call = inspect.signature(original_run).bind_partial(*args, **kwargs).arguments
            except (TypeError, ValueError):
                call = kwargs
            source = kwargs.get("source")
            if source is None:
                source = next(
                    (value for value in args if hasattr(value, "chat_id") and hasattr(value, "platform")),
                    None,
                )
            platform_obj = getattr(source, "platform", "")
            platform = str(getattr(platform_obj, "value", platform_obj) or "").lower()
            if platform == "weixin":
                _refresh_context_fill_from_cached_agent(runner, source, call.get("session_key"))
            result = await original_run(*args, **kwargs)
            if platform == "weixin" and isinstance(result, dict):
                chat_id = str(getattr(source, "chat_id", "") or "")
                pending = _peek_turn_model(chat_id)
                model = (
                    result.get("model_name")
                    or result.get("model")
                    or result.get("resolved_model")
                    or result.get("routed_model")
                    or (pending[0] if pending else None)
                )
                response = result.get("final_response") or result.get("response") or ""
                response = _delivery_shaped_response(platform_obj, response)
                _remember_model(chat_id, model, completed=True, response=response)
                _capture_turn_context_fill(
                    runner, source, call.get("session_key"), result, chat_id
                )
            return result

        runner._run_agent_inner = wrapped_run
    runner._hermes_wechat_model_route_v4 = True
    return True


def patch_turn_runner_status() -> bool:
    """Mark only direct model-commentary fallback sends as model-authored.

    Weixin cannot edit ordinary messages, so Hermes may fail to construct a
    stream consumer and route ``interim_assistant_cb`` through
    ``TurnRunner._send_status_text``. That method also carries real system
    status traffic, so patching every call would recreate the old "everything
    is the model" defect. The callback supplies a stable semantic call-site
    label; use that structural signal and leave every other status send alone.
    """
    try:
        from gateway.run_turn_runner import TurnRunner
    except (ImportError, AttributeError):
        return False
    installed = False
    original = getattr(TurnRunner, "_send_status_text", None)
    if not callable(original):
        return installed

    if not getattr(TurnRunner, "_hermes_wechat_interim_origin_v1", False):
        @functools.wraps(original)
        def wrapped(self: Any, text: str, metadata: Any, log_message: str) -> Any:
            ctx = getattr(self, "_ctx", None)
            source = getattr(ctx, "source", None)
            platform_obj = getattr(source, "platform", "")
            platform = str(getattr(platform_obj, "value", platform_obj) or "").lower()
            if platform == "weixin" and log_message == "interim_assistant_callback scheduling error":
                chat_id = str(getattr(source, "chat_id", "") or "")
                pending = _peek_turn_model(chat_id)
                if pending:
                    metadata = dict(metadata or {})
                    metadata.update({"actor": "model", "model_name": pending[0]})
            return original(self, text, metadata, log_message)

        TurnRunner._send_status_text = wrapped
        TurnRunner._hermes_wechat_interim_origin_v1 = True
        installed = True

    # ``TurnRunner._finish_stream_consumer`` is the last synchronous boundary
    # before the authoritative final response is queued to the stream consumer.
    # Update the consumer with the post-fallback model here; _run_agent_inner
    # and agent:end both occur after this boundary and are too late for a fast
    # final send.
    finish = getattr(TurnRunner, "_finish_stream_consumer", None)
    if callable(finish) and not getattr(TurnRunner, "_hermes_wechat_final_origin_v2", False):
        @functools.wraps(finish)
        def wrapped_finish(self: Any, result: Any, agent_history: Any, stream_consumer: Any) -> Any:
            # This boundary is reached before BOTH stream finalization and the
            # queued-follow-up first-response send. _run_agent_inner/agent:end
            # can occur after that send and cannot establish its provenance.
            ctx = getattr(self, '_ctx', None)
            source = getattr(ctx, 'source', None)
            platform_obj = getattr(source, 'platform', '')
            platform = str(getattr(platform_obj, 'value', platform_obj) or '').lower()
            holder = getattr(ctx, 'agent_holder', None) or []
            agent = holder[0] if holder else None
            origin = None
            if (platform == 'weixin' and isinstance(result, dict)
                    and not result.get('failed') and not result.get('interrupted')
                    and result.get('completed') is not False):
                model = getattr(agent, 'model', None) or result.get('model') or result.get('model_name')
                body = result.get('final_response')
                if model and isinstance(body, str) and body.strip() and body != '(empty)':
                    adapter = (getattr(ctx, '_status_adapter', None) or getattr(ctx, '_live_status_adapter', None)
                               or getattr(self, 'adapter', None))
                    if adapter is None:
                        owner = getattr(self, '_runner', None)
                        resolve = getattr(owner, '_delivery_adapter_for', None)
                        if callable(resolve): adapter = resolve(source)
                    chat_id = str(getattr(source, 'chat_id', '') or '')
                    origin = (adapter, chat_id, model, platform_obj)
                    _record_final_delivery_shapes(adapter, chat_id, model, _delivery_shaped_response(platform_obj, body))
            if stream_consumer is not None:
                ctx = getattr(self, "_ctx", None)
                source = getattr(ctx, "source", None)
                platform_obj = getattr(source, "platform", "")
                platform = str(getattr(platform_obj, "value", platform_obj) or "").lower()
                if platform == "weixin":
                    agent_holder = getattr(ctx, "agent_holder", None) or []
                    agent = agent_holder[0] if agent_holder else None
                    model = (
                        getattr(agent, "model", None)
                        or (result.get("model") if isinstance(result, dict) else None)
                        or getattr(stream_consumer, "_hermes_wechat_model_origin", None)
                    )
                    normalized = _safe_model(model)
                    if normalized != "hermes":
                        setattr(stream_consumer, "_hermes_wechat_model_origin", normalized)
                        metadata = dict(getattr(stream_consumer, "metadata", None) or {})
                        metadata.update({"actor": "model", "model_name": normalized})
                        stream_consumer.metadata = metadata
            value = finish(self, result, agent_history, stream_consumer)
            if origin is not None:
                adapter, chat_id, model, platform_obj = origin
                # Core can canonicalize media paths inside finish(). Bind its
                # actual rewritten body too, before a queued first send runs.
                _record_final_delivery_shapes(adapter, chat_id, model,
                    _delivery_shaped_response(platform_obj, result.get('final_response')))
            return value

        TurnRunner._finish_stream_consumer = wrapped_finish
        TurnRunner._hermes_wechat_final_origin_v1 = True
        TurnRunner._hermes_wechat_final_origin_v2 = True
        installed = True
    return installed


def _counter_path() -> Path:
    root = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
    return root / "plugin-data" / "hermes-wechat-enhance" / "bubble-counters.json"


def _queue_path() -> Path:
    root = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
    return root / "plugin-data" / "hermes-wechat-enhance" / "send-queue.sqlite3"


def _quote_cache_path() -> Path:
    root = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
    return root / "plugin-data" / "hermes-wechat-enhance" / "quote-cache.sqlite3"


def _package_identity() -> Dict[str, str]:
    "What this process actually loaded: manifest version and file path."
    # The marker alone cannot tell two releases apart, and a shell that installed a
    # new tree says nothing about the module the running gateway imported.
    version = ""
    package_dir = Path(__file__).resolve().parent
    for candidate in (package_dir.parent / "plugin.yaml", package_dir / "plugin.yaml"):
        try:
            for line in candidate.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("version:"):
                    version = line.split(":", 1)[1].strip().strip("\"'")
                    break
        except Exception:
            continue
        if version:
            break
    return {"version": version, "package_file": str(Path(__file__).resolve())}


def refresh_queue_status(adapter: Any) -> None:
    """Recompute the pending count for a single adapter, cheaply."""
    refresh_runtime_status({"adapters": {"weixin": adapter}})


def refresh_runtime_status(context: Optional[Dict[str, Any]] = None) -> None:
    """Refresh live queue observability after startup or an inbound drain."""
    path = _queue_path().parent / "runtime-status.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except Exception:
        value = {}
    adapters = list(_iter_context_adapters(context)) if context else []
    total = 0
    for adapter in adapters:
        queue = getattr(adapter, "_hermes_wechat_v021_pending_queue", None)
        if queue is not None:
            with suppress(Exception):
                total += int(queue.total())
    if not adapters:
        # No live adapter in hand (startup, or a caller that has none): read the
        # durable queue instead of reporting a confident zero. A status file that
        # says 0 while three bubbles sit on disk is worse than no status file.
        with suppress(Exception):
            total = int(PendingBubbleStore(_queue_path()).total())
    value["pending_bubbles"] = total
    value.update(_package_identity())
    value["recorded_at"] = time.time()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with suppress(OSError):
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception as exc:
        logger.warning("Hermes WeChat Enhance: runtime receipt refresh failed: %s", exc)


def _normalize_transport_markdown(content: Any) -> str:
    """Normalize Markdown blocks without inserting display-width newlines.

    Weixin performs visual wrapping itself. Hermes v0.21's copy-friendly
    formatter hard-wraps long source lines before delivery, but source
    newlines are semantic Markdown breaks in Weixin. That splits list items
    and even ``[label](url)`` tokens into visibly separated paragraphs.
    Preserve logical lines and leave visual wrapping to the client.
    """
    text = "" if content is None else str(content)
    try:
        from gateway.platforms.weixin import _normalize_markdown_blocks

        return _normalize_markdown_blocks(text)
    except (ImportError, AttributeError):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        output = []
        previous_blank = False
        for raw in text.splitlines():
            line = raw.rstrip()
            blank = not line.strip()
            if blank and previous_blank:
                continue
            output.append("" if blank else line)
            previous_blank = blank
        return "\n".join(output).strip()


def patch_adapter(adapter: Any) -> bool:
    if getattr(adapter, "_hermes_wechat_v021_bubble_footer_v1", False):
        return False
    required = (
        "send", "format_message", "_send_text_chunk", "_split_text", "_process_message",
        "_token_store", "_account_id", "_dedup",
    )
    missing = [name for name in required if not hasattr(adapter, name)]
    if missing:
        raise RuntimeError(f"unsupported WeixinAdapter; missing: {', '.join(missing)}")

    original_send = adapter.send
    original_format_message = adapter.format_message
    original_send_text_chunk = adapter._send_text_chunk
    original_split_text = adapter._split_text
    original_process_message = adapter._process_message
    original_send_file = getattr(adapter, "_send_file", None)
    store = BubbleCounterStore(_counter_path())
    queue = PendingBubbleStore(_queue_path())
    quote_store = OutboundQuoteStore(_quote_cache_path())
    quote_capture = _install_outbound_quote_capture(adapter, quote_store)
    locks: Dict[str, asyncio.Lock] = {}
    retry_tasks: Dict[str, asyncio.Task[Any]] = {}
    retry_deadlines: Dict[str, float] = {}

    def ensure_drainer(
        _self: Any,
        chat_id: str,
        *,
        delay: float = 0.0,
        reason: str = "backlog",
        preempt: bool = False,
    ) -> bool:
        """Guarantee a live FIFO drain worker for this peer while rows exist.

        Enqueue, inbound, startup recovery and the worker itself all call this,
        so a dead worker is replaced without waiting for a lucky inbound.  The
        queue row is the source of truth: a failed send never removes it, so
        reviving a worker can never duplicate or drop a bubble.
        """
        key = str(chat_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                return False
        wanted = loop.time() + max(0.0, float(delay))
        current = retry_tasks.get(key)
        if current is not None and not current.done():
            existing = retry_deadlines.get(key)
            # Preemption is reserved for an explicit cooldown that expires
            # sooner than the sleeping worker.  A worker that is actively
            # draining has a deadline already in the past, so this never
            # cancels a physical send in progress.
            if not preempt or existing is None or wanted >= existing - 1e-3:
                return True
            current.cancel()

        async def retry_worker() -> None:
            attempt = 0
            pending_left = 0
            paused_for_token = False
            cancelled = False
            wait_for = max(0.0, float(delay))
            try:
                # The queue owns one invariant: while it is non-empty it keeps
                # trying to drain itself, with no dependence on any inbound
                # message.  A failed bubble stays in place (record_failure only
                # bumps ``attempts``; ``client_id`` is UNIQUE and enqueue is
                # INSERT OR IGNORE, so a retry can never duplicate a row) and a
                # successful send is the only thing that dequeues it — so an
                # unbounded loop cannot accumulate duplicates.  Backoff is capped
                # at DRAIN_BACKOFF_CEILING_SECONDS so a rate-limited or down
                # endpoint is probed at a bounded cadence; an explicit cooldown
                # resumes fast instead of waiting for the ceiling.
                while True:
                    attempt += 1
                    retry_deadlines[key] = loop.time() + wait_for
                    if wait_for > 0:
                        await asyncio.sleep(wait_for)
                    account_id = str(getattr(_self, "_account_id", ""))
                    try:
                        pending_left = int(await asyncio.to_thread(queue.count, account_id, key))
                    except Exception:
                        logger.exception(
                            "Hermes WeChat Enhance: deferred FIFO queue.count failed peer=%s; assuming backlog",
                            hashlib.sha256(key.encode()).hexdigest()[:12],
                        )
                        pending_left = 1
                    if pending_left <= 0:
                        return
                    try:
                        result = await drain_pending(_self, key)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # A crash inside drain must not kill the wakeup: the row
                        # is still queued, so keep probing at the capped cadence.
                        logger.exception(
                            "Hermes WeChat Enhance: deferred FIFO drain crashed peer=%s",
                            hashlib.sha256(key.encode()).hexdigest()[:12],
                        )
                        result = {
                            "ok": False,
                            "pending": pending_left,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    pending_left = int(result.get("pending", pending_left) or 0)
                    if bool(result.get("ok")) or pending_left <= 0:
                        if int(result.get("sent", 0)):
                            logger.warning(
                                "Hermes WeChat Enhance: deferred FIFO retry recovered peer=%s sent=%d attempts=%d",
                                hashlib.sha256(key.encode()).hexdigest()[:12],
                                int(result.get("sent", 0)),
                                attempt,
                            )
                        return
                    wait_for = _drain_delay(_self, result.get("error"), attempt + 1)
                    if wait_for is None:
                        # Session expired: the stored token is dead and only a
                        # fresh inbound refreshes it.  The row stays queued.
                        paused_for_token = True
                        logger.warning(
                            "Hermes WeChat Enhance: deferred FIFO paused until fresh inbound token peer=%s pending=%d error=%s",
                            hashlib.sha256(key.encode()).hexdigest()[:12],
                            pending_left,
                            str(result.get("error"))[:200],
                        )
                        return
                    if attempt == MAX_TRANSIENT_DRAIN_RETRIES or attempt % 20 == 0:
                        logger.warning(
                            "Hermes WeChat Enhance: deferred FIFO still pending after %d attempts peer=%s pending=%d; continuing with capped backoff (ceiling=%.0fs, reason=%s)",
                            attempt,
                            hashlib.sha256(key.encode()).hexdigest()[:12],
                            pending_left,
                            DRAIN_BACKOFF_CEILING_SECONDS,
                            reason,
                        )
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception:
                logger.exception("Hermes WeChat Enhance: deferred FIFO retry crashed")
            finally:
                if retry_tasks.get(key) is asyncio.current_task():
                    retry_tasks.pop(key, None)
                    retry_deadlines.pop(key, None)
                    if not cancelled and not paused_for_token and pending_left > 0:
                        # Unforeseen exit while rows remain: replace the worker
                        # instead of leaving the queue without a wakeup.
                        with suppress(Exception):
                            ensure_drainer(
                                _self,
                                key,
                                delay=DRAIN_PROBE_DELAY_SECONDS,
                                reason="worker re-arm",
                            )

        retry_deadlines[key] = wanted
        retry_tasks[key] = asyncio.create_task(
            retry_worker(), name=f"hermes-wechat-fifo-retry-{hashlib.sha256(key.encode()).hexdigest()[:8]}"
        )
        return True

    def schedule_retry(_self: Any, chat_id: str, error: Any) -> bool:
        first_delay = _drain_delay(_self, error, 1)
        if first_delay is None:
            logger.warning(
                "Hermes WeChat Enhance: deferred FIFO waits for fresh inbound token peer=%s error=%s",
                hashlib.sha256(str(chat_id).encode()).hexdigest()[:12],
                str(error)[:200],
            )
            return False
        return ensure_drainer(
            _self,
            chat_id,
            delay=first_delay,
            reason=f"error: {str(error)[:120]}",
            preempt=True,
        )

    def format_message(_self: Any, content: Optional[str]) -> str:
        return _normalize_transport_markdown(content)

    def split_text(_self: Any, content: str):
        limit = max(1, int(getattr(_self, "MAX_MESSAGE_LENGTH", 2000)) - FOOTER_RESERVE)
        try:
            from gateway.platforms.weixin import _split_text_for_weixin_delivery

            return _split_text_for_weixin_delivery(
                content,
                limit,
                bool(getattr(_self, "_split_multiline_messages", False)),
            )
        except (ImportError, AttributeError):
            chunks = original_split_text(content)
            return [
                part
                for chunk in chunks
                for part in (chunk[i : i + limit] for i in range(0, len(chunk), limit))
            ]

    async def send_text_chunk(
        _self: Any,
        *,
        chat_id: str,
        chunk: str,
        context_token: Optional[str],
        client_id: str,
    ) -> None:
        lock = locks.setdefault(str(chat_id), asyncio.Lock())
        async with lock:
            account_id = str(getattr(_self, "_account_id", ""))
            binding = _owned_transport_binding(_self,chat_id)
            if await asyncio.to_thread(queue.withdrawal_requested, account_id, str(chat_id), binding):
                await asyncio.to_thread(queue.record_suppressed, account_id, str(chat_id), client_id, binding)
                return
            model = _safe_model(_ACTIVE_MODEL.get())
            # The sqlite queue and counter stores do blocking disk I/O; keep it
            # off the gateway event loop so a slow disk or lock contention can
            # never stall unrelated sessions.
            if await asyncio.to_thread(queue.count, account_id, str(chat_id)):
                pending = await asyncio.to_thread(
                    queue.enqueue, account_id, str(chat_id), client_id, chunk, model,
                    binding=_owned_transport_binding(_self, chat_id)
                )
                logger.warning(
                    "Hermes WeChat Enhance: queued bubble behind existing FIFO backlog peer=%s pending=%d",
                    hashlib.sha256(str(chat_id).encode()).hexdigest()[:12],
                    pending,
                )
                # A backlog means a physical send already failed.  If its worker
                # died, this enqueue must revive one instead of waiting for the
                # next inbound message.
                ensure_drainer(
                    _self,
                    str(chat_id),
                    delay=DRAIN_REVIVE_DELAY_SECONDS,
                    reason="enqueue-behind-backlog",
                )
                refresh_queue_status(_self)
                return
            count, generation = await asyncio.to_thread(
                store.preview, account_id, str(chat_id), context_token
            )
            hold = _budget_guard_reason(count)
            if hold:
                # The token has no send left. Holding the bubble keeps both the
                # content and the contract: the next inbound rotates the token, and
                # the drain then numbers this bubble as the new token use one.
                pending = await asyncio.to_thread(
                    queue.enqueue, account_id, str(chat_id), client_id, chunk, model, hold,
                    binding=_owned_transport_binding(_self, chat_id)
                )
                logger.warning(
                    "Hermes WeChat Enhance: %s peer=%s pending=%d; holding until an inbound rotates the token",
                    hold,
                    hashlib.sha256(str(chat_id).encode()).hexdigest()[:12],
                    pending,
                )
                refresh_queue_status(_self)
                return
            decorated = _decorate_footer(chunk, count, model, str(chat_id))
            try:
                await original_send_text_chunk(
                    chat_id=chat_id,
                    chunk=decorated,
                    context_token=context_token,
                    client_id=client_id,
                )
            except Exception as exc:
                if _is_delivery_uncertain_error(exc):
                    logger.warning(
                        "Hermes WeChat Enhance: physical bubble delivery uncertain; not queued for retry peer=%s error=%s",
                        hashlib.sha256(str(chat_id).encode()).hexdigest()[:12],
                        exc,
                    )
                    refresh_queue_status(_self)
                    raise
                pending = await asyncio.to_thread(
                    queue.enqueue, account_id, str(chat_id), client_id, chunk, model, str(exc),
                    binding=_owned_transport_binding(_self, chat_id)
                )
                logger.warning(
                    "Hermes WeChat Enhance: physical bubble queued after delivery failure peer=%s pending=%d error=%s",
                    hashlib.sha256(str(chat_id).encode()).hexdigest()[:12],
                    pending,
                    exc,
                )
                # Keep a worker pointed at the queue for every error except a
                # dead session, which pauses until a fresh inbound token.  The
                # bubble itself stays queued either way.
                refresh_queue_status(_self)
                schedule_retry(_self, str(chat_id), exc)
                return
            await asyncio.to_thread(
                queue.record_acknowledgement, account_id, str(chat_id), client_id,
                _owned_transport_binding(_self, chat_id)
            )
            committed = await asyncio.to_thread(
                store.commit, account_id, str(chat_id), generation, count
            )
            if not committed:
                logger.warning(
                    "Hermes WeChat Enhance: context changed during acknowledged send; counter not committed"
                )

    async def send(
        _self: Any,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        binding = _transport_binding(metadata)
        model, completed = _resolve_model(str(chat_id), content, metadata, adapter=_self)
        token = _ACTIVE_MODEL.set(model)
        binding_token = _TRANSPORT_BINDING.set((asyncio.current_task(), _self, str(chat_id), binding))
        try:
            result = await original_send(
                chat_id=chat_id,
                content=content,
                reply_to=reply_to,
                metadata=metadata,
            )
        finally:
            _TRANSPORT_BINDING.reset(binding_token)
            _ACTIVE_MODEL.reset(token)
        # The completed turn model is intentionally NOT consumed here.  A long
        # final answer is delivered as several physical bubbles; popping the
        # registry after the first left every later bubble of the same turn
        # (and any interim rail-B commentary) falling back to ``hermes``.  The
        # entry is prefix-matched against outgoing content, so control traffic
        # still cannot borrow it, and the next turn's runtime resolve overwrites
        # it while TURN_MODEL_TTL_SECONDS bounds staleness.
        return result

    async def send_file(
        _self: Any,
        chat_id: str,
        path: str,
        caption: str,
        force_file_attachment: bool = False,
    ) -> str:
        """Count each acknowledged media bubble at the physical send boundary.

        Hermes runtimes that still pass captions directly to ``_send_file``
        would otherwise send an unnumbered text bubble internally.  Route such
        captions through the normal text path first, then count the media item
        itself without adding a footer to binary content.
        """
        if original_send_file is None:
            raise RuntimeError("unsupported WeixinAdapter; missing: _send_file")
        if caption:
            caption_result = await _self.send(
                chat_id=chat_id,
                content=caption,
                metadata={"is_system": True, "source": "weixin-media-caption"},
            )
            if not getattr(caption_result, "success", False):
                raise RuntimeError(
                    str(getattr(caption_result, "error", "media caption delivery failed"))
                )
        lock = locks.setdefault(str(chat_id), asyncio.Lock())
        async with lock:
            account_id = str(getattr(_self, "_account_id", ""))
            context_token = _self._token_store.get(account_id, str(chat_id))
            count, generation = await asyncio.to_thread(
                store.preview, account_id, str(chat_id), context_token
            )
            hold = _budget_guard_reason(count)
            if hold:
                raise RuntimeError(hold)
            message_id = await original_send_file(
                chat_id,
                path,
                "",
                force_file_attachment=force_file_attachment,
            )
            if not await asyncio.to_thread(
                store.commit, account_id, str(chat_id), generation, count
            ):
                logger.warning(
                    "Hermes WeChat Enhance: context changed during acknowledged media send; counter not committed"
                )
            return message_id

    async def drain_pending(_self: Any, chat_id: str) -> Dict[str, Any]:
        lock = locks.setdefault(str(chat_id), asyncio.Lock())
        account_id = str(getattr(_self, "_account_id", ""))
        sent = 0
        uncertain = 0
        async with lock:
            while True:
                item = await asyncio.to_thread(queue.peek, account_id, str(chat_id))
                if not item:
                    break
                if await asyncio.to_thread(queue.withdrawal_requested, account_id, str(chat_id), item.get('transport_binding')):
                    await asyncio.to_thread(queue.withdraw_pending, account_id, str(chat_id), item['transport_binding'])
                    continue
                context_token = _self._token_store.get(account_id, str(chat_id))
                count, generation = await asyncio.to_thread(
                    store.preview, account_id, str(chat_id), context_token
                )
                hold = _budget_guard_reason(count)
                if hold:
                    logger.warning(
                        "Hermes WeChat Enhance: %s peer=%s; drain paused until an inbound rotates the token",
                        hold,
                        hashlib.sha256(str(chat_id).encode()).hexdigest()[:12],
                    )
                    refresh_queue_status(_self)
                    return {
                        "ok": False,
                        "sent": sent,
                        "pending": await asyncio.to_thread(queue.count, account_id, str(chat_id)),
                        "token_blocked": True,
                        "error": hold,
                    }
                decorated = _decorate_footer(item["chunk"], count, _safe_model(item["model"]), str(chat_id))
                try:
                    await original_send_text_chunk(
                        chat_id=str(chat_id),
                        chunk=decorated,
                        context_token=context_token,
                        client_id=str(item["client_id"]),
                    )
                except Exception as exc:
                    if _is_delivery_uncertain_error(exc):
                        moved = await asyncio.to_thread(
                            queue.record_delivery_uncertain, account_id, str(chat_id), int(item["seq"]), str(exc)
                        )
                        uncertain += 1
                        logger.error(
                            "Hermes WeChat Enhance: deferred FIFO bubble delivery uncertain; not retried peer=%s seq=%s moved=%s error=%s",
                            hashlib.sha256(str(chat_id).encode()).hexdigest()[:12],
                            item["seq"], moved, exc,
                        )
                        refresh_queue_status(_self)
                        continue
                    await asyncio.to_thread(
                        queue.record_failure, int(item["seq"]), str(exc)
                    )
                    scheduled = schedule_retry(_self, str(chat_id), exc)
                    return {
                        "ok": False,
                        "sent": sent,
                        "pending": await asyncio.to_thread(queue.count, account_id, str(chat_id)),
                        "error": str(exc),
                        "retry_scheduled": scheduled,
                        "token_blocked": not scheduled,
                    }
                if not await asyncio.to_thread(
                    store.commit, account_id, str(chat_id), generation, count
                ):
                    logger.warning("Hermes WeChat Enhance: context changed during FIFO drain; counter not committed")
                await asyncio.to_thread(
                    queue.record_acknowledgement, account_id, str(chat_id),
                    str(item['client_id']), item.get('transport_binding'),
                    queued_seq=int(item['seq'])
                )
                sent += 1
        refresh_queue_status(_self)
        result = {"ok": True, "sent": sent, "pending": 0}
        if uncertain:
            result["delivery_uncertain"] = uncertain
        return result

    async def recover_pending(_self: Any):
        account_id = str(getattr(_self, '_account_id', ''))
        prefix = account_id + ':'
        cache = getattr(_self._token_store, '_cache', {})
        candidates = tuple(key[len(prefix):] for key in cache
                           if isinstance(key, str) and key.startswith(prefix)) if isinstance(cache, dict) else ()
        routes, unresolved = await asyncio.to_thread(queue.recover_routes, account_id, candidates)
        for chat in routes:
            # Queue rows are the source of truth, so arm a drain for every
            # recovered route even without a cached token: core sends tokenless
            # as a documented fallback (group replies always are), and a dead
            # session pauses the worker without losing the row.
            ensure_drainer(_self, chat, delay=0.0, reason="startup recovery")
        if unresolved:
            logger.error('Hermes WeChat Enhance: %d legacy pending route(s) unresolved; preserving rows, explicit route reconciliation required', unresolved)
        return {'scheduled_routes': len(routes), 'unresolved_routes': unresolved}

    async def withdraw_binding(_self: Any, chat_id: str, binding: str):
        """Host-controlled withdrawal; caller must authorize it independently.

        Persist before waiting for physical IO so later drain iterations observe
        the deny. An already in-flight physical send is never cancelled/recalled.
        """
        account_id = str(getattr(_self,'_account_id',''))
        await asyncio.to_thread(queue.request_withdrawal, account_id, str(chat_id), binding)
        lock = locks.setdefault(str(chat_id),asyncio.Lock())
        async with lock:
            removed = await asyncio.to_thread(queue.withdraw_pending, account_id, str(chat_id), binding)
        return {'removed_count':removed,'observation_available':queue.receipts_available,
                'already_sent_possible':True,'external_recall_proven':False}

    async def process_message(_self: Any, message: Dict[str, Any]) -> Any:
        try:
            from gateway.platforms.weixin import _extract_text, _guess_chat_type
        except ImportError:
            return await original_process_message(message)
        sender_id = str(message.get("from_user_id") or "").strip()
        if not sender_id or sender_id == str(getattr(_self, "_account_id", "")):
            return await original_process_message(message)

        # Resolve the physical send destination first.  The FIFO backlog is
        # enqueued under the destination chat id that core's send passes to
        # _send_text_chunk (effective_chat_id), so the drain must use that same
        # key.  For a DM effective_chat_id == sender_id (no behaviour change);
        # for a group it is the room id, which is why draining by sender_id
        # previously stranded group backlogs until an explicit /continue.
        chat_type, effective_chat_id = _guess_chat_type(message, getattr(_self, "_account_id", ""))
        drain_key = str(effective_chat_id or sender_id)

        # A fresh context_token accompanies every inbound Weixin message.  Persist
        # it under the sender (exactly as core does) before content/message dedup
        # so even an upstream retry renews the reply window.
        context_token = str(message.get("context_token") or "").strip()
        if context_token:
            await _set_context_token(_self._token_store, _self._account_id, sender_id, context_token)

        # Resume the durable FIFO backlog on EVERY inbound, not only when a token
        # arrives.  drain_pending reuses the last stored token and fails closed
        # (re-queues + bounded backoff) when none is valid, so a tokenless inbound
        # can still recover a backlog that an earlier transient failure stranded.
        drain_result = await drain_pending(_self, drain_key)
        if (
            int(drain_result.get("pending", 0)) > 0
            and not drain_result.get("retry_scheduled")
            and not drain_result.get("token_blocked")
        ):
            # Defensive: the row survived but no worker owns the next attempt.
            ensure_drainer(
                _self,
                drain_key,
                delay=DRAIN_REVIVE_DELAY_SECONDS,
                reason="inbound",
            )
        refresh_runtime_status({"adapters": {"weixin": _self}})

        normalized = normalize_weixin_inbound_reference(
            message,
            quote_store=quote_store,
            account_id=str(getattr(_self, "_account_id", "")),
            chat_id=drain_key,
        )
        text = str(_extract_text(message.get("item_list") or []) or "")
        if await _emit_inbound_action(_self, message, normalized):
            return None
        if text.strip() != "/continue":
            if int(drain_result.get("sent", 0)):
                logger.warning(
                    "Hermes WeChat Enhance: inbound token resumed FIFO peer=%s sent=%d pending=%d ok=%s",
                    hashlib.sha256(drain_key.encode()).hexdigest()[:12],
                    int(drain_result.get("sent", 0)),
                    int(drain_result.get("pending", 0)),
                    bool(drain_result.get("ok")),
                )
            return await original_process_message(message)

        message_id = str(message.get("message_id") or "").strip()
        if message_id and _self._dedup.is_duplicate(message_id):
            return None
        if chat_type == "group":
            if not _self._is_group_allowed(effective_chat_id):
                return None
        elif not _self._is_dm_intake_allowed(sender_id):
            return None
        logger.warning(
            "Hermes WeChat Enhance: /continue handled locally peer=%s sent=%d pending=%d ok=%s",
            hashlib.sha256(drain_key.encode()).hexdigest()[:12],
            int(drain_result.get("sent", 0)),
            int(drain_result.get("pending", 0)),
            bool(drain_result.get("ok")),
        )
        return None

    adapter.format_message = MethodType(format_message, adapter)
    adapter._split_text = MethodType(split_text, adapter)
    adapter._send_text_chunk = MethodType(send_text_chunk, adapter)
    if original_send_file is not None:
        adapter._send_file = MethodType(send_file, adapter)
    adapter.send = MethodType(send, adapter)
    adapter._drain_pending = MethodType(drain_pending, adapter)
    adapter._hermes_wechat_v021_ensure_drainer = MethodType(ensure_drainer, adapter)
    adapter._hermes_wechat_recover_pending = MethodType(recover_pending, adapter)
    adapter._process_message = MethodType(process_message, adapter)
    adapter._hermes_wechat_v021_pending_queue = queue
    adapter._hermes_transport_receipts_v1 = queue
    adapter._hermes_transport_withdraw_binding_v1 = MethodType(withdraw_binding,adapter)
    adapter._hermes_wechat_v021_quote_store = quote_store
    adapter._hermes_wechat_v021_quote_capture = quote_capture
    adapter._hermes_wechat_v021_retry_tasks = retry_tasks
    adapter._hermes_wechat_v021_bubble_footer_v1 = True
    adapter._hermes_wechat_v021_bubble_footer_originals = {
        "send": original_send,
        "format_message": original_format_message,
        "_send_text_chunk": original_send_text_chunk,
        "_split_text": original_split_text,
        "_process_message": original_process_message,
        "_send_file": original_send_file,
    }
    return True


def _bind_weixin_module_alias(adapters: Iterable[Any]) -> str:
    """Bind the live Weixin adapter module under its 0.21 import path.

    Hermes 0.22+ ships Weixin as the bundled platform plugin
    plugins/platforms/weixin/adapter.py (and 1.0+ as an official platform
    plugin); only 0.21 exposed gateway.platforms.weixin. Our lazy imports keep
    using that stable path, so point it at the module that defines the live
    adapter instance.
    """
    import sys

    existing = sys.modules.get("gateway.platforms.weixin")
    if existing is not None and hasattr(existing, "_send_message"):
        return str(getattr(existing, "__name__", ""))
    for adapter in adapters:
        module_name = type(adapter).__module__
        module = sys.modules.get(module_name)
        if module is None or not hasattr(module, "_send_message"):
            continue
        sys.modules["gateway.platforms.weixin"] = module
        parent = sys.modules.get("gateway.platforms")
        if parent is not None:
            setattr(parent, "weixin", module)
        return module_name
    return ""


async def install_v021_bubble_footer_hook(
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    adapters = list(_iter_context_adapters(context))
    runner = None
    try:
        from gateway.run import _gateway_runner_ref

        runner = _gateway_runner_ref()
        if not adapters:
            adapters = list(
                _iter_context_adapters(
                    {
                        "adapters": getattr(runner, "adapters", None),
                        "_profile_adapters": getattr(runner, "_profile_adapters", None),
                    }
                )
            )
    except Exception as exc:
        if not adapters:
            logger.error("Hermes WeChat Enhance: v0.21 adapter discovery failed: %s", exc)

    _bind_weixin_module_alias(adapters)

    model_route_installed = patch_gateway_runner(runner)
    stream_origin_installed = patch_stream_consumer()
    interim_origin_installed = patch_turn_runner_status()
    from hermes_wechat_enhance.lifecycle import patch_core_weixin_startup_notifications

    startup_owner_installed = patch_core_weixin_startup_notifications(runner)
    side_question_provenance_installed = patch_side_question_provenance(runner=runner)
    background_task_provenance_installed = patch_background_task_provenance()

    from hermes_wechat_enhance.slash_command_dedup import patch_weixin_adapter

    installed = already = 0
    slash_installed = slash_already = 0
    errors = []
    try:
        from gateway.run_turn_runner import TurnRunner
        final_producer_ready = bool(getattr(TurnRunner, '_hermes_wechat_final_origin_v2', False))
    except ImportError:
        final_producer_ready = False
    if adapters and not final_producer_ready:
        errors.append('final-result producer provenance boundary unavailable')
    for adapter in adapters:
        try:
            if patch_adapter(adapter):
                installed += 1
            else:
                already += 1
            recovery = await adapter._hermes_wechat_recover_pending()
            if recovery['unresolved_routes']:
                errors.append('legacy pending routes require explicit reconciliation')
            # The exemption is part of the live v0.21 startup contract, not a
            # standalone test utility.  Install it after the footer wrapper so
            # its task-local content-key scope reaches the official core
            # _process_message captured by patch_adapter.
            if patch_weixin_adapter(adapter):
                slash_installed += 1
            else:
                slash_already += 1
        except Exception as exc:
            errors.append(str(exc))
            logger.exception("Hermes WeChat Enhance: v0.21 bubble footer install failed")
    level = logger.warning if installed or already else logger.error
    level(
        "Hermes WeChat Enhance: %s installed=%d already=%d slash_installed=%d "
        "slash_already=%d model_route=%s errors=%d",
        MARKER,
        installed,
        already,
        slash_installed,
        slash_already,
        model_route_installed,
        len(errors),
    )
    pending = 0
    for adapter in adapters:
        queue = getattr(adapter, "_hermes_wechat_v021_pending_queue", None)
        if queue is not None:
            with suppress(Exception):
                pending += int(queue.total())
    result = {
        "marker": MARKER,
        "delivery_marker": DELIVERY_MARKER,
        "installed": installed,
        "already": already,
        "slash_dedup_installed": slash_installed,
        "slash_dedup_already": slash_already,
        "model_route": model_route_installed,
        "stream_origin": stream_origin_installed,
        "interim_origin": interim_origin_installed,
        "startup_owner": startup_owner_installed,
        "errors": errors,
        "capabilities": {
            "bubble_footer": True,
            "durable_fifo": True,
            "continue_intercept": True,
            "all_inbound_context_refresh": True,
            "turn_model_before_interim": True,
            "stream_boundary_model_origin": True,
            "nonstream_interim_model_origin": True,
            "pre_delivery_final_model_origin": True,
            "early_final_result_provenance": final_producer_ready,
            "consumer_owned_stream_model_origin": True,
            "fallback_model_before_stream_finalize": True,
            "sole_weixin_startup_ready_owner": True,
            "fresh_slash_command_content_dedup_exemption": True,
        },
        "pending_bubbles": pending,
        "recorded_at": time.time(),
    }
    try:
        path = _queue_path().parent / "runtime-status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with suppress(OSError):
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception as exc:
        logger.warning("Hermes WeChat Enhance: runtime receipt write failed: %s", exc)
    return result
