"""Hot-swappable BYOK AI & Voice Provider Configuration Store for SpareMonitor.

Stores user-supplied API keys, custom endpoints, model overrides, and per-feature
routing atomically in `~/.mindboard/ai_providers.json` with strict `0600` owner-only
permissions. Plaintext API keys are NEVER returned in public API responses or SSE
payloads — only masked previews, configured status, and source (`user` | `env` | `none`).
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from mindboard.paths import get_data_dir

DEFAULT_AI_CONFIG_PATH = Path.home() / ".mindboard" / "ai_providers.json"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

LLM_PROVIDER_IDS = ("ollama", "anthropic", "openai", "gemini", "custom")
STT_PROVIDER_IDS = ("native", "openai_whisper", "groq_whisper", "deepgram", "custom_stt")
TTS_PROVIDER_IDS = ("off", "native", "openai", "elevenlabs")
TASK_IDS = ("next_prompt_picks", "summaries", "enhance_prompt")

DEFAULT_MODELS: dict[str, str] = {
    "ollama": "",
    "anthropic": "claude-haiku-4-5-20251001",
    "openai": "gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
    "custom": "",
}

DEFAULT_STT_MODELS: dict[str, str] = {
    "native": "",
    "openai_whisper": "gpt-4o-mini-transcribe",
    "groq_whisper": "whisper-large-v3-turbo",
    "deepgram": "nova-3",
    "custom_stt": "whisper-1",
}

DEFAULT_TTS_VOICES: dict[str, str] = {
    "off": "",
    "native": "",
    "openai": "nova",
    "elevenlabs": "21m00Tcm4TlvDq8ikWAM",
}

DEFAULT_AI_CONFIG: dict[str, Any] = {
    "providers": {
        "ollama": {
            "enabled": True,
            "base_url": "http://127.0.0.1:11434",
            "model": "",
        },
        "anthropic": {
            "enabled": True,
            "api_key": "",
            "model": DEFAULT_MODELS["anthropic"],
        },
        "openai": {
            "enabled": True,
            "api_key": "",
            "model": DEFAULT_MODELS["openai"],
        },
        "gemini": {
            "enabled": True,
            "api_key": "",
            "model": DEFAULT_MODELS["gemini"],
        },
        "custom": {
            "enabled": True,
            "label": "OpenRouter / Custom",
            "base_url": "",
            "api_key": "",
            "model": "",
        },
    },
    "voice": {
        "stt_provider": "native",
        "stt_model": "",
        "stt_base_url": "",
        "groq_api_key": "",
        "deepgram_api_key": "",
        "custom_stt_api_key": "",
        "tts_provider": "off",
        "tts_voice": "",
        "tts_model": "",
        "elevenlabs_api_key": "",
    },
    "routing": {
        "next_prompt_picks": {"provider": "auto", "model": ""},
        "summaries": {"provider": "auto", "model": ""},
        "enhance_prompt": {"provider": "auto", "model": ""},
    },
}

_store_lock = threading.RLock()
_active_config_path: Path = DEFAULT_AI_CONFIG_PATH
_cached_raw: tuple[int, dict[str, Any]] = (-1, {})
_cached_stat_at: float = 0.0
_config_version: int = 1
_ollama_tags_cache: tuple[float, str, list[str]] = (0.0, "", [])


def get_ai_config_path() -> Path:
    env_p = (os.environ.get("MINDBOARD_AI_CONFIG_PATH") or "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if _active_config_path == DEFAULT_AI_CONFIG_PATH and (os.environ.get("SPAREMONITOR_DATA_DIR") or "").strip():
        return get_data_dir() / "ai_providers.json"
    return _active_config_path


def set_ai_config_path(path: Path) -> None:
    global _active_config_path, _cached_raw, _cached_stat_at, _config_version
    with _store_lock:
        _active_config_path = Path(path).expanduser()
        _cached_raw = (-1, {})
        _cached_stat_at = 0.0
        _config_version += 1


def get_config_version() -> int:
    return _config_version


def mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "•" * len(s)
    prefix = s[:6] if "-" in s[:8] else s[:4]
    return f"{prefix}…{s[-4:]}"


def _is_masked_placeholder(val: str) -> bool:
    s = (val or "").strip()
    return "…" in s or "•" in s


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _sanitize_url(url: str, default: str = "") -> str:
    s = (url or "").strip().rstrip("/")
    if not s:
        return default
    if not (s.startswith("http://") or s.startswith("https://")):
        return default
    return s[:280]


def _url_host_key(url: str) -> str:
    """Return normalized `host:port` (lowercase) for host-change detection."""
    s = (url or "").strip()
    if not s:
        return ""
    try:
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme.lower() == "https" else 80
        return f"{host}:{port}"
    except Exception:
        return ""


def is_allowed_custom_endpoint_url(url: str) -> bool:
    """Validate BYOK Custom LLM / STT `base_url`:
    - Loopback (`127.0.0.1`, `localhost`, `::1`) is allowed over `http://` or `https://` for local servers (LM Studio, vLLM, whisper.cpp).
    - Non-loopback endpoints MUST use `https://` and MUST NOT target link-local metadata (`169.254.0.0/16`, `fe80::/10`),
      `.local` mDNS, `0.0.0.0`, or private RFC1918 IPs (unless `SPAREMONITOR_ALLOW_PRIVATE_LLM_URL=1`).
    """
    import ipaddress

    s = _sanitize_url(url, "")
    if not s:
        return False
    try:
        parsed = urllib.parse.urlparse(s)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").strip().lower()
    except Exception:
        return False
    if not host or scheme not in ("http", "https"):
        return False
    if host in _LOOPBACK_HOSTS:
        return True
    if host in ("0.0.0.0", "::") or host.endswith(".local"):
        return False
    if scheme != "https" and os.environ.get("SPAREMONITOR_ALLOW_PRIVATE_LLM_URL") != "1":
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_reserved:
            return False
        if ip_obj.is_private and not ip_obj.is_loopback and os.environ.get("SPAREMONITOR_ALLOW_PRIVATE_LLM_URL") != "1":
            return False
    except ValueError:
        # Hostname (not literal IP): block AWS/GCP metadata aliases
        if host in ("metadata.google.internal", "metadata", "instance-data"):
            return False
    return True


def _sanitize_custom_endpoint_url(url: str) -> str:
    s = _sanitize_url(url, "")
    if not s:
        return ""
    return s if is_allowed_custom_endpoint_url(s) else ""


def is_allowed_ollama_url(url: str) -> bool:
    """Restrict Ollama URLs to loopback hosts unless `SPAREMONITOR_ALLOW_REMOTE_OLLAMA=1`."""
    s = _sanitize_url(url, "")
    if not s:
        return False
    if os.environ.get("SPAREMONITOR_ALLOW_REMOTE_OLLAMA") == "1":
        return True
    try:
        host = (urllib.parse.urlparse(s).hostname or "").lower()
    except Exception:
        return False
    return host in _LOOPBACK_HOSTS


def _sanitize_ollama_url(url: str) -> str:
    cleaned = _sanitize_url(url, "http://127.0.0.1:11434")
    if is_allowed_ollama_url(cleaned):
        return cleaned
    return "http://127.0.0.1:11434"


def _sanitize_config(raw: dict[str, Any]) -> dict[str, Any]:
    merged = _deep_merge(DEFAULT_AI_CONFIG, raw if isinstance(raw, dict) else {})
    provs = merged.get("providers") if isinstance(merged.get("providers"), dict) else {}
    clean_provs: dict[str, Any] = {}

    ol = provs.get("ollama") if isinstance(provs.get("ollama"), dict) else {}
    clean_provs["ollama"] = {
        "enabled": bool(ol.get("enabled", True)),
        "base_url": _sanitize_ollama_url(str(ol.get("base_url") or "")),
        "model": str(ol.get("model") or "").strip()[:140],
    }

    for pid in ("anthropic", "openai", "gemini"):
        p = provs.get(pid) if isinstance(provs.get(pid), dict) else {}
        clean_provs[pid] = {
            "enabled": bool(p.get("enabled", True)),
            "api_key": str(p.get("api_key") or "").strip()[:300],
            "model": (str(p.get("model") or "").strip() or DEFAULT_MODELS[pid])[:140],
        }

    cust = provs.get("custom") if isinstance(provs.get("custom"), dict) else {}
    clean_provs["custom"] = {
        "enabled": bool(cust.get("enabled", True)),
        "label": (str(cust.get("label") or "OpenRouter / Custom").strip() or "OpenRouter / Custom")[:48],
        "base_url": _sanitize_custom_endpoint_url(str(cust.get("base_url") or "")),
        "api_key": str(cust.get("api_key") or "").strip()[:300],
        "model": str(cust.get("model") or "").strip()[:140],
    }

    v = merged.get("voice") if isinstance(merged.get("voice"), dict) else {}
    stt_p = str(v.get("stt_provider") or "native").strip().lower()
    if stt_p not in STT_PROVIDER_IDS:
        stt_p = "native"
    tts_p = str(v.get("tts_provider") or "off").strip().lower()
    if tts_p not in TTS_PROVIDER_IDS:
        tts_p = "off"
    clean_voice = {
        "stt_provider": stt_p,
        "stt_model": str(v.get("stt_model") or "").strip()[:120],
        "stt_base_url": _sanitize_custom_endpoint_url(str(v.get("stt_base_url") or "")),
        "groq_api_key": str(v.get("groq_api_key") or "").strip()[:300],
        "deepgram_api_key": str(v.get("deepgram_api_key") or "").strip()[:300],
        "custom_stt_api_key": str(v.get("custom_stt_api_key") or "").strip()[:300],
        "tts_provider": tts_p,
        "tts_voice": str(v.get("tts_voice") or "").strip()[:120],
        "tts_model": str(v.get("tts_model") or "").strip()[:120],
        "elevenlabs_api_key": str(v.get("elevenlabs_api_key") or "").strip()[:300],
    }

    r = merged.get("routing") if isinstance(merged.get("routing"), dict) else {}
    clean_routing: dict[str, dict[str, str]] = {}
    valid_route_provs = ("auto",) + LLM_PROVIDER_IDS
    for tid in TASK_IDS:
        entry = r.get(tid) if isinstance(r.get(tid), dict) else {}
        rp = str(entry.get("provider") or "auto").strip().lower()
        if rp not in valid_route_provs:
            rp = "auto"
        clean_routing[tid] = {
            "provider": rp,
            "model": str(entry.get("model") or "").strip()[:140],
        }

    return {
        "providers": clean_provs,
        "voice": clean_voice,
        "routing": clean_routing,
    }


def _load_ai_config_cached(path: Path | None = None) -> dict[str, Any]:
    """Internal mtime-cached loader with 0.5s stat throttling on default config path."""
    global _cached_raw, _cached_stat_at
    is_default = path is None and not (os.environ.get("MINDBOARD_AI_CONFIG_PATH") or "").strip() and not (os.environ.get("SPAREMONITOR_DATA_DIR") or "").strip()
    now_m = time.monotonic()
    with _store_lock:
        if is_default and _cached_raw[0] >= 0 and (now_m - _cached_stat_at) < 0.5:
            return _cached_raw[1]
        cfg_path = Path(path).expanduser() if path is not None else get_ai_config_path()
        try:
            mt = os.stat(cfg_path).st_mtime_ns
        except OSError:
            if path is None:
                _cached_stat_at = now_m
                if _cached_raw[0] == 0:
                    return _cached_raw[1]
            fresh = _sanitize_config({})
            if path is None:
                _cached_raw = (0, fresh)
            return fresh
        if path is None:
            _cached_stat_at = now_m
            if _cached_raw[0] == mt:
                return _cached_raw[1]
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        clean = _sanitize_config(raw)
        if path is None:
            _cached_raw = (mt, clean)
        return clean


def load_ai_config_readonly(path: Path | None = None) -> dict[str, Any]:
    """Fast zero-deepcopy read-only view of the cached BYOK AI & Voice config for hot paths."""
    return _load_ai_config_cached(path)


def load_ai_config(path: Path | None = None) -> dict[str, Any]:
    """Load the sanitized BYOK AI & Voice config from disk (cached by mtime_ns)."""
    return copy.deepcopy(_load_ai_config_cached(path))


def update_ai_config(patch: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Atomically patch the BYOK AI & Voice config (`0600` perms) and hot-bump config version.

    Preserves existing saved API keys when patch omits them or echoes a masked preview (`sk-…`).
    Pass `clear_keys: ["anthropic", "openai", "gemini", "custom", "groq", "deepgram", "custom_stt", "elevenlabs"]`
    to explicitly delete saved user keys.
    """
    global _cached_raw, _config_version
    if not isinstance(patch, dict):
        raise ValueError("AI config patch must be a JSON object")
    cfg_path = Path(path).expanduser() if path is not None else get_ai_config_path()
    with _store_lock:
        cur = load_ai_config(cfg_path)
        sanitized_patch = copy.deepcopy(patch)
        clear_keys = {str(x).strip().lower() for x in (sanitized_patch.pop("clear_keys", None) or [])}

        # Preserve existing secrets if patch sends empty string or masked preview without explicit clear,
        # EXCEPT when base_url / stt_base_url host changes (never send a stored secret to a different host!).
        p_provs = sanitized_patch.get("providers")
        if isinstance(p_provs, dict):
            ol_sub = p_provs.get("ollama")
            if isinstance(ol_sub, dict) and "base_url" in ol_sub:
                raw_ol_url = str(ol_sub.get("base_url") or "").strip()
                if raw_ol_url and not is_allowed_ollama_url(raw_ol_url):
                    raise ValueError(
                        "Ollama base_url must use a loopback host (127.0.0.1 / localhost / ::1) "
                        "unless SPAREMONITOR_ALLOW_REMOTE_OLLAMA=1 is set."
                    )

            for pid in ("anthropic", "openai", "gemini", "custom"):
                sub = p_provs.get(pid)
                if not isinstance(sub, dict):
                    continue
                host_changed = False
                if pid == "custom" and "base_url" in sub:
                    raw_cust_url = str(sub.get("base_url") or "").strip()
                    if raw_cust_url and not is_allowed_custom_endpoint_url(raw_cust_url):
                        raise ValueError(
                            "Custom LLM base_url must use https:// (or loopback http://127.0.0.1 / localhost) "
                            "and cannot target private/link-local IPs."
                        )
                    old_host = _url_host_key(str(cur["providers"]["custom"].get("base_url") or ""))
                    new_host = _url_host_key(_sanitize_url(raw_cust_url, ""))
                    if new_host != old_host:
                        host_changed = True
                if host_changed:
                    # Require a fresh plaintext api_key whenever custom base_url host changes
                    val = str(sub.get("api_key") or "").strip()
                    if not val or _is_masked_placeholder(val):
                        sub["api_key"] = ""
                elif "api_key" in sub:
                    val = str(sub.get("api_key") or "").strip()
                    if not val or _is_masked_placeholder(val):
                        sub["api_key"] = cur["providers"][pid].get("api_key", "")
        p_voice = sanitized_patch.get("voice")
        if isinstance(p_voice, dict):
            stt_host_changed = False
            if "stt_base_url" in p_voice:
                raw_stt_url = str(p_voice.get("stt_base_url") or "").strip()
                if raw_stt_url and not is_allowed_custom_endpoint_url(raw_stt_url):
                    raise ValueError(
                        "Custom STT stt_base_url must use https:// (or loopback http://127.0.0.1 / localhost) "
                        "and cannot target private/link-local IPs."
                    )
                old_stt_host = _url_host_key(str(cur["voice"].get("stt_base_url") or ""))
                new_stt_host = _url_host_key(_sanitize_url(raw_stt_url, ""))
                if new_stt_host != old_stt_host:
                    stt_host_changed = True
            for vk in ("groq_api_key", "deepgram_api_key", "custom_stt_api_key", "elevenlabs_api_key"):
                if vk == "custom_stt_api_key" and stt_host_changed:
                    val = str(p_voice.get(vk) or "").strip()
                    if not val or _is_masked_placeholder(val):
                        p_voice[vk] = ""
                elif vk in p_voice:
                    val = str(p_voice.get(vk) or "").strip()
                    if not val or _is_masked_placeholder(val):
                        p_voice[vk] = cur["voice"].get(vk, "")

        merged = _sanitize_config(_deep_merge(cur, sanitized_patch))

        # Apply explicit key deletions
        for pid in ("anthropic", "openai", "gemini", "custom"):
            if pid in clear_keys:
                merged["providers"][pid]["api_key"] = ""
        voice_clear_map = {
            "groq": "groq_api_key",
            "groq_api_key": "groq_api_key",
            "deepgram": "deepgram_api_key",
            "deepgram_api_key": "deepgram_api_key",
            "custom_stt": "custom_stt_api_key",
            "custom_stt_api_key": "custom_stt_api_key",
            "elevenlabs": "elevenlabs_api_key",
            "elevenlabs_api_key": "elevenlabs_api_key",
        }
        for alias, field in voice_clear_map.items():
            if alias in clear_keys:
                merged["voice"][field] = ""

        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".json.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(merged, fh, ensure_ascii=False, indent=2)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.replace(tmp, cfg_path)
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass
        try:
            mt = os.stat(cfg_path).st_mtime_ns
        except OSError:
            mt = 0
        if path is None:
            _cached_raw = (mt, copy.deepcopy(merged))
        _config_version += 1
        return merged


