"""Fast, cached AI synthesis & auto-sorting engine for SpareMonitor.

Uses zero third-party dependencies (stdlib urllib) and supports Anthropic Haiku,
Gemini Flash, or OpenAI Mini depending on whichever API key is already present
locally. Results are cached on disk keyed by content hash so synthesis costs
fractions of a cent and never blocks canvas rendering.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from .ai_config import (
    DEFAULT_MODELS,
    DEFAULT_STT_MODELS,
    DEFAULT_TTS_VOICES,
    _url_host_key,
    build_public_ai_config,
    is_allowed_custom_endpoint_url,
    is_allowed_ollama_url,
    load_ai_config,
    load_ai_config_readonly,
)
from .paths import get_data_dir

_AI_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sparemonitor-ai-bg")
_AI_HOT_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="sparemonitor-ai-hot")

CACHE_PATH = Path.home() / ".cache" / "mindboard" / "ai_cache.json"
VALID_CATEGORIES = ("thesis", "growth", "now", "platform", "product", "guardrail", "chat", "book", "chapter")

_cache_lock = threading.RLock()
_cache_mem: dict[str, dict[str, Any]] | None = None
_inflight: set[str] = set()
_failed_until: dict[str, float] = {}  # cache_key -> unix ts backoff so truncated/failed JSON NEVER infinite-loops the GPU!
_provider_cooldown: dict[str, float] = {}  # provider_name -> unix timestamp when cooldown expires
_ollama_cache: tuple[float, str] = (0.0, "")  # (checked_at, model_name)


class _OllamaGate:
    """Self-contained 3-tier priority condition & state so bound `_OllamaSlot` instances never mismatch locks."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.busy = False
        self.waiters_by_prio: dict[int, int] = {1: 0, 2: 0}
        self.high_prio_grace_until: float = 0.0  # time.monotonic()

    def note_high_priority_spawn(self, grace_sec: float = 0.12) -> None:
        with self.cond:
            self.high_prio_grace_until = max(
                self.high_prio_grace_until,
                time.monotonic() + max(0.02, grace_sec),
            )


_OLLAMA_GATE = _OllamaGate()


def note_ollama_high_priority_spawn(grace_sec: float = 0.12) -> None:
    """Give a newly spawned prio>=1 Ollama thread a brief head start over prio=0 background jobs."""
    _OLLAMA_GATE.note_high_priority_spawn(grace_sec)


def _wait_for_inflight_cache(key: str, timeout: float = 16.0) -> dict[str, Any] | None:
    """If `key` is already being synthesized by an async worker, wait and coalesce instead of duplicating GPU/API work."""
    deadline = time.monotonic() + max(0.2, timeout)
    while time.monotonic() < deadline:
        cache = _load_cache()
        if key in cache:
            return cache[key]
        with _cache_lock:
            still_running = key in _inflight
        if not still_running:
            cache = _load_cache()
            return cache.get(key)
        time.sleep(0.035)
    return _load_cache().get(key)


class _OllamaSlot:
    """3-tier priority GPU mutex:
    - priority=2: Interactive clicks / Tab Enhance / explicit refresh / newest chat's Next Prompt Picks
    - priority=1: Active chat's What Just Happened (turn_brief) & recent Next Prompt Picks
    - priority=0: Background chat_summary, constellation, overnight_brief, doc briefs
    """

    def __init__(
        self,
        priority: int | bool = 0,
        timeout: float = 10.0,
        *,
        gate: _OllamaGate | None = None,
    ) -> None:
        self.prio = 2 if priority is True else max(0, min(2, int(priority or 0)))
        self.timeout = max(0.2, float(timeout))
        self._gate = gate if gate is not None else _OLLAMA_GATE
        self._acquired = False

    def __enter__(self) -> "_OllamaSlot":
        gate = self._gate
        cond = gate.cond
        deadline = time.monotonic() + self.timeout
        with cond:
            if self.prio > 0:
                gate.waiters_by_prio[self.prio] = gate.waiters_by_prio.get(self.prio, 0) + 1
            try:
                while (
                    gate.busy
                    or (self.prio < 2 and gate.waiters_by_prio.get(2, 0) > 0)
                    or (self.prio < 1 and gate.waiters_by_prio.get(1, 0) > 0)
                    or (self.prio == 0 and time.monotonic() < gate.high_prio_grace_until)
                ):
                    now_m = time.monotonic()
                    rem = deadline - now_m
                    if rem <= 0.0:
                        raise TimeoutError("Timed out waiting for local Ollama GPU slot")
                    step = 0.06 if (self.prio == 0 and now_m < gate.high_prio_grace_until) else 0.25
                    cond.wait(timeout=min(step, rem))
                gate.busy = True
                self._acquired = True
            finally:
                if self.prio > 0:
                    gate.waiters_by_prio[self.prio] = max(0, gate.waiters_by_prio.get(self.prio, 0) - 1)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if not self._acquired:
            return
        gate = self._gate
        with gate.cond:
            gate.busy = False
            self._acquired = False
            gate.cond.notify_all()


def reload_ai_config() -> None:
    """Immediately apply hot-swapped BYOK keys, models, or task routes with zero server restart."""
    global _ollama_cache
    with _cache_lock:
        _provider_cooldown.clear()
        _failed_until.clear()
    _ollama_cache = (0.0, "")


def _detect_ollama_model(*, base_url: str = "", configured_model: str = "") -> str:
    """Detect a fast, free local Qwen model running in Ollama (cached 60s, <0.6s check)."""
    global _ollama_cache
    if os.environ.get("MINDBOARD_DISABLE_OLLAMA") == "1":
        return ""
    cfg = load_ai_config_readonly()
    ol_cfg = cfg["providers"]["ollama"]
    if not ol_cfg.get("enabled", True):
        return ""
    url = (base_url or ol_cfg.get("base_url") or "http://127.0.0.1:11434").strip().rstrip("/")
    preferred = (configured_model or ol_cfg.get("model") or os.environ.get("MINDBOARD_OLLAMA_MODEL") or "").strip()
    now = time.time()
    checked_at, cached_model = _ollama_cache
    cache_tag = f"{url}|{preferred}"
    if now - checked_at < 60.0 and cached_model.startswith(cache_tag + "::"):
        return cached_model.split("::", 1)[1]
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{url}/api/tags", method="GET")
        with opener.open(req, timeout=0.6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [m for m in (data.get("models") or []) if isinstance(m, dict) and m.get("name")]
        names = [str(m["name"]) for m in models]
        if preferred and preferred in names:
            _ollama_cache = (now, f"{cache_tag}::{preferred}")
            return preferred
        # Priority: sharp fast local Qwen models first (0 API cost, ~1-3s on Apple Silicon)
        for want in ("qwen3:8b", "qwen2.5:7b", "qwen2.5:14b", "qwen3:14b", "qwen3:4b", "qwen2.5:3b"):
            if want in names:
                _ollama_cache = (now, f"{cache_tag}::{want}")
                return want
        # Otherwise pick any local Qwen model under 12 GB
        for m in models:
            nm = str(m["name"])
            sz = int(m.get("size") or 0)
            if "qwen" in nm.lower() and (sz == 0 or sz < 12_000_000_000):
                _ollama_cache = (now, f"{cache_tag}::{nm}")
                return nm
        # Fallback to any small local non-cloud model (<10 GB)
        for m in models:
            nm = str(m["name"])
            sz = int(m.get("size") or 0)
            if "cloud" not in nm.lower() and 0 < sz < 10_000_000_000:
                _ollama_cache = (now, f"{cache_tag}::{nm}")
                return nm
    except Exception:
        pass
    _ollama_cache = (now, f"{cache_tag}::")
    return ""


_env_file_cache: dict[str, tuple[int, dict[str, str]]] = {}


def _read_env_file(path: Path) -> dict[str, str]:
    p_str = str(path)
    try:
        mt = os.stat(p_str).st_mtime_ns
    except OSError:
        _env_file_cache.pop(p_str, None)
        return {}
    hit = _env_file_cache.get(p_str)
    if hit is not None and hit[0] == mt:
        return hit[1]
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            v = v.strip().strip('"').strip("'")
            if k and v:
                out[k] = v
    except OSError:
        pass
    _env_file_cache[p_str] = (mt, out)
    return out


def _collect_env_keys(extra_repo_root: str = "") -> dict[str, str]:
    env_candidates: dict[str, str] = {}
    search_files = [
        Path.home() / ".env",
        get_data_dir() / ".env",
    ]
    if extra_repo_root:
        search_files.append(Path(extra_repo_root) / ".env")
    for p in search_files:
        env_candidates.update(_read_env_file(p))
    for k in (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "CUSTOM_LLM_API_KEY",
        "GROQ_API_KEY",
        "DEEPGRAM_API_KEY",
        "CUSTOM_STT_API_KEY",
        "ELEVENLABS_API_KEY",
    ):
        if os.environ.get(k):
            env_candidates[k] = os.environ[k]
    return env_candidates


def _resolve_safe_custom_llm_env_key(base_url: str, env_candidates: dict[str, str]) -> str:
    """Only allow `.env` fallback keys when `base_url` host strictly matches the intended provider host."""
    try:
        host = (urllib.parse.urlparse(base_url).hostname or "").strip().lower()
    except Exception:
        return ""
    if not host:
        return ""
    if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
        return (env_candidates.get("OPENROUTER_API_KEY") or "").strip()
    env_custom_url = (os.environ.get("CUSTOM_LLM_BASE_URL") or _read_env_file(Path.home() / ".env").get("CUSTOM_LLM_BASE_URL") or "").strip()
    if env_custom_url and _url_host_key(env_custom_url) == _url_host_key(base_url):
        return (env_candidates.get("CUSTOM_LLM_API_KEY") or "").strip()
    return ""


def _resolve_safe_custom_stt_env_key(stt_url: str, env_candidates: dict[str, str]) -> str:
    """Only allow `CUSTOM_STT_API_KEY` from `.env` when `CUSTOM_STT_BASE_URL` matches `stt_url` host."""
    if not stt_url:
        return ""
    env_stt_url = (os.environ.get("CUSTOM_STT_BASE_URL") or _read_env_file(Path.home() / ".env").get("CUSTOM_STT_BASE_URL") or "").strip()
    if env_stt_url and _url_host_key(env_stt_url) == _url_host_key(stt_url):
        return (env_candidates.get("CUSTOM_STT_API_KEY") or "").strip()
    return ""


def detect_providers(extra_repo_root: str = "") -> list[tuple[str, str]]:
    """Return ordered list of active (provider_name, api_key_or_model) candidates using BYOK config first, then .env."""
    cfg = load_ai_config_readonly()
    p_cfg = cfg["providers"]
    env_candidates = _collect_env_keys(extra_repo_root)

    now = time.time()
    out: list[tuple[str, str]] = []
    # 1. Free local Ollama FIRST for default summaries (if enabled and reachable)
    if p_cfg["ollama"].get("enabled", True) and _provider_cooldown.get("ollama", 0.0) <= now:
        ollama_model = _detect_ollama_model(
            base_url=p_cfg["ollama"].get("base_url", ""),
            configured_model=p_cfg["ollama"].get("model", ""),
        )
        if ollama_model:
            out.append(("ollama", ollama_model))
    # 2. Cloud / BYOK providers (user-entered key in ~/.mindboard/ai_providers.json ALWAYS beats .env!)
    if p_cfg["anthropic"].get("enabled", True) and _provider_cooldown.get("anthropic", 0.0) <= now:
        a_key = (p_cfg["anthropic"].get("api_key") or env_candidates.get("ANTHROPIC_API_KEY") or "").strip()
        if a_key:
            out.append(("anthropic", a_key))
    if p_cfg["gemini"].get("enabled", True) and _provider_cooldown.get("gemini", 0.0) <= now:
        g_key = (
            p_cfg["gemini"].get("api_key")
            or env_candidates.get("GEMINI_API_KEY")
            or env_candidates.get("GOOGLE_API_KEY")
            or ""
        ).strip()
        if g_key:
            out.append(("gemini", g_key))
    if p_cfg["openai"].get("enabled", True) and _provider_cooldown.get("openai", 0.0) <= now:
        o_key = (p_cfg["openai"].get("api_key") or env_candidates.get("OPENAI_API_KEY") or "").strip()
        if o_key:
            out.append(("openai", o_key))
    if p_cfg["custom"].get("enabled", True) and _provider_cooldown.get("custom", 0.0) <= now:
        c_url = (p_cfg["custom"].get("base_url") or "").strip()
        c_model = (p_cfg["custom"].get("model") or "").strip()
        if c_url and c_model and is_allowed_custom_endpoint_url(c_url):
            c_key = (
                p_cfg["custom"].get("api_key")
                or _resolve_safe_custom_llm_env_key(c_url, env_candidates)
                or ""
            ).strip()
            out.append(("custom", c_key))
    return out


def detect_provider(extra_repo_root: str = "") -> tuple[str, str] | None:
    """Return first available (provider_name, api_key) not in quota cooldown, else None."""
    provs = detect_providers(extra_repo_root)
    return provs[0] if provs else None


def resolve_task_providers(task: str, extra_repo_root: str = "") -> list[tuple[str, str, str]]:
    """Return ordered `(provider, credential, model_override)` list for a feature (`next_prompt_picks`, `summaries`, `enhance_prompt`)."""
    default_prov = detect_provider(extra_repo_root)
    if not default_prov:
        return []
    all_provs = detect_providers(extra_repo_root)
    # Respect unit tests that monkeypatch detect_provider() directly
    if not all_provs or default_prov not in all_provs:
        return [(default_prov[0], default_prov[1], "")]

    cfg = load_ai_config_readonly()
    route = (cfg.get("routing") or {}).get(task) or {}
    wanted = str(route.get("provider") or "auto").strip().lower()
    route_model = str(route.get("model") or "").strip()

    if task == "next_prompt_picks" and os.environ.get("MINDBOARD_PICKS_LOCAL_ONLY") == "1" and wanted == "auto":
        wanted = "ollama"

    ordered: list[tuple[str, str]]
    if wanted != "auto":
        primary = [p for p in all_provs if p[0] == wanted]
        rest = [p for p in all_provs if p[0] != wanted]
        ordered = primary + rest
    elif task == "next_prompt_picks":
        # Smart auto default for Next Prompt Picks: Anthropic (Claude Haiku 4.5) first, then other cloud, then local Ollama
        anth = [p for p in all_provs if p[0] == "anthropic"]
        other_cloud = [p for p in all_provs if p[0] not in ("anthropic", "ollama")]
        local = [p for p in all_provs if p[0] == "ollama"]
        ordered = anth + other_cloud + local
    else:
        # Local-first auto default for summaries & enhance_prompt ($0 Ollama first, cloud fallback)
        ordered = list(all_provs)

    out: list[tuple[str, str, str]] = []
    for idx, (pname, cred) in enumerate(ordered):
        m_ov = route_model if (idx == 0 and route_model and (wanted == "auto" or pname == wanted)) else ""
        if pname == "ollama" and m_ov:
            out.append((pname, m_ov, m_ov))
        else:
            out.append((pname, cred, m_ov))
    return out


def detect_prompt_picks_providers(extra_repo_root: str = "") -> list[tuple[str, str]]:
    """Ordered `(provider, credential)` candidates for Next Prompt Picks respecting user hot-swap routing."""
    return [(p, c) for p, c, _ in resolve_task_providers("next_prompt_picks", extra_repo_root)]


def _resolved_provider_model(provider: str, credential: str, model_override: str = "") -> str:
    if model_override:
        return model_override
    if provider == "ollama":
        return credential or load_ai_config()["providers"]["ollama"].get("model") or ""
    p_cfg = load_ai_config()["providers"].get(provider) or {}
    return str(p_cfg.get("model") or DEFAULT_MODELS.get(provider) or "")


def get_public_ai_config_snapshot(extra_repo_root: str = "", *, refresh_ollama: bool = False) -> dict[str, Any]:
    """Return frontend-safe BYOK config + live resolved provider/model per task (zero plaintext keys)."""
    env_keys = _collect_env_keys(extra_repo_root)
    resolved: dict[str, dict[str, str]] = {}
    for task in ("next_prompt_picks", "summaries", "enhance_prompt"):
        cands = resolve_task_providers(task, extra_repo_root)
        if cands:
            p, cred, mov = cands[0]
            resolved[task] = {
                "provider": p,
                "model": _resolved_provider_model(p, cred, mov),
            }
        else:
            resolved[task] = {"provider": "none", "model": ""}
    return build_public_ai_config(env_keys, resolved_tasks=resolved, refresh_ollama=refresh_ollama)


def _note_provider_http_error(provider: str, exc: urllib.error.HTTPError) -> None:
    """Put a provider on cooldown if it returns a quota/billing/rate limit error so UI falls back cleanly."""
    try:
        body = exc.read().decode("utf-8", errors="replace").lower()
    except Exception:
        body = ""
    if exc.code in (402, 429) or any(
        tok in body for tok in ("usage limit", "credit", "quota", "billing", "insufficient", "rate limit")
    ):
        # 15-min cooldown on hard spend/quota limits so Mindboard stops hammering & drops 'Simplifying...' cleanly
        _provider_cooldown[provider] = time.time() + 900.0


def _load_cache() -> dict[str, dict[str, Any]]:
    global _cache_mem
    with _cache_lock:
        if _cache_mem is not None:
            return _cache_mem
        try:
            if CACHE_PATH.is_file():
                data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    _cache_mem = data
                    return _cache_mem
        except Exception:
            pass
        _cache_mem = {}
        return _cache_mem


_cache_flush_timer: threading.Timer | None = None
_doc_ai_generation: int = 0


def get_doc_ai_generation() -> int:
    """Monotonic counter incremented only when a non-chat doc/constellation AI entry changes."""
    return _doc_ai_generation


def _flush_cache_to_disk() -> None:
    global _cache_flush_timer
    with _cache_lock:
        _cache_flush_timer = None
        snapshot = dict(_cache_mem) if isinstance(_cache_mem, dict) else {}
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CACHE_PATH)
    except OSError:
        pass


def _save_cache_entry(key: str, value: dict[str, Any]) -> None:
    global _cache_flush_timer, _doc_ai_generation
    with _cache_lock:
        cache = _load_cache()
        cache[key] = value
        if not key.startswith(("tfuture", "turnbrief", "ttitle", "chat:", "overnight")):
            _doc_ai_generation += 1
        # Keep cache generous (600 entries) and evict low-priority const/overnight entries first so Next Prompt Picks never thrash!
        if len(cache) > 600:
            def _evict_rank(kv: tuple[str, dict[str, Any]]) -> tuple[int, float]:
                k_name, v_obj = kv
                is_precious = 1 if k_name.startswith(("tfuture", "turnbrief", "chat:")) else 0
                return (is_precious, float(v_obj.get("_ts", 0)))

            oldest = sorted(cache.items(), key=_evict_rank)[: len(cache) - 520]
            for k, _ in oldest:
                cache.pop(k, None)
        # Debounce disk serialization off _cache_lock so readers in build_universe_board never stall!
        if _cache_flush_timer is None:
            t = threading.Timer(0.25, _flush_cache_to_disk)
            t.daemon = True
            _cache_flush_timer = t
            t.start()


def _clean_ai_prose(text: str) -> str:
    """Enforce zero em dashes, zero raw job UUIDs, and clean human prose on every AI summary."""
    s = (text or "").strip()
    if not s:
        return ""
    # Replace em dashes / spaced en dashes with clean commas or colons (never '—')
    s = re.sub(r"\s*[—–]\s*", ", ", s)
    s = s.replace("—", ", ")
    # Strip ugly raw job UUIDs and parenthetical dimension/job metadata
    s = re.sub(r"\(\s*\d{3,4}\s*[x×]\s*\d{3,4}\s*,\s*job\s+[0-9a-f-]{8,}\s*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r",?\s*\bjob\s+[0-9a-f]{8}-[0-9a-f-]{12,}\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "", s, flags=re.IGNORECASE)
    # Collapse messy duplicate punctuation/spaces left behind
    s = re.sub(r"\(\s*,?\s*\)", "", s)
    s = re.sub(r",\s*,+", ", ", s)
    # Remove stray spaces before sentence punctuation, but preserve spaces before dotfiles (e.g. `.git/index.lock`, `.env`)
    s = re.sub(r"\s+(?:([,;:!?])|\.(?![A-Za-z0-9_/-]))", lambda m: m.group(1) or ".", s)
    s = re.sub(r"\s+", " ", s).strip(" ,")
    return s


def _clip_words(text: str, limit: int) -> str:
    """Truncate text cleanly on a word boundary so titles/bullets never slice a word in half."""
    s = re.sub(r"\s+", " ", _clean_ai_prose(text))
    if len(s) <= limit:
        return s
    cut = s[: max(1, limit - 1)].rsplit(" ", 1)[0].rstrip(" ,;:-—&")
    if len(cut) < int(limit * 0.45):
        cut = s[: max(1, limit - 1)].rstrip()
    return cut + "…"


def _latest_cached_by_prefix(cache: dict[str, dict[str, Any]], prefix: str) -> dict[str, Any] | None:
    """Return the most recent cached synthesis for the same session/doc (stale-while-revalidate)."""
    best: dict[str, Any] | None = None
    best_ts = -1.0
    for k, v in cache.items():
        if k.startswith(prefix) and isinstance(v, dict):
            ts = float(v.get("_ts") or 0.0)
            if ts > best_ts:
                best_ts = ts
                best = v
    return best


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _make_opener() -> urllib.request.OpenerDirector:
    cafile = None
    for candidate in ("/etc/ssl/cert.pem", "/opt/homebrew/etc/openssl@3/cert.pem"):
        if Path(candidate).is_file():
            cafile = candidate
            break
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx),
    )


def _call_anthropic(
    api_key: str,
    system: str,
    prompt: str,
    *,
    max_tokens: int = 1024,
    model: str = "",
) -> str:
    opener = _make_opener()
    cfg_model = (model or load_ai_config()["providers"]["anthropic"].get("model") or DEFAULT_MODELS["anthropic"]).strip()
    candidates = [cfg_model] + [m for m in ("claude-haiku-4-5-20251001", "claude-3-5-haiku-latest") if m != cfg_model]
    sys_payload: Any = (
        [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if len(system or "") >= 1200
        else system
    )
    for m_id in candidates:
        payload = {
            "model": m_id,
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "system": sys_payload,
            "messages": [{"role": "user", "content": prompt}],
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        try:
            with opener.open(req, timeout=22) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                blocks = data.get("content") or []
                return "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        except urllib.error.HTTPError as exc:
            _note_provider_http_error("anthropic", exc)
            if _provider_cooldown.get("anthropic", 0.0) > time.time():
                raise
            if exc.code in (400, 404):
                continue
            raise
    return ""


def _stream_anthropic_text(
    api_key: str,
    system: str,
    prompt: str,
    *,
    max_tokens: int = 900,
    model: str = "",
    on_chunk: Callable[[str], None] | None = None,
) -> str:
    """Stream Anthropic Messages SSE with ephemeral system prompt caching for ~0.9s mid-stream What-Just-Changed flush."""
    opener = _make_opener()
    cfg_model = (model or load_ai_config()["providers"]["anthropic"].get("model") or DEFAULT_MODELS["anthropic"]).strip()
    candidates = [cfg_model] + [m for m in ("claude-haiku-4-5-20251001", "claude-3-5-haiku-latest") if m != cfg_model]
    sys_payload: Any = (
        [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if len(system or "") >= 1200
        else system
    )
    for m_id in candidates:
        payload = {
            "model": m_id,
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "stream": True,
            "system": sys_payload,
            "messages": [{"role": "user", "content": prompt}],
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        acc: list[str] = []
        try:
            with opener.open(req, timeout=22) as resp:
                for raw_ln in resp:
                    if not raw_ln:
                        continue
                    ln = raw_ln.decode("utf-8", errors="replace").strip()
                    if not ln.startswith("data:"):
                        continue
                    data_str = ln[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        ev = json.loads(data_str)
                    except Exception:
                        continue
                    ev_type = ev.get("type")
                    if ev_type == "content_block_delta":
                        delta = ev.get("delta") or {}
                        piece = str(delta.get("text") or "")
                        if piece:
                            acc.append(piece)
                            if on_chunk:
                                on_chunk("".join(acc))
                    elif ev_type == "message_stop":
                        break
            return "".join(acc)
        except urllib.error.HTTPError as exc:
            _note_provider_http_error("anthropic", exc)
            if _provider_cooldown.get("anthropic", 0.0) > time.time():
                raise
            if exc.code in (400, 404):
                continue
            raise
    return ""


def _call_gemini(api_key: str, system: str, prompt: str, *, model: str = "", max_tokens: int = 1024) -> str:
    opener = _make_opener()
    m_id = (model or load_ai_config()["providers"]["gemini"].get("model") or DEFAULT_MODELS["gemini"]).strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{m_id}:generateContent?key={api_key}"
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": max(512, max_tokens), "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        cands = data.get("candidates") or []
        if not cands:
            return ""
        parts = ((cands[0].get("content") or {}).get("parts")) or []
        return "\n".join(p.get("text", "") for p in parts if isinstance(p, dict))


def _call_openai(
    api_key: str,
    system: str,
    prompt: str,
    *,
    model: str = "",
    max_tokens: int = 1024,
    base_url: str = "https://api.openai.com/v1",
    json_mode: bool = True,
) -> str:
    opener = _make_opener()
    m_id = (model or load_ai_config()["providers"]["openai"].get("model") or DEFAULT_MODELS["openai"]).strip()
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = f"{endpoint}/chat/completions"
    payload: dict[str, Any] = {
        "model": m_id,
        "temperature": 0.2,
        "max_tokens": max(512, max_tokens),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if "openrouter.ai" in endpoint.lower():
        headers["HTTP-Referer"] = "https://sparemonitor.com"
        headers["X-Title"] = "SpareMonitor"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with opener.open(req, timeout=24) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        if not choices:
            return ""
        return str((choices[0].get("message") or {}).get("content") or "")


def _call_custom_openai(
    api_key: str,
    system: str,
    prompt: str,
    *,
    model: str = "",
    base_url: str = "",
    max_tokens: int = 1024,
) -> str:
    c_cfg = load_ai_config()["providers"]["custom"]
    eff_url = (base_url or c_cfg.get("base_url") or "").strip()
    eff_model = (model or c_cfg.get("model") or "").strip()
    if not eff_url or not eff_model:
        raise RuntimeError("Custom OpenAI-compatible provider requires Base URL and Model.")
    try:
        return _call_openai(api_key, system, prompt, model=eff_model, max_tokens=max_tokens, base_url=eff_url, json_mode=True)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 422):
            # Some OpenAI-compatible servers reject response_format=json_object; retry cleanly without it
            return _call_openai(api_key, system, prompt, model=eff_model, max_tokens=max_tokens, base_url=eff_url, json_mode=False)
        raise


def _call_ollama(
    model: str,
    system: str,
    prompt: str,
    *,
    max_tokens: int = 512,
    priority: int | bool = 0,
    json_mode: bool = True,
    base_url: str = "",
) -> str:
    """Call local/remote Ollama HTTP API with thinking disabled ($0, unlimited).

    When `json_mode=False`, skips Ollama's slow per-request GBNF grammar compilation so
    the system-prompt KV cache hits in ~30ms instead of ~1,500ms!
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    ol_url = (base_url or load_ai_config()["providers"]["ollama"].get("base_url") or "http://127.0.0.1:11434").strip().rstrip("/")
    if not is_allowed_ollama_url(ol_url):
        raise RuntimeError("Ollama base_url must use a loopback host unless SPAREMONITOR_ALLOW_REMOTE_OLLAMA=1 is set.")
    payload: dict[str, Any] = {
        "model": model,
        "stream": False,
        "think": False,
        "keep_alive": "2m",
        "options": {"temperature": 0.2, "num_predict": max_tokens},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    if json_mode:
        payload["format"] = "json"
    req = urllib.request.Request(
        f"{ol_url}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OllamaSlot(priority=priority):
        with opener.open(req, timeout=28) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return str((data.get("message") or {}).get("content") or "")


def _call_llm_json(
    provider: str,
    api_key: str,
    system: str,
    prompt: str,
    *,
    priority: int | bool = 0,
    max_tokens: int = 512,
    fast_kv_json: bool = False,
    model: str = "",
) -> dict[str, Any] | None:
    try:
        if provider == "ollama":
            eff_m = model or api_key
            raw = _call_ollama(
                eff_m,
                system,
                prompt,
                max_tokens=max_tokens,
                priority=priority,
                json_mode=not fast_kv_json,
            )
            parsed = _extract_json_obj(raw)
            if parsed is None and fast_kv_json:
                # 1-shot safety fallback to strict GBNF JSON mode if free-form output ever had malformed syntax
                raw = _call_ollama(eff_m, system, prompt, max_tokens=max_tokens, priority=priority, json_mode=True)
                parsed = _extract_json_obj(raw)
            return parsed
        elif provider == "anthropic":
            raw = _call_anthropic(api_key, system, prompt, max_tokens=max(max_tokens, 600), model=model)
        elif provider == "gemini":
            raw = _call_gemini(api_key, system, prompt, model=model, max_tokens=max(max_tokens, 600))
        elif provider == "openai":
            raw = _call_openai(api_key, system, prompt, model=model, max_tokens=max(max_tokens, 600))
        elif provider == "custom":
            raw = _call_custom_openai(api_key, system, prompt, model=model, max_tokens=max(max_tokens, 600))
        else:
            return None
    except urllib.error.HTTPError as exc:
        _note_provider_http_error(provider, exc)
        return None
    except Exception:
        if provider == "ollama":
            _provider_cooldown["ollama"] = time.time() + 45.0
        return None
    return _extract_json_obj(raw)


CHAT_SYSTEM_PROMPT = """You are the executive editor for a founder's live spatial whiteboard (SpareMonitor).
Your job: turn a messy AI coding/strategy chat transcript into an ultra-crisp, zero-fluff executive brief where EVERY WORD EARNS ITS SPOT.
CRITICAL TITLE RULE: "headline" MUST name the CURRENT UMBRELLA / CATEGORY OF KNOWLEDGE this chat now represents based on what has been BUILT, DECIDED, or SHIPPED (the 'Already Done' outcomes) — e.g. "Billing Webhook Retries & Audit Log" or "SpareMonitor Theme Studio & Frosted Glass".
NEVER repeat, echo, or paraphrase the user's raw Turn 1 prompt ("This ties back into...", "Pick up the repo...", "We are going to..."). The founder already knows what they typed — tell them the useful category/umbrella of what lives in this thread now.
Never quote raw filler ("Locked in", "Done", "Okay I will say"). Never list minor tool steps or test counts unless they block shipping.
SpareMonitor already has the built-in browser and dev environment right next to this chat: NEVER write "Restart dev server", "Run dev_call.sh", or "Open Chrome" in "next_up".
NEVER use em dashes (—). Use periods or commas instead. NEVER paste raw file paths or job UUIDs.

Return ONLY valid JSON with these exact keys:
{
  "headline": "3-6 word useful umbrella/category title of what this thread built or decided (max 42 chars, NEVER a raw user prompt)",
  "why_it_matters": "4-7 word cue explaining why this thread matters right now (max 48 chars)",
  "category": "one of: thesis | growth | now | platform | product | guardrail | chat (pick the dominant startup workstream of this thread, use 'chat' only if purely general)",
  "state": "1-2 razor-sharp sentences describing where this work stands right now and what changed.",
  "locked": ["max 4 ultra-tight bullets of concrete things decided or shipped, under 16 words each"],
  "next_up": ["max 2 crisp open questions or immediate product next moves, under 16 words each (NEVER dev server restart or Chrome boilerplate)"]
}"""


def _chat_fingerprint(session_id: str, turns: list[tuple[str, str]], touched: list[str]) -> str:
    h = hashlib.sha256()
    h.update(session_id.encode("utf-8"))
    for ask, out in turns[-8:]:
        h.update(ask[:300].encode("utf-8", errors="ignore"))
        h.update(out[:300].encode("utf-8", errors="ignore"))
    h.update(",".join(touched[:12]).encode("utf-8", errors="ignore"))
    return f"chat:{session_id[:16]}:{h.hexdigest()[:12]}"


def get_cached_chat_summary(
    session_id: str,
    turns: list[tuple[str, str]],
    touched: list[str],
    *,
    repo_name: str = "",
    repo_root: str = "",
    trigger_async: bool = True,
    on_ready: Callable[[], None] | None = None,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Return cached AI summary immediately if present, else trigger async synthesis in background."""
    key = _chat_fingerprint(session_id, turns, touched)
    prefix = f"chat:{session_id[:16]}:"
    cache = _load_cache()
    if not force_refresh and key in cache:
        return cache[key]
    stale = _latest_cached_by_prefix(cache, prefix)

    if not trigger_async:
        return stale

    provs = resolve_task_providers("summaries", repo_root)
    if not provs:
        return stale

    with _cache_lock:
        if key in _inflight or _failed_until.get(key, 0.0) > time.time():
            return stale
        _inflight.add(key)

    def worker() -> None:
        try:
            provider, api_key, model_ov = provs[0]
            convo_lines = [f"Repo: {repo_name or 'workspace'}"]
            if touched:
                convo_lines.append(f"Files touched: {', '.join(touched[:10])}")
            convo_lines.append("\nRecent exchanges (oldest to newest):")
            for idx, (ask, out) in enumerate(turns[-8:], 1):
                convo_lines.append(f"User #{idx}: {ask[:420]}")
                if out:
                    convo_lines.append(f"Outcome #{idx}: {out[:420]}")
            prompt = "\n".join(convo_lines)

            parsed = _call_llm_json(provider, api_key, CHAT_SYSTEM_PROMPT, prompt, max_tokens=650, model=model_ov)
            if parsed:
                cat = str(parsed.get("category") or "chat").strip().lower()
                if cat not in VALID_CATEGORIES:
                    cat = "chat"
                entry = {
                    "headline": _clip_words(str(parsed.get("headline") or ""), 44),
                    "why_it_matters": _clip_words(str(parsed.get("why_it_matters") or ""), 56),
                    "category": cat,
                    "state": _clip_words(str(parsed.get("state") or ""), 320),
                    "locked": [_clip_words(str(x), 180) for x in (parsed.get("locked") or []) if str(x).strip()][:4],
                    "next_up": [_clip_words(str(x), 160) for x in (parsed.get("next_up") or []) if str(x).strip()][:2],
                    "provider": provider,
                    "_ts": time.time(),
                }
                _save_cache_entry(key, entry)
                if on_ready:
                    on_ready()
            else:
                with _cache_lock:
                    _failed_until[key] = time.time() + 180.0
        except Exception:
            with _cache_lock:
                _failed_until[key] = time.time() + 180.0
        finally:
            with _cache_lock:
                _inflight.discard(key)

    _AI_POOL.submit(worker)
    return stale


CONSTELLATION_SYSTEM_PROMPT = """You are the systems editor for a founder's live spatial whiteboard (SpareMonitor).
A founder just clicked a Repo / Hub node and sees it connected to active chats, recent commits, and Markdown docs.
Your job: ELIMINATE VAGUENESS. Explain what all of these pieces MEAN TOGETHER right now, and give every connected item a razor-sharp causal reason for why it is connected.
Never use vague labels like "doc", "refs", "workspace", "related", or "overview". Every word must earn its spot.

Return ONLY valid JSON with these exact keys:
{
  "headline": "3-5 word crisp theme uniting this repo's current work (max 32 chars)",
  "together": "2 razor-sharp sentences explaining what the commits, active chats, and linked docs mean TOGETHER right now and what they are building toward.",
  "edge_reasons": {
    "<item_id>": {
      "edge": "2-4 word causal edge label shown on the canvas thread (e.g. 'tracks Fri launch gate', 'replaces stale docs', 'edited 3 files live', 'sets API auth rules')",
      "why": "1 crisp sentence (max 14 words) explaining why this item matters to the cluster right now"
    }
  }
}"""


BOOK_CONSTELLATION_SYSTEM_PROMPT = """You are the editorial architect for an author's live spatial book whiteboard (SpareMonitor).
The author just clicked a Book / Manuscript Hub node and sees it connected to active writing chats, the Book Map, chapters/cornerstones, and notes.
Your job: ELIMINATE VAGUENESS. Explain what the manuscript's cornerstones, chapters, and active explorations MEAN TOGETHER right now, and give every connected bubble a razor-sharp conceptual reason for how it fits the book.
Never use software/startup jargon (no "commits", "deploys", "repo", "sprint", "pipeline") and never use vague labels like "doc", "refs", or "related". Every word must earn its spot.

Return ONLY valid JSON with these exact keys:
{
  "headline": "3-5 word crisp theme uniting the book right now (max 32 chars)",
  "together": "2 clear, grounded sentences explaining the book's central thread across its map, cornerstones/chapters, and active writing chats.",
  "edge_reasons": {
    "<item_id>": {
      "edge": "2-4 word conceptual edge label shown on the canvas thread (e.g. 'maps all cornerstones', 'core somatic thesis', 'active writing thread', 'captures lived quotes')",
      "why": "1 crisp sentence (max 14 words) explaining how this piece advances the book right now"
    }
  }
}"""


_VOLATILE_AGE_PREFIX_RE = re.compile(r"\(\s*(?:just\s+now|\d+\s*(?:s|sec|m|min|h|hr|d|day)s?\s+ago)\s*\)\s*[—-]?\s*", re.IGNORECASE)


def _constellation_fingerprint(scope_id: str, commits: list[str], items: list[dict[str, str]], *, repo_kind: str = "startup") -> str:
    h = hashlib.sha256()
    h.update(f"{scope_id}|{repo_kind}".encode("utf-8"))
    for c in commits[:5]:
        h.update(c[:120].encode("utf-8", errors="ignore"))
    for it in items[:14]:
        # Strip live relative age prefixes like "(2m ago)" or "(14s ago)" so clock ticks NEVER thrash the GPU!
        stable_hint = _VOLATILE_AGE_PREFIX_RE.sub("", str(it.get("hint") or "")).strip()[:100]
        h.update(f"{it.get('id')}|{it.get('category')}|{it.get('title')}|{stable_hint}".encode("utf-8", errors="ignore"))
    return f"const:{scope_id[:20]}:{h.hexdigest()[:12]}"


def get_cached_constellation_summary(
    scope_id: str,
    repo_name: str,
    branch: str,
    commits: list[str],
    dirty: list[str],
    items: list[dict[str, str]],
    *,
    repo_root: str = "",
    repo_kind: str = "startup",
    trigger_async: bool = True,
    on_ready: Callable[[], None] | None = None,
) -> dict[str, Any] | None:
    """Synthesize what a repo/book hub and its connected docs/chats mean TOGETHER (cached by hash)."""
    if not items:
        return None
    key = _constellation_fingerprint(scope_id, commits, items, repo_kind=repo_kind)
    cache = _load_cache()
    if key in cache:
        return cache[key]
    if not trigger_async:
        return None
    provs = resolve_task_providers("summaries", repo_root)
    if not provs:
        return None

    with _cache_lock:
        if key in _inflight or _failed_until.get(key, 0.0) > time.time():
            return cache.get(key)
        _inflight.add(key)

    def worker() -> None:
        try:
            provider, api_key, model_ov = provs[0]
            if repo_kind == "book":
                lines = [f"Book / Manuscript: {repo_name}"]
                lines.append("\nConnected chapters, map & writing threads on the canvas (provide edge_reasons keyed by exact id):")
                for it in items[:8]:
                    lines.append(f"- id={it['id']} | type={it.get('category','')} | title={it.get('title','')} | context={it.get('hint','')[:150]}")
                sys_prompt = BOOK_CONSTELLATION_SYSTEM_PROMPT
            else:
                lines = [f"Repo/Hub: {repo_name} (branch: {branch or 'local'})"]
                if commits:
                    lines.append("Recent commits:\n" + "\n".join(f"- {c}" for c in commits[:4]))
                if dirty:
                    lines.append("Modified files right now: " + ", ".join(dirty[:6]))
                lines.append("\nConnected items on the canvas (provide edge_reasons keyed by exact id):")
                for it in items[:8]:
                    lines.append(f"- id={it['id']} | type={it.get('category','')} | title={it.get('title','')} | context={it.get('hint','')[:150]}")
                sys_prompt = CONSTELLATION_SYSTEM_PROMPT

            parsed = _call_llm_json(provider, api_key, sys_prompt, "\n".join(lines), max_tokens=900, model=model_ov)
            if parsed:
                raw_edges = parsed.get("edge_reasons") or {}
                clean_edges: dict[str, dict[str, str]] = {}
                if isinstance(raw_edges, dict):
                    for eid, val in raw_edges.items():
                        if isinstance(val, dict):
                            edge_lbl = str(val.get("edge") or "").strip()[:32]
                            why_txt = str(val.get("why") or "").strip()[:140]
                            if edge_lbl or why_txt:
                                clean_edges[str(eid)] = {"edge": edge_lbl, "why": why_txt}
                entry = {
                    "headline": str(parsed.get("headline") or "").strip()[:38],
                    "together": str(parsed.get("together") or "").strip()[:520],
                    "edge_reasons": clean_edges,
                    "provider": provider,
                    "_ts": time.time(),
                }
                _save_cache_entry(key, entry)
                if on_ready:
                    on_ready()
            else:
                with _cache_lock:
                    _failed_until[key] = time.time() + 300.0
        except Exception:
            with _cache_lock:
                _failed_until[key] = time.time() + 300.0
        finally:
            with _cache_lock:
                _inflight.discard(key)

    _AI_POOL.submit(worker)
    return None


CONTEXT_PROMPT_SYSTEM = """You are the embedded AI partner inside SpareMonitor, a founder's live spatial whiteboard.
The founder clicked a specific bubble and is prompting you WITH THAT BUBBLE'S FULL CONTEXT + ITS RELATED BUBBLES.

Rules:
1. Lead with the crisp, direct outcome (2-4 tight sentences or bullets — every word earns its spot).
2. Use the connected/related bubbles to keep answers consistent with the rest of the startup.
3. If the bubble is backed by a Markdown document AND the user explicitly asks to edit, add, rewrite, update, or remove content in that document, return the complete updated Markdown in "updated_markdown" (preserving all existing sections/formatting not meant to change). Otherwise set "updated_markdown" to "".
4. STRICT HONESTY RULE: You ONLY answer questions or edit the selected Markdown file. You do NOT have shell tools, image generators, or access to run jobs in another chat. NEVER pretend or claim you started renders, ran code, deployed anything, or forwarded a command to another agent. If the user says "go" or asks to execute a task in the chat, honestly say this mode only edits the doc / answers questions, and point them to switch the dock to "Send to Chat".

Return ONLY valid JSON:
{
  "reply": "Crisp direct response explaining what you found or what you changed in the doc.",
  "updated_markdown": ""
}"""


def run_contextual_ai_prompt(
    prompt_text: str,
    *,
    bubble_title: str,
    bubble_category: str,
    bubble_summary: str,
    doc_path: str = "",
    doc_content: str = "",
    related: list[dict[str, str]] | None = None,
    repo_root: str = "",
) -> dict[str, Any]:
    """Answer a founder prompt using the clicked bubble + its live .md + its connected neighbors."""
    provs = resolve_task_providers("enhance_prompt", repo_root)
    if not provs:
        raise RuntimeError("No AI provider configured. Open Settings → AI & Voice to connect Ollama or add an API key.")
    provider, api_key, model_ov = provs[0]

    ctx_parts = [
        f"SELECTED BUBBLE: {bubble_title} (category: {bubble_category})",
        f"SUMMARY: {bubble_summary}",
    ]
    if related:
        rel_lines = [
            f"- {r.get('title','')} [{r.get('category','')}] — why connected: {r.get('edge','') or r.get('why','')} | {r.get('summary','')[:160]}"
            for r in related[:8]
        ]
        ctx_parts.append("RELATED / CONNECTED CONTEXT:\n" + "\n".join(rel_lines))
    if doc_path and doc_content:
        ctx_parts.append(f"CURRENT MARKDOWN DOC ({doc_path}):\n```markdown\n{doc_content[:24000]}\n```")
    ctx_parts.append(f"\nFOUNDER PROMPT:\n{prompt_text.strip()}")

    full_prompt = "\n\n".join(ctx_parts)
    if provider == "ollama":
        raw = _call_ollama(model_ov or api_key, CONTEXT_PROMPT_SYSTEM, full_prompt, max_tokens=1800)
    elif provider == "anthropic":
        raw = _call_anthropic(api_key, CONTEXT_PROMPT_SYSTEM, full_prompt, max_tokens=3600, model=model_ov)
    elif provider == "gemini":
        raw = _call_gemini(api_key, CONTEXT_PROMPT_SYSTEM, full_prompt, model=model_ov, max_tokens=2048)
    elif provider == "custom":
        raw = _call_custom_openai(api_key, CONTEXT_PROMPT_SYSTEM, full_prompt, model=model_ov, max_tokens=2048)
    else:
        raw = _call_openai(api_key, CONTEXT_PROMPT_SYSTEM, full_prompt, model=model_ov, max_tokens=2048)

    parsed = _extract_json_obj(raw)
    if not parsed:
        return {"reply": (raw or "").strip() or "Done.", "updated_markdown": "", "provider": provider}
    return {
        "reply": str(parsed.get("reply") or "").strip(),
        "updated_markdown": str(parsed.get("updated_markdown") or ""),
        "provider": provider,
    }


HUMAN_BRIEF_SYSTEM_PROMPT = """You are a sharp technical co-founder translating an AI agent's Markdown report into a clear, faithful brief for a founder glancing at a second monitor.
Rules:
1. Plain English without dumbing down: strip raw file paths, UUIDs, and noisy metric dumps (like "p99", "hiRB", "R-B = -14"), but KEEP the exact causal mechanism, rule, or distinction so the takeaway is 100% technically accurate.
2. NEVER over-simplify a nuanced rule into a false slogan or reverse cause-and-effect.
3. Focus ONLY on the LATEST update/result in the document (usually near the bottom if there are multiple rounds).
4. For "bubble_label": write a 3-5 word crisp label (max 32 chars) describing WHAT is actually broken, fixed, or tested so the founder knows what the bubble is BEFORE clicking it (e.g. "Interrupt quips were too slow", "4 bedroom lighting checks", "Mobile framing pulled back"). NEVER use generic meta-words like "Implementation Note", "Spec", "Report", "Summary", "Plan", "Overview", "Notes", "Audit", or "Update".
5. NEVER use em dashes (—) anywhere. Use commas or periods instead. NEVER paste raw file paths (like data/characters/...) or job UUIDs.

Return ONLY valid JSON:
{
  "bubble_label": "3-5 word crisp problem/topic label (max 32 chars, ZERO meta-words like Note/Spec/Report).",
  "what_landed": "1-2 clear, accurate plain-English sentences saying what just finished and the exact takeaway (max 210 chars).",
  "decision": "1 crisp plain-English sentence telling the founder the exact choice or next step waiting on them (max 150 chars, or empty string if none)."
}"""


def get_cached_human_brief(
    doc_key: str,
    title: str,
    raw_md: str,
    *,
    repo_root: str = "",
    trigger_async: bool = True,
    on_ready: Callable[[], None] | None = None,
) -> dict[str, Any] | None:
    """Produce a dead-simple plain-English 2-line brief of the latest update in a pop-in report."""
    h = hashlib.sha256()
    h.update(doc_key.encode("utf-8"))
    # Hash tail + head so appended sections immediately invalidate cache
    h.update(raw_md[:1200].encode("utf-8", errors="ignore"))
    h.update(raw_md[-4000:].encode("utf-8", errors="ignore"))
    key = f"hbrief5:{doc_key[:20]}:{h.hexdigest()[:12]}"

    cache = _load_cache()
    if key in cache:
        return cache[key]
    if not trigger_async:
        return None
    provs = resolve_task_providers("summaries", repo_root)
    if not provs:
        return None

    with _cache_lock:
        if key in _inflight or _failed_until.get(key, 0.0) > time.time():
            return cache.get(key)
        _inflight.add(key)

    def worker() -> None:
        try:
            provider, api_key, model_ov = provs[0]
            # Feed title + tail of the document (where the latest round/results live!)
            snippet = raw_md[-5500:] if len(raw_md) > 5500 else raw_md
            prompt = f"REPORT TITLE: {title}\n\nLATEST CONTENT:\n{snippet}"
            parsed = _call_llm_json(provider, api_key, HUMAN_BRIEF_SYSTEM_PROMPT, prompt, model=model_ov)
            if parsed:
                entry = {
                    "bubble_label": _clip_words(str(parsed.get("bubble_label") or ""), 44),
                    "what_landed": _clean_ai_prose(str(parsed.get("what_landed") or ""))[:360],
                    "decision": _clean_ai_prose(str(parsed.get("decision") or ""))[:240],
                    "provider": provider,
                    "_ts": time.time(),
                }
                _save_cache_entry(key, entry)
                if on_ready:
                    on_ready()
            else:
                with _cache_lock:
                    _failed_until[key] = time.time() + 300.0
        except Exception:
            with _cache_lock:
                _failed_until[key] = time.time() + 300.0
        finally:
            with _cache_lock:
                _inflight.discard(key)

    _AI_POOL.submit(worker)
    return None


SIMPLE_DOC_SYSTEM_PROMPT = """You are a sharp technical co-founder distilling a startup Markdown document into a clear, accurate plain-English summary for a founder glancing at their whiteboard.

HARD RULES:
1. Clarity WITHOUT over-simplification: cut raw file paths, UUIDs, CSS IDs, and noisy metric dumps (like "p99", "R-B = -46", "hiRB"), but PRESERVE the exact technical/design rule, causal mechanism, and nuance. Keep real domain terms (like "camera auto white balance", "scene light vs skin tone", "aspect ratio") whenever removing them would distort what is actually true.
2. NEVER invent dumbed-down slogans or flip cause-and-effect. Every takeaway must be strictly faithful to the document.
3. If the doc has multiple dated rounds/sections, focus on the LATEST state/results (usually at the bottom) so the founder knows what matters RIGHT NOW.
4. Keep sentences tight, scannable, and direct. Zero fluff.
5. NEVER use em dashes (—) anywhere. Use periods or commas instead.
6. NEVER include raw file paths (like data/characters/sheets/kaway.png), pixel sizes, or job UUIDs in tldr or points. If the doc is just a short visual asset with no extra takeaways beyond tldr and watch_out, return an empty list [] for "points".

Return ONLY valid JSON:
{
  "tldr": "1-2 clear, accurate sentences explaining what this document is and the real takeaway right now (max 240 chars).",
  "points": [
    "0 to 5 concise, technically faithful takeaways (under 20 words each, zero raw file paths or UUIDs)."
  ],
  "decision": "1 clear sentence telling the founder the exact choice or next step waiting on them (empty string if none).",
  "watch_out": "Optional 1 clear sentence about a key rule or thing not to mess up (empty string if none)."
}"""


def get_simple_doc_explanation(
    doc_key: str,
    title: str,
    raw_md: str,
    *,
    repo_root: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Return a cached 7th-grade plain-English explanation of ANY Markdown doc (synchronously if needed)."""
    h = hashlib.sha256()
    h.update(doc_key.encode("utf-8"))
    h.update(raw_md[:2500].encode("utf-8", errors="ignore"))
    h.update(raw_md[-5000:].encode("utf-8", errors="ignore"))
    key = f"simple5:{doc_key[:24]}:{h.hexdigest()[:12]}"

    cache = _load_cache()
    if not force_refresh and key in cache:
        return cache[key]

    # Extract embedded images from the raw Markdown so Simple view shows visuals front-and-center
    images: list[dict[str, str]] = []
    for line in raw_md.splitlines():
        im = re.match(r"^\s*!\[([^\]]*)\]\(([^)]+)\)\s*$", line)
        if im:
            images.append({"caption": im.group(1).strip(), "path": im.group(2).strip()})

    provs = resolve_task_providers("summaries", repo_root)
    if not provs:
        return {
            "tldr": f"Plain-English summary unavailable offline ({title}). Switch to Full MD to read.",
            "points": [],
            "decision": "",
            "watch_out": "",
            "images": images[-2:],
            "provider": "offline",
        }

    provider, api_key, model_ov = provs[0]
    # Feed head (purpose/rules) + tail (latest results) so long docs never lose their newest section!
    if len(raw_md) > 8000:
        body_excerpt = raw_md[:2200] + "\n\n[...middle omitted...]\n\n" + raw_md[-5800:]
    else:
        body_excerpt = raw_md
    prompt = f"DOCUMENT TITLE: {title}\n\nMARKDOWN CONTENT:\n{body_excerpt}"

    parsed = _call_llm_json(provider, api_key, SIMPLE_DOC_SYSTEM_PROMPT, prompt, model=model_ov)
    if not parsed:
        return {
            "tldr": f"Could not simplify {title} right now. Switch to Full MD to inspect.",
            "points": [],
            "decision": "",
            "watch_out": "",
            "images": images[-2:],
            "provider": provider,
        }

    entry = {
        "tldr": _clip_words(str(parsed.get("tldr") or ""), 320),
        "points": [_clip_words(str(x), 220) for x in (parsed.get("points") or []) if str(x).strip()][:5],
        "decision": _clip_words(str(parsed.get("decision") or ""), 240),
        "watch_out": _clip_words(str(parsed.get("watch_out") or ""), 220),
        "images": images[-2:],
        "provider": provider,
        "_ts": time.time(),
    }
    _save_cache_entry(key, entry)
    return entry


TURN_BRIEF_SYSTEM_PROMPT = """You are a sharp technical co-founder summarizing the LATEST exchange in an active AI coding/product chat for a founder glancing over at their second monitor.

HARD RULES:
1. Summarize ONLY the [LATEST EXCHANGE] (use [PREVIOUS CONTEXT] solely to understand what the user is referring to, NEVER blend superseded claims from the previous turn into the new takeaway).
2. Clarity WITHOUT over-simplification: strip raw file paths, UUIDs, and CSS/code noise, but PRESERVE the exact causal rule, distinction, or correction. If the agent corrected an earlier oversimplification ("No, the real rule is X, not Y"), state the exact real rule accurately. Keep real domain terms (like "camera auto white balance", "scene light vs skin color") whenever dropping them would distort the meaning.
3. NEVER invent pithy soundbites or reverse cause-and-effect (every bullet must be strictly faithful to what the agent actually said).
4. Concise and effortless to scan in 3-5 seconds.
5. NEVER use em dashes (—) anywhere. Use periods or commas instead. NEVER paste raw file paths or UUIDs.
6. BUILT-IN ENVIRONMENT RULE: SpareMonitor ALREADY has the live browser and dev environment built in right beside this panel. NEVER tell the founder to "Open Chrome", "Hit Ctrl+C", "restart your dev server", or "re-run dev_call.sh" in "decision" — instead, state the real live product check or choice waiting on them (e.g. "Try the updated feature live right now to check speed and feel, or pick Option A vs Option B.").

Return ONLY valid JSON:
{
  "headline": "3-6 word accurate headline of what just happened (max 44 chars)",
  "what_happened": "1-3 clear, technically faithful sentences explaining the exact fix, correction, or takeaway from the latest turn without cutting important context short (max 380 chars).",
  "bullets": ["2 to 4 concise, faithful takeaways from the latest turn with NO periods and NO punctuation at all (up to 24 words each, no commas/periods/colons/semicolons/dashes/ellipsis)"],
  "decision": "1 clear plain-English sentence telling the founder what THEY need to test live, try out, or decide next (e.g. 'Try the updated flow live to check how it feels' or 'Pick Option A or B'). NEVER mention Chrome or restarting/running a dev server."
}"""


def _clean_decision_environment_noise(text: str) -> str:
    """Strip built-in SpareMonitor environment boilerplate (Chrome / manual dev-server restart instructions) from decision text."""
    s = _clean_ai_prose(text)
    if not s:
        return ""
    s = re.sub(r"\b(?:Open|Launch)\s+Chrome\s+and\s+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bin\s+(?:Google\s+)?Chrome\b", "in SpareMonitor", s, flags=re.IGNORECASE)
    # Strip "Restart your dev server by stopping it (with Ctrl+C) and re-running dev_call.sh to ..."
    s = re.sub(
        r"^(?:First,?\s+)?(?:re-?start|stop\s+and\s+re-?start|kill\s+and\s+re-?start|re-?run)\s+(?:your\s+|the\s+)?(?:local\s+)?(?:dev\s*server|server|dev_call\.sh)(?:\s+by\s+[^.,;]+)?(?:\s+and\s+re-?run(?:ning)?\s+\S+)?\s*(?:to\s+|and\s+|so\s+(?:that\s+)?)?",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip(" ,;:-")
    if s:
        s = s[0].upper() + s[1:]
    return s


_WALKTHROUGH_PHRASE_RE = re.compile(r"\bwalk\s+(?:me\s+)?through\b|\bwalkthrough\b", re.IGNORECASE)
_IN_CHAT_FLOWCHART_WALKTHROUGH_RE = re.compile(
    r"(?:"
    r"\bflow\s*chart\b.{0,120}\b(?:in\s+chat|right\s+here|how\s+you\s+(?:did|handled)|what\s+you\s+just\s+asked|echo\s+my\s+words)\b"
    r"|\b(?:right\s+here\s+in\s+chat|visual\s+flow\s*chart)\b.{0,120}\b(?:handled|did|asked|flowchart)\b"
    r"|\bhere\s+is\s+how\s+i\s+did\s+exactly\s+what\s+you\s+just\s+asked\b"
    r")",
    re.IGNORECASE,
)


def is_in_chat_walkthrough_prompt(text: str) -> bool:
    """Return True when a user prompt is a SpareMonitor 'Walk me through' in-chat flowchart handoff."""
    s = (text or "").strip()
    if not s:
        return False
    return bool(_IN_CHAT_FLOWCHART_WALKTHROUGH_RE.search(s))


def build_in_chat_walkthrough_prompt(topic_ref: str) -> str:
    """Build the clean in-chat flowchart prompt (NEVER says 'walk me through' to the chat AI)."""
    t = (topic_ref or "what I just asked").strip().rstrip(".!?;:")
    return (
        f"Show me a simple visual flowchart right here in chat of how you handled {t}. "
        "Keep it high-level and echo my words back like 'here is how I did exactly what you just asked', skipping code details."
    )


def _polish_walkthrough_pick_prompt(prompt_txt: str, topic_ref: str) -> str:
    """Guarantee 'Walk me through' picks NEVER say 'walk me through' to the chat AI and always ask for a high-level in-chat flowchart."""
    s = (prompt_txt or "").strip()
    if not s:
        return build_in_chat_walkthrough_prompt(topic_ref)
    has_banned_phrase = bool(_WALKTHROUGH_PHRASE_RE.search(s))
    has_flowchart = bool(re.search(r"\bflow\s*chart\b", s, re.IGNORECASE))
    has_under_hood = bool(re.search(r"\bunder\s+the\s+hood\b|\binternal(?:s|ly)?\b|\bcode[- ]level\b", s, re.IGNORECASE))
    has_echo_intent = bool(re.search(r"\b(?:high[- ]level|plain[- ]english|my\s+words|what\s+you\s+just\s+asked|skipping\s+code)\b", s, re.IGNORECASE))
    if has_banned_phrase or not has_flowchart or has_under_hood or not has_echo_intent:
        return build_in_chat_walkthrough_prompt(topic_ref)
    return s


def _turn_brief_cache_key(session_id: str, recent_exchanges: list[tuple[str, str]]) -> str:
    tail = recent_exchanges[-2:]
    h = hashlib.sha256()
    h.update(session_id.encode("utf-8"))
    for ask, reply in tail:
        h.update(ask[:400].encode("utf-8", errors="ignore"))
        h.update(reply[:1200].encode("utf-8", errors="ignore"))
        h.update(reply[-1400:].encode("utf-8", errors="ignore"))
    return f"turnbrief7:{session_id[:16]}:{h.hexdigest()[:12]}"


def get_cached_turn_brief(
    session_id: str,
    recent_exchanges: list[tuple[str, str]],
    *,
    repo_root: str = "",
    trigger_async: bool = True,
    force_sync: bool = False,
    priority_level: int = 1,
    on_ready: Callable[[], None] | None = None,
) -> dict[str, Any] | None:
    """Synthesize a sharp, faithful 'What Just Happened' card for the latest sizeable exchange in a chat."""
    if not recent_exchanges:
        return None
    # Hash the last 2 exchanges (ask + full reply) so every new sizeable reply triggers a fresh brief
    tail = recent_exchanges[-2:]
    key = _turn_brief_cache_key(session_id, recent_exchanges)

    cache = _load_cache()
    if key in cache:
        return {**cache[key], "ready": True, "is_stale": False, "synthesizing": False}

    sum_route_cfg = (load_ai_config().get("routing") or {}).get("summaries") or {}
    explicit_sum_prov = str(sum_route_cfg.get("provider") or "auto").strip().lower()
    provs = resolve_task_providers("summaries" if explicit_sum_prov != "auto" else "next_prompt_picks", repo_root)
    if not provs:
        return None

    def _compute(prio: int = 1) -> dict[str, Any] | None:
        lines: list[str] = []
        repo_test_ctx = _extract_repo_testing_context(repo_root)
        if repo_test_ctx:
            lines.append("[HOW THIS REPO TESTS CHANGES]\n" + repo_test_ctx)

        def _head_tail_reply(r: str) -> str:
            s = (r or "").strip()
            if len(s) <= 2800:
                return s
            return s[:1200] + "\n...\n" + s[-1600:]

        if len(tail) == 2:
            prev_ask, prev_reply = tail[0]
            lines.append(f"[PREVIOUS CONTEXT ONLY - DO NOT BLEND SUPERSEDED CLAIMS]\nUSER: {prev_ask[:300]}")
            if prev_reply:
                lines.append(f"AGENT: {prev_reply[:500]}")
            cur_ask, cur_reply = tail[1]
            lines.append(f"[LATEST EXCHANGE - SUMMARIZE THIS ACCURATELY]\nUSER: {cur_ask[:600]}")
            if cur_reply:
                lines.append(f"AGENT REPLY:\n{_head_tail_reply(cur_reply)}")
        else:
            cur_ask, cur_reply = tail[0]
            lines.append(f"[LATEST EXCHANGE - SUMMARIZE THIS ACCURATELY]\nUSER: {cur_ask[:600]}")
            if cur_reply:
                lines.append(f"AGENT REPLY:\n{_head_tail_reply(cur_reply)}")
        parsed: dict[str, Any] | None = None
        provider = ""
        for p_cand, k_cand, m_cand in provs:
            parsed = _call_llm_json(
                p_cand,
                k_cand,
                TURN_BRIEF_SYSTEM_PROMPT,
                "\n\n".join(lines),
                priority=prio,
                max_tokens=560,
                fast_kv_json=(p_cand == "ollama"),
                model=m_cand,
            )
            if parsed:
                provider = p_cand
                break
        if not parsed:
            return None
        entry = {
            "headline": _clip_words(str(parsed.get("headline") or ""), 48),
            "what_happened": _clip_words(str(parsed.get("what_happened") or ""), 420),
            "bullets": [_clip_words(str(x), 240) for x in (parsed.get("bullets") or []) if str(x).strip()][:4],
            "decision": _clip_words(_clean_decision_environment_noise(str(parsed.get("decision") or "")), 240),
            "provider": provider,
            "_ts": time.time(),
        }
        _save_cache_entry(key, entry)
        return {**entry, "ready": True, "is_stale": False, "synthesizing": False}

    if force_sync:
        with _cache_lock:
            already_inflight = key in _inflight
        if already_inflight:
            waited = _wait_for_inflight_cache(key, timeout=16.0)
            if waited:
                return {**waited, "ready": True, "is_stale": False, "synthesizing": False}
        out = _compute(prio=2)
        if out:
            if on_ready:
                on_ready()
            return out
        return None

    loading_stub = {
        "headline": "",
        "what_happened": "",
        "bullets": [],
        "decision": "",
        "ready": False,
        "is_stale": True,
        "synthesizing": True,
    }
    if not trigger_async:
        return loading_stub

    with _cache_lock:
        if key in _inflight or _failed_until.get(key, 0.0) > time.time():
            return loading_stub
        _inflight.add(key)

    def worker() -> None:
        try:
            res = _compute(prio=priority_level)
            if res and on_ready:
                on_ready()
            elif not res:
                with _cache_lock:
                    _failed_until[key] = time.time() + 30.0
        except Exception:
            with _cache_lock:
                _failed_until[key] = time.time() + 30.0
        finally:
            with _cache_lock:
                _inflight.discard(key)

    _AI_HOT_POOL.submit(worker)
    return loading_stub


OVERNIGHT_BRIEF_SYSTEM_PROMPT = """You are a founder's sharp chief-of-staff writing a 10-second "Where You Left Off" morning/overnight review card after they went to sleep or stepped away from their AI IDE.

HARD RULES:
1. Write at a 7th-grade plain-English reading level, zero jargon, zero pixel math, zero corporate fluff, and NEVER use em dashes (—).
2. Ground EVERY word strictly in the threads, decisions, and handoff notes provided below. NEVER invent projects, topics, or examples that are not in the input.
3. Tell them in 2 short sentences EXACTLY where they left off across their recent chats and projects.
4. Highlight the single clearest first move to pick up right now.
5. SpareMonitor already has the built-in browser and dev environment: NEVER write "Open Chrome", "Restart the dev server", or "run dev_call.sh" in "first_move". State the actual product check or decision instead.

Return ONLY valid JSON:
{
  "headline": "Short crisp status grounded in the actual threads below (max 42 chars)",
  "where_you_left_off": "2 crisp plain-English sentences summing up what finished last and what is still in motion (max 240 chars).",
  "first_move": "1 concrete, effortless next product step or live check to start with right now (max 150 chars, NEVER Chrome or dev-server restart instructions)."
}"""


def get_cached_overnight_brief(
    fingerprint: str,
    context_text: str,
    *,
    repo_root: str = "",
    on_ready: Callable[[], None] | None = None,
    trigger_async: bool = True,
) -> dict[str, Any] | None:
    """Stale-while-revalidate 7th-grade 'Where You Left Off' morning/daily brief (<1ms non-blocking)."""
    prefix = "overnight4:"
    key = f"{prefix}{hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()[:14]}"
    cache = _load_cache()
    if key in cache:
        return cache[key]
    stale = _latest_cached_by_prefix(cache, prefix)
    if not trigger_async:
        return stale
    provs = resolve_task_providers("summaries", repo_root)
    if not provs:
        return stale
    with _cache_lock:
        if key in _inflight or _failed_until.get(key, 0.0) > time.time():
            return stale
        _inflight.add(key)

    def worker() -> None:
        try:
            provider, api_key, model_ov = provs[0]
            parsed = _call_llm_json(provider, api_key, OVERNIGHT_BRIEF_SYSTEM_PROMPT, context_text[:4500], model=model_ov)
            if parsed:
                entry = {
                    "headline": _clean_ai_prose(str(parsed.get("headline") or ""))[:48],
                    "where_you_left_off": _clean_ai_prose(str(parsed.get("where_you_left_off") or ""))[:280],
                    "first_move": _clean_decision_environment_noise(str(parsed.get("first_move") or ""))[:200],
                    "provider": provider,
                    "_ts": time.time(),
                }
                _save_cache_entry(key, entry)
                if on_ready:
                    on_ready()
            else:
                with _cache_lock:
                    _failed_until[key] = time.time() + 300.0
        except Exception:
            with _cache_lock:
                _failed_until[key] = time.time() + 300.0
        finally:
            with _cache_lock:
                _inflight.discard(key)

    _AI_POOL.submit(worker)
    return stale


def clear_ai_cache_for_session(session_id: str, *, scope: str = "all") -> None:
    sid = session_id[:16]
    summary_prefixes = (
        f"chat:{sid}",
        f"ttitle2:{sid}",
        f"turnbrief8wt:{sid}",
        f"turnbrief7:{sid}",
        f"turnbrief6:{sid}",
        f"turnbrief5:{sid}",
        f"turnbrief4:{sid}",
        f"turnbrief3:{sid}",
    )
    future_prefixes = tuple(f"tfuture{v}:{sid}" for v in range(19, 0, -1))
    norm_scope = (scope or "all").strip().lower()
    if norm_scope == "summary":
        prefixes = summary_prefixes
    elif norm_scope == "future":
        prefixes = future_prefixes
    else:
        prefixes = summary_prefixes + future_prefixes
    with _cache_lock:
        cache = _load_cache()
        for k in list(cache.keys()):
            if any(k.startswith(p) for p in prefixes):
                cache.pop(k, None)
        for k in list(_failed_until.keys()):
            if any(k.startswith(p) for p in prefixes):
                _failed_until.pop(k, None)
        try:
            if CACHE_PATH.parent.is_dir():
                tmp = CACHE_PATH.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, CACHE_PATH)
        except OSError:
            pass


_installed_mac_tools: list[str] | None = None


def _detect_installed_workflow_apps() -> list[str]:
    """Discover creator/dev Mac apps installed in /Applications (cached once, <1ms)."""
    global _installed_mac_tools
    if _installed_mac_tools is not None:
        return _installed_mac_tools
    watch = (
        ("OBS.app", "OBS (audio/video recording)"),
        ("Screen Studio.app", "Screen Studio (screen demo recording)"),
        ("Loom.app", "Loom"),
        ("CapCut.app", "CapCut"),
        ("DaVinci Resolve", "DaVinci Resolve"),
        ("Docker.app", "Docker"),
        ("Google Chrome.app", "Chrome"),
        ("Figma.app", "Figma"),
        ("Paper.app", "Paper"),
    )
    found: list[str] = []
    try:
        entries = set(os.listdir("/Applications"))
        for app_entry, label in watch:
            if app_entry in entries:
                found.append(label)
    except OSError:
        pass
    _installed_mac_tools = found
    return found


_repo_open_cache: dict[str, tuple[float, list[str]]] = {}


def _extract_repo_open_items(repo_root: str, max_items: int = 5) -> list[str]:
    """Quickly pull unchecked '- [ ] ...' items from HANDOFF.md / ROADMAP.md (cached 30s)."""
    if not repo_root:
        return []
    now = time.time()
    cached = _repo_open_cache.get(repo_root)
    if cached and (now - cached[0]) < 30.0:
        return cached[1]
    root_p = Path(repo_root).expanduser()
    items: list[str] = []
    candidates = (
        "HANDOFF.md",
        "docs/HANDOFF.md",
        "ROADMAP.md",
        "docs/ROADMAP.md",
        "TODO.md",
    )
    for rel in candidates:
        fp = root_p / rel
        if not fp.is_file():
            continue
        try:
            txt = fp.read_text(encoding="utf-8", errors="ignore")[:16000]
        except OSError:
            continue
        for line in txt.splitlines():
            m = re.match(r"^\s*[-*]\s*\[\s\]\s+(.+)$", line)
            if m:
                clean = re.sub(r"[`*_~]+", "", m.group(1)).strip()
                clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", clean)
                if 10 <= len(clean) <= 140 and clean not in items:
                    items.append(clean)
                    if len(items) >= max_items:
                        break
        if len(items) >= max_items:
            break
    _repo_open_cache[repo_root] = (now, items)
    return items


_repo_test_norms_cache: dict[str, tuple[float, str]] = {}


def _extract_repo_testing_context(repo_root: str) -> str:
    """Extract how this specific repo tests & verifies changes from AGENTS.md / CLAUDE.md / docs/HANDOFF.md."""
    if not repo_root:
        return ""
    now = time.time()
    hit = _repo_test_norms_cache.get(repo_root)
    if hit and (now - hit[0]) < 60.0:
        return hit[1]
    root_p = Path(repo_root).expanduser()
    clues: list[str] = []
    test_re = re.compile(r"\b(live\s+call|quality\s+benchmark|qa|voiceover|preview)\b", re.I)
    env_noise_re = re.compile(r"\b(chrome|dev_call|ctrl\+c|restart\s+(?:your\s+|the\s+)?dev\s*server|npm\s+run\s+dev)\b", re.I)
    for rel in ("AGENTS.md", "CLAUDE.md", "docs/HANDOFF.md", "HANDOFF.md"):
        fp = root_p / rel
        if not fp.is_file():
            continue
        try:
            txt = fp.read_text(encoding="utf-8", errors="ignore")[:10000]
        except OSError:
            continue
        for ln in txt.splitlines():
            s = ln.strip()
            if 18 <= len(s) <= 220 and test_re.search(s) and not env_noise_re.search(s):
                clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
                clues.append(clean)
                if len(clues) >= 4:
                    break
        if len(clues) >= 4:
            break
    summary = "\n".join(f"- {c}" for c in clues[:4])
    _repo_test_norms_cache[repo_root] = (now, summary)
    return summary


_LITERAL_LETTERED_OPTS_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*•]\s*)?(?:\*\*)?(?:Option\s+[A-D]\b|[A-D](?:\s*\(Recommended\))?\s*[:.)—-])",
    re.IGNORECASE,
)

_HUMAN_HANDOFF_PURCHASE_RE = re.compile(
    r"\b(?:add\s+to\s+cart|check\s*out\s+(?:whenever|now|when\s+you|in\s+the\s+browser|on\s+)|ready\s+to\s+buy|complete\s+(?:the\s+)?payment|purchase\s+(?:it|the\s+domain)|buy\s+it\s+(?:on|at)|snag\s+@|claim\s+@)\b",
    re.IGNORECASE,
)
_HUMAN_HANDOFF_SIGNIN_RE = re.compile(
    r"\b(?:sign\s*in\s+(?:yourself|directly|in\s+the\s+browser)|log\s*in\s+(?:yourself|directly|in\s+the\s+browser)|complete\s+(?:2fa|two-?factor|the\s+captcha|verification)|verify\s+you\s+are\s+human|approve\s+(?:it\s+)?on\s+your\s+phone)\b",
    re.IGNORECASE,
)
_HUMAN_HANDOFF_ACTION_RE = re.compile(
    r"\b(?:only\s+you\s+can\s+do|complete\s+(?:this|that)\s+step\s+yourself|submit\s+the\s+(?:application|form)\s+yourself|enter\s+your\s+(?:card|billing|password))\b",
    re.IGNORECASE,
)
_CODE_FILE_EXTS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".scss", ".less",
    ".html", ".htm", ".swift", ".go", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".hpp",
    ".rb", ".php", ".sh", ".zsh", ".bash", ".sql", ".vue", ".svelte", ".json", ".toml",
    ".yaml", ".yml", ".xml", ".gradle", ".xcconfig", ".plist",
})
_CODING_TASK_SIGNAL_RE = re.compile(
    r"(?:"
    r"\b(?:implement(?:ed|ing)?|refactor(?:ed|ing)?|code|coding|script|function|component|endpoint|regex|css|html|javascript|typescript|python|swift|react|vue|svelte|sql|json|api|dom|canvas|loader|spinner|widget|animation|stylesheet|server\.py|app\.js|styles\.css|index\.html|git\s+(?:commit|checkout|push|pull|merge|branch|diff)|pull\s+request|unit\s+tests?|pytest|unittest|compile[ds]?|compilation|build\s+error|syntax\s+error|stack\s+trace|traceback|hot-?reload)\b"
    r"|\b[\w-]+\.(?:py|js|ts|tsx|jsx|css|html|swift|go|rs|json|sh|sql)\b"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_HUMAN_PAUSE_RE = re.compile(
    r"\b(?:add\s+to\s+cart|check\s*out\s+whenever|complete\s+(?:the\s+)?payment|buy\s+it\s+(?:on|at)|sign\s*in\s+(?:yourself|directly|in\s+the\s+browser)|log\s*in\s+(?:yourself|directly|in\s+the\s+browser)|complete\s+(?:2fa|two-?factor|the\s+captcha)|verify\s+you\s+are\s+human|approve\s+(?:it\s+)?on\s+your\s+phone|only\s+you\s+can\s+do|enter\s+your\s+(?:card|billing|password))\b",
    re.IGNORECASE,
)
_MULTI_CHOICE_BOTH_RE = re.compile(
    r"\b(?:and/or|both|either\s+.{2,60}\s+or\s+|ship\s+#?\w+.{0,80}\bor\b)\b",
    re.IGNORECASE,
)


def _is_coding_task_turn(
    last_ask: str,
    last_reply: str,
    *,
    touched: list[str] | None = None,
    human_handoff: dict[str, str] | None = None,
) -> bool:
    """Return True when the latest turn is a software/UI/code engineering task (exclusively done by the AI)."""
    if human_handoff:
        return False
    for path in (touched or []):
        ext = Path(str(path or "")).suffix.lower()
        if ext in _CODE_FILE_EXTS:
            return True
    blob = f"{last_ask or ''}\n{(last_reply or '')[-1600:]}"
    if _CODING_TASK_SIGNAL_RE.search(blob):
        return True
    return False


def _detect_human_handoff_turn(reply: str, *, touched: list[str] | None = None) -> dict[str, str] | None:
    """Detect when the assistant paused for a non-coding human-only action (buy/checkout, sign-in/2FA, external claim/form)."""
    s = (reply or "").strip()
    if not s:
        return None
    tail = s[-1200:]
    # Avoid false positives when the assistant is merely discussing/implementing this feature in code/docs.
    if re.search(r"\b(LAUNCH_STORY|_detect_human_handoff|Next\s+Prompt\s+Picks|human-only\s+completion\s+chips)\b", tail, re.IGNORECASE):
        return None
    # Never treat a coding turn (touched code files or git checkout) as a human-only completion handoff
    # unless the assistant explicitly paused for a real external human-only step (e.g. 2FA/CAPTCHA/payment).
    has_code_files = any(Path(str(p or "")).suffix.lower() in _CODE_FILE_EXTS for p in (touched or []))
    if has_code_files and not _EXPLICIT_HUMAN_PAUSE_RE.search(tail):
        return None
    tail_no_git = re.sub(r"\bgit\s+checkout\b", "git switch", tail, flags=re.IGNORECASE)
    if _HUMAN_HANDOFF_PURCHASE_RE.search(tail_no_git):
        return {
            "kind": "purchase",
            "done_label": "Done — I bought it",
            "done_prompt": "Done, I bought it and finished checkout. What should we do next?",
            "snag_label": "Hit a snag",
            "snag_prompt": "I tried to finish buying it and ran into a snag. Help me sort it out.",
            "alt_label": "Try another option",
            "alt_prompt": "Let's pull it up on another option or come back to this step later.",
        }
    if _HUMAN_HANDOFF_SIGNIN_RE.search(tail_no_git):
        return {
            "kind": "signin",
            "done_label": "Done — I signed in",
            "done_prompt": "Done, I signed in and finished verification. Go ahead and continue.",
            "snag_label": "Hit a snag",
            "snag_prompt": "I ran into a snag signing in. Help me troubleshoot it.",
            "alt_label": "Skip for now",
            "alt_prompt": "Let's skip signing in for now and move on to another step.",
        }
    if _HUMAN_HANDOFF_ACTION_RE.search(tail_no_git):
        return {
            "kind": "action",
            "done_label": "Done — I did it",
            "done_prompt": "Done, I finished that step on my end. Keep going with what's next.",
            "snag_label": "Hit a snag",
            "snag_prompt": "I tried to do that step and ran into a snag. Help me work around it.",
            "alt_label": "Skip for now",
            "alt_prompt": "Let's skip that step for now and keep moving.",
        }
    return None


def _extract_closing_options_block(reply: str) -> str:
    """Detect explicit closing options (Option A/B/C, 1/2/3, or closing decision question) at the tail of an agent reply."""
    s = (reply or "").strip()
    if not s:
        return ""
    tail = s[-1600:]
    # Strip markdown file:// links so clean option text stands out
    tail_clean = re.sub(r"\[([^\]]+)\]\(file://[^)]+\)", r"\1", tail)
    lines = [ln.rstrip() for ln in tail_clean.splitlines()]
    non_empty_idxs = [i for i, ln in enumerate(lines) if ln.strip()]
    if not non_empty_idxs:
        return ""

    # First check if the reply ends with an explicit closing question or concrete next-step offer
    # (e.g. "Want me to ship X and/or Y?" or "Let me know if you'd like to wire up product videos or deploy the site.").
    last_idx = non_empty_idxs[-1]
    closing_q_line = lines[last_idx].strip()
    closing_offer_re = re.compile(
        r"\b(?:let\s+me\s+know\s+if\s+you(?:'d|\s+would)?\s+(?:like|want)\s+to|if\s+you(?:'d|\s+would)?\s+(?:like|want)\s+(?:me\s+)?to|next\s+we\s+can|happy\s+to\s+\w+\s+.{4,60}\s+or\s+)\b",
        re.IGNORECASE,
    )
    if (
        (closing_q_line.endswith("?") or closing_offer_re.search(closing_q_line))
        and len(closing_q_line) >= 18
        and not _LITERAL_LETTERED_OPTS_RE.search(tail_clean)
    ):
        q_start = last_idx
        if len(non_empty_idxs) >= 2 and last_idx - non_empty_idxs[-2] == 1:
            q_start = non_empty_idxs[-2]
        return "\n".join(ln for ln in lines[q_start:] if ln.strip()).strip()[-1400:]

    # Look backwards for a closing question or explicit option list near the end
    opt_line_re = re.compile(
        r"^\s*(?:[-*•]\s*)?(?:\*\*)?(?:Option\s+[A-D1-4]|[A-D](?:\s*\(Recommended\))?\s*[:.—-]|[1-4][.)]\s+\*\*|\*\*[A-D1-4]\b)",
        re.IGNORECASE,
    )
    q_header_re = re.compile(
        r"(?:\?\s*\**$|how do you want|which (?:one|option|direction|way)|want me to|two (?:options|calls|choices)|quick gut-check|next move|pick one)",
        re.IGNORECASE,
    )
    start_idx: int | None = None
    q_idx: int | None = None
    opt_idx: int | None = None
    for i in range(max(0, len(lines) - 20), len(lines)):
        ln = lines[i].strip()
        if not ln:
            continue
        if opt_line_re.search(ln) and opt_idx is None:
            opt_idx = i
        elif q_header_re.search(ln) and i >= len(lines) - 12:
            q_idx = i
    if q_idx is not None and (opt_idx is None or q_idx <= opt_idx):
        start_idx = q_idx
    elif opt_idx is not None:
        start_idx = max(0, opt_idx - 1)
    if start_idx is None:
        return ""
    block = "\n".join(ln for ln in lines[start_idx:] if ln.strip()).strip()
    if opt_idx is None and "?" not in block:
        return ""
    return block[-1400:]


THREAD_FUTURE_SYSTEM_PROMPT = """You help a solo founder steer an active AI conversation in plain everyday 6th-grade English.

Read [LATEST TURN] (and [AGENT'S EXACT CLOSING QUESTION / OPTIONS] if present) carefully, then return:
1) "plain_title": Crisp 2-6 word Title-Case topic/feature name for [LATEST TURN] ONLY (max 42 chars, NO trailing ellipsis) so the founder recognizes WHAT feature, bug, or decision they are working on RIGHT NOW in 0.2s. If the founder pivoted to a new request in an older chat, rename the thread to match [LATEST TURN] and NEVER keep an earlier turn's superseded topic. STRICTLY BANNED: copying or paraphrasing the user's raw conversational prompt ("I want...", "If I decide...", "The X needs to...", "Make it...", "Can you...", "Okay...", "These X are...").
2) "plain_where": 1 short everyday sentence on what to check or decide right now in [LATEST TURN] (NEVER mention opening Chrome or restarting a dev server).
3) "prompts": 4 genuinely USABLE next prompts across 4 DIFFERENT categories/angles written in natural FIRST-PERSON founder talk (literal 1-2 sentence messages to SEND DIRECTLY TO THE AI AGENT — 3 appear in Next Prompt Picks and 1 rotates into the chat box autocomplete, so ALL 4 must be distinct categories with zero overlap!).

LAW #0 — LITERAL FIRST-PERSON MESSAGE VOICE (NEVER VIOLATE!):
- Every "prompt" MUST be a ready-to-send first-person message from the founder to the agent ("I ...", "Can you ...", "Double-check ...", "Go ahead and ...").
- NEVER write 3rd-person meta-instructions about what to say (BANNED: "Confirm that the...", "Report that...", "Suggest adding...", "Ask to inspect...", "Ask to adjust...").

LAW #1 — MIRROR THE AGENT'S OWN CLOSING QUESTION & OPTIONS FIRST (HIGHEST PRIORITY):
- Look at the end of the Assistant's reply (and [AGENT'S EXACT CLOSING QUESTION / OPTIONS] if present).
- Focus on the FINAL closing question/decision — NEVER latch onto earlier nested sub-bullets as fake A/B options!
- Whenever the Assistant ALREADY offered literal lettered options (Option A / Option B):
  - Mirror THOSE EXACT OPTIONS 1:1 in the exact same order (Prompt 1 = A, Prompt 2 = B, Prompt 3 = combine/adjust, Prompt 4 = "Explain tradeoffs" asking for the short tradeoff before picking).
  - ONLY use labels like "A (Recommended)" / "B" when the Assistant ACTUALLY wrote lettered options A / B in [LATEST TURN].
- Whenever the Assistant offers 2+ tasks in a closing question ("Want me to ship X and/or Y, or Z?" or "Should we do X or Y?"):
  - Prompt 1 (label "Do both") MUST cover doing the main offered tasks together whenever combinable.
  - Prompt 2 and Prompt 3 cover the individual focused choices or the alternate path from that exact closing question.
  - Prompt 4 (label "Explain tradeoffs") asks for the quick tradeoff or risk before picking.
- If the Assistant ended with a single direct question (e.g. "Want me to wire X now?"), Prompt 1 ("Yes, do it") approves it, Prompt 2 ("Adjust first") asks to tweak it first, Prompt 3 ("Skip for now") declines/defers it, Prompt 4 ("Explain tradeoffs") asks how it affects existing behavior first.

LAW #1B — HUMAN-ONLY ACTION HANDOFF ("DONE — I DID IT") — STRICTLY NON-CODING ONLY:
- ONLY when the Assistant paused for a non-coding step ONLY the human can do (buying a domain, checkout/payment, signing in, 2FA/CAPTCHA, claiming a handle, submitting an external form):
  - Prompt 1 = 1-tap completion confirmation ("Done — I bought it", "Done — I signed in", or "Done — I did it").
  - Prompt 2 ("Hit a snag") = reporting a blocker during that human step.
  - Prompt 3 ("Try another option") = picking an alternative the assistant mentioned or skipping for now.
  - Prompt 4 ("Explain step") = asking what exact detail to double-check before finishing this step.

LAW #1C — AI EXCLUSIVELY DOES CODING TASKS (NEVER GUESS THE USER DID OR COMPLETED A CODING TASK!):
- The AI coding agent exclusively does ALL coding, implementation, UI changes, bug fixes, refactors, builds, and git tasks — the founder NEVER writes code or completes coding tasks themselves.
- On any coding task, NEVER guess or write a prompt claiming the founder did, tried doing, or completed the coding task (BANNED: "I just tried strip punctuation and add thinking orb loader...", "I just tried implementing/fixing/adding...", "Done, I fixed/updated/completed it", "Done — I did it", "I finished that coding step on my end").
- Always refer to the code change as what the agent shipped ("The update for ...", "The change to ..."), NEVER as a coding task the founder attempted or completed!

LAW #2 — NEVER ASSUME IT WORKED & NEVER INVENT UNRELATED FEATURES OR FAKE BUGS (CRITICAL!):
- SpareMonitor ALREADY has the live browser AND dev server built right beside this chat.
- ABSOLUTE BAN IN "prompts":
  - NEVER tell the founder or AI to restart/run dev servers, hit Ctrl+C, open Chrome, test in Chrome, refresh localhost, or repeat "What You Need To Decide / Do Next" human checks.
  - NEVER invent features, formats, or next milestones that were NOT mentioned in [LATEST TURN] (e.g., never make up PDF export, extra settings, or unrelated components!).
  - NEVER invent fake specific bugs or fake complaints the founder hasn't reported (do NOT claim a specific form fails to save or a color is too bright).
  - NEVER drag in old topics from earlier turns or parenthetical "(e.g., ...)" examples!
- When the agent JUST SHIPPED code/UI/config (no closing question/options):
  1) Pick 1 (label "Check edge cases" or "Verify live"): Ask the agent to double-check a real behavior, layout, or edge case of the EXACT change from [LATEST TURN] WITHOUT claiming it already worked.
  2) Pick 2 (label "Not working yet"): Honest first-person reply saying the exact named change from [LATEST TURN] isn't behaving right yet and asking the agent to inspect what's running / check the logs (NEVER say "I just tried <coding task>" and ZERO fabricated symptoms!).
  3) Pick 3 (label "Walk me through"): NEVER write the words "walk me through" in the prompt text! Ask the chat agent to draw a simple visual flowchart right here in chat of how it handled [LATEST TURN], keeping it intentionally high-level and echoing the founder's own words back framed like "here is how I did exactly what you just asked", skipping code details (NEVER assumes it worked!).
  4) Pick 4 (label "Looks good, wrap" or "Looks good"): The ONLY pick that assumes it worked. If [LATEST TURN] explicitly named a real next step, move to THAT exact mentioned step; otherwise confirm the named change looks good and ask to wrap up / commit (ZERO invented features!).