def list_ollama_models(base_url: str = "http://127.0.0.1:11434", *, force: bool = False) -> list[str]:
    """Query local/remote Ollama `/api/tags` for installed models (cached 30s, <0.6s timeout)."""
    global _ollama_tags_cache
    url = _sanitize_ollama_url(base_url)
    if not is_allowed_ollama_url(url):
        return []
    now = time.time()
    if not force and _ollama_tags_cache[1] == url and (now - _ollama_tags_cache[0]) < 30.0:
        return list(_ollama_tags_cache[2])
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{url}/api/tags", method="GET")
        with opener.open(req, timeout=0.7) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        names = [
            str(m["name"])
            for m in (data.get("models") or [])
            if isinstance(m, dict) and m.get("name") and "cloud" not in str(m["name"]).lower()
        ]
        _ollama_tags_cache = (now, url, names)
        return list(names)
    except Exception:
        _ollama_tags_cache = (now, url, [])
        return []


def build_public_ai_config(
    env_keys: dict[str, str],
    *,
    resolved_tasks: dict[str, dict[str, str]] | None = None,
    path: Path | None = None,
    refresh_ollama: bool = False,
) -> dict[str, Any]:
    """Return a frontend-safe view of AI & Voice config with ZERO plaintext secrets."""
    cfg = load_ai_config(path)
    ol_cfg = cfg["providers"]["ollama"]
    ollama_models = list_ollama_models(ol_cfg["base_url"], force=refresh_ollama) if ol_cfg.get("enabled", True) else []

    def _key_meta(user_val: str, env_names: tuple[str, ...]) -> dict[str, Any]:
        u = (user_val or "").strip()
        if u:
            return {"has_key": True, "source": "user", "masked_key": mask_secret(u)}
        for en in env_names:
            ev = (env_keys.get(en) or "").strip()
            if ev:
                return {"has_key": True, "source": "env", "masked_key": mask_secret(ev)}
        return {"has_key": False, "source": "none", "masked_key": ""}

    pub_provs: dict[str, Any] = {
        "ollama": {
            "enabled": bool(ol_cfg.get("enabled", True)),
            "base_url": ol_cfg["base_url"],
            "model": ol_cfg["model"],
            "available": bool(ollama_models),
            "installed_models": ollama_models[:24],
        },
        "anthropic": {
            "enabled": bool(cfg["providers"]["anthropic"].get("enabled", True)),
            "model": cfg["providers"]["anthropic"]["model"],
            **_key_meta(cfg["providers"]["anthropic"].get("api_key", ""), ("ANTHROPIC_API_KEY",)),
        },
        "openai": {
            "enabled": bool(cfg["providers"]["openai"].get("enabled", True)),
            "model": cfg["providers"]["openai"]["model"],
            **_key_meta(cfg["providers"]["openai"].get("api_key", ""), ("OPENAI_API_KEY",)),
        },
        "gemini": {
            "enabled": bool(cfg["providers"]["gemini"].get("enabled", True)),
            "model": cfg["providers"]["gemini"]["model"],
            **_key_meta(cfg["providers"]["gemini"].get("api_key", ""), ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
        },
        "custom": {
            "enabled": bool(cfg["providers"]["custom"].get("enabled", True)),
            "label": cfg["providers"]["custom"]["label"],
            "base_url": cfg["providers"]["custom"]["base_url"],
            "model": cfg["providers"]["custom"]["model"],
            **_key_meta(cfg["providers"]["custom"].get("api_key", ""), ("OPENROUTER_API_KEY", "CUSTOM_LLM_API_KEY")),
        },
    }

    v = cfg["voice"]
    pub_voice: dict[str, Any] = {
        "stt_provider": v["stt_provider"],
        "stt_model": v["stt_model"],
        "stt_default_model": DEFAULT_STT_MODELS.get(v["stt_provider"], ""),
        "stt_base_url": v["stt_base_url"],
        "groq": _key_meta(v.get("groq_api_key", ""), ("GROQ_API_KEY",)),
        "deepgram": _key_meta(v.get("deepgram_api_key", ""), ("DEEPGRAM_API_KEY",)),
        "custom_stt": _key_meta(v.get("custom_stt_api_key", ""), ("CUSTOM_STT_API_KEY",)),
        "tts_provider": v["tts_provider"],
        "tts_voice": v["tts_voice"],
        "tts_default_voice": DEFAULT_TTS_VOICES.get(v["tts_provider"], ""),
        "tts_model": v["tts_model"],
        "elevenlabs": _key_meta(v.get("elevenlabs_api_key", ""), ("ELEVENLABS_API_KEY",)),
    }

    return {
        "ok": True,
        "version": get_config_version(),
        "storage_path": str(path or get_ai_config_path()),
        "providers": pub_provs,
        "voice": pub_voice,
        "routing": copy.deepcopy(cfg["routing"]),
        "resolved": resolved_tasks or {},
        "presets": {
            "anthropic": ["claude-haiku-4-5-20251001", "claude-sonnet-4-6", "claude-3-5-haiku-latest"],
            "openai": ["gpt-4o-mini", "gpt-4.1-mini", "gpt-4.1"],
            "gemini": ["gemini-2.5-flash", "gemini-2.5-pro"],
            "stt": DEFAULT_STT_MODELS,
            "tts_voices": DEFAULT_TTS_VOICES,
        },
    }