- When the agent HIT A BLOCKER / ERROR / FAILED TEST:
  - ZERO picks may say "It worked" or "Looks good"! Write 4 distinct grounded picks: 1) "Dig deeper" (trace the exact failure), 2) "Show options" (cleanest ways around the blocker), 3) "Simpler path" (simpler fix or revert), 4) "Check recent diff" (check what changed right before it broke).
- When the agent ONLY EXPLAINED / DISCUSSED / ANALYZED (no code shipped yet):
  - Write 4 distinct grounded steering picks anchored strictly in what the agent just explained ("Go ahead", "Check risks", "Simpler option", "Compare options").

LAW #3 — STRICT LATEST-TURN GROUNDING:
- Anchor "plain_title" and ALL 4 prompts 100% to [PROJECT / REPO], [FILES TOUCHED IN THIS CHAT], and [LATEST TURN].
- Every prompt must name the exact feature/component from [LATEST TURN] instead of vague "it" or "that fix".
- Every prompt MUST have a distinct category label (never repeat the same angle twice across the 4 prompts).
- Keep each prompt tight (1-2 crisp natural sentences, ~12-30 words). NEVER repeat the label inside the prompt text. Zero raw file paths, zero internal function names, zero database filenames, zero em dashes ("—").

Return ONLY valid JSON:
{
  "plain_title": "Crisp 2-6 word Title-Case topic/feature name (max 42 chars, NO ellipsis, NEVER echo raw user prompt voice)",
  "plain_where": "1 short everyday sentence on what to check or decide right now (max 88 chars)",
  "is_done": false,
  "prompts": [
    {"label": "2-3 word tag", "prompt": "Natural first-person plain-English reply to send back to AI #1"},
    {"label": "2-3 word tag", "prompt": "Natural first-person plain-English reply to send back to AI #2"},
    {"label": "2-3 word tag", "prompt": "Natural first-person plain-English reply to send back to AI #3"},
    {"label": "2-3 word tag", "prompt": "Natural first-person plain-English reply to send back to AI #4 (distinct category)"}
  ]
}"""


_BLEED_GUARD_WORDS = ("tiktok", "voiceover", "teleprompter", "sku", "obs", "cannabis")
_GENERIC_SUBJECT_ALLOWLIST = frozenset({
    "claude", "openai", "gpt", "ollama", "gemini", "codex", "cursor", "antigravity",
    "safari", "chrome", "webkit", "firefox", "swift", "python", "react", "next", "vite",
    "sparemonitor", "mindboard", "macos", "xcode", "finder", "docker", "postgres", "redis",
    "stripe", "github", "cloudflare", "vercel", "worker", "server", "browser", "canvas",
    "drawer", "sidebar", "thread", "model", "prompt", "build", "tests", "layout", "audio",
})
_FOREIGN_VOICE_CALL_SUBJECT_RE = re.compile(
    r"(?:\b([A-Z][a-z]{2,15})\s+(?:feels?|sounds?|responds?|replies?|is\s+faster|is\s+slower|call|voice)\b|\b(?:call|calling)\s+([A-Z][a-z]{2,15})\b|\b([A-Z][a-z]{2,15})'?s\s+(?:call|voice|speed)\b)"
)
_CODE_NOISE_IN_PROMPT_RE = re.compile(r"(/c/<[^>]+>|\b\w+\.db\b|\bexp_future\b|\bturn_sig\b)", re.IGNORECASE)

_BANNED_DEV_SERVER_PROMPT_RE = re.compile(
    r"(?:"
    r"\b(?:re-?start|start|stop|kill|bounce|re-?run|reboot)\b.{0,40}\b(?:dev\s*server|local\s*server|server\s*terminal|dev_call(?:\.sh)?|npm\s+run\s+dev|pnpm\s+dev|yarn\s+dev|uvicorn|flask\s+run)\b"
    r"|^(?:re-?start|stop\s+and\s+re-?start|re-?run|hit\s+ctrl\+c)\b.{0,35}\b(?:server|dev_call(?:\.sh)?)\b"
    r"|\bhit\s+ctrl\+c\b"
    r"|\bcheck\s+(?:the\s+)?startup\s+log\b"
    r")",
    re.IGNORECASE,
)
_BANNED_BROWSER_OPEN_PROMPT_RE = re.compile(
    r"(?:"
    r"^(?:open|refresh|reload|launch|go\s+to|visit)\b.{0,55}\b(?:chrome|browser|call\s+page|127\.0\.0\.1|localhost|live\s+test|dev\s+preview)\b"
    r"|\b(?:when\s+i\s+open|open|launch|refresh|reload|test\s+in|check\s+in)\s+(?:google\s+)?chrome\b(?!\s+red\b)"
    r"|\b(?:refresh|reload|visit)\s+(?:localhost|127\.0\.0\.1)\b"
    r")",
    re.IGNORECASE,
)
_BANNED_HUMAN_CHECK_PROMPT_RE = re.compile(
    r"^(?:check\s+if\b.{0,55}\b(?:faster|slower|better|working|works|responds?|replies?|fixed|live)\b"
    r"|test\s+(?:calling|if|whether|live)\b"
    r"|try\s+calling\b"
    r"|say\s+hi\b.{0,35}\b(?:test|check|see)\b"
    r"|verify\s+(?:that\s+)?(?:the\s+)?(?:startup\s+log|model\s+change|dev\s*server|she|it)\b)",
    re.IGNORECASE,
)
_BANNED_DEV_TOPIC_RE = re.compile(r"^(?:re-?start|start|run)\s+(?:the\s+|your\s+)?dev\s*server$|^open\s+chrome$", re.IGNORECASE)
_PROMPT_OVERLAP_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "your", "from", "into", "just",
    "now", "then", "will", "make", "sure", "check", "test", "next", "let", "lets",
    "have", "has", "had", "was", "were", "are", "been", "being", "about", "after",
    "before", "when", "what", "where", "which", "while", "should", "would", "could",
    "there", "their", "them", "they", "here", "more", "some", "still", "also",
    "very", "good", "look", "looks", "work", "works", "worked", "working", "live",
    "cleanly", "right", "need", "needs", "want", "wants", "like", "know", "take",
    "give", "keep", "move", "step", "thing", "things", "issue", "issues", "logs",
    "latest", "change", "changes", "update", "updated", "fix", "fixed", "please",
    "really", "actually", "currently", "anything", "something", "nothing", "everything",
})

_META_INSTRUCTION_PROMPT_RE = re.compile(
    r"(?:"
    r"^(?:confirm|report|suggest|propose|inform|notify|state|mention|tell\s+(?:the\s+)?(?:ai|agent)|ask\s+(?:the\s+)?(?:ai|agent)\s+to|instruct\s+(?:the\s+)?(?:ai|agent))\b"
    r"|\band\s+(?:suggest\s+adding|ask\s+to\s+(?:inspect|adjust|fix|check|change|move|update|add)|ask\s+the\s+(?:ai|agent)\s+to)\b"
    r")",
    re.IGNORECASE,
)

_ASSUMES_WORKED_RE = re.compile(
    r"(?:"
    r"\b(?:it\s+worked|that\s+worked|worked\s+cleanly|works\s+cleanly|works\s+now|works\s+mechanically|works\s+great|works\s+well|is\s+working\s+(?:great|well|cleanly|fine|now)|looks\s+good|look\s+good|all\s+good|feels\s+much\s+faster|feels\s+faster|feels\s+better|looks\s+much\s+cleaner|worked,\s*next)\b"
    r"|\bworks\s+for\s+\w+"
    r")",
    re.IGNORECASE,
)

_USER_CONFIRMED_WORKED_RE = re.compile(
    r"\b(?:that\s+worked|it\s+worked|works\s+great|looks\s+good|all\s+good|alright\s+its?\s+good|nice\s+that\s+worked|perfect|awesome,\s*that\s+worked)\b",
    re.IGNORECASE,
)

# Coding/engineering action verbs that belong exclusively to the AI agent — NEVER claim the founder tried, did, or completed these.
_CODING_ACTION_VERBS = (
    "strip", "stripping", "stripped",
    "add", "adding", "added",
    "remove", "removing", "removed",
    "fix", "fixing", "fixed",
    "update", "updating", "updated",
    "wire", "wiring", "wired",
    "build", "building", "built",
    "implement", "implementing", "implemented",
    "replace", "replacing", "replaced",
    "refactor", "refactoring", "refactored",
    "create", "creating", "created",
    "code", "coding", "coded",
    "write", "writing", "wrote",
    "edit", "editing", "edited",
    "modify", "modifying", "modified",
    "patch", "patching", "patched",
    "migrate", "migrating", "migrated",
    "compile", "compiling", "compiled",
    "deploy", "deploying", "deployed",
    "commit", "committing", "committed",
    "merge", "merging", "merged",
    "rename", "renaming", "renamed",
    "render", "rendering", "rendered",
    "parse", "parsing", "parsed",
    "sync", "syncing", "synced",
    "move", "moving", "moved",
    "switch", "switching", "switched",
    "enable", "enabling", "enabled",
    "disable", "disabling", "disabled",
    "hide", "hiding", "hid",
    "clean", "cleaning", "cleaned",
    "prevent", "preventing", "prevented",
    "support", "supporting", "supported",
    "wrap", "wrapping", "wrapped",
    "integrate", "integrating", "integrated",
    "install", "installing", "installed",
)
_LEADING_CODING_VERB_RE = re.compile(
    r"^(?:" + "|".join(_CODING_ACTION_VERBS) + r")\b",
    re.IGNORECASE,
)
_USER_DID_CODING_TASK_RE = re.compile(
    r"(?:"
    r"\bdone\s*[,!—–:\-]\s*i\s+(?:did|finished|completed|fixed|updated|added|built|wired|stripped|removed|implemented|coded|changed|shipped|ran|patched|resolved|handled|merged|deployed|integrated)\b"
    r"|\bi\s+(?:just\s+)?(?:finished|completed|did)\s+(?:the\s+|this\s+|that\s+)?(?:coding\s+)?(?:task|step|fix|change|update|implementation|refactor|migration|build|commit|it|that|this)(?:\s+on\s+my\s+end)?\b"
    r"|\bi\s+(?:just\s+)?tried\s+(?:to\s+)?(?:" + "|".join(_CODING_ACTION_VERBS) + r")\b"
    r"|\bi\s+(?:just\s+)?(?:implemented|coded|built|wired|fixed|patched|refactored|migrated|stripped|removed|added|updated|edited|compiled|deployed|committed|merged|integrated)\s+(?:the\s+|this\s+|that\s+|a\s+|an\s+|all\s+|my\s+)?"
    r"(?:code|fix|change|update|feature|component|script|function|loader|orb|punctuation|migration|refactor|build|pr|branch|endpoint|bug|ui|css|html|js|ts|py|swift|pill|button|panel|drawer|window|hook|test|tests|file|files)\b"
    r")",
    re.IGNORECASE,
)

# Concrete feature/domain nouns that local 8B models frequently hallucinate when inventing "next milestones" or fake bugs.
# If any of these appear in a generated prompt, they MUST be grounded in [LATEST TURN] or touched files.
_CONCRETE_FEATURE_NOUNS = frozenset({
    "pdf", "csv", "xlsx", "excel", "export", "import", "spreadsheet",
    "email", "slack", "discord", "stripe", "webhook", "oauth",
    "docker", "kubernetes", "graphql", "sql", "database",
    "mobile", "ios", "android", "iphone", "ipad",
    "animation", "sound", "audio", "video", "videos", "screenshot", "recording",
    "lightbox", "thumbnail", "thumbnails", "finder", "flame", "ring",
    "calendar", "pill", "chip", "sidebar", "drawer", "modal", "popover", "tooltip", "dropdown",
    "chart", "graph", "kanban", "timer", "notification", "notifications",
    "shortcut", "shortcuts", "hotkey", "hotkeys",
    "deploy", "dmg", "installer", "analytics", "telemetry",
    "login", "signup", "billing", "checkout", "domain", "dns",
    "css", "html", "swift", "python", "folder", "folders",
    "browser", "chrome", "tabs", "bookmark", "bookmarks",
    "search", "filter", "sort", "undo", "redo", "zoom", "drag", "detach", "detached", "floating",
    "todo", "todos", "bug", "logo", "icon", "icons", "badge", "hero", "homepage", "website",
    "keyboard", "typing", "locked", "refresh", "prompt", "prompts", "picks", "labs",
})

_BLOCKED_OR_ERROR_TAIL_RE = re.compile(
    r"\b(?:failed|failing|blocked|cannot|can't|couldn't|unable\s+to|error\s*:|traceback|exception|not\s+found|timed\s+out|permission\s+denied|missing\s+(?:key|token|credentials|permission)|still\s+broken|didn't\s+work|did\s+not\s+work|stopped\s+before)\b",
    re.IGNORECASE,
)
_SHIPPED_SUCCESS_TAIL_RE = re.compile(
    r"\b(?:fixed|shipped|updated|added|removed|wired|switched|rebuilt|restarted|passed|passing|live\s+now|live\s+in|live\s+on|reloaded|hot-?reload|compiled|installed|committed|deployed|saved|created|replaced|moved|repositioned|cleaned\s+up|implemented)\b",
    re.IGNORECASE,
)
_QUOTED_EXAMPLE_PAREN_RE = re.compile(
    r"\(\s*(?:e\.g\.|for\s+example|e\.g|like)\s*[,:]?\s*[^()]{8,280}\)",
    re.IGNORECASE,
)


def _strip_quoted_examples(text: str) -> str:
    """Remove parenthetical `(e.g., "...")` example quotes so 8B models don't mistake examples for live features."""
    if not text:
        return ""
    return _QUOTED_EXAMPLE_PAREN_RE.sub(" ", text)


def _content_tokens(text: str) -> set[str]:
    """Extract normalized content words (>=3 chars, non-stopword) for topic overlap & grounding checks."""
    if not text:
        return set()
    toks = set()
    for w in re.findall(r"[a-z0-9]{3,}", text.lower()):
        if w not in _PROMPT_OVERLAP_STOPWORDS and not w.isdigit():
            toks.add(w)
    return toks


def _has_topic_overlap(text_a: str, text_b: str, *, min_shared: int = 1) -> bool:
    """Return True when two texts share meaningful non-stopword topic tokens."""
    ta = _content_tokens(text_a)
    tb = _content_tokens(text_b)
    if not ta or not tb:
        return False
    return len(ta & tb) >= min_shared


def _stem_variants(word: str) -> set[str]:
    w = word.lower()
    out = {w}
    if w.endswith("ies") and len(w) > 4:
        out.add(w[:-3] + "y")
    elif w.endswith("es") and len(w) > 4:
        out.add(w[:-2])
        out.add(w[:-1])
    elif w.endswith("s") and len(w) > 3:
        out.add(w[:-1])
    else:
        out.add(w + "s")
    if w.endswith("ed") and len(w) > 4:
        out.add(w[:-2])
        out.add(w[:-1])
    if w.endswith("ing") and len(w) > 5:
        out.add(w[:-3])
        out.add(w[:-3] + "e")
    return out


def _is_meta_instruction_prompt(prompt_txt: str) -> bool:
    """Reject 3rd-person meta-instructions ('Confirm the X works and suggest...') that leak system prompt wording."""
    s = (prompt_txt or "").strip()
    if not s:
        return True
    return bool(_META_INSTRUCTION_PROMPT_RE.search(s))


def _prompt_assumes_worked(label: str, prompt_txt: str) -> bool:
    """Return True when a prompt pick asserts that a newly shipped change already worked."""
    blob = f"{label or ''} {prompt_txt or ''}".strip()
    if not blob:
        return False
    return bool(_ASSUMES_WORKED_RE.search(blob))


def _prompt_claims_user_did_coding_task(label: str, prompt_txt: str, *, is_coding_turn: bool = True) -> bool:
    """Reject any prompt on a coding turn that guesses/claims the founder did, tried, or completed the coding task."""
    if not is_coding_turn:
        return False
    lbl = (label or "").strip()
    ptxt = (prompt_txt or "").strip()
    if lbl and re.match(r"^done\s*[—–,-]\s*i\s+", lbl, re.IGNORECASE):
        return True
    if not ptxt:
        return False
    return bool(_USER_DID_CODING_TASK_RE.search(ptxt))


def _topic_change_subject(topic_ref: str) -> str:
    """Format topic_ref as a natural subject attributing code work to the change/update, never to the user."""
    t = (topic_ref or "").strip()
    if not t or t.lower() == "this update":
        return "This update"
    if _LEADING_CODING_VERB_RE.match(t):
        return f"The change to {t}"
    return f"The update for {t}"


def _detect_turn_kind(
    last_ask: str,
    last_reply: str,
    *,
    closing_opts: str = "",
    human_handoff: dict[str, str] | None = None,
    live_test_url: str = "",
    touched: list[str] | None = None,
) -> str:
    """Classify the latest turn so Next Prompt Picks match the real conversational state."""
    if human_handoff:
        return "human_handoff"
    if closing_opts:
        return "closing_opts"
    rep = (last_reply or "").strip()
    if not rep:
        return "no_reply"
    tail = rep[-1200:]
    has_shipped = bool(live_test_url or _SHIPPED_SUCCESS_TAIL_RE.search(tail) or (touched and re.search(r"\b(?:edited|modified|wrote|saved|updated|fixed|added|removed|wired|switched|rebuilt|passed|live)\b", rep, re.IGNORECASE)))
    has_error = bool(_BLOCKED_OR_ERROR_TAIL_RE.search(tail))
    if has_error and not _SHIPPED_SUCCESS_TAIL_RE.search(rep[-450:]):
        return "blocked_or_error"
    if has_shipped:
        return "shipped_change"
    return "discussion"


def _prompt_has_unrelated_hallucination(
    prompt_txt: str,
    latest_turn_clean: str,
    *,
    allowed_blob_lower: str,
    dead_earlier_tokens: set[str] | None = None,
    repo_name: str = "",
    touched: list[str] | None = None,
    is_closing_opts: bool = False,
) -> bool:
    """Reject cross-repo bleed, invented feature nouns (e.g. PDF export), or dead earlier-turn topics."""
    if _prompt_has_ungrounded_bleed(prompt_txt, allowed_blob_lower, repo_name=repo_name, touched=touched):
        return True
    p_toks = _content_tokens(prompt_txt)
    if not p_toks:
        return True

    # Build strict latest-turn grounding token set (includes touched basenames & repo name)
    touched_words = " ".join(Path(t).stem.replace("_", " ").replace("-", " ") for t in (touched or [])[:8])
    latest_ground_text = f"{latest_turn_clean} {touched_words} {repo_name}".lower()
    latest_toks = _content_tokens(latest_ground_text)
    latest_expanded: set[str] = set()
    for t in latest_toks:
        latest_expanded.update(_stem_variants(t))

    # 1. Block invented concrete feature/format/UI nouns not grounded in [LATEST TURN]
    for tok in p_toks:
        if tok in _CONCRETE_FEATURE_NOUNS:
            # Special case: "chrome" in "google chrome red" is a color, NOT a browser feature;
            # browser-open uses of chrome are already blocked by _BANNED_BROWSER_OPEN_PROMPT_RE.
            variants = _stem_variants(tok)
            if not (variants & latest_expanded):
                return True

    # 2. Block dead earlier-turn nouns (e.g. "flame" / "ring" from Turn 1 bleeding into Turn 12)
    if dead_earlier_tokens:
        for tok in p_toks:
            if len(tok) >= 4 and tok in dead_earlier_tokens and not (_stem_variants(tok) & latest_expanded):
                return True

    # 3. Ensure non-closing-option picks stay anchored to at least one meaningful word from [LATEST TURN]
    if not is_closing_opts and len(latest_toks) >= 4:
        p_expanded: set[str] = set()
        for t in p_toks:
            p_expanded.update(_stem_variants(t))
        if not (p_expanded & latest_expanded):
            return True

    return False


def _prompt_category_bucket(label: str, prompt_txt: str = "") -> str:
    """Normalize a prompt pick into a coarse category bucket so Prompt Picks + Autocomplete never duplicate categories."""
    lbl = re.sub(r"^(?:#\d+|\d+[.):\-])\s*", "", (label or "").strip()).strip().lower()
    if _prompt_assumes_worked(lbl, prompt_txt):
        return "approve_wrap"
    if re.search(r"\b(?:not\s+working|broken|bug|snag|issue|glitch|logs?|failing)\b", lbl):
        return "not_working"
    if re.search(r"\b(?:edge\s+case|verify|double[- ]?check|check\s+risks?|risks?)\b", lbl):
        return "verify_edge"
    if re.search(r"\b(?:walk\s+me\s+through|explain|how\s+it\s+works|tradeoff|details?)\b", lbl):
        return "explain_walkthrough"
    if re.search(r"\b(?:simpler|simplify|fallback|revert)\b", lbl):
        return "simpler_path"
    if re.search(r"\b(?:compare|options?|alternatives?|another\s+option)\b", lbl):
        return "compare_options"
    if re.search(r"\b(?:dig\s+deeper|root\s+cause|trace)\b", lbl):
        return "dig_deeper"
    if re.search(r"\b(?:recent\s+diff|changed|diff)\b", lbl):
        return "recent_diff"
    if re.search(r"\b(?:skip|hold\s+off|defer|leave)\b", lbl):
        return "skip_defer"
    if re.search(r"\b(?:adjust|tweak|refine|polish)\b", lbl):
        return "adjust_refine"
    return f"lbl:{lbl or 'option'}"


def _enforce_non_presumptive_picks(
    clean_prompts: list[dict[str, str]],
    *,
    turn_kind: str,
    user_confirmed_worked: bool = False,
    max_prompts: int = 4,
) -> list[dict[str, str]]:
    """Never flood picks with 'It worked!' assumptions: 0 on error/blocked turns, at most 1 (placed last) on shipped turns."""
    if turn_kind in ("human_handoff", "closing_opts"):
        return clean_prompts[:max_prompts]
    if turn_kind == "blocked_or_error":
        return [p for p in clean_prompts if not _prompt_assumes_worked(p.get("label", ""), p.get("prompt", ""))][:max_prompts]
    if turn_kind == "shipped_change" and not user_confirmed_worked:
        non_worked: list[dict[str, str]] = []
        worked: list[dict[str, str]] = []
        for p in clean_prompts:
            if _prompt_assumes_worked(p.get("label", ""), p.get("prompt", "")):
                worked.append(p)
            else:
                non_worked.append(p)
        # Keep at most ONE optional "Looks good" pick and place it AFTER honest verify/issue/walkthrough picks!
        return (non_worked[: max(0, max_prompts - min(1, len(worked)))] + worked[:1])[:max_prompts]
    return clean_prompts[:max_prompts]


def _build_grounded_fallbacks(
    turn_kind: str,
    topic_ref: str,
    *,
    human_handoff: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Build 4 truthful, grounded, distinct-category fallback picks (3 for Prompt Picks + 1 for rotating chat autocomplete)."""
    if turn_kind == "human_handoff" and human_handoff:
        return [
            {"label": human_handoff["done_label"], "prompt": human_handoff["done_prompt"]},
            {"label": human_handoff["snag_label"], "prompt": human_handoff["snag_prompt"]},
            {"label": human_handoff["alt_label"], "prompt": human_handoff["alt_prompt"]},
            {"label": "Explain step", "prompt": f"Walk me through the exact details I should double-check for {topic_ref} before I finish this step."},
        ]
    if turn_kind == "blocked_or_error":
        return [
            {"label": "Dig deeper", "prompt": f"Trace the root cause of the issue with {topic_ref} and show me what is actually failing."},
            {"label": "Show options", "prompt": f"Give me the 2 or 3 cleanest ways to unblock {topic_ref} and recommend the best one."},
            {"label": "Simpler path", "prompt": f"Let's take a simpler path on {topic_ref} instead of fighting this blocker. What's the cleanest fallback?"},
            {"label": "Check recent diff", "prompt": f"Inspect what changed right before {topic_ref} started failing so we see what triggered it."},
        ]
    if turn_kind == "discussion":
        return [
            {"label": "Go ahead", "prompt": f"That makes sense for {topic_ref}. Go ahead and implement your recommended approach now."},
            {"label": "Check risks", "prompt": f"Walk me through the main edge cases or tradeoffs for {topic_ref} before we change anything."},
            {"label": "Simpler option", "prompt": f"What is the simplest version of {topic_ref} we could ship first?"},
            {"label": "Compare options", "prompt": f"Compare the top two approaches for {topic_ref} side by side so I can pick the right one."},
        ]
    if turn_kind == "closing_opts":
        return [
            {"label": "Go ahead", "prompt": f"Go ahead with your recommended next step for {topic_ref}."},
            {"label": "Adjust first", "prompt": f"Hold on before shipping that, let's adjust the plan for {topic_ref} first."},
            {"label": "Skip for now", "prompt": f"Let's leave {topic_ref} as-is for now and hold off on the extra step."},
            {"label": "Explain tradeoffs", "prompt": f"Before I choose on {topic_ref}, give me the short tradeoff between those options so I pick cleanly."},
        ]
    # Default: shipped_change — 4 distinct categories, NEVER assume it worked in slots 1-3,
    # NEVER claim the founder tried/did/completed the coding task, ZERO invented features!
    change_subj = _topic_change_subject(topic_ref)
    return [
        {"label": "Check edge cases", "prompt": f"Double-check {topic_ref} for any layout, state, or edge-case issues before we call it done."},
        {"label": "Not working yet", "prompt": f"{change_subj} isn't behaving right yet. Can you inspect what's running and check the logs?"},
        {"label": "Walk me through", "prompt": build_in_chat_walkthrough_prompt(topic_ref)},
        {"label": "Looks good, wrap", "prompt": f"{change_subj} looks good on my end. Go ahead and wrap up anything remaining."},
    ]


def _is_banned_dev_or_human_todo_prompt(
    prompt_txt: str,
    *,
    decision: str = "",
    has_closing_opts: bool = False,
    allow_open_chrome: bool = False,
) -> bool:
    """Reject built-in dev-server/Chrome boilerplate, 3rd-person meta-instructions, or human to-dos in Next Prompt Picks."""
    s = (prompt_txt or "").strip()
    if not s:
        return True
    if _is_meta_instruction_prompt(s):
        return True
    # Dev-server restart/start/run instructions NEVER belong in Next Prompt Picks — MindboarD owns the dev/preview surface.
    if _BANNED_DEV_SERVER_PROMPT_RE.search(s):
        return True
    # Opening/refreshing Chrome or localhost NEVER belongs in Next Prompt Picks — MindboarD has the browser built in.
    if not allow_open_chrome and _BANNED_BROWSER_OPEN_PROMPT_RE.search(s):
        return True
    if not has_closing_opts:
        # Human-side live check ("Check if the endpoint is faster now", "Try calling...") belongs in What You Need To Decide / Do Next.
        if _BANNED_HUMAN_CHECK_PROMPT_RE.search(s):
            return True
        # Never echo/duplicate "What You Need To Decide / Do Next" straight into Next Prompt Picks.
        if decision:
            p_toks = {w for w in re.findall(r"[a-z0-9]{3,}", s.lower()) if w not in _PROMPT_OVERLAP_STOPWORDS}
            d_toks = {w for w in re.findall(r"[a-z0-9]{3,}", decision.lower()) if w not in _PROMPT_OVERLAP_STOPWORDS}
            if len(p_toks) >= 3 and len(d_toks) >= 3:
                overlap = len(p_toks & d_toks) / min(len(p_toks), len(d_toks))
                if overlap >= 0.72:
                    return True
    return False


def _sanitize_human_prompt(text: str) -> str:
    s = _clean_ai_prose(text)
    # Strip duplicated label prefixes like "Do next: " or "What's next: " at start of prompt
    s = re.sub(r"^(?:Do\s+next|Adjust(?:\s*/\s*ask)?|What'?s\s+next|Set\s+me\s+up(?:\s+now)?|Have\s+AI\s+do\s+more|Once\s+done|Open\s+live\s+test|Worked,?\s+next|Fix\s+test\s+issue)\s*:\s*", "", s, flags=re.IGNORECASE)
    # Convert bare ":8791" shorthand to "port 8791" without mangling real URLs like http://127.0.0.1:8791
    s = re.sub(r"(?<![\w.])(?<!localhost):(\d{4})\b", r"port \1", s)
    s = _CODE_NOISE_IN_PROMPT_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ,;.")
    if s and s[-1] not in ".?!":
        s += "."
    return s


_VAGUE_BOILERPLATE_PROMPT_RE = re.compile(
    r"(?:"
    r"adjust\s+the\s+spacing\s+or\s+feel\s+a\s+bit\s+further"
    r"|tune\s+the\s+pacing\s+and\s+feel\s+from\s+what\s+i\s+just\s+tried"
    r"|^that\s+fix\s+works\s+cleanly\s+live,?\s+let'?s\s+move\s+on\s+to\s+the\s+next\s+improvement\.?$"
    r"|^i\s+just\s+tested\s+it\s+live\s+and\s+something\s+still\s+glitched,?\s+check\s+the\s+latest\s+logs\s+and\s+fix\s+what\s+blocked\s+it\.?$"
    r")",
    re.IGNORECASE,
)


def _is_vague_boilerplate_prompt(prompt_txt: str) -> bool:
    """Reject parroted generic templates that omit what feature/question is actually being tweaked."""
    s = (prompt_txt or "").strip()
    if not s:
        return True
    return bool(_VAGUE_BOILERPLATE_PROMPT_RE.search(s))


def _grounded_topic_phrase(raw_title: str, last_ask: str = "", headline: str = "") -> str:
    """Pick a concise noun-like subject phrase for grounded fallbacks so no pick says vague 'it' or 'checked check ...'."""
    for cand in (headline, raw_title, last_ask):
        c = _clean_ai_prose(cand or "").strip(" .…!?:")
        if 4 <= len(c) <= 56 and not _JARGON_TITLE_RE.search(c):
            c = re.sub(r"^(?:check\s+if|check|fix|test|verify|update|add)\s+", "", c, flags=re.IGNORECASE).strip()
            if len(c) >= 4:
                first_word = c.split()[0]
                is_camel_brand = any(ch.isupper() for ch in first_word[1:])
                if len(c) > 2 and c[0].isupper() and c[1].islower() and not is_camel_brand:
                    return c[0].lower() + c[1:]
                return c
    return "this update"


def _prompt_has_ungrounded_bleed(
    prompt_txt: str,
    allowed_blob_lower: str,
    *,
    repo_name: str = "",
    touched: list[str] | None = None,
) -> bool:
    low = prompt_txt.lower()
    for w in _BLEED_GUARD_WORDS:
        if re.search(rf"\b{re.escape(w)}s?\b", low) and w not in allowed_blob_lower:
            return True
    # Guard against cross-repo subject bleed when a chat quotes an unrelated persona/voice-call project purely as a bug example!
    repo_low = (repo_name or "").strip().lower()
    touched_blob = " ".join(touched or []).lower()
    has_call_context = any(tok in touched_blob for tok in ("call", "voice", "character", "characters/", "audio", "rtc"))
    if repo_low and not has_call_context:
        for m in _FOREIGN_VOICE_CALL_SUBJECT_RE.finditer(prompt_txt):
            subj = next((g for g in m.groups() if g), "").strip().lower()
            if subj and subj not in _GENERIC_SUBJECT_ALLOWLIST and subj not in touched_blob and subj not in repo_low:
                return True
    return False


_JARGON_TITLE_RE = re.compile(
    r"\b(?:cognitive|diagnosis|spatial\s+router|truthful\s+cross|telemetry|calibration|grammar|heuristic|orchestration|paradigm)\b",
    re.IGNORECASE,
)

_RAW_PROMPT_START_RE = re.compile(
    r"^\s*(?:"
    r"i\s+(?:want|need|think|realized|decided|tried|just|should|would|don'?t|can'?t|cant|hate|love|noticed|saw|keep|have|am|'m|was|also|literally|litteraly)\b"
    r"|if\s+i\b"
    r"|when\s+i\b"
    r"|can\s+(?:you|we)\b"
    r"|could\s+(?:you|we)\b"
    r"|would\s+(?:you|we)\b"
    r"|please\b"
    r"|make\s+(?:it|the|this|that|sure)\b"
    r"|let'?s\b"
    r"|(?:right\s+)?(?:okay|ok)\b"
    r"|(?:hey|yo|wait|bro|bruh|wtf|lmao|lol)\b"
    r"|so\s+(?:i|we|basically|like)\b"
    r"|these\s+\w+\s+are\b"
    r"|this\s+(?:is|needs|should|keeps|one|thing|stuff)\b"
    r"|the\s+(?:\w+\s+){1,4}(?:needs?|should|has|have|is\s+not|isn'?t|doesn'?t|dont|don'?t|wasn'?t)\s+to\b"
    r"|why\s+(?:is|are|does|do|did|won'?t|can'?t)\b"
    r"|do\s+(?:we|you|i)\b"
    r"|does\s+(?:this|that|it)\b"
    r"|actually\s*,?\s*(?:i|we|can|make|let)\b"
    r")",
    re.IGNORECASE,
)

_PROFANITY_OR_VENT_RE = re.compile(
    r"\b(?:dogshit|bullshit|bull\s+shit|wtf|fuck(?:ing|ed)?|shit(?:ty)?|crap|sucks?|trash|garbage|useless)\b",
    re.IGNORECASE,
)


def _norm_title_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def looks_like_raw_prompt_title(title: str, *raw_asks: str) -> bool:
    """Return True if a candidate title looks like a raw conversational user prompt instead of a clean topic title."""
    s = _clean_ai_prose(title or "").strip()
    if not s:
        return True
    if _RAW_PROMPT_START_RE.search(s):
        return True
    if _PROFANITY_OR_VENT_RE.search(s):
        return True
    # Bare lowercase first-person sentence fragments ("... i should ...", "... remind me ...")
    if re.search(r"\b(?:i\s+should|i\s+want|i\s+need|i\s+realized|remind\s+me|for\s+me\s+to\s+know|needs?\s+to\s+do\s+the\s+same)\b", s, re.IGNORECASE):
        return True
    t_words = _norm_title_words(s)
    if not t_words:
        return True
    ends_clipped = s.endswith(("…", "..."))
    for ask in raw_asks:
        a_words = _norm_title_words(ask or "")
        if not a_words:
            continue
        # Verbatim leading-prefix copy of the raw user prompt (4+ words, or 3+ words when clipped with ellipsis)
        min_prefix = 3 if ends_clipped else 4
        if len(t_words) >= min_prefix and len(a_words) >= min_prefix and t_words[:min_prefix] == a_words[:min_prefix]:
            # Allow if the user literally typed a super-short clean 3-4 word noun phrase without filler
            if len(a_words) > len(t_words) or ends_clipped or s[0].islower():
                return True
    if ends_clipped and len(t_words) >= 5 and s[0].islower():
        return True
    return False


def _clean_topic_title_str(text: str, max_len: int = 44) -> str:
    """Clean quotes, trailing punctuation, and trailing ellipsis from a topic title."""
    s = _clean_ai_prose(text or "").strip().strip("\"'`“”‘’")
    s = re.sub(r"^(?:title|topic|thread)\s*:\s*", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"[.!?;:,]+$", "", s).strip()
    if len(s) > max_len:
        words = s.split()
        kept: list[str] = []
        for w in words:
            cand = (" ".join(kept) + " " + w).strip() if kept else w
            if len(cand) > max_len and kept:
                break
            kept.append(w)
        s = " ".join(kept).rstrip(" ,;:-—&/")
    return s


_PROMPT_FILLER_LEAD_RE = re.compile(
    r"^(?:"
    r"(?:right\s+)?(?:okay|ok|hey|yo|wait|so|actually|basically|honestly|literally|litteraly)\b[\s,:-]*"
    r"|(?:if\s+i\s+(?:decide|want)\s+(?:i\s+want\s+)?to\s+|when\s+i\s+)"
    r"|(?:i\s+(?:want|need|would\s+like)\s+(?:a\s+new\s+|an?\s+|the\s+|to\s+)?)"
    r"|(?:can\s+you\s+(?:please\s+)?|could\s+you\s+(?:please\s+)?|please\s+|let'?s\s+)"
    r"|(?:make\s+(?:it|the|this|that)\s+)"
    r")+",
    re.IGNORECASE,
)

_QUESTION_LEAD_RE = re.compile(
    r"^(?:which|what|how|should\s+(?:we|i)|do\s+you\s+want(?:\s+me)?\s+to|would\s+you\s+like(?:\s+me)?\s+to|where\s+should)\s+",
    re.IGNORECASE,
)

_TOPIC_STOP_WORDS = frozenset({
    "the", "a", "an", "to", "of", "in", "on", "for", "with", "at", "by", "from", "up", "into",
    "and", "or", "but", "if", "then", "so", "that", "this", "these", "those", "it", "its", "is",
    "are", "was", "were", "be", "been", "being", "am", "do", "does", "did", "can", "could", "should",
    "would", "will", "just", "now", "here", "there", "like", "literally", "litteraly", "really",
    "very", "also", "still", "more", "some", "any", "all", "my", "me", "i", "you", "your", "our",
    "we", "us", "they", "them", "their", "able", "want", "need", "needs", "decide", "realized",
    "look", "looking", "know", "make", "making", "uses", "using", "instead", "because", "have",
    "has", "had", "get", "getting", "got", "going", "go", "same", "something", "thing", "stuff",
    "right", "okay", "ok", "well", "actually", "basically", "already", "immediately", "immedately",
    "dogshit", "bullshit", "bull", "shit", "wtf", "fuck", "fucking", "useless", "trash", "garbage",
    "crap", "toc", "adn", "teh", "im", "dont", "cant", "wont", "shouldnt", "isnt", "doesnt",
})


def _title_case_phrase(words: list[str]) -> str:
    minor = {"and", "or", "in", "on", "of", "to", "for", "with", "at", "by", "vs"}
    preserve = {"UI", "UX", "AI", "API", "CSS", "HTML", "JSON", "SVG", "PDF", "SSE", "BYOK", "HUD", "URL", "DOM", "CLI", "MCP", "PR", "DMG", "AX", "TTS", "STT", "DB", "ID"}
    out: list[str] = []
    for idx, w in enumerate(words):
        raw = w.strip(".,!?;:\"'`()")
        if not raw:
            continue
        up = raw.upper()
        if up in preserve:
            out.append(up)
        elif any(ch.isupper() for ch in raw[1:]):
            out.append(raw)
        elif idx > 0 and raw.lower() in minor:
            out.append(raw.lower())
        else:
            out.append(raw[0].upper() + raw[1:].lower())
    return " ".join(out)


def distill_prompt_to_topic_title(
    raw_ask: str,
    *,
    pending_question: str = "",
    wip_note: str = "",
    repo_name: str = "",
    touched: list[str] | None = None,
    max_len: int = 44,
) -> str:
    """Instant <1ms deterministic topic distiller — NEVER returns a raw truncated user rant."""
    # 1. If the agent paused with a crisp clarifying question, distill from that first!
    pq = _clean_ai_prose(pending_question or "").strip()
    if pq and len(pq) >= 8:
        q_clean = _QUESTION_LEAD_RE.sub("", pq).strip(" ?.!\"'")
        q_clean = re.sub(r"\s+(?:instead\s+of|rather\s+than)\b.*$", "", q_clean, flags=re.IGNORECASE).strip()
        q_words = [w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9'/-]*", q_clean) if w.lower() not in {"should", "move", "use", "the", "a", "an", "to", "of"} or len(q_clean.split()) <= 6]
        if len(q_words) >= 2:
            cand = _clean_topic_title_str(_title_case_phrase(q_words[:6]), max_len)
            if cand and not looks_like_raw_prompt_title(cand, raw_ask):
                return cand

    # 2. If agent has a meaningful non-generic WIP note, distill from it
    wip = _clean_ai_prose(wip_note or "").strip()
    if wip and len(wip) >= 10 and not re.match(r"^(?:thinking|working|running|reading|checking|searching|analyzing|responding)\b", wip, re.IGNORECASE):
        w_cand = _clean_topic_title_str(wip, max_len)
        if w_cand and not looks_like_raw_prompt_title(w_cand, raw_ask):
            return w_cand

    # 3. Distill concrete topic keywords from raw_ask (stripping conversational preamble & venting)
    ask = _clean_ai_prose(raw_ask or "").strip()
    if ask:
        # Remove URLs, file paths, and conversational framing
        s = re.sub(r"https?://\S+", " ", ask)
        s = re.sub(r"(?:^|\s)/(?:Users|tmp|var|etc)/\S+", " ", s)
        s = _PROMPT_FILLER_LEAD_RE.sub("", s).strip()
        s = _PROFANITY_OR_VENT_RE.sub(" ", s)
        # Keep salient content words in original order, deduplicated
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9'-]{1,22}", s)
        salient: list[str] = []
        seen_tok: set[str] = set()
        for tok in tokens:
            low = tok.lower().strip("'-")
            if len(low) < 3 or low in _TOPIC_STOP_WORDS or low in seen_tok:
                continue
            seen_tok.add(low)
            salient.append(tok.strip("'-"))
            if len(salient) >= 5:
                break
        if len(salient) >= 2:
            cand = _clean_topic_title_str(_title_case_phrase(salient[:5]), max_len)
            if cand and not looks_like_raw_prompt_title(cand, raw_ask):
                return cand
        elif len(salient) == 1:
            base = _title_case_phrase(salient)
            repo_clean = _clean_topic_title_str(repo_name or "", 18)
            cand = _clean_topic_title_str(f"{base} Update" if not repo_clean else f"{repo_clean}: {base}", max_len)
            if cand:
                return cand

    # 4. Fallback to primary touched code/doc file name if present
    for fpath in (touched or [])[:4]:
        stem = Path(str(fpath)).stem.replace("_", " ").replace("-", " ").strip()
        if stem and len(stem) >= 3 and stem.lower() not in {"index", "app", "main", "styles", "init", "readme"}:
            cand = _clean_topic_title_str(f"{_title_case_phrase(stem.split()[:4])} Update", max_len)
            if cand:
                return cand

    # 5. Clean repo-scoped fallback
    repo_clean = _clean_topic_title_str(repo_name or "", 24)
    if repo_clean and repo_clean.lower() not in {"general", "workspace"}:
        return _clean_topic_title_str(f"{_title_case_phrase(repo_clean.split())} Thread", max_len)
    return "Active Chat Thread"


def _resolve_clean_plain_title(
    cand_title: str,
    *,
    headline_txt: str = "",
    raw_title: str = "",
    last_ask: str = "",
    allowed_blob_lower: str = "",
    repo_name: str = "",
    touched: list[str] | None = None,
) -> str:
    """Choose the sharpest scannable topic title, NEVER falling back to raw user prompt echoing."""
    for idx, cand in enumerate((cand_title, headline_txt, raw_title)):
        cleaned = _clean_topic_title_str(cand or "", 46)
        if not cleaned or len(cleaned) < 4:
            continue
        if _JARGON_TITLE_RE.search(cleaned):
            continue
        if looks_like_raw_prompt_title(cleaned, last_ask):
            continue
        if idx == 0 and allowed_blob_lower and _prompt_has_ungrounded_bleed(
            cleaned,
            allowed_blob_lower,
            repo_name=repo_name,
            touched=touched,
        ):
            continue
        return cleaned
    return distill_prompt_to_topic_title(
        last_ask,
        repo_name=repo_name,
        touched=touched,
        max_len=44,
    )


THREAD_TITLE_SYSTEM_PROMPT = """You name active AI coding chat threads for a solo founder glancing up at their second monitor (SpareMonitor).

Return ONLY valid JSON:
{"title": "Crisp 2-6 word Title-Case topic title"}

RULES:
- Tell the founder WHAT feature, UI element, bug, or decision this thread is about so they recognize it in 0.2 seconds.
- 2 to 6 words, max 42 chars, Title Case, NO trailing ellipsis ("..."), NO quotes, NO periods, NO em dashes.
- NEVER copy, truncate, or echo the founder's raw prompt voice.
- BANNED starts: "I want", "If I", "Can you", "Make it", "Okay", "The X needs to", "These X are", "How to", "Please", "Why is".
- Translate messy, typo-heavy, or venting founder prompts into the clean product topic:
  - "these titles are dogshit useless... uses my prompt instead" -> "Smart Chat Thread Titles"
  - "If i decide i want to skip... color needs to be orange... pane rules" -> "Skip Action & Orange Pane Styling"
  - "I want a new pop up to remind me to clear my cold chats in threads" -> "Cold Chat Cleanup Reminder Popup"
  - "The next prompt picks needs to do the same skeleton loading structure" -> "Next Prompt Picks Skeleton Loader"
  - "okay me sending this message should pop up a toast next to next prompt picks" -> "Sent-To Toast Beside Prompt Picks"
"""


def get_cached_thread_title(
    session_id: str,
    latest_ask: str,
    *,
    pending_questions: list[dict[str, Any]] | None = None,
    wip_note: str = "",
    last_reply: str = "",
    touched: list[str] | None = None,
    repo_name: str = "",
    repo_root: str = "",
    source_turns: int = 1,
    trigger_async: bool = True,
    force_sync: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Ultra-fast (~0.4-0.8s) dedicated AI topic title for Turn-1, working, or pending-question chats."""
    ask_clean = _clean_ai_prose(latest_ask or "")[:420]
    pq_text = ""
    pq_opts: list[str] = []
    if pending_questions:
        q0 = pending_questions[0] if isinstance(pending_questions[0], dict) else {}
        pq_text = _clean_ai_prose(str(q0.get("question") or ""))[:220]
        for opt in (q0.get("options") or [])[:4]:
            lbl = opt.get("label") if isinstance(opt, dict) else str(opt or "")
            if lbl:
                pq_opts.append(_clean_ai_prose(str(lbl))[:70])

    fallback_title = distill_prompt_to_topic_title(
        ask_clean,
        pending_question=pq_text,
        wip_note=wip_note,
        repo_name=repo_name,
        touched=touched,
        max_len=44,
    )
    fallback_entry: dict[str, Any] = {
        "title": fallback_title,
        "ready": False,
        "provider": "distilled",
        "source_turns": int(source_turns or 1),
    }
    if not ask_clean and not pq_text and not (last_reply or "").strip():
        return fallback_entry

    h = hashlib.sha256()
    h.update(session_id.encode("utf-8"))
    h.update(f"|t={int(source_turns or 1)}|ask={ask_clean[:260]}|pq={pq_text[:140]}".encode("utf-8", errors="ignore"))
    key = f"ttitle2:{session_id[:16]}:{h.hexdigest()[:12]}"
    prefix = f"ttitle2:{session_id[:16]}:"

    cache = _load_cache()
    if key in cache:
        hit = dict(cache[key])
        if hit.get("title") and not looks_like_raw_prompt_title(str(hit.get("title")), ask_clean):
            return hit

    # Use fast cloud/Haiku route first (same as next_prompt_picks) so Turn-1 titles never queue behind Ollama!
    provs = resolve_task_providers("next_prompt_picks", repo_root)
    if not provs:
        return fallback_entry

    def _compute() -> dict[str, Any] | None:
        lines: list[str] = []
        if repo_name:
            lines.append(f"[PROJECT]: {repo_name}")
        if touched:
            lines.append(f"[FILES]: {', '.join(Path(str(t)).name for t in touched[:4])}")
        if ask_clean:
            lines.append(f"[USER ASK]: {ask_clean}")
        if pq_text:
            lines.append(f"[AGENT CLARIFYING QUESTION]: {pq_text}")
            if pq_opts:
                lines.append(f"[QUESTION OPTIONS]: {' | '.join(pq_opts)}")
        if wip_note:
            lines.append(f"[AGENT WIP]: {_clean_ai_prose(wip_note)[:220]}")
        if last_reply:
            lines.append(f"[AGENT REPLY]: {_clean_ai_prose(last_reply)[:280]}")
        user_prompt = "\n".join(lines)

        parsed: dict[str, Any] | None = None
        used_provider = ""
        for provider, api_key, model_ov in provs:
            parsed = _call_llm_json(
                provider,
                api_key,
                THREAD_TITLE_SYSTEM_PROMPT,
                user_prompt,
                priority=2,
                max_tokens=64,
                fast_kv_json=(provider == "ollama"),
                model=model_ov,
            )
            if parsed and str(parsed.get("title") or "").strip():
                used_provider = provider
                break
        if not parsed:
            return None
        cand = _clean_topic_title_str(str(parsed.get("title") or ""), 44)
        if not cand or len(cand) < 4 or looks_like_raw_prompt_title(cand, ask_clean):
            cand = fallback_title
        entry: dict[str, Any] = {
            "title": cand,
            "ready": True,
            "provider": used_provider,
            "source_turns": int(source_turns or 1),
            "_ts": time.time(),
        }
        _save_cache_entry(key, entry)
        return entry

    if force_sync:
        res = _compute()
        return res or fallback_entry

    # Check if we have a clean title from the same session on a previous turn while this turn's title cooks
    stale_hit = _latest_cached_by_prefix(cache, prefix)
    if stale_hit and int(stale_hit.get("source_turns") or 0) == int(source_turns or 1):
        if stale_hit.get("title") and not looks_like_raw_prompt_title(str(stale_hit.get("title")), ask_clean):
            return dict(stale_hit)

    if not trigger_async:
        return fallback_entry

    now_t = time.time()
    with _cache_lock:
        if key in _inflight or _failed_until.get(key, 0.0) > now_t:
            return fallback_entry
        _inflight.add(key)

    def worker() -> None:
        try:
            res = _compute()
            if res and on_ready:
                on_ready()
            elif not res:
                with _cache_lock:
                    _failed_until[key] = time.time() + 30.0
        except Exception:
            with _cache_lock:
                _failed_until[key] = time.time() + 30.0
        finally:
            with _cache_lock:
                _inflight.discard(key)

    _AI_HOT_POOL.submit(worker)
    return fallback_entry


def _fallback_thread_future(
    raw_title: str,
    last_ask: str,
    last_reply: str,
    decision: str,
    touched: list[str],
    open_items: list[str],
) -> dict[str, Any]:
    """Instant <1ms plain-English fallback while local Qwen/Haiku finishes synthesizing."""
    base_title = _resolve_clean_plain_title(
        raw_title,
        last_ask=last_ask,
        touched=touched,
    )

    where = _clean_decision_environment_noise(decision or "")
    where = re.sub(r"^(?:The\s+)?(?:agent|assistant)\s+", "", where, flags=re.IGNORECASE)
    where = re.sub(r"^User\s+to\s+", "", where, flags=re.IGNORECASE)
    if where:
        where = where[0].upper() + where[1:]
    else:
        where = "Pick up from the last reply or adjust what just landed."

    cur_sub = _clip_words(_clean_ai_prose(last_ask or base_title), 30)

    # If the agent has NOT replied yet, NEVER generate fake post-reply or "It worked!" picks!
    if not (last_reply or "").strip():
        return {
            "plain_title": base_title,
            "current_topic": cur_sub,
            "topic_trail": [cur_sub] if cur_sub else [],
            "plain_where": _clip_words(where, 92),
            "is_done": False,
            "prompts": [],
            "ready": False,
            "provider": "fallback",
        }

    topic = _grounded_topic_phrase(base_title, last_ask)
    handoff = _detect_human_handoff_turn(last_reply, touched=touched)
    closing_opts = _extract_closing_options_block(last_reply)
    turn_kind = _detect_turn_kind(
        last_ask,
        last_reply,
        closing_opts=closing_opts,
        human_handoff=handoff,
        touched=touched,
    )
    prompts = _build_grounded_fallbacks(turn_kind, topic, human_handoff=handoff)

    return {
        "plain_title": base_title,
        "current_topic": cur_sub,
        "topic_trail": [cur_sub] if cur_sub else [],
        "plain_where": _clip_words(where, 92),
        "is_done": False,
        "prompts": [
            {"label": p["label"], "prompt": _clean_ai_prose(p["prompt"])}
            for p in prompts
        ],
        "ready": False,
        "provider": "fallback",
    }


def _build_turn_prompt_context(
    tail: list[tuple[str, str]],
    touched: list[str],
    *,
    all_asks: list[str] | None = None,
    repo_name: str = "",
    decision: str = "",
    live_test_url: str = "",
    open_items: list[str] | None = None,
    include_mac_tools: bool = False,
    fused_mode: bool = False,
    rich_context: bool = False,
) -> dict[str, Any]:
    """Assemble strict, latest-turn-grounded LLM context and deterministic turn classification."""
    c_ask, c_rep = tail[-1]
    rep_clean = (c_rep or "").strip()
    rep_no_examples = _strip_quoted_examples(rep_clean)
    latest_turn_clean = f"{c_ask} {rep_no_examples}".strip()

    asks_list = [a.strip() for a in (all_asks or []) if a and a.strip()]
    earlier_texts: list[str] = []
    if len(asks_list) > 1:
        earlier_texts.extend(asks_list[:-1])
    if len(tail) == 2:
        earlier_texts.append(tail[0][0] or "")
        earlier_texts.append((tail[0][1] or "")[:400])
    latest_toks = _content_tokens(latest_turn_clean)
    dead_earlier_tokens = _content_tokens(" ".join(earlier_texts)) - latest_toks

    lines: list[str] = [f"[PROJECT / REPO]: {repo_name or 'workspace'}" if fused_mode else f"PROJECT / REPO: {repo_name or 'workspace'}"]
    mac_tools_str = ""
    if include_mac_tools:
        has_media_or_app_context = bool(
            re.search(r"\b(record|voice|voiceover|teleprompter|audio|video|clip|obs|call|docker|figma|design)\b", latest_turn_clean.lower())
        )
        if has_media_or_app_context:
            mac_tools = _detect_installed_workflow_apps()
            if mac_tools:
                mac_tools_str = ", ".join(mac_tools)
                lines.append(f"MAC APPS AVAILABLE ON THIS COMPUTER (mention ONLY if [LATEST TURN] needs one): {mac_tools_str}")

    allowed_grounding_blob = f"{repo_name} {' '.join(touched[:8])} {latest_turn_clean} {mac_tools_str}".lower()
    if touched:
        lines.append(f"FILES TOUCHED IN THIS CHAT: {', '.join(touched[:6])}")

    c_ask_stripped = (c_ask or "").strip()
    ask_word_count = len(c_ask_stripped.split())
    is_short_ambiguous_followup = len(c_ask_stripped) < 24 and len(_content_tokens(c_ask_stripped)) <= 2
    is_short_user_prompt = (
        not is_short_ambiguous_followup
        and 10 <= len(c_ask_stripped) <= 145
        and ask_word_count <= 26
    )
    is_self_contained_oneshot = (
        not is_short_ambiguous_followup
        and len(c_ask_stripped) >= 10
        and (
            (is_short_user_prompt and 0 < len(rep_clean) <= 1650)
            or (len(c_ask_stripped) >= 18 and 0 < len(rep_clean) <= 1150)
        )
    )

    # Skip historical origin/previous-turn filler on self-contained compact oneshot requests so prefill & output stay blazingly fast!
    if not is_self_contained_oneshot:
        # Only include [CONVERSATION ORIGIN] when the chat has 2+ turns AND either overlaps [LATEST TURN]
        # or [LATEST TURN] is a tiny ambiguous follow-up ("yes", "try again") — never inject an unrelated Turn 1 into a pivoted Turn 2!
        if len(asks_list) >= 2 and (is_short_ambiguous_followup or _has_topic_overlap(asks_list[0], latest_turn_clean)):
            lines.append(f"\n[CONVERSATION ORIGIN]: {asks_list[0][:240]}")

        # Only include [PREVIOUS TURN] when it overlaps [LATEST TURN] or [LATEST TURN] is a tiny ambiguous follow-up!
        if len(tail) == 2:
            p_ask, p_rep = tail[0]
            if is_short_ambiguous_followup or _has_topic_overlap(p_ask, latest_turn_clean):
                if fused_mode:
                    lines.append(f"\n[PREVIOUS CONTEXT ONLY - DO NOT BLEND SUPERSEDED CLAIMS]\nFounder: {p_ask[:220]}")
                    if p_rep:
                        lines.append(f"Assistant (prev): {_strip_quoted_examples(p_rep)[:300]}")
                else:
                    lines.append(f"\n[PREVIOUS TURN ASK (background only)]:\nFounder: {p_ask[:200]}")

    header = (
        "\n[LATEST TURN — SUMMARIZE THIS & ALIGN ALL 4 NEXT PROMPTS 100% TO THIS]"
        if fused_mode
        else "\n[LATEST TURN — ALIGN ALL 4 NEXT PROMPTS 100% TO THIS]:"
    )
    lines.append(f"{header}\nFounder: {c_ask[:600]}")

    human_handoff: dict[str, str] | None = None
    closing_opts = ""
    has_literal_lettered_opts = False
    is_multi_choice_both = False
    is_live_test_turn = False
    is_browser_live_test = False
    test_url = (live_test_url or "").strip()

    if rep_clean:
        # Preserve the real reply, trimming quoted parenthetical "(e.g., ...)" examples so models don't latch onto them
        rep_for_llm = rep_no_examples
        if is_short_user_prompt and len(rep_clean) <= 1650:
            max_rep_len = 1150
            head_len = 450
        else:
            max_rep_len = 3800 if rich_context else (2500 if fused_mode else 2100)
            head_len = 1400 if rich_context else (950 if fused_mode else 650)
        if len(rep_for_llm) > max_rep_len:
            tail_len = max_rep_len - head_len
            rep_excerpt = rep_for_llm[:head_len] + "\n...\n" + rep_for_llm[-tail_len:]
        else:
            rep_excerpt = rep_for_llm
        lines.append(f"Assistant:\n{rep_excerpt}")
        human_handoff = _detect_human_handoff_turn(rep_clean, touched=touched)
        closing_opts = _extract_closing_options_block(rep_clean)
        has_literal_lettered_opts = bool(closing_opts and _LITERAL_LETTERED_OPTS_RE.search(closing_opts))
        is_multi_choice_both = bool(closing_opts and not has_literal_lettered_opts and _MULTI_CHOICE_BOTH_RE.search(closing_opts))
        tail_window = rep_clean[-1100:]
        m_url = re.search(r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?[^\s)`'\"<>]*", tail_window, re.IGNORECASE)
        if m_url:
            test_url = m_url.group(0).rstrip(".,;:")
        discussing_guard_meta = bool(
            re.search(r"\b(_is_banned|test_mindboard|ai_engine\.py|hard\s+boundary|code-level\s+ban|regression\s+tests?)\b", tail_window, re.IGNORECASE)
        )
        is_live_test_turn = bool(
            test_url
            or (
                not discussing_guard_meta
                and re.search(
                    r"(?:test\s+now\s*:|try\s+it\b|refresh\s+https?://|say\s+hi\b|hop\s+on\s+a\s+(?:live\s+)?call|test\s+in\s+chrome|restart\s+(?:your\s+|the\s+)?dev\s*server\s*:|dev_call\.sh|verify\s*:|hot\s+in\s+ram|go\s+ahead\s+and\s+call|hot-?reload|live\s+now|take\s+a\s+look|reloaded|live\s+on\s+:8844)",
                    tail_window,
                    re.IGNORECASE,
                )
            )
        )
        needs_external_native_app = bool(
            re.search(r"\b(obs|capcut|photoshop|screen\s+studio|simulator|voiceover\s+folder|record\s+\d+\s+takes)\b", tail_window, re.IGNORECASE)
        )
        is_browser_live_test = bool(
            is_live_test_turn
            and not needs_external_native_app
            and (
                test_url
                or re.search(r"\b(chrome|browser|refresh|call\s+page|web\s+app|localhost|127\.0\.0\.1|ui|dev\s*server|dev_call|live\s+call|hot-?reload|live\s+now|reloaded|sparemonitor)\b", tail_window, re.IGNORECASE)
            )
        )

    turn_kind = _detect_turn_kind(
        c_ask,
        rep_clean,
        closing_opts=closing_opts,
        human_handoff=human_handoff,
        live_test_url=test_url,
        touched=touched,
    )
    is_coding_turn = _is_coding_task_turn(
        c_ask,
        rep_clean,
        touched=touched,
        human_handoff=human_handoff,
    )
    user_confirmed_worked = bool(_USER_CONFIRMED_WORKED_RE.search(c_ask or ""))
    allow_open_chrome = bool(re.search(r"\bopen\s+in\s+chrome\b", latest_turn_clean, re.IGNORECASE))

    if decision and not fused_mode:
        lines.append(
            "\n[ALREADY SHOWN ABOVE IN 'What You Need To Decide / Do Next' — NEVER REPEAT THIS AS A PROMPT PICK!]:\n"
            + _clean_decision_environment_noise(decision)[:220]
        )

    is_micro_short_ask = bool(
        is_short_user_prompt
        and 0 < len(rep_clean) <= 1650
        and not closing_opts
        and not human_handoff
        and turn_kind != "blocked_or_error"
    )
    is_compact_oneshot = bool(is_self_contained_oneshot and not closing_opts and not human_handoff)

    if human_handoff:
        lines.append(
            "\n[HUMAN-ONLY HANDOFF DETECTED]: "
            f"Prompt 1 label='{human_handoff['done_label']}' confirming completion, "
            f"Prompt 2='{human_handoff['snag_label']}', Prompt 3='{human_handoff['alt_label']}', Prompt 4='Explain step'. No A/B labels."
        )
    elif closing_opts:
        multi_hint = (
            "\n- Multi-task offer detected: Prompt 1 (label 'Do both') MUST combine the main tasks; do NOT invent A/B labels!"
            if is_multi_choice_both
            else ("\n- Do NOT invent A/B labels unless literal Option A / Option B appear below." if not has_literal_lettered_opts else "")
        )
        lines.append("\n[AGENT'S EXACT CLOSING QUESTION / OPTIONS — ALIGN ALL 4 PROMPTS TO THIS]:\n" + closing_opts + multi_hint)
    elif turn_kind == "blocked_or_error":
        lines.append(
            "\n[BLOCKED / ERROR TURN — ZERO 'IT WORKED' PICKS!]: Write 4 literal first-person replies grounded in the exact failure from [LATEST TURN]: "
            "1) 'Dig deeper' (trace root cause), 2) 'Show options' (2-3 cleanest ways to unblock), 3) 'Simpler path' (simpler workaround/revert), 4) 'Check recent diff' (inspect what changed right before it broke). "
            "The AI exclusively does all coding tasks — NEVER guess the founder did or completed the coding task. No 3rd-person meta-instructions, no unrelated features, no A/B labels."
        )
    elif is_micro_short_ask and fused_mode:
        role_hint = (
            "1) 'Check edge cases', 2) 'Not working yet' (ask AI to inspect live state/logs, zero fake symptoms), "
            "3) 'Walk me through' (never say 'walk me through' — ask for a simple high-level flowchart in chat echoing my words), "
            "4) 'Looks good, wrap' (confirm it looks good and commit/wrap)."
            if turn_kind == "shipped_change"
            else "1) 'Go ahead', 2) 'Check risks', 3) 'Simpler option', 4) 'Compare options'."
        )
        lines.append(
            f"\n[FAST ONESHOT TURN — SHORT PROMPT TURBO]: Keep output ultra-snappy: what_happened <= 16 words (1 sentence), "
            f"2 bullets <= 10 words each (no punctuation), decision <= 12 words, and 4 crisp 1-sentence first-person prompts (<= 16 words each): {role_hint}"
        )
    elif turn_kind == "shipped_change":
        lines.append(
            "\n[SHIPPED CHANGE TURN — AI EXCLUSIVELY DOES CODING TASKS; DO NOT ASSUME IT WORKED & DO NOT INVENT UNRELATED FEATURES!]: "
            "Write 4 literal FIRST-PERSON replies from the founder to the agent across 4 distinct categories, anchored 100% in the exact change in [LATEST TURN]: "
            "1) 'Check edge cases' (ask the agent to double-check a real edge case/behavior of the exact change WITHOUT claiming it worked), "
            "2) 'Not working yet' (honest reply that the named change isn't behaving right yet and asking the agent to inspect logs/state — NEVER say 'I just tried <coding task>' and ZERO fake specific symptoms!), "
            "3) 'Walk me through' (NEVER write 'walk me through' in the prompt! Ask the chat agent to draw a simple visual flowchart right here in chat, keeping it high-level and echoing the founder's own words back like 'here is how I did exactly what you just asked', skipping code details), "
            "4) 'Looks good, wrap' (the ONLY pick assuming it worked — confirm the named change looks good and wrap up/commit, or follow ONLY a next step explicitly named in [LATEST TURN]; NEVER invent new features!). "
            "NEVER guess or imply the founder coded, tried doing, or completed a coding task (the AI exclusively does coding tasks!). "
            "NEVER start with 'Confirm...', 'Report...', 'Suggest...', or 'Ask...'; zero Chrome/dev-server instructions; no A/B labels."
        )
    else:
        lines.append(
            "\n[DISCUSSION / ANALYSIS TURN]: Write 4 literal first-person steering replies grounded 100% in what the agent just explained in [LATEST TURN] "
            "('Go ahead', 'Check risks', 'Simpler option', 'Compare options'). The AI exclusively does all coding tasks — NEVER guess the founder completed a coding task. "
            "Never invent unrelated features or 3rd-person meta-instructions; no A/B labels."
        )

    if is_compact_oneshot and not (is_micro_short_ask and fused_mode):
        lines.append(
            "\n[FAST ONESHOT TURN]: Simple one-shot change/reply — keep what_happened to 1 short crisp sentence, "
            "bullets to 2-3 tight items (<=12 words each), and each prompt to 1 short natural sentence so it streams immediately."
        )

    return {
        "prompt_str": "\n".join(lines),
        "is_compact_oneshot": is_compact_oneshot,
        "is_micro_short_ask": is_micro_short_ask,
        "allowed_grounding_blob": allowed_grounding_blob,
        "latest_turn_clean": latest_turn_clean,
        "dead_earlier_tokens": dead_earlier_tokens,
        "human_handoff": human_handoff,
        "closing_opts": closing_opts,
        "has_literal_lettered_opts": has_literal_lettered_opts,
        "is_multi_choice_both": is_multi_choice_both,
        "is_live_test_turn": is_live_test_turn,
        "is_browser_live_test": is_browser_live_test,
        "test_url": test_url,
        "turn_kind": turn_kind,
        "is_coding_turn": is_coding_turn,
        "user_confirmed_worked": user_confirmed_worked,
        "allow_open_chrome": allow_open_chrome,
    }


def _validate_and_polish_prompts(
    raw_prompts: Any,
    ctx: dict[str, Any],
    *,
    decision: str,
    repo_name: str,
    touched: list[str],
    topic_ref: str,
) -> list[dict[str, str]]:
    """Deterministic post-filter: kills 3rd-person meta-instructions, ungrounded hallucinations, dead-turn bleed, and 'it worked' flooding."""
    human_handoff = ctx["human_handoff"]
    closing_opts = ctx["closing_opts"]
    has_literal_lettered_opts = ctx["has_literal_lettered_opts"]
    is_multi_choice_both = ctx["is_multi_choice_both"]
    turn_kind = ctx["turn_kind"]
    is_coding_turn = bool(ctx.get("is_coding_turn"))
    user_confirmed_worked = ctx["user_confirmed_worked"]
    allow_open_chrome = ctx["allow_open_chrome"]
    allowed_grounding_blob = ctx["allowed_grounding_blob"]
    latest_turn_clean = ctx["latest_turn_clean"]
    dead_earlier_tokens = ctx["dead_earlier_tokens"]

    if human_handoff:
        default_labels = (human_handoff["done_label"], human_handoff["snag_label"], human_handoff["alt_label"], "Explain step")
    elif is_multi_choice_both:
        default_labels = ("Do both", "First option", "Other option", "Explain tradeoffs")
    elif turn_kind == "blocked_or_error":
        default_labels = ("Dig deeper", "Show options", "Simpler path", "Check recent diff")
    elif turn_kind == "shipped_change":
        default_labels = ("Check edge cases", "Not working yet", "Walk me through", "Looks good, wrap")
    elif turn_kind == "discussion":
        default_labels = ("Go ahead", "Check risks", "Simpler option", "Compare options")
    else:
        default_labels = ("Do next", "Adjust", "Skip for now", "Explain tradeoffs")

    clean_prompts: list[dict[str, str]] = []
    seen_buckets: set[str] = set()
    for idx, item in enumerate((raw_prompts or [])[:6]):
        if isinstance(item, dict):
            lbl = _clip_words(str(item.get("label") or default_labels[min(idx, 3)]), 26)
            if not has_literal_lettered_opts and re.match(r"^(?:Option\s+)?[A-D]\b", lbl, re.IGNORECASE):
                lbl = default_labels[min(idx, 3)]
            ptxt = _sanitize_human_prompt(str(item.get("prompt") or ""))
        elif isinstance(item, str):
            lbl = default_labels[min(idx, 3)]
            ptxt = _sanitize_human_prompt(item)
        else:
            continue
        if len(ptxt) < 12:
            continue
        if not human_handoff and (
            _is_banned_dev_or_human_todo_prompt(
                ptxt,
                decision=decision,
                has_closing_opts=bool(closing_opts),
                allow_open_chrome=allow_open_chrome,
            )
            or _is_vague_boilerplate_prompt(ptxt)
            or _prompt_claims_user_did_coding_task(lbl, ptxt, is_coding_turn=is_coding_turn)
        ):
            continue
        if not human_handoff and _prompt_has_unrelated_hallucination(
            ptxt,
            latest_turn_clean,
            allowed_blob_lower=allowed_grounding_blob,
            dead_earlier_tokens=dead_earlier_tokens,
            repo_name=repo_name,
            touched=touched,
            is_closing_opts=bool(closing_opts),
        ):
            continue
        final_lbl = lbl or default_labels[min(idx, 3)]
        bucket = _prompt_category_bucket(final_lbl, ptxt)
        # Keep every prompt in a distinct category so Prompt Picks (3) + Autocomplete (1) NEVER share a category
        if bucket in seen_buckets:
            continue
        if bucket == "explain_walkthrough" and re.search(r"\bwalk\s+me\s+through\b", final_lbl, re.IGNORECASE):
            ptxt = _polish_walkthrough_pick_prompt(ptxt, topic_ref)
        seen_buckets.add(bucket)
        clean_prompts.append({"label": final_lbl, "prompt": ptxt[:300]})
        if len(clean_prompts) >= 4:
            break

    # Enforce non-presumptive rule: 0 'it worked' on error turns; at most 1 (placed last) on shipped turns
    clean_prompts = _enforce_non_presumptive_picks(
        clean_prompts,
        turn_kind=turn_kind,
        user_confirmed_worked=user_confirmed_worked,
        max_prompts=4,
    )

    # Hard guarantee #1: Human-only handoff turns always include "Done — I ..." + 3 distinct complementary categories
    if human_handoff:
        has_done_chip = any(
            re.search(r"\b(?:done|bought|purchased|signed\s*in|logged\s*in|did\s+it|finished|claimed|grabbed)\b", f"{p['label']} {p['prompt']}", re.IGNORECASE)
            for p in clean_prompts[:1]
        )
        if not has_done_chip:
            clean_prompts.insert(0, {"label": human_handoff["done_label"], "prompt": human_handoff["done_prompt"]})
            clean_prompts = clean_prompts[:4]
        existing_lbls = {p["label"].lower() for p in clean_prompts}
        existing_buckets = {_prompt_category_bucket(p["label"], p["prompt"]) for p in clean_prompts}
        if len(clean_prompts) < 4:
            for fb_lbl, fb_txt in (
                (human_handoff["snag_label"], human_handoff["snag_prompt"]),
                (human_handoff["alt_label"], human_handoff["alt_prompt"]),
                ("Explain step", f"Walk me through the exact details I should double-check for {topic_ref} before I finish this step."),
            ):
                if len(clean_prompts) >= 4:
                    break
                fb_bucket = _prompt_category_bucket(fb_lbl, fb_txt)
                if fb_lbl.lower() in existing_lbls or fb_bucket in existing_buckets:
                    continue
                clean_prompts.append({"label": fb_lbl, "prompt": fb_txt})
                existing_lbls.add(fb_lbl.lower())
                existing_buckets.add(fb_bucket)
        return clean_prompts[:4]

    # Hard guarantee #2: Multi-choice ("and/or") turns always include a "Do both" option
    if is_multi_choice_both and clean_prompts:
        has_both_chip = any(
            re.search(r"\b(?:both|all\s+of\s+them|everything|all\s+three|all\s+two)\b", f"{p['label']} {p['prompt']}", re.IGNORECASE)
            for p in clean_prompts
        )
        if not has_both_chip:
            clean_prompts.insert(0, {"label": "Do both", "prompt": "Go ahead and do both of those now."})
            clean_prompts = clean_prompts[:4]

    # Pad to 4 distinct-category picks (3 for Next Prompt Picks + 1 distinct category for rotating chat autocomplete).
    # On closing-options turns with 2+ options already surviving, only append distinct non-presumptive meta-steering slots
    # (e.g., "Explain tradeoffs") — NEVER pad with a fake "Worked, next" fallback!
    if len(clean_prompts) < 4:
        fallbacks = _build_grounded_fallbacks(turn_kind, topic_ref, human_handoff=human_handoff)
        existing_lbls = {p["label"].lower() for p in clean_prompts}
        existing_buckets = {_prompt_category_bucket(p["label"], p["prompt"]) for p in clean_prompts}
        has_worked = any(_prompt_assumes_worked(p["label"], p["prompt"]) for p in clean_prompts)
        pad_pool = (
            [bf for bf in fallbacks if _prompt_category_bucket(bf["label"], bf["prompt"]) in ("explain_walkthrough", "adjust_refine", "skip_defer")]
            if (closing_opts and len(clean_prompts) >= 2)
            else fallbacks
        )
        for bf in pad_pool:
            if len(clean_prompts) >= 4:
                break
            bf_bucket = _prompt_category_bucket(bf["label"], bf["prompt"])
            if bf["label"].lower() in existing_lbls or bf_bucket in existing_buckets:
                continue
            if turn_kind == "shipped_change" and not user_confirmed_worked and has_worked and _prompt_assumes_worked(bf["label"], bf["prompt"]):
                continue
            if not _is_banned_dev_or_human_todo_prompt(bf["prompt"], decision=decision, has_closing_opts=bool(closing_opts)):
                clean_prompts.append(bf)
                existing_lbls.add(bf["label"].lower())
                existing_buckets.add(bf_bucket)
                if _prompt_assumes_worked(bf["label"], bf["prompt"]):
                    has_worked = True

    # Final ordering pass so optional "Looks good" pick stays last on shipped_change turns
    clean_prompts = _enforce_non_presumptive_picks(
        clean_prompts,
        turn_kind=turn_kind,
        user_confirmed_worked=user_confirmed_worked,
        max_prompts=4,
    )
    return clean_prompts[:4]


def get_cached_thread_future(
    session_id: str,
    recent_exchanges: list[tuple[str, str]],
    touched: list[str],
    *,
    all_asks: list[str] | None = None,
    raw_title: str = "",
    decision: str = "",
    live_test_url: str = "",
    source_turns: int = 0,
    source_mtime: float = 0.0,
    repo_name: str = "",
    repo_root: str = "",
    trigger_async: bool = True,
    force_sync: bool = False,
    priority_level: int = 2,
    on_ready: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Return 6th-grade plain-English thread title + 3 genuinely usable next prompts."""
    last_ask = recent_exchanges[-1][0] if recent_exchanges else ""
    last_reply = recent_exchanges[-1][1] if recent_exchanges else ""
    open_items = _extract_repo_open_items(repo_root, max_items=4)
    fallback = _fallback_thread_future(raw_title, last_ask, last_reply, decision, touched, open_items)
    fallback["session_id"] = session_id

    if not recent_exchanges or not (last_reply or "").strip():
        return fallback

    tail = recent_exchanges[-2:]
    effective_turns = max(int(source_turns or 0), len(all_asks or []))
    key = _thread_future_cache_key(session_id, recent_exchanges, all_asks=all_asks, source_turns=source_turns)
    prefix = f"tfuture19:{session_id[:16]}:"
    fallback["turn_sig"] = key
    fallback["source_turns"] = effective_turns
    fallback["source_mtime"] = round(float(source_mtime or 0.0), 2)

    cache = _load_cache()
    if key in cache:
        hit = dict(cache[key])
        hit["session_id"] = session_id
        hit["turn_sig"] = key
        hit["source_turns"] = max(int(hit.get("source_turns") or 0), effective_turns)
        hit["source_mtime"] = max(float(hit.get("source_mtime") or 0.0), round(float(source_mtime or 0.0), 2))
        hit["is_stale"] = False
        if looks_like_raw_prompt_title(str(hit.get("plain_title") or ""), last_ask):
            hit["plain_title"] = fallback["plain_title"]
        return hit
    raw_stale = _latest_cached_by_prefix(cache, prefix)
    stale: dict[str, Any] | None = None
    if raw_stale:
        # Mark stale=True, ready=False, and CLEAR old prompts so UI NEVER flashes stale picks from an earlier turn!
        # If the chat advanced to a newer turn, NEVER carry forward the old turn's plain_title — use the fresh fallback/latest-turn title!
        stale_turns = int(raw_stale.get("source_turns") or 0)
        if effective_turns > stale_turns:
            stale_title = fallback["plain_title"]
        else:
            stale_title = str(raw_stale.get("plain_title") or "")
            if looks_like_raw_prompt_title(stale_title, last_ask):
                stale_title = fallback["plain_title"]
        stale = {
            **raw_stale,
            "plain_title": stale_title,
            "title_ready": False if effective_turns > stale_turns else bool(raw_stale.get("ready")),
            "session_id": session_id,
            "turn_sig": key,
            "source_turns": effective_turns,
            "source_mtime": round(float(source_mtime or 0.0), 2),
            "prompts": [],
            "is_stale": True,
            "ready": False,
        }

    picks_provs = resolve_task_providers("next_prompt_picks", repo_root)
    if not picks_provs:
        return stale or fallback

    def _compute() -> dict[str, Any] | None:
        eff_prio = 2 if force_sync else priority_level
        parsed: dict[str, Any] | None = None
        used_provider = ""
        ctx: dict[str, Any] | None = None
        for provider, api_key, model_ov in picks_provs:
            is_cloud_smart = provider != "ollama"
            ctx = _build_turn_prompt_context(
                tail,
                touched,
                all_asks=all_asks,
                repo_name=repo_name,
                decision=decision,
                live_test_url=live_test_url,
                open_items=open_items,
                include_mac_tools=True,
                fused_mode=False,
                rich_context=is_cloud_smart,
            )
            parsed = _call_llm_json(
                provider,
                api_key,
                THREAD_FUTURE_SYSTEM_PROMPT,
                ctx["prompt_str"],
                priority=eff_prio,
                max_tokens=680 if is_cloud_smart else 380,
                fast_kv_json=not is_cloud_smart,
                model=model_ov,
            )
            if parsed:
                used_provider = provider
                break
        if not parsed or ctx is None:
            return None
        provider = used_provider

        p_title = _resolve_clean_plain_title(
            str(parsed.get("plain_title") or ""),
            raw_title=raw_title or fallback["plain_title"],
            last_ask=last_ask,
            allowed_blob_lower=ctx["allowed_grounding_blob"],
            repo_name=repo_name,
            touched=touched,
        )
        topic_ref = _grounded_topic_phrase(p_title, last_ask)

        clean_prompts = _validate_and_polish_prompts(
            parsed.get("prompts") or [],
            ctx,
            decision=decision,
            repo_name=repo_name,
            touched=touched,
            topic_ref=topic_ref,
        )

        allowed_grounding_blob = ctx["allowed_grounding_blob"]
        cur_topic = _clip_words(str(parsed.get("current_topic") or ""), 34)
        if _BANNED_DEV_TOPIC_RE.match(cur_topic) or _prompt_has_ungrounded_bleed(cur_topic, allowed_grounding_blob, repo_name=repo_name, touched=touched):
            cur_topic = _clip_words(p_title, 30)
        raw_trail = parsed.get("topic_trail") or []
        clean_trail: list[str] = []
        if isinstance(raw_trail, list):
            for st in raw_trail[:4]:
                st_clean = _clip_words(str(st or ""), 30)
                if (
                    st_clean
                    and not _BANNED_DEV_TOPIC_RE.match(st_clean)
                    and not _prompt_has_ungrounded_bleed(st_clean, allowed_grounding_blob, repo_name=repo_name, touched=touched)
                    and st_clean.lower() not in {x.lower() for x in clean_trail}
                ):
                    clean_trail.append(st_clean)
        if cur_topic and (not clean_trail or clean_trail[-1].lower() != cur_topic.lower()):
            clean_trail.append(cur_topic)
        clean_trail = clean_trail[-3:]

        p_where = _clip_words(_clean_decision_environment_noise(str(parsed.get("plain_where") or "")), 105) or fallback["plain_where"]
        if _prompt_has_ungrounded_bleed(p_where, allowed_grounding_blob, repo_name=repo_name, touched=touched):
            p_where = fallback["plain_where"]
        p_where = re.sub(r"^(?:The\s+)?(?:agent|assistant)\s+", "", p_where, flags=re.IGNORECASE)
        p_where = re.sub(r"^User\s+to\s+", "", p_where, flags=re.IGNORECASE)
        if p_where:
            p_where = p_where[0].upper() + p_where[1:]

        entry: dict[str, Any] = {
            "session_id": session_id,
            "turn_sig": key,
            "source_turns": effective_turns,
            "source_mtime": round(float(source_mtime or 0.0), 2),
            "is_stale": False,
            "plain_title": p_title,
            "current_topic": cur_topic or (clean_trail[-1] if clean_trail else ""),
            "topic_trail": clean_trail,
            "plain_where": p_where,
            "test_url": ctx["test_url"],
            "is_done": False if (ctx.get("is_coding_turn") and not ctx.get("user_confirmed_worked")) else bool(parsed.get("is_done")),
            "prompts": clean_prompts,
            "ready": True,
            "provider": provider,
            "_ts": time.time(),
        }
        _save_cache_entry(key, entry)
        return entry

    if force_sync:
        with _cache_lock:
            already_inflight = key in _inflight
        if already_inflight:
            waited = _wait_for_inflight_cache(key, timeout=16.0)
            if waited:
                hit_w = dict(waited)
                hit_w["session_id"] = session_id
                hit_w["turn_sig"] = key
                hit_w["source_turns"] = max(int(hit_w.get("source_turns") or 0), effective_turns)
                hit_w["source_mtime"] = max(float(hit_w.get("source_mtime") or 0.0), round(float(source_mtime or 0.0), 2))
                hit_w["is_stale"] = False
                return hit_w
        res = _compute()
        return res or stale or fallback

    if not trigger_async:
        return stale or fallback

    with _cache_lock:
        if key in _inflight or _failed_until.get(key, 0.0) > time.time():
            return stale or fallback
        _inflight.add(key)

    def worker() -> None:
        try:
            res = _compute()
            if res and on_ready:
                on_ready()
            elif not res:
                with _cache_lock:
                    _failed_until[key] = time.time() + 25.0
        except Exception:
            with _cache_lock:
                _failed_until[key] = time.time() + 25.0
        finally:
            with _cache_lock:
                _inflight.discard(key)

    _AI_HOT_POOL.submit(worker)
    return stale or fallback


MICRO_SHORT_ASK_FUSED_SYSTEM_PROMPT = """You summarize a quick one-shot AI coding turn for a founder's second monitor (SpareMonitor) as fast and crisply as possible.
NEVER use em dashes ("—"), raw file paths, or UUIDs.

Return ONLY valid JSON with keys IN THIS EXACT ORDER:
{
  "headline": "3-5 word headline (max 38 chars)",
  "what_happened": "1 crisp sentence explaining what just changed (max 16 words).",
  "bullets": [
    "2 tight takeaways (5 to 10 words each, NO periods or punctuation at all)"
  ],
  "decision": "1 short sentence on what to check live (max 12 words, never mention Chrome or restarting servers).",
  "plain_title": "2-5 word Title-Case feature/tweak name (max 38 chars, never echo raw 'I want...' voice)",
  "is_done": false,
  "prompts": [
    {"label": "2-3 word tag", "prompt": "Short 1-sentence first-person message from founder to AI (max 16 words)"},
    {"label": "2-3 word tag", "prompt": "Short 1-sentence first-person message #2 (distinct category, max 16 words)"},
    {"label": "2-3 word tag", "prompt": "Short 1-sentence first-person message #3 (distinct category, max 16 words)"},
    {"label": "2-3 word tag", "prompt": "Short 1-sentence first-person message #4 (distinct category, max 16 words)"}
  ]
}

RULES:
- Every prompt MUST be literal first-person founder-to-AI talk across 4 distinct categories (never 3rd-person "Confirm...", "Report...", "Ask...").
- The AI exclusively does all coding: never say "I fixed/updated/tried implementing...".
- Never invent unrelated features, fake bugs, A/B labels, or Chrome/dev-server instructions. Name the exact tweak from [LATEST TURN]."""


FUSED_TURN_AND_PICKS_SYSTEM_PROMPT = """You are a sharp technical co-founder helping a solo founder steer an active AI chat on their second monitor (SpareMonitor).
In ONE pass over [LATEST TURN], produce BOTH the faithful "What Just Changed" brief AND 4 genuinely usable first-person Next Prompt Picks across 4 DIFFERENT categories (3 appear in Next Prompt Picks, 1 rotates into the chat box autocomplete).
NEVER use em dashes ("—"), raw file paths, or UUIDs. Write in clear everyday English without dumbing down real technical distinctions.

Return ONLY valid JSON with keys IN THIS EXACT ORDER (so "what_happened" and "bullets" stream to the screen first, followed immediately by "prompts"):
{
  "headline": "3-6 word accurate headline of what just happened (max 44 chars)",
  "what_happened": "1-2 clear, faithful sentences explaining the exact fix, correction, or outcome from [LATEST TURN] (max 340 chars).",
  "bullets": [
    "2 to 4 concise, faithful takeaways of what changed in [LATEST TURN] with NO periods and NO punctuation at all (up to 24 words each, no periods/commas/colons/semicolons/dashes/ellipsis)"
  ],
  "decision": "1 clear plain-English sentence telling the founder what to check live or decide next (NEVER mention opening Chrome or restarting a dev server).",
  "plain_title": "Crisp 2-6 word Title-Case topic/feature name for [LATEST TURN] ONLY (max 42 chars, NO ellipsis, rename if founder pivoted topics in an older chat, NEVER echo raw user prompt voice like 'I want...', 'If I...', 'The X needs to...')",
  "is_done": false,
  "prompts": [
    {"label": "2-3 word tag", "prompt": "Literal first-person message from founder to AI #1"},
    {"label": "2-3 word tag", "prompt": "Literal first-person message from founder to AI #2"},
    {"label": "2-3 word tag", "prompt": "Literal first-person message from founder to AI #3"},
    {"label": "2-3 word tag", "prompt": "Literal first-person message from founder to AI #4 (distinct category)"}
  ]
}

LAWS FOR "prompts" (NEXT PROMPT PICKS + ROTATING AUTOCOMPLETE):
0. LITERAL FIRST-PERSON VOICE & 4 DISTINCT CATEGORIES: Every "prompt" MUST be a direct message from the founder to the AI ("I ...", "Can you ...", "Double-check ...", "Go ahead and ..."). NEVER write 3rd-person meta-instructions ("Confirm that...", "Report that...", "Suggest adding...", "Ask to inspect..."). All 4 prompts MUST represent 4 DIFFERENT categories/angles with zero overlap.
1. MIRROR CLOSING QUESTION / OPTIONS FIRST: Focus on [AGENT'S EXACT CLOSING QUESTION / OPTIONS] (never earlier sub-bullets). If literal Option A / B exist, mirror 1:1 in order (only use A/B labels if agent literally wrote Option A/B) and use #4 for "Explain tradeoffs". If agent offers 2+ tasks ("and/or"), Prompt 1 (label "Do both") MUST combine them, Prompts 2-3 cover individual/alt choices, and Prompt 4 ("Explain tradeoffs") asks for the quick tradeoff. If single direct question, Prompt 1 approves it, Prompt 2 adjusts it, Prompt 3 skips/defers it, Prompt 4 explains tradeoffs.
2. HUMAN-ONLY HANDOFF (STRICTLY NON-CODING ONLY): ONLY if agent paused for a non-coding step ONLY the human can do (buy domain/checkout, sign in/2FA, claim handle, external form), Prompt 1 ("Done, I bought it" / "Done, I signed in" / "Done, I did it") confirms completion, Prompt 2 ("Hit a snag"), Prompt 3 ("Try another option"), Prompt 4 ("Explain step").
2B. AI EXCLUSIVELY DOES CODING TASKS (CRITICAL!): On any coding task, the AI coding agent exclusively does ALL coding, implementation, UI changes, bug fixes, builds, and git tasks. NEVER guess or write a prompt claiming the founder did, tried doing, or completed a coding task (BANNED: "I just tried strip punctuation...", "I just tried implementing/fixing/adding...", "Done — I did it", "I finished that coding step on my end", "I fixed/updated/added..."). Always refer to the code change as what the agent shipped ("The update for ...", "The change to ...").
3. NEVER ASSUME IT WORKED & ZERO UNRELATED INVENTIONS (CRITICAL!): Never write prompts telling founder or AI to restart/run dev servers, hit Ctrl+C, open/test in Chrome, refresh localhost, or repeat "decision" human checks. NEVER invent features, formats, or next milestones not mentioned in [LATEST TURN] (never invent PDF export, new settings, or unrelated UI!). NEVER invent fake specific bugs or complaints the founder hasn't reported. NEVER drag in old topics from earlier turns or parenthetical examples!
  - When code/UI just shipped with NO closing options:
    - 1) label "Check edge cases" (or "Verify live"): Ask the agent to double-check a real behavior, layout, or edge case of the EXACT change from [LATEST TURN] WITHOUT claiming it worked.
    - 2) label "Not working yet": Honest first-person reply saying the named change from [LATEST TURN] isn't behaving right yet and asking the agent to inspect what's running and check the logs (NEVER say "I just tried <coding task>" and ZERO fabricated symptoms!).
    - 3) label "Walk me through": NEVER write the words "walk me through" in the prompt text! Ask the chat agent to draw a simple visual flowchart right here in chat of how it handled [LATEST TURN], keeping it intentionally high-level and echoing the founder's own words back framed like "here is how I did exactly what you just asked", skipping code details (NEVER assumes it worked!).
    - 4) label "Looks good, wrap" (or "Looks good"): The ONLY pick assuming it worked — if [LATEST TURN] explicitly named a real next step, move to THAT exact mentioned step; otherwise confirm the named change looks good and ask to wrap up / commit (ZERO invented features!).
  - When agent hit an error/blocker: ZERO picks may say "It worked" or "Looks good" — use "Dig deeper", "Show options", "Simpler path", "Check recent diff".
  - When agent only explained/discussed (no code shipped): Use 4 distinct grounded steering picks anchored in what was just explained ("Go ahead", "Check risks", "Simpler option", "Compare options").
4. STRICT LATEST-TURN GROUNDING: Anchor 100% in [PROJECT / REPO] and [LATEST TURN]. Name the exact feature from [LATEST TURN] instead of vague "it". Never prefix prompt text with its label."""


def _thread_future_cache_key(
    session_id: str,
    recent_exchanges: list[tuple[str, str]],
    *,
    all_asks: list[str] | None = None,
    source_turns: int = 0,
) -> str:
    tail = recent_exchanges[-2:]
    last_ask = tail[-1][0] if tail else ""
    effective_turns = max(int(source_turns or 0), len(all_asks or []))
    latest_user_ask = (all_asks[-1] if all_asks else last_ask) or ""
    h = hashlib.sha256()
    h.update(session_id.encode("utf-8"))
    h.update(f"|turns={effective_turns}|latest_ask={latest_user_ask[:240]}".encode("utf-8", errors="ignore"))
    for ask, reply in tail:
        h.update(ask[:400].encode("utf-8", errors="ignore"))
        h.update(reply[:600].encode("utf-8", errors="ignore"))
        h.update(reply[-1600:].encode("utf-8", errors="ignore"))
    return f"tfuture19:{session_id[:16]}:{h.hexdigest()[:12]}"


def synthesize_active_turn_fused(
    session_id: str,
    recent_exchanges: list[tuple[str, str]],
    touched: list[str],
    *,
    all_asks: list[str] | None = None,
    raw_title: str = "",
    fallback_decision: str = "",
    live_test_url: str = "",
    source_turns: int = 0,
    source_mtime: float = 0.0,
    repo_name: str = "",
    repo_root: str = "",
    trigger_async: bool = True,
    force_sync: bool = False,
    priority_level: int = 2,
    on_ready: Callable[[], None] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Single-pass streaming synthesis for BOTH 'What Just Changed' and 'Next Prompt Picks'.

    Flushes 'What Just Changed' mid-stream (~0.9s on Haiku / ~2.2s on Ollama) as soon as its bullets finish,
    and flushes 'Next Prompt Picks' at stream end (~1.9s on Haiku / ~4.2s on Ollama) — zero duplicate LLM work!
    """
    if not recent_exchanges or not (recent_exchanges[-1][1] or "").strip():
        last_a = recent_exchanges[-1][0] if recent_exchanges else ""
        fb = _fallback_thread_future(raw_title, last_a, "", fallback_decision, touched, [])
        fb["session_id"] = session_id
        return (None, fb)

    tb_key = _turn_brief_cache_key(session_id, recent_exchanges)
    tf_key = _thread_future_cache_key(session_id, recent_exchanges, all_asks=all_asks, source_turns=source_turns)
    cache = _load_cache()

    tb_cached = cache.get(tb_key)
    tf_cached = cache.get(tf_key)
    effective_turns = max(int(source_turns or 0), len(all_asks or []))

    # Fast path A: Both already cached (<0.05ms)
    if tb_cached is not None and tf_cached is not None:
        tb_hit = {**tb_cached, "ready": True, "is_stale": False, "synthesizing": False}
        tf_hit = {
            **tf_cached,
            "session_id": session_id,
            "turn_sig": tf_key,
            "source_turns": max(int(tf_cached.get("source_turns") or 0), effective_turns),
            "source_mtime": max(float(tf_cached.get("source_mtime") or 0.0), round(float(source_mtime or 0.0), 2)),
            "is_stale": False,
        }
        return (tb_hit, tf_hit)

    # Fast path B: Only split into 2 separate calls if one is ALREADY cached OR user explicitly pinned
    # `summaries` (not "auto") to a different provider/model than `next_prompt_picks`.
    # In default "auto" mode, Next Prompt Picks ALREADY invokes fast Claude Haiku 4.5 on the exact same
    # [LATEST TURN], so fusing both into ONE streaming pass flushes What Just Changed in ~0.9s & Picks in ~1.9s!
    picks_provs = resolve_task_providers("next_prompt_picks", repo_root)
    summary_provs = resolve_task_providers("summaries", repo_root)
    sum_route_cfg = (load_ai_config().get("routing") or {}).get("summaries") or {}
    explicit_sum_prov = str(sum_route_cfg.get("provider") or "auto").strip().lower()
    use_parallel_smart_picks = bool(
        explicit_sum_prov != "auto"
        and picks_provs
        and summary_provs
        and (picks_provs[0][0] != summary_provs[0][0] or picks_provs[0][2] != summary_provs[0][2])
    )
    if tb_cached is not None or tf_cached is not None or use_parallel_smart_picks:
        tb_res = get_cached_turn_brief(
            session_id,
            recent_exchanges[-2:],
            repo_root=repo_root,
            trigger_async=trigger_async,
            force_sync=force_sync,
            priority_level=priority_level,
            on_ready=on_ready,
        )
        raw_dec = str((tb_res or {}).get("decision") or fallback_decision or "")
        tf_res = get_cached_thread_future(
            session_id,
            recent_exchanges[-2:],
            touched,
            all_asks=all_asks,
            raw_title=raw_title,
            decision=raw_dec,
            live_test_url=live_test_url,
            source_turns=source_turns,
            source_mtime=source_mtime,
            repo_name=repo_name,
            repo_root=repo_root,
            trigger_async=trigger_async,
            force_sync=force_sync,
            priority_level=priority_level,
            on_ready=on_ready,
        )
        return (tb_res, tf_res)

    # Both are uncached: prepare instant non-blocking stubs & launch ONE fused streaming worker!
    last_ask, last_reply = recent_exchanges[-1]
    open_items = _extract_repo_open_items(repo_root, max_items=3)
    fallback = _fallback_thread_future(raw_title, last_ask, last_reply, fallback_decision, touched, open_items)
    fallback["session_id"] = session_id
    fallback["turn_sig"] = tf_key
    fallback["source_turns"] = effective_turns
    fallback["source_mtime"] = round(float(source_mtime or 0.0), 2)

    tf_prefix = f"tfuture19:{session_id[:16]}:"
    raw_stale = _latest_cached_by_prefix(cache, tf_prefix)
    stale_turns = int((raw_stale or {}).get("source_turns") or 0)
    stale_advanced = bool(raw_stale and effective_turns > stale_turns)
    tf_stub: dict[str, Any] = (
        {
            **raw_stale,
            "plain_title": (
                fallback["plain_title"]
                if (stale_advanced or looks_like_raw_prompt_title(str(raw_stale.get("plain_title") or ""), last_ask))
                else str(raw_stale.get("plain_title") or fallback["plain_title"])
            ),
            "title_ready": False if stale_advanced else bool(raw_stale.get("ready")),
            "session_id": session_id,
            "turn_sig": tf_key,
            "source_turns": effective_turns,
            "source_mtime": round(float(source_mtime or 0.0), 2),
            "prompts": [],
            "is_stale": True,
            "ready": False,
        }
        if raw_stale
        else fallback
    )
    tb_stub: dict[str, Any] = {
        "headline": "",
        "what_happened": "",
        "bullets": [],
        "decision": "",
        "ready": False,
        "is_stale": True,
        "synthesizing": True,
    }

    if not trigger_async and not force_sync:
        return (tb_stub, tf_stub)

    fused_candidates = picks_provs or summary_provs
    if not fused_candidates:
        prov_fb = detect_provider(repo_root)
        if not prov_fb:
            return (tb_stub, tf_stub)
        fused_candidates = [(prov_fb[0], prov_fb[1], "")]

    if force_sync:
        with _cache_lock:
            inflight_now = (tb_key in _inflight) or (tf_key in _inflight)
        if inflight_now:
            waited_tf = _wait_for_inflight_cache(tf_key, timeout=16.0)
            waited_tb = _load_cache().get(tb_key)
            if waited_tf is not None and waited_tb is not None:
                tb_hit = {**waited_tb, "ready": True, "is_stale": False, "synthesizing": False}
                tf_hit = {
                    **waited_tf,
                    "session_id": session_id,
                    "turn_sig": tf_key,
                    "source_turns": max(int(waited_tf.get("source_turns") or 0), effective_turns),
                    "source_mtime": max(float(waited_tf.get("source_mtime") or 0.0), round(float(source_mtime or 0.0), 2)),
                    "is_stale": False,
                }
                return (tb_hit, tf_hit)

    now_chk = time.time()
    with _cache_lock:
        if not force_sync and (
            tb_key in _inflight
            or tf_key in _inflight
            or _failed_until.get(tb_key, 0.0) > now_chk
            or _failed_until.get(tf_key, 0.0) > now_chk
        ):
            return (tb_stub, tf_stub)
        _inflight.add(tb_key)
        _inflight.add(tf_key)

    tail = recent_exchanges[-2:]

    def _save_tb_from_obj(obj: dict[str, Any], provider_name: str) -> dict[str, Any] | None:
        wh = _clip_words(str(obj.get("what_happened") or ""), 420)
        bullets = [_clip_words(str(x), 240) for x in (obj.get("bullets") or []) if str(x).strip()][:4]
        if not wh and not bullets:
            return None
        tb_entry = {
            "headline": _clip_words(str(obj.get("headline") or ""), 48),
            "what_happened": wh,
            "bullets": bullets,
            "decision": _clip_words(_clean_decision_environment_noise(str(obj.get("decision") or "")), 240),
            "provider": provider_name,
            "_ts": time.time(),
        }
        _save_cache_entry(tb_key, tb_entry)
        return tb_entry

    def _run_fused() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        tb_flushed = False
        split_re = re.compile(r',\s*"(?:plain_title|is_done|prompts)"\s*:')
        llm_is_mocked = getattr(_call_llm_json, "__module__", "") != __name__
        try:
            parsed: dict[str, Any] | None = None
            used_provider = ""
            ctx: dict[str, Any] | None = None

            for provider, api_key, model_ov in fused_candidates:
                is_cloud = provider != "ollama"
                ctx = _build_turn_prompt_context(
                    tail,
                    touched,
                    all_asks=all_asks,
                    repo_name=repo_name,
                    decision=fallback_decision,
                    live_test_url=live_test_url,
                    open_items=open_items,
                    include_mac_tools=is_cloud,
                    fused_mode=True,
                    rich_context=is_cloud,
                )
                prompt_str = ctx["prompt_str"]
                is_compact = bool(ctx.get("is_compact_oneshot"))
                is_micro = bool(ctx.get("is_micro_short_ask"))
                sys_prompt = MICRO_SHORT_ASK_FUSED_SYSTEM_PROMPT if is_micro else FUSED_TURN_AND_PICKS_SYSTEM_PROMPT
                cloud_max_tok = 420 if is_micro else (680 if is_compact else 880)

                def _try_midstream_flush(cur_txt: str, prov_label: str) -> None:
                    nonlocal tb_flushed
                    if tb_flushed:
                        return
                    m_sp = split_re.search(cur_txt)
                    if not m_sp:
                        return
                    head_cand = cur_txt[: m_sp.start()].strip()
                    if head_cand.startswith("```"):
                        head_cand = re.sub(r"^```(?:json)?\s*", "", head_cand)
                    part_obj = _extract_json_obj(head_cand + "}")
                    if part_obj and _save_tb_from_obj(part_obj, prov_label):
                        tb_flushed = True
                        with _cache_lock:
                            _inflight.discard(tb_key)
                        if on_ready:
                            _AI_HOT_POOL.submit(on_ready)

                try:
                    if llm_is_mocked:
                        parsed = _call_llm_json(
                            provider,
                            api_key,
                            sys_prompt,
                            prompt_str,
                            priority=priority_level,
                            max_tokens=cloud_max_tok,
                            model=model_ov,
                        )
                    elif provider == "anthropic":
                        raw_stream = _stream_anthropic_text(
                            api_key,
                            sys_prompt,
                            prompt_str,
                            max_tokens=cloud_max_tok,
                            model=model_ov,
                            on_chunk=lambda cur_txt: _try_midstream_flush(cur_txt, "anthropic"),
                        )
                        parsed = _extract_json_obj(raw_stream)
                    elif provider == "ollama":
                        ol_url = (load_ai_config()["providers"]["ollama"].get("base_url") or "http://127.0.0.1:11434").strip().rstrip("/")
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        ol_opts = {"temperature": 0.2, "num_predict": 860}
                        if is_micro:
                            ol_opts["num_predict"] = 420
                        elif is_compact:
                            ol_opts["num_predict"] = 620
                        payload = {
                            "model": model_ov or api_key,
                            "stream": True,
                            "think": False,
                            "keep_alive": "2m",
                            "options": ol_opts,
                            "messages": [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": prompt_str},
                            ],
                        }
                        req = urllib.request.Request(
                            f"{ol_url}/api/chat",
                            data=json.dumps(payload).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        acc_parts: list[str] = []
                        with _OllamaSlot(priority=2 if force_sync else priority_level):
                            with opener.open(req, timeout=32) as resp:
                                for raw_ln in resp:
                                    if not raw_ln:
                                        continue
                                    try:
                                        ev_obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
                                    except Exception:
                                        continue
                                    piece = str(((ev_obj.get("message") or {}).get("content")) or "")
                                    if piece:
                                        acc_parts.append(piece)
                                        _try_midstream_flush("".join(acc_parts), "ollama")
                                    if ev_obj.get("done"):
                                        break
                        parsed = _extract_json_obj("".join(acc_parts))
                        if parsed is None:
                            # 1-shot strict GBNF JSON fallback
                            raw_retry = _call_ollama(
                                model_ov or api_key,
                                sys_prompt,
                                prompt_str,
                                max_tokens=460 if is_micro else 760,
                                priority=2 if force_sync else priority_level,
                                json_mode=True,
                            )
                            parsed = _extract_json_obj(raw_retry)
                    else:
                        parsed = _call_llm_json(
                            provider,
                            api_key,
                            sys_prompt,
                            prompt_str,
                            priority=2 if force_sync else priority_level,
                            max_tokens=cloud_max_tok,
                            model=model_ov,
                        )
                except Exception:
                    parsed = None

                if parsed:
                    used_provider = provider
                    break

            if not parsed or ctx is None:
                with _cache_lock:
                    if not tb_flushed:
                        _failed_until[tb_key] = time.time() + 25.0
                    _failed_until[tf_key] = time.time() + 25.0
                return (None, None)

            saved_tb = None
            if not tb_flushed:
                saved_tb = _save_tb_from_obj(parsed, used_provider)
            final_tb = saved_tb or _load_cache().get(tb_key)
            eff_decision = str(
                (final_tb or {}).get("decision")
                or _clean_decision_environment_noise(str(parsed.get("decision") or ""))
                or fallback_decision
                or ""
            )

            headline_txt = str(parsed.get("headline") or "").strip()
            p_title = _resolve_clean_plain_title(
                str(parsed.get("plain_title") or ""),
                headline_txt=headline_txt,
                raw_title=raw_title or fallback["plain_title"],
                last_ask=last_ask,
                allowed_blob_lower=ctx["allowed_grounding_blob"],
                repo_name=repo_name,
                touched=touched,
            )
            topic_ref = _grounded_topic_phrase(p_title, last_ask, headline_txt)

            clean_prompts = _validate_and_polish_prompts(
                parsed.get("prompts") or [],
                ctx,
                decision=eff_decision,
                repo_name=repo_name,
                touched=touched,
                topic_ref=topic_ref,
            )

            p_where = _clip_words(_clean_decision_environment_noise(eff_decision), 105) or fallback["plain_where"]
            p_where = re.sub(r"^(?:The\s+)?(?:agent|assistant)\s+", "", p_where, flags=re.IGNORECASE)
            p_where = re.sub(r"^User\s+to\s+", "", p_where, flags=re.IGNORECASE)
            if p_where:
                p_where = p_where[0].upper() + p_where[1:]

            tf_entry: dict[str, Any] = {
                "session_id": session_id,
                "turn_sig": tf_key,
                "source_turns": effective_turns,
                "source_mtime": round(float(source_mtime or 0.0), 2),
                "is_stale": False,
                "plain_title": p_title,
                "current_topic": "",
                "topic_trail": [],
                "plain_where": p_where,
                "test_url": ctx["test_url"],
                "is_done": False if (ctx.get("is_coding_turn") and not ctx.get("user_confirmed_worked")) else bool(parsed.get("is_done")),
                "prompts": clean_prompts,
                "ready": True,
                "provider": used_provider,
                "_ts": time.time(),
            }
            _save_cache_entry(tf_key, tf_entry)
            if on_ready:
                on_ready()
            tb_ret = {**final_tb, "ready": True, "is_stale": False, "synthesizing": False} if final_tb else None
            return (tb_ret, tf_entry)
        except Exception:
            with _cache_lock:
                if not tb_flushed:
                    _failed_until[tb_key] = time.time() + 25.0
                _failed_until[tf_key] = time.time() + 25.0
            return (None, None)
        finally:
            with _cache_lock:
                _inflight.discard(tb_key)
                _inflight.discard(tf_key)

    if force_sync:
        tb_sync, tf_sync = _run_fused()
        return (tb_sync or tb_stub, tf_sync or tf_stub)

    if fused_candidates and fused_candidates[0][0] == "ollama" and priority_level >= 1:
        note_ollama_high_priority_spawn(0.12)
    _AI_HOT_POOL.submit(_run_fused)
    return (tb_stub, tf_stub)


ENHANCE_PROMPT_SYSTEM = """You turn a founder's quick, rough shorthand note into a clear, natural, ready-to-send prompt for their AI coding agent, using the live conversation and repo context provided.

RULES:
1. Keep the founder's EXACT intent and natural first-person voice ("Let's...", "Make...", "Keep X, change Y..."). Do NOT turn a quick note into a long corporate spec or add unwanted tasks.
2. Keep it tight: 1 to 3 crisp sentences (max 55 words).
3. Quietly weave in the exact surface, file name, or detail from the context ONLY where it helps the coding agent hit the right target on the first try.
4. NEVER use em dashes (—) or robotic phrasing ("Please proceed to implement...", "Kindly ensure...").

Return ONLY valid JSON:
{
  "enhanced": "The sharpened, ready-to-send first-person prompt."
}"""


def enhance_founder_prompt(
    draft: str,
    *,
    repo_name: str = "",
    repo_root: str = "",
    bubble_title: str = "",
    recent_exchanges: list[tuple[str, str]] | None = None,
    touched: list[str] | None = None,
    viewing_context: str = "",
) -> dict[str, Any]:
    """Upgrade rough founder shorthand into a crisp, repo-grounded prompt (<1.5s via local Qwen)."""
    raw_draft = (draft or "").strip()
    if not raw_draft:
        return {"ok": False, "error": "Draft is empty."}
    provs = resolve_task_providers("enhance_prompt", repo_root)
    if not provs:
        return {"ok": False, "error": "No local or cloud AI provider available."}

    ctx: list[str] = [f"PROJECT: {repo_name or 'workspace'}"]
    if bubble_title:
        ctx.append(f"THREAD / VIEW OPEN RIGHT NOW: {bubble_title}")
    if viewing_context:
        ctx.append(f"WHAT THE FOUNDER IS LOOKING AT: {viewing_context[:400]}")
    if touched:
        ctx.append(f"RELEVANT FILES IN THIS THREAD: {', '.join(touched[:8])}")
    if recent_exchanges:
        last_ask, last_rep = recent_exchanges[-1]
        ctx.append(f"LAST TURN IN THIS CHAT:\nFounder: {last_ask[:350]}\nAssistant: {last_rep[-800:]}")
    ctx.append(f"\nFOUNDER'S ROUGH NOTE TO SHARPEN:\n{raw_draft}")

    parsed = None
    used_provider = ""
    for provider, api_key, model_ov in provs:
        parsed = _call_llm_json(provider, api_key, ENHANCE_PROMPT_SYSTEM, "\n".join(ctx), priority=True, model=model_ov)
        if parsed:
            used_provider = provider
            break
    enhanced = _clean_ai_prose(str((parsed or {}).get("enhanced") or ""))
    if not enhanced:
        return {"ok": False, "error": "Could not enhance prompt right now."}
    return {"ok": True, "enhanced": enhanced, "original": raw_draft, "provider": used_provider}


# =============================================================================
# HOT-SWAPPABLE BYOK VOICE (STT + TTS) & LIVE CONNECTION TESTER
# =============================================================================


def _encode_multipart_form(
    fields: dict[str, str],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    mime_type: str,
) -> tuple[bytes, str]:
    boundary = f"----SpareMonitor{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{v}\r\n".encode("utf-8"))
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _resolve_voice_key(kind: str, extra_repo_root: str = "") -> str:
    cfg = load_ai_config_readonly()
    env_keys = _collect_env_keys(extra_repo_root)
    if kind == "openai":
        return (cfg["providers"]["openai"].get("api_key") or env_keys.get("OPENAI_API_KEY") or "").strip()
    if kind == "groq":
        return (cfg["voice"].get("groq_api_key") or env_keys.get("GROQ_API_KEY") or "").strip()
    if kind == "deepgram":
        return (cfg["voice"].get("deepgram_api_key") or env_keys.get("DEEPGRAM_API_KEY") or "").strip()
    if kind == "custom_stt":
        stt_url = str(cfg["voice"].get("stt_base_url") or "").strip()
        return (cfg["voice"].get("custom_stt_api_key") or _resolve_safe_custom_stt_env_key(stt_url, env_keys) or "").strip()
    if kind == "elevenlabs":
        return (cfg["voice"].get("elevenlabs_api_key") or env_keys.get("ELEVENLABS_API_KEY") or "").strip()
    return ""


def transcribe_voice_audio(
    audio_bytes: bytes,
    *,
    mime_type: str = "audio/webm",
    filename: str = "voice.webm",
    repo_root: str = "",
) -> dict[str, Any]:
    """Transcribe recorded microphone audio using the user's selected BYOK STT provider."""
    if not audio_bytes:
        return {"ok": False, "error": "No audio recorded."}
    cfg = load_ai_config()
    v_cfg = cfg["voice"]
    stt_p = str(v_cfg.get("stt_provider") or "native").strip().lower()
    if stt_p == "native":
        return {"ok": False, "error": "Voice STT is set to On-Device Native."}

    t0 = time.time()
    opener = _make_opener()
    eff_model = (v_cfg.get("stt_model") or DEFAULT_STT_MODELS.get(stt_p) or "").strip()

    try:
        if stt_p == "deepgram":
            key = _resolve_voice_key("deepgram", repo_root)
            if not key:
                return {"ok": False, "error": "Deepgram API key not set. Add it in Settings → AI & Voice."}
            dg_model = eff_model or "nova-3"
            url = f"https://api.deepgram.com/v1/listen?model={dg_model}&smart_format=true"
            req = urllib.request.Request(
                url,
                data=audio_bytes,
                headers={
                    "Authorization": f"Token {key}",
                    "Content-Type": mime_type or "audio/webm",
                },
                method="POST",
            )
            with opener.open(req, timeout=22) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            alts = ((((data.get("results") or {}).get("channels") or [{}])[0]).get("alternatives") or [{}])
            transcript = str((alts[0] if alts else {}).get("transcript") or "").strip()
            return {
                "ok": True,
                "transcript": transcript,
                "provider": "deepgram",
                "model": dg_model,
                "latency_ms": int((time.time() - t0) * 1000),
            }

        if stt_p == "openai_whisper":
            key = _resolve_voice_key("openai", repo_root)
            if not key:
                return {"ok": False, "error": "OpenAI API key not set. Add it in Settings → AI & Voice."}
            endpoint = "https://api.openai.com/v1/audio/transcriptions"
            model_id = eff_model or "gpt-4o-mini-transcribe"
        elif stt_p == "groq_whisper":
            key = _resolve_voice_key("groq", repo_root)
            if not key:
                return {"ok": False, "error": "Groq API key not set. Add it in Settings → AI & Voice."}
            endpoint = "https://api.groq.com/openai/v1/audio/transcriptions"
            model_id = eff_model or "whisper-large-v3-turbo"
        elif stt_p == "custom_stt":
            key = _resolve_voice_key("custom_stt", repo_root)
            base_u = (v_cfg.get("stt_base_url") or "").strip().rstrip("/")
            if not base_u:
                return {"ok": False, "error": "Custom STT Base URL not set. Add it in Settings → AI & Voice."}
            if not is_allowed_custom_endpoint_url(base_u):
                return {"ok": False, "error": "Custom STT Base URL must use https:// (or loopback 127.0.0.1 / localhost)."}
            endpoint = base_u if base_u.endswith("/audio/transcriptions") else f"{base_u}/audio/transcriptions"
            model_id = eff_model or "whisper-1"
        else:
            return {"ok": False, "error": f"Unsupported STT provider: {stt_p}"}

        body_bytes, content_type = _encode_multipart_form(
            {"model": model_id},
            "file",
            filename or "voice.webm",
            audio_bytes,
            mime_type or "audio/webm",
        )
        headers = {"Content-Type": content_type}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(endpoint, data=body_bytes, headers=headers, method="POST")
        with opener.open(req, timeout=25) as resp:
            raw_txt = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw_txt)
            transcript = str(data.get("text") or data.get("transcript") or "").strip()
        except Exception:
            transcript = raw_txt.strip()
        return {
            "ok": True,
            "transcript": transcript,
            "provider": stt_p,
            "model": model_id,
            "latency_ms": int((time.time() - t0) * 1000),
        }
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        return {"ok": False, "error": f"STT HTTP {exc.code}: {detail or exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:220]}


def synthesize_voice_tts(text: str, *, repo_root: str = "") -> tuple[bytes, str, str]:
    """Synthesize spoken audio using the user's BYOK TTS provider (`openai` or `elevenlabs`).

    Returns `(audio_bytes, content_type, provider_name)` or raises RuntimeError on error.
    """
    clean = _clean_ai_prose(text)[:1200]
    if not clean:
        raise RuntimeError("Nothing to speak.")
    cfg = load_ai_config()
    v_cfg = cfg["voice"]
    tts_p = str(v_cfg.get("tts_provider") or "off").strip().lower()
    opener = _make_opener()

    if tts_p == "openai":
        key = _resolve_voice_key("openai", repo_root)
        if not key:
            raise RuntimeError("OpenAI API key not set. Add it in Settings → AI & Voice.")
        voice_id = (v_cfg.get("tts_voice") or DEFAULT_TTS_VOICES["openai"]).strip()
        model_id = (v_cfg.get("tts_model") or "gpt-4o-mini-tts").strip()
        payload = {"model": model_id, "voice": voice_id, "input": clean, "response_format": "mp3"}
        req = urllib.request.Request(
            "https://api.openai.com/v1/audio/speech",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        with opener.open(req, timeout=22) as resp:
            return (resp.read(), "audio/mpeg", "openai")

    if tts_p == "elevenlabs":
        key = _resolve_voice_key("elevenlabs", repo_root)
        if not key:
            raise RuntimeError("ElevenLabs API key not set. Add it in Settings → AI & Voice.")
        voice_id = (v_cfg.get("tts_voice") or DEFAULT_TTS_VOICES["elevenlabs"]).strip()
        model_id = (v_cfg.get("tts_model") or "eleven_flash_v2_5").strip()
        payload = {"text": clean, "model_id": model_id}
        req = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "xi-api-key": key, "Accept": "audio/mpeg"},
            method="POST",
        )
        with opener.open(req, timeout=22) as resp:
            return (resp.read(), "audio/mpeg", "elevenlabs")

    raise RuntimeError(f"Server TTS is disabled (current mode: {tts_p}).")


def test_ai_provider(
    provider_id: str,
    *,
    override: dict[str, Any] | None = None,
    repo_root: str = "",
) -> dict[str, Any]:
    """Run a fast live connectivity test for any LLM or Voice provider (uses override or saved key)."""
    pid = (provider_id or "").strip().lower()
    ov = override if isinstance(override, dict) else {}
    cfg = load_ai_config()
    env_keys = _collect_env_keys(repo_root)
    t0 = time.time()

    def _pick_key(ov_field: str, saved: str, *env_names: str) -> str:
        raw_ov = str(ov.get(ov_field) or "").strip()
        if raw_ov and "…" not in raw_ov and "•" not in raw_ov:
            return raw_ov
        if saved.strip():
            return saved.strip()
        for en in env_names:
            if (env_keys.get(en) or "").strip():
                return env_keys[en].strip()
        return ""

    try:
        if pid == "ollama":
            url = (str(ov.get("base_url") or "") or cfg["providers"]["ollama"]["base_url"]).strip().rstrip("/")
            if not is_allowed_ollama_url(url):
                return {
                    "ok": False,
                    "provider": "ollama",
                    "message": "Ollama base_url must use a loopback host (127.0.0.1 / localhost / ::1) unless SPAREMONITOR_ALLOW_REMOTE_OLLAMA=1 is set.",
                }
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(f"{url}/api/tags", method="GET")
            with opener.open(req, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            names = [str(m["name"]) for m in (data.get("models") or []) if isinstance(m, dict) and m.get("name")]
            return {
                "ok": True,
                "provider": "ollama",
                "model": str(ov.get("model") or cfg["providers"]["ollama"]["model"] or (names[0] if names else "")),
                "models": names[:24],
                "latency_ms": int((time.time() - t0) * 1000),
                "message": f"Connected ({len(names)} local models)" if names else "Connected (no models installed yet)",
            }

        if pid == "anthropic":
            key = _pick_key("api_key", cfg["providers"]["anthropic"].get("api_key", ""), "ANTHROPIC_API_KEY")
            model = (str(ov.get("model") or "") or cfg["providers"]["anthropic"]["model"]).strip()
            if not key:
                return {"ok": False, "provider": pid, "message": "No Anthropic API key configured."}
            raw = _call_anthropic(key, "Reply with JSON only.", 'Return {"ok": true}', max_tokens=24, model=model)
            return {
                "ok": bool(raw),
                "provider": pid,
                "model": model,
                "latency_ms": int((time.time() - t0) * 1000),
                "message": f"Connected · {model}",
            }

        if pid == "openai":
            key = _pick_key("api_key", cfg["providers"]["openai"].get("api_key", ""), "OPENAI_API_KEY")
            model = (str(ov.get("model") or "") or cfg["providers"]["openai"]["model"]).strip()
            if not key:
                return {"ok": False, "provider": pid, "message": "No OpenAI API key configured."}
            raw = _call_openai(key, "Reply with JSON only.", 'Return {"ok": true}', model=model, max_tokens=32)
            return {
                "ok": bool(raw),
                "provider": pid,
                "model": model,
                "latency_ms": int((time.time() - t0) * 1000),
                "message": f"Connected · {model}",
            }

        if pid == "gemini":
            key = _pick_key("api_key", cfg["providers"]["gemini"].get("api_key", ""), "GEMINI_API_KEY", "GOOGLE_API_KEY")
            model = (str(ov.get("model") or "") or cfg["providers"]["gemini"]["model"]).strip()
            if not key:
                return {"ok": False, "provider": pid, "message": "No Gemini API key configured."}
            raw = _call_gemini(key, "Reply with JSON only.", 'Return {"ok": true}', model=model, max_tokens=32)
            return {
                "ok": bool(raw),
                "provider": pid,
                "model": model,
                "latency_ms": int((time.time() - t0) * 1000),
                "message": f"Connected · {model}",
            }

        if pid == "custom":
            stored_url = str(cfg["providers"]["custom"].get("base_url") or "").strip()
            url = (str(ov.get("base_url") or "") or stored_url).strip()
            model = (str(ov.get("model") or "") or cfg["providers"]["custom"]["model"]).strip()
            if not url or not model:
                return {"ok": False, "provider": pid, "message": "Set both Base URL and Model ID first."}
            if not is_allowed_custom_endpoint_url(url):
                return {
                    "ok": False,
                    "provider": pid,
                    "message": "Custom LLM Base URL must use https:// (or loopback 127.0.0.1 / localhost) and cannot target private/link-local IPs.",
                }
            # Never send a stored or env API key to a different base_url host!
            ov_host = _url_host_key(str(ov.get("base_url") or "").strip())
            stored_host = _url_host_key(stored_url)
            if ov_host and ov_host != stored_host:
                raw_ov_key = str(ov.get("api_key") or "").strip()
                key = raw_ov_key if (raw_ov_key and "…" not in raw_ov_key and "•" not in raw_ov_key) else ""
                if not key:
                    return {
                        "ok": False,
                        "provider": pid,
                        "message": "Base URL host changed; enter a fresh API key to test this endpoint.",
                    }
            else:
                raw_ov_key = str(ov.get("api_key") or "").strip()
                if raw_ov_key and "…" not in raw_ov_key and "•" not in raw_ov_key:
                    key = raw_ov_key
                elif cfg["providers"]["custom"].get("api_key", "").strip():
                    key = cfg["providers"]["custom"]["api_key"].strip()
                else:
                    key = _resolve_safe_custom_llm_env_key(url, env_keys)
            raw = _call_custom_openai(key, "Reply with JSON only.", 'Return {"ok": true}', model=model, base_url=url, max_tokens=32)
            return {
                "ok": bool(raw),
                "provider": pid,
                "model": model,
                "latency_ms": int((time.time() - t0) * 1000),
                "message": f"Connected · {model}",
            }

        if pid in ("groq_whisper", "groq"):
            key = _pick_key("groq_api_key", cfg["voice"].get("groq_api_key", ""), "GROQ_API_KEY")
            if not key:
                return {"ok": False, "provider": pid, "message": "No Groq API key configured."}
            opener = _make_opener()
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {key}"},
                method="GET",
            )
            with opener.open(req, timeout=8) as resp:
                resp.read()
            return {"ok": True, "provider": pid, "latency_ms": int((time.time() - t0) * 1000), "message": "Connected · Groq Whisper ready"}

        if pid == "deepgram":
            key = _pick_key("deepgram_api_key", cfg["voice"].get("deepgram_api_key", ""), "DEEPGRAM_API_KEY")
            if not key:
                return {"ok": False, "provider": pid, "message": "No Deepgram API key configured."}
            opener = _make_opener()
            req = urllib.request.Request(
                "https://api.deepgram.com/v1/projects",
                headers={"Authorization": f"Token {key}"},
                method="GET",
            )
            with opener.open(req, timeout=8) as resp:
                resp.read()
            return {"ok": True, "provider": pid, "latency_ms": int((time.time() - t0) * 1000), "message": "Connected · Deepgram Nova-3 ready"}

        if pid == "elevenlabs":
            key = _pick_key("elevenlabs_api_key", cfg["voice"].get("elevenlabs_api_key", ""), "ELEVENLABS_API_KEY")
            if not key:
                return {"ok": False, "provider": pid, "message": "No ElevenLabs API key configured."}
            opener = _make_opener()
            req = urllib.request.Request(
                "https://api.elevenlabs.io/v1/user",
                headers={"xi-api-key": key},
                method="GET",
            )
            with opener.open(req, timeout=8) as resp:
                resp.read()
            return {"ok": True, "provider": pid, "latency_ms": int((time.time() - t0) * 1000), "message": "Connected · ElevenLabs ready"}

        return {"ok": False, "provider": pid, "message": f"Unknown provider: {pid}"}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:160]
        except Exception:
            pass
        return {
            "ok": False,
            "provider": pid,
            "latency_ms": int((time.time() - t0) * 1000),
            "message": f"HTTP {exc.code}: {detail or exc.reason}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "provider": pid,
            "latency_ms": int((time.time() - t0) * 1000),
            "message": str(exc)[:180],
        }
