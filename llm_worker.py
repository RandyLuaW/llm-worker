#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
llm_worker.py — OpenAI-compatible low-cost worker bridge (CLI + stdio MCP server).

Designed for a Parent-Worker orchestration pattern:
  - Parent agent (the strong model) owns planning, contracts, git worktree isolation,
    adversarial diff verification, and final merge.
  - Worker model (any low- or mid-cost model behind your own OpenAI-compatible
    endpoint) handles bulk code audits, boilerplate generation, and bounded
    edit -> compile/test repair loops.

Zero third-party Python dependencies (stdlib only).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
from datetime import datetime, timezone
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Ensure UTF-8 streams on Windows so Chinese paths/logs and MCP stdio never hit cp936 errors.
for _stream_name in ("stdin", "stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

_SCRIPT_DIR = Path(__file__).resolve().parent
if _SCRIPT_DIR.name == "scripts" and (
    (_SCRIPT_DIR.parent / "config.json").exists() or (_SCRIPT_DIR.parent / "SKILL.md").exists()
):
    SKILL_DIR = _SCRIPT_DIR.parent
else:
    SKILL_DIR = _SCRIPT_DIR
DEFAULT_CONFIG_PATH = SKILL_DIR / "config.json"
USER_CONFIG_PATH = Path(
    os.environ.get("LLM_WORKER_CONFIG") or (Path.home() / ".config" / "llm-worker" / "config.json")
).expanduser()

DEFAULT_MODEL_TIERS: dict[str, dict[str, Any]] = {
    "low_cost_medium_capability": {"label": "低价 · 中等能力", "models": []},
    "mid_cost_medium_capability": {"label": "中价 · 中等能力", "models": []},
    "high_cost_strong_capability": {"label": "高价 · 强能力（默认不下放）", "models": []},
}

DEFAULT_ROUTING_TIERS: dict[str, dict[str, Any]] = {
    "low": {
        "label": "低价 · 轻量任务（默认）",
        "aliases": ["low_cost_medium_capability"],
        "allow_auto_delegate": True,
        "strategy": "",
        "candidates": [],
    },
    "mid": {
        "label": "中价 · 中等任务",
        "aliases": ["mid_cost_medium_capability"],
        "allow_auto_delegate": True,
        "strategy": "",
        "candidates": [],
    },
    "high": {
        "label": "高价 · 强能力（默认不下放）",
        "aliases": ["high_cost_strong_capability"],
        "allow_auto_delegate": False,
        "strategy": "",
        "candidates": [],
    },
}

DEFAULT_FAILOVER_CONFIG: dict[str, Any] = {
    "explicit_model_failover": False,
    "retry_on_status": [408, 429, 500, 502, 503, 504],
    "retry_on_channel_error": [401, 402, 403, 404],
    "retry_on_network_error": True,
    "max_attempts": 4,
    "cooldown_sec": 60,
}

VALID_ROUTING_STRATEGIES = ("priority_failover", "round_robin")
DEFAULT_MCP_TOTAL_TIMEOUT_SEC = 360
_STDERR_LOG_LOCK = threading.Lock()
_IN_MCP_SERVER = False
_MCP_LOG_MAX_BYTES = 1024 * 1024
_SUBPROCESS_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _get_mcp_log_path() -> Path | None:
    raw = os.environ.get("LLM_WORKER_MCP_LOG_FILE")
    if raw is not None:
        s = raw.strip()
        if not s or s.lower() in ("0", "false", "none", "off"):
            return None
        return Path(s).expanduser()
    return USER_CONFIG_PATH.parent / "mcp.log"


def _get_mcp_total_timeout_sec() -> int:
    raw = os.environ.get("LLM_WORKER_MCP_TOTAL_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            val = int(float(raw))
            if val > 0:
                return max(30, min(1800, val))
        except ValueError:
            pass
    return DEFAULT_MCP_TOTAL_TIMEOUT_SEC


def _log_mcp(msg: str) -> None:
    if not _IN_MCP_SERVER and not os.environ.get("LLM_WORKER_DEBUG_LOG"):
        return
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[llm-worker {ts} pid={os.getpid()}] {msg}\n"
    with _STDERR_LOG_LOCK:
        try:
            sys.stderr.write(line)
            sys.stderr.flush()
        except Exception:
            pass
        log_path = _get_mcp_log_path()
        if log_path is not None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                if log_path.exists() and log_path.stat().st_size >= _MCP_LOG_MAX_BYTES:
                    os.replace(log_path, log_path.with_name(log_path.name + ".1"))
                with log_path.open("a", encoding="utf-8", errors="replace") as fh:
                    fh.write(line)
            except Exception:
                pass


class ProviderCallError(RuntimeError):
    """Structured error raised when invoking an upstream provider endpoint fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        kind: str = "unknown",
        provider_id: str = "",
        model_id: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind
        self.provider_id = provider_id
        self.model_id = model_id


def split_provider_model(spec: str | None) -> tuple[str | None, str]:
    """Parse optional `provider::model` syntax without clashing with `/` or `:` model IDs."""
    raw = (spec or "").strip()
    if not raw:
        return (None, "")
    if "::" in raw:
        prov, mod = raw.split("::", 1)
        return (prov.strip() or None, mod.strip())
    return (None, raw)

DEFAULT_AUDIT_CHECKLIST = [
    "边界条件与空值/越界/除零/空集合处理缺陷",
    "静默失败（裸 except/吞异常/错误未返回或缺少上下文）",
    "资源泄漏或非原子写入（文件句柄/子进程/临时文件未清理）",
    "Windows 环境与编码陷阱（GBK/UTF-8、路径含空格、CRLF、权限边界）",
    "接口契约或类型不一致（返回值/参数/字段名与调用方预期不符）",
    "并发竞争与状态污染（共享状态覆盖、锁缺失、不可重入）",
]

IGNORE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".worktrees", ".cache", ".pytest_cache", ".mypy_cache",
}


@dataclass(frozen=True)
class ModelParams:
    context_window: int | None = None
    max_tokens: int | None = None
    max_tokens_field: str = "max_tokens"
    temperature: float | None = None
    top_p: float | None = None
    supports_temperature: bool = True
    supports_json_mode: bool | None = None
    supports_tool_calling: bool | None = None
    supports_reasoning: bool = False
    reasoning_effort: str = ""
    owned_by: str = ""
    probe_source: str = ""
    probed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "context_window": self.context_window,
            "max_tokens": self.max_tokens,
            "max_tokens_field": self.max_tokens_field,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "supports_temperature": self.supports_temperature,
            "supports_json_mode": self.supports_json_mode,
            "supports_tool_calling": self.supports_tool_calling,
            "supports_reasoning": self.supports_reasoning,
            "reasoning_effort": self.reasoning_effort,
            "owned_by": self.owned_by,
            "probe_source": self.probe_source,
            "probed_at": self.probed_at,
        }


@dataclass(frozen=True)
class RouteCandidate:
    provider: str
    model: str
    enabled: bool = True
    timeout_sec: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
            "enabled": self.enabled,
        }
        if self.timeout_sec is not None:
            out["timeout_sec"] = self.timeout_sec
        return out


@dataclass(frozen=True)
class RoutingTier:
    key: str
    label: str
    aliases: tuple[str, ...] = ()
    allow_auto_delegate: bool = True
    strategy: str = ""
    candidates: tuple[RouteCandidate, ...] = ()

    def enabled_candidates(self) -> tuple[RouteCandidate, ...]:
        return tuple(c for c in self.candidates if c.enabled and c.provider and c.model)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "aliases": list(self.aliases),
            "allow_auto_delegate": self.allow_auto_delegate,
            "strategy": self.strategy,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class FailoverPolicy:
    explicit_model_failover: bool = False
    retry_on_status: tuple[int, ...] = (408, 429, 500, 502, 503, 504)
    retry_on_channel_error: tuple[int, ...] = (401, 402, 403, 404)
    retry_on_network_error: bool = True
    max_attempts: int = 4
    cooldown_sec: int = 60

    def to_dict(self) -> dict[str, Any]:
        return {
            "explicit_model_failover": self.explicit_model_failover,
            "retry_on_status": list(self.retry_on_status),
            "retry_on_channel_error": list(self.retry_on_channel_error),
            "retry_on_network_error": self.retry_on_network_error,
            "max_attempts": self.max_attempts,
            "cooldown_sec": self.cooldown_sec,
        }


@dataclass(frozen=True)
class RoutingConfig:
    enabled: bool = False
    default_tier: str = "low"
    strategy: str = "priority_failover"
    failover: FailoverPolicy = FailoverPolicy()
    tiers: tuple[RoutingTier, ...] = ()

    def find_tier(self, tier_name: str | None) -> RoutingTier | None:
        key = (tier_name or "").strip().lower()
        if not key:
            return None
        for t in self.tiers:
            if t.key.lower() == key:
                return t
            if any(a.lower() == key for a in t.aliases):
                return t
        return None

    def find_tiers_containing(
        self,
        provider_id: str | None,
        model_id: str,
    ) -> list[tuple[RoutingTier, int]]:
        clean_model = (model_id or "").strip()
        clean_pid = (provider_id or "").strip()
        if not clean_model:
            return []
        exact: list[tuple[RoutingTier, int]] = []
        by_model: list[tuple[RoutingTier, int]] = []
        for t in self.tiers:
            enabled = t.enabled_candidates()
            for idx, cand in enumerate(enabled):
                if cand.model != clean_model:
                    continue
                if clean_pid and cand.provider == clean_pid:
                    exact.append((t, idx))
                    break
                if not clean_pid:
                    by_model.append((t, idx))
                    break
        return exact if exact else by_model

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "default_tier": self.default_tier,
            "strategy": self.strategy,
            "failover": self.failover.to_dict(),
            "tiers": {t.key: t.to_dict() for t in self.tiers},
        }


@dataclass(frozen=True)
class WorkerConfig:
    base_url: str
    api_key: str
    default_model: str
    allowed_models: tuple[str, ...]
    timeout_sec: int
    max_concurrency: int
    max_file_bytes: int
    model_tiers: tuple[tuple[str, str, tuple[str, ...]], ...] = ()
    provider_id: str = "default"
    provider_name: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()
    model_params: tuple[tuple[str, ModelParams], ...] = ()
    max_mcp_response_chars: int = 4500
    routing: RoutingConfig | None = None
    providers_snapshot: tuple[tuple[str, dict[str, Any]], ...] = ()
    default_tier: str | None = None
    failover_override: bool | None = None
    explicit_provider: bool = False
    explicit_model: bool = False
    explicit_endpoint: bool = False

    def get_model_params(self, model_id: str) -> ModelParams | None:
        for mid, mp in self.model_params:
            if mid == model_id:
                return mp
        return None

    def get_provider_snapshot(self, provider_id: str) -> dict[str, Any] | None:
        for pid, pdata in self.providers_snapshot:
            if pid == provider_id:
                return pdata
        return None


def _load_json_file(path: Path, required: bool = False) -> dict[str, Any]:
    if not path.exists():
        if required:
            raise FileNotFoundError(f"配置文件不存在: {path}")
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"配置文件 JSON 解析失败 ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"配置文件顶层必须是 JSON 对象 ({path})")
    return data


def _validate_base_url(url: str) -> str:
    clean = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"非法的 base_url: {url!r}（仅支持 http:// 或 https://）")
    return clean


def _coerce_optional_int(val: Any, min_val: int = 1) -> int | None:
    if val is None or val == "":
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv if iv >= min_val else None


def _coerce_optional_float(val: Any, min_val: float = 0.0, max_val: float = 2.0) -> float | None:
    if val is None or val == "":
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if fv < min_val or fv > max_val:
        return None
    return round(fv, 4)


def _normalize_extra_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        ks = str(k).strip()
        if ks and v is not None:
            out[ks] = str(v).strip()
    return out


def normalize_model_params(raw: Any) -> ModelParams:
    if not isinstance(raw, dict):
        return ModelParams()
    field = str(raw.get("max_tokens_field") or "max_tokens").strip()
    if field not in ("max_tokens", "max_completion_tokens"):
        field = "max_tokens"
    sup_temp = raw.get("supports_temperature")
    sup_json = raw.get("supports_json_mode")
    sup_tools = raw.get("supports_tool_calling")
    sup_reason = raw.get("supports_reasoning")
    return ModelParams(
        context_window=_coerce_optional_int(raw.get("context_window"), 256),
        max_tokens=_coerce_optional_int(raw.get("max_tokens"), 16),
        max_tokens_field=field,
        temperature=_coerce_optional_float(raw.get("temperature"), 0.0, 2.0),
        top_p=_coerce_optional_float(raw.get("top_p"), 0.0, 1.0),
        supports_temperature=True if sup_temp is None else bool(sup_temp),
        supports_json_mode=None if sup_json is None else bool(sup_json),
        supports_tool_calling=None if sup_tools is None else bool(sup_tools),
        supports_reasoning=bool(sup_reason) if sup_reason is not None else False,
        reasoning_effort=str(raw.get("reasoning_effort") or "").strip(),
        owned_by=str(raw.get("owned_by") or "").strip(),
        probe_source=str(raw.get("probe_source") or "").strip(),
        probed_at=str(raw.get("probed_at") or "").strip(),
    )


def _normalize_models_map(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        mid = str(k).strip()
        if not mid:
            continue
        out[mid] = normalize_model_params(v).to_dict()
    return out


def _normalize_allowed_models(raw: Any, source_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{source_name} 中的 allowed_models 必须是字符串数组")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{source_name} 中的 allowed_models 元素必须是字符串，当前为 {type(item).__name__}")
        s = item.strip()
        if not s:
            raise ValueError(f"{source_name} 中的 allowed_models 包含空模型名")
        if s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def _normalize_model_tiers(raw: Any) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """Normalize `model_tiers` into (tier_key, tier_label, models).

    Accepts both compact form ``{"low": ["m1", "m2"]}`` and labeled form
    ``{"low": {"label": "低价 · 中等能力", "models": ["m1"]}}`` so the shipped
    template stays human-readable without pinning any vendor model name.
    """
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError("model_tiers 必须是对象（tier -> 模型数组 或 {label, models}）")
    out: list[tuple[str, str, tuple[str, ...]]] = []
    for key, val in raw.items():
        tier_key = str(key).strip()
        if not tier_key:
            continue
        if isinstance(val, dict):
            label = str(val.get("label") or tier_key).strip() or tier_key
            models_raw = val.get("models")
        else:
            label = tier_key
            models_raw = val
        if models_raw is None:
            models: tuple[str, ...] = ()
        elif isinstance(models_raw, list):
            models = tuple(str(m).strip() for m in models_raw if str(m).strip())
        else:
            raise ValueError(f"model_tiers[{tier_key}] 必须是模型名数组或 {{label, models}} 对象")
        out.append((tier_key, label, models))
    return tuple(out)


def _tiers_to_dict(tiers: tuple[tuple[str, str, tuple[str, ...]], ...]) -> dict[str, dict[str, Any]]:
    if not tiers:
        return {k: {"label": v["label"], "models": list(v["models"])} for k, v in DEFAULT_MODEL_TIERS.items()}
    return {k: {"label": lbl, "models": list(ms)} for k, lbl, ms in tiers}


def normalize_provider_config(pid: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single provider dict into canonical schema v2 shape."""
    if not isinstance(raw, dict):
        raw = {}
    allowed_raw = raw.get("allowed_models")
    allowed = list(_normalize_allowed_models(allowed_raw, f"provider[{pid}]")) if isinstance(allowed_raw, list) else []
    tiers_tuple = _normalize_model_tiers(raw.get("model_tiers")) if isinstance(raw.get("model_tiers"), dict) else ()
    timeout_val = _coerce_optional_int(raw.get("timeout_sec"), 1) or 120
    conc_val = _coerce_optional_int(raw.get("max_concurrency"), 1) or 3
    conc_val = max(1, min(8, conc_val))
    max_bytes_val = _coerce_optional_int(raw.get("max_file_bytes"), 4096) or 160000
    max_mcp_chars = _coerce_optional_int(raw.get("max_mcp_response_chars"), 1000) or 4500
    max_mcp_chars = max(1000, min(32000, max_mcp_chars))
    return {
        "name": str(raw.get("name") or pid).strip() or pid,
        "api_type": str(raw.get("api_type") or "openai_compat").strip() or "openai_compat",
        "base_url": str(raw.get("base_url") or "").strip(),
        "api_key": str(raw.get("api_key") or "").strip(),
        "api_key_file": str(raw.get("api_key_file") or "").strip(),
        "api_key_env": str(raw.get("api_key_env") or "LLM_WORKER_API_KEY").strip(),
        "default_model": str(raw.get("default_model") or "").strip(),
        "allowed_models": allowed,
        "model_tiers": _tiers_to_dict(tiers_tuple),
        "timeout_sec": timeout_val,
        "max_concurrency": conc_val,
        "max_file_bytes": max_bytes_val,
        "max_mcp_response_chars": max_mcp_chars,
        "extra_headers": _normalize_extra_headers(raw.get("extra_headers")),
        "models": _normalize_models_map(raw.get("models")),
    }


def _normalize_status_codes(raw: Any, default_codes: list[int]) -> list[int]:
    if not isinstance(raw, list):
        return list(default_codes)
    out: list[int] = []
    for item in raw:
        try:
            code = int(item)
        except (TypeError, ValueError):
            continue
        if 100 <= code <= 599 and code not in out:
            out.append(code)
    return out


def normalize_routing_config(raw: Any) -> dict[str, Any]:
    """Normalize upper-level cross-provider routing & failover configuration."""
    r = raw if isinstance(raw, dict) else {}
    enabled = bool(r.get("enabled", False))
    strategy = str(r.get("strategy") or "priority_failover").strip()
    if strategy not in VALID_ROUTING_STRATEGIES:
        strategy = "priority_failover"

    raw_fo = r.get("failover") if isinstance(r.get("failover"), dict) else {}
    max_attempts = _coerce_optional_int(raw_fo.get("max_attempts"))
    if max_attempts is None:
        max_attempts = int(DEFAULT_FAILOVER_CONFIG["max_attempts"])
    max_attempts = max(1, min(16, max_attempts))

    cooldown_sec = _coerce_optional_int(raw_fo.get("cooldown_sec"))
    if cooldown_sec is None:
        cooldown_sec = int(DEFAULT_FAILOVER_CONFIG["cooldown_sec"])
    cooldown_sec = max(0, min(3600, cooldown_sec))

    failover = {
        "explicit_model_failover": bool(
            raw_fo.get("explicit_model_failover", DEFAULT_FAILOVER_CONFIG["explicit_model_failover"])
        ),
        "retry_on_status": _normalize_status_codes(
            raw_fo.get("retry_on_status"),
            list(DEFAULT_FAILOVER_CONFIG["retry_on_status"]),
        ),
        "retry_on_channel_error": _normalize_status_codes(
            raw_fo.get("retry_on_channel_error"),
            list(DEFAULT_FAILOVER_CONFIG["retry_on_channel_error"]),
        ),
        "retry_on_network_error": bool(
            raw_fo.get("retry_on_network_error", DEFAULT_FAILOVER_CONFIG["retry_on_network_error"])
        ),
        "max_attempts": max_attempts,
        "cooldown_sec": cooldown_sec,
    }

    raw_tiers = r.get("tiers") if isinstance(r.get("tiers"), dict) else {}
    tiers_out: dict[str, dict[str, Any]] = {}

    ordered_keys: list[str] = list(DEFAULT_ROUTING_TIERS.keys())
    for k in raw_tiers.keys():
        sk = str(k).strip()
        if sk and sk not in ordered_keys:
            ordered_keys.append(sk)

    for tkey in ordered_keys:
        base_def = DEFAULT_ROUTING_TIERS.get(tkey)
        raw_t = raw_tiers.get(tkey)
        if not isinstance(raw_t, dict):
            if base_def is not None:
                tiers_out[tkey] = {
                    "label": str(base_def["label"]),
                    "aliases": list(base_def["aliases"]),
                    "allow_auto_delegate": bool(base_def["allow_auto_delegate"]),
                    "strategy": str(base_def.get("strategy") or ""),
                    "candidates": [],
                }
            continue

        default_label = str(base_def["label"]) if base_def else tkey
        default_aliases = list(base_def["aliases"]) if base_def else []
        default_auto = bool(base_def["allow_auto_delegate"]) if base_def else True

        raw_aliases = raw_t.get("aliases")
        aliases: list[str] = []
        if isinstance(raw_aliases, list):
            for a in raw_aliases:
                sa = str(a).strip()
                if sa and sa not in aliases:
                    aliases.append(sa)
        for a in default_aliases:
            if a not in aliases:
                aliases.append(a)

        t_strat = str(raw_t.get("strategy") or "").strip()
        if t_strat and t_strat not in VALID_ROUTING_STRATEGIES:
            t_strat = ""

        cands_out: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        raw_cands = raw_t.get("candidates")
        if isinstance(raw_cands, list):
            for item in raw_cands:
                if isinstance(item, str):
                    p_part, m_part = split_provider_model(item)
                    if not p_part or not m_part:
                        continue
                    c_dict: dict[str, Any] = {"provider": p_part, "model": m_part, "enabled": True}
                elif isinstance(item, dict):
                    p_part = str(item.get("provider") or "").strip()
                    m_part = str(item.get("model") or "").strip()
                    if not p_part or not m_part:
                        continue
                    c_dict = {
                        "provider": p_part,
                        "model": m_part,
                        "enabled": bool(item.get("enabled", True)),
                    }
                    t_ov = _coerce_optional_int(item.get("timeout_sec"))
                    if t_ov is not None and t_ov > 0:
                        c_dict["timeout_sec"] = max(5, min(600, t_ov))
                else:
                    continue
                pair = (c_dict["provider"], c_dict["model"])
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                cands_out.append(c_dict)

        tiers_out[tkey] = {
            "label": str(raw_t.get("label") or default_label).strip() or default_label,
            "aliases": aliases,
            "allow_auto_delegate": bool(raw_t.get("allow_auto_delegate", default_auto)),
            "strategy": t_strat,
            "candidates": cands_out,
        }

    default_tier = str(r.get("default_tier") or "low").strip()
    if default_tier not in tiers_out:
        default_tier = "low" if "low" in tiers_out else next(iter(tiers_out.keys()))

    return {
        "enabled": enabled,
        "default_tier": default_tier,
        "strategy": strategy,
        "failover": failover,
        "tiers": tiers_out,
    }


def _routing_dict_to_config(raw: Any) -> RoutingConfig:
    norm = normalize_routing_config(raw)
    fo = norm["failover"]
    policy = FailoverPolicy(
        explicit_model_failover=bool(fo["explicit_model_failover"]),
        retry_on_status=tuple(int(x) for x in fo["retry_on_status"]),
        retry_on_channel_error=tuple(int(x) for x in fo["retry_on_channel_error"]),
        retry_on_network_error=bool(fo["retry_on_network_error"]),
        max_attempts=int(fo["max_attempts"]),
        cooldown_sec=int(fo["cooldown_sec"]),
    )
    tiers_list: list[RoutingTier] = []
    for tkey, tval in norm["tiers"].items():
        cands = tuple(
            RouteCandidate(
                provider=c["provider"],
                model=c["model"],
                enabled=bool(c.get("enabled", True)),
                timeout_sec=c.get("timeout_sec"),
            )
            for c in tval.get("candidates") or []
        )
        tiers_list.append(
            RoutingTier(
                key=tkey,
                label=str(tval.get("label") or tkey),
                aliases=tuple(tval.get("aliases") or ()),
                allow_auto_delegate=bool(tval.get("allow_auto_delegate", True)),
                strategy=str(tval.get("strategy") or ""),
                candidates=cands,
            )
        )
    return RoutingConfig(
        enabled=bool(norm["enabled"]),
        default_tier=str(norm["default_tier"]),
        strategy=str(norm["strategy"]),
        failover=policy,
        tiers=tuple(tiers_list),
    )


def normalize_config_doc(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Convert v1 flat config, v2 multi-provider config, or v3 routing config into canonical v3 document."""
    if not isinstance(raw, dict) or not raw:
        return {
            "schema_version": 3,
            "active_provider": "default",
            "routing": normalize_routing_config(None),
            "providers": {"default": normalize_provider_config("default", {"name": "默认提供商"})},
        }
    if isinstance(raw.get("providers"), dict) and raw["providers"]:
        providers: dict[str, dict[str, Any]] = {}
        for k, v in raw["providers"].items():
            pid = str(k).strip()
            if not pid or not isinstance(v, dict):
                continue
            providers[pid] = normalize_provider_config(pid, v)
        if not providers:
            providers["default"] = normalize_provider_config("default", {"name": "默认提供商"})
        active = str(raw.get("active_provider") or "").strip()
        if active not in providers:
            active = next(iter(providers.keys()))
        return {
            "schema_version": 3,
            "active_provider": active,
            "routing": normalize_routing_config(raw.get("routing")),
            "providers": providers,
        }
    p_data = dict(raw)
    p_data.setdefault("name", "默认提供商")
    return {
        "schema_version": 3,
        "active_provider": "default",
        "routing": normalize_routing_config(raw.get("routing")),
        "providers": {"default": normalize_provider_config("default", p_data)},
    }


def _extract_provider_view(raw_cfg: dict[str, Any], provider_id: str | None) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw_cfg, dict) or not raw_cfg:
        return ("default", {})
    if isinstance(raw_cfg.get("providers"), dict):
        provs = raw_cfg["providers"]
        chosen = (provider_id or "").strip() or str(raw_cfg.get("active_provider") or "").strip()
        if chosen and isinstance(provs.get(chosen), dict):
            return (chosen, provs[chosen])
        if not provider_id and provs:
            first_k = next(iter(provs.keys()))
            if isinstance(provs[first_k], dict):
                return (str(first_k), provs[first_k])
        return (chosen or "default", {})
    if not provider_id or provider_id == "default":
        return ("default", raw_cfg)
    return (provider_id, {})


def _same_endpoint(url_a: str, url_b: str) -> bool:
    pa = urllib.parse.urlparse(url_a)
    pb = urllib.parse.urlparse(url_b)
    if pa.scheme.lower() != pb.scheme.lower():
        return False
    ha = (pa.hostname or "").lower()
    hb = (pb.hostname or "").lower()
    if ha in ("127.0.0.1", "localhost", "::1") and hb in ("127.0.0.1", "localhost", "::1"):
        return pa.port == pb.port and pa.path.rstrip("/") == pb.path.rstrip("/")
    return url_a.rstrip("/").lower() == url_b.rstrip("/").lower()


def _enforce_allowed_model(model_id: str, allowed_models: tuple[str, ...]) -> None:
    if allowed_models and model_id not in allowed_models:
        raise ValueError(
            f"模型 `{model_id}` 不在当前允许列表内；仅允许使用: {', '.join(allowed_models)}"
        )


def _resolve_whitelist(
    resolved_url: str,
    user_prov: dict[str, Any],
    skill_prov: dict[str, Any],
) -> tuple[str, ...]:
    """Pick the model whitelist that applies to `resolved_url`.

    A whitelist is bound to the endpoint declared next to it in the same config file:
    point the bridge at a different gateway and it stops applying, so unrelated provider
    model names are never rejected by accident. A whitelist declared without a
    `base_url` is treated as an explicit opt-in for whatever endpoint is in use.
    User config wins over the shipped template.
    """
    for source_name, cfg in (
        (str(USER_CONFIG_PATH), user_prov),
        (str(DEFAULT_CONFIG_PATH), skill_prov),
    ):
        if not cfg:
            continue
        raw = cfg.get("allowed_models")
        if raw is None:
            continue
        models = _normalize_allowed_models(raw, source_name)
        if not models:
            continue
        declared = str(cfg.get("base_url") or "").strip()
        if not declared or _same_endpoint(resolved_url, _validate_base_url(declared)):
            return models
    return ()


def resolve_provider_api_key(
    *,
    api_key: str | None = None,
    key_file: str | None = None,
    api_key_env: str | None = None,
    fallback_key: str = "",
    fallback_key_file: str = "",
    required: bool = True,
    use_global_env: bool = True,
) -> str:
    """Resolve API key using standard precedence: explicit > env > inline > key_file."""
    env_key_name = (api_key_env or "LLM_WORKER_API_KEY").strip()
    global_env_key = os.environ.get("LLM_WORKER_API_KEY", "").strip() if use_global_env else ""
    specific_env_key = ""
    if env_key_name:
        if env_key_name != "LLM_WORKER_API_KEY" or use_global_env:
            specific_env_key = os.environ.get(env_key_name, "").strip()
    resolved_key = (
        (api_key or "").strip()
        or specific_env_key
        or global_env_key
        or (fallback_key or "").strip()
    )
    if not resolved_key:
        global_kf = os.environ.get("LLM_WORKER_KEY_FILE", "").strip() if use_global_env else ""
        kf_raw = (
            (key_file or "").strip()
            or global_kf
            or (fallback_key_file or "").strip()
        )
        if kf_raw:
            kf = Path(kf_raw).expanduser()
            if not kf.is_file():
                raise FileNotFoundError(
                    f"找不到 API key 文件: {kf}；请检查网关密钥或设置环境变量 LLM_WORKER_API_KEY"
                )
            resolved_key = kf.read_text(encoding="utf-8", errors="replace").strip()
    if not resolved_key and required:
        raise ValueError("未能获取 API key：请传入 --api-key、设置 LLM_WORKER_API_KEY 或配置 api_key_file")
    return resolved_key


def _extract_all_providers(raw_cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_cfg, dict) or not raw_cfg:
        return {}
    if isinstance(raw_cfg.get("providers"), dict):
        return {
            str(k).strip(): v
            for k, v in raw_cfg["providers"].items()
            if str(k).strip() and isinstance(v, dict)
        }
    return {"default": dict(raw_cfg)}


def _merge_provider_dict(skill_prov: dict[str, Any], user_prov: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {**skill_prov, **user_prov}
    merged_models: dict[str, Any] = {}
    if isinstance(skill_prov.get("models"), dict):
        merged_models.update(skill_prov["models"])
    if isinstance(user_prov.get("models"), dict):
        merged_models.update(user_prov["models"])
    merged["models"] = merged_models
    merged["extra_headers"] = {
        **_normalize_extra_headers(skill_prov.get("extra_headers")),
        **_normalize_extra_headers(user_prov.get("extra_headers")),
    }
    return merged


def _build_providers_snapshot(
    skill_cfg: dict[str, Any],
    user_cfg: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    s_all = _extract_all_providers(skill_cfg)
    u_all = _extract_all_providers(user_cfg)
    all_pids: list[str] = list(u_all.keys())
    for k in s_all.keys():
        if k not in all_pids:
            all_pids.append(k)
    snapshot: dict[str, dict[str, Any]] = {}
    for pid in all_pids:
        s_prov = s_all.get(pid) or {}
        u_prov = u_all.get(pid) or {}
        merged = _merge_provider_dict(s_prov, u_prov)
        merged["_skill_prov"] = s_prov
        merged["_user_prov"] = u_prov
        snapshot[pid] = merged
    return snapshot


def _resolve_routing_from_docs(skill_cfg: dict[str, Any], user_cfg: dict[str, Any]) -> RoutingConfig:
    if isinstance(user_cfg, dict) and isinstance(user_cfg.get("routing"), dict):
        return _routing_dict_to_config(user_cfg["routing"])
    if isinstance(skill_cfg, dict) and isinstance(skill_cfg.get("routing"), dict):
        return _routing_dict_to_config(skill_cfg["routing"])
    return _routing_dict_to_config(None)


def _instantiate_provider_config(
    pid: str,
    merged: dict[str, Any],
    *,
    model_override: str | None = None,
    base_url_override: str | None = None,
    api_key_override: str | None = None,
    key_file_override: str | None = None,
    timeout_override: int | None = None,
    require_model: bool = True,
    use_global_env: bool = True,
    routing: RoutingConfig | None = None,
    providers_snapshot_tuple: tuple[tuple[str, dict[str, Any]], ...] = (),
    default_tier: str | None = None,
    failover_override: bool | None = None,
    explicit_provider: bool = False,
    explicit_model: bool = False,
    explicit_endpoint: bool = False,
) -> WorkerConfig:
    user_prov = merged.get("_user_prov") if isinstance(merged.get("_user_prov"), dict) else merged
    skill_prov = merged.get("_skill_prov") if isinstance(merged.get("_skill_prov"), dict) else {}

    env_url = os.environ.get("LLM_WORKER_BASE_URL", "").strip() if use_global_env else ""
    raw_url = (base_url_override or "").strip() or env_url or str(merged.get("base_url") or "").strip()
    if not raw_url:
        raise ValueError(
            f"提供商 `{pid}` 未配置 base_url：请设置环境变量 LLM_WORKER_BASE_URL、传入 --base-url，"
            "或运行 `llm_worker.py ui` 在可视化界面中配置"
        )
    resolved_url = _validate_base_url(raw_url)
    allowed_models = _resolve_whitelist(resolved_url, user_prov, skill_prov)

    env_model = os.environ.get("LLM_WORKER_MODEL", "").strip() if use_global_env else ""
    resolved_model = (
        (model_override or "").strip()
        or env_model
        or str(merged.get("default_model") or "").strip()
    )
    if not resolved_model and require_model:
        raise ValueError(
            "未配置模型：请在调用时传 --model、--tier、设置环境变量 LLM_WORKER_MODEL，"
            "或在配置文件中填写 default_model"
        )
    if resolved_model:
        _enforce_allowed_model(resolved_model, allowed_models)

    env_timeout = os.environ.get("LLM_WORKER_TIMEOUT_SEC") if use_global_env else None
    resolved_timeout = int(
        timeout_override
        if timeout_override is not None
        else (env_timeout or merged.get("timeout_sec") or 120)
    )
    if resolved_timeout <= 0:
        raise ValueError(f"timeout_sec 必须大于 0，当前为 {resolved_timeout}")

    max_conc = max(1, min(8, int(merged.get("max_concurrency") or 3)))
    max_bytes = max(4096, int(merged.get("max_file_bytes") or 160000))
    raw_mcp_chars = os.environ.get("LLM_WORKER_MAX_MCP_CHARS") or merged.get("max_mcp_response_chars") or 4500
    max_mcp_chars = max(1000, min(32000, int(raw_mcp_chars)))

    resolved_key = resolve_provider_api_key(
        api_key=api_key_override,
        key_file=key_file_override,
        api_key_env=str(merged.get("api_key_env") or "LLM_WORKER_API_KEY"),
        fallback_key=str(merged.get("api_key") or ""),
        fallback_key_file=str(merged.get("api_key_file") or ""),
        required=True,
        use_global_env=use_global_env,
    )

    merged_models = merged.get("models") if isinstance(merged.get("models"), dict) else {}
    model_params_tuple = tuple(
        (str(mid).strip(), normalize_model_params(mval))
        for mid, mval in merged_models.items()
        if str(mid).strip()
    )
    merged_headers = _normalize_extra_headers(merged.get("extra_headers"))

    return WorkerConfig(
        base_url=resolved_url,
        api_key=resolved_key,
        default_model=resolved_model,
        allowed_models=allowed_models,
        timeout_sec=resolved_timeout,
        max_concurrency=max_conc,
        max_file_bytes=max_bytes,
        model_tiers=_normalize_model_tiers(merged.get("model_tiers")),
        provider_id=pid,
        provider_name=str(merged.get("name") or pid),
        extra_headers=tuple(merged_headers.items()),
        model_params=model_params_tuple,
        max_mcp_response_chars=max_mcp_chars,
        routing=routing,
        providers_snapshot=providers_snapshot_tuple,
        default_tier=default_tier,
        failover_override=failover_override,
        explicit_provider=explicit_provider,
        explicit_model=explicit_model,
        explicit_endpoint=explicit_endpoint,
    )


def resolve_config(
    *,
    provider: str | None = None,
    model: str | None = None,
    tier: str | None = None,
    allow_failover: bool | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    key_file: str | None = None,
    timeout_sec: int | None = None,
    require_model: bool = True,
) -> WorkerConfig:
    """Resolve config with precedence: explicit args > env > user config > skill default config."""
    skill_cfg = _load_json_file(DEFAULT_CONFIG_PATH, required=False)
    user_cfg = _load_json_file(USER_CONFIG_PATH, required=False)

    routing_cfg = _resolve_routing_from_docs(skill_cfg, user_cfg)
    providers_snapshot = _build_providers_snapshot(skill_cfg, user_cfg)
    snapshot_tuple = tuple(providers_snapshot.items())

    raw_model_in = (model or "").strip() or os.environ.get("LLM_WORKER_MODEL", "").strip()
    spec_pid, clean_model_in = split_provider_model(raw_model_in)
    explicit_model_flag = bool(clean_model_in)

    requested_provider = (
        (provider or "").strip()
        or spec_pid
        or os.environ.get("LLM_WORKER_PROVIDER", "").strip()
        or None
    )
    explicit_provider_flag = bool(requested_provider)
    explicit_endpoint_flag = bool(
        (base_url or "").strip()
        or os.environ.get("LLM_WORKER_BASE_URL", "").strip()
        or (api_key or "").strip()
        or (key_file or "").strip()
    )

    requested_tier = (tier or "").strip() or os.environ.get("LLM_WORKER_TIER", "").strip() or None

    use_tier_routing = False
    resolved_tier_name: str | None = None
    if requested_tier:
        resolved_tier_name = requested_tier
        if routing_cfg.find_tier(requested_tier) is not None and not explicit_endpoint_flag:
            use_tier_routing = True
    elif (
        routing_cfg.enabled
        and not explicit_provider_flag
        and not explicit_model_flag
        and not explicit_endpoint_flag
    ):
        resolved_tier_name = routing_cfg.default_tier
        use_tier_routing = True

    if use_tier_routing and resolved_tier_name:
        tier_obj = routing_cfg.find_tier(resolved_tier_name)
        if tier_obj is not None:
            enabled_cands = tier_obj.enabled_candidates()
            if enabled_cands:
                last_err: Exception | None = None
                for cand in enabled_cands:
                    p_data = providers_snapshot.get(cand.provider)
                    if not p_data:
                        last_err = ValueError(f"档位 `{tier_obj.key}` 引用了不存在的提供商 `{cand.provider}`")
                        continue
                    try:
                        return _instantiate_provider_config(
                            cand.provider,
                            p_data,
                            model_override=cand.model,
                            timeout_override=timeout_sec if timeout_sec is not None else cand.timeout_sec,
                            require_model=require_model,
                            use_global_env=False,
                            routing=routing_cfg,
                            providers_snapshot_tuple=snapshot_tuple,
                            default_tier=tier_obj.key,
                            failover_override=allow_failover,
                            explicit_provider=False,
                            explicit_model=False,
                            explicit_endpoint=False,
                        )
                    except Exception as exc:
                        last_err = exc
                        continue
                if require_model and last_err is not None:
                    raise last_err

    if requested_provider:
        u_pid, user_prov = _extract_provider_view(user_cfg, requested_provider)
        s_pid, skill_prov = _extract_provider_view(skill_cfg, requested_provider)
        if not user_prov and not skill_prov:
            known = set(providers_snapshot.keys())
            raise ValueError(
                f"未找到名为 `{requested_provider}` 的提供商配置；可用提供商: {', '.join(sorted(known)) or '(无)'}"
            )
        active_pid = requested_provider
    else:
        u_pid, user_prov = _extract_provider_view(user_cfg, None)
        s_pid, skill_prov = _extract_provider_view(skill_cfg, u_pid if user_prov else None)
        active_pid = u_pid if user_prov else s_pid

        if explicit_model_flag and not explicit_endpoint_flag and providers_snapshot:
            cur_merged = providers_snapshot.get(active_pid) or _merge_provider_dict(skill_prov, user_prov)
            cur_known = set((cur_merged.get("models") or {}).keys())
            if cur_merged.get("default_model"):
                cur_known.add(str(cur_merged["default_model"]).strip())
            cur_known.update(str(x).strip() for x in (cur_merged.get("allowed_models") or []))
            if clean_model_in not in cur_known:
                matches: list[str] = []
                for pid_k, p_dict in providers_snapshot.items():
                    p_known = set((p_dict.get("models") or {}).keys())
                    if p_dict.get("default_model"):
                        p_known.add(str(p_dict["default_model"]).strip())
                    p_known.update(str(x).strip() for x in (p_dict.get("allowed_models") or []))
                    if clean_model_in in p_known:
                        matches.append(pid_k)
                if len(matches) == 1:
                    active_pid = matches[0]
                    user_prov = (providers_snapshot[active_pid].get("_user_prov") or {})
                    skill_prov = (providers_snapshot[active_pid].get("_skill_prov") or {})

    merged = providers_snapshot.get(active_pid) or _merge_provider_dict(skill_prov, user_prov)
    if "_user_prov" not in merged:
        merged = dict(merged)
        merged["_user_prov"] = user_prov
        merged["_skill_prov"] = skill_prov

    return _instantiate_provider_config(
        active_pid,
        merged,
        model_override=clean_model_in or None,
        base_url_override=base_url,
        api_key_override=api_key,
        key_file_override=key_file,
        timeout_override=timeout_sec,
        require_model=require_model,
        use_global_env=True,
        routing=routing_cfg,
        providers_snapshot_tuple=snapshot_tuple,
        default_tier=resolved_tier_name,
        failover_override=allow_failover,
        explicit_provider=explicit_provider_flag,
        explicit_model=explicit_model_flag,
        explicit_endpoint=explicit_endpoint_flag,
    )


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _urlopen_for(url: str, req: urllib.request.Request, timeout: float | int):
    # Bypass system HTTP proxies for loopback gateways so 127.0.0.1 calls never get hijacked.
    if _is_loopback_url(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _set_response_socket_timeout(resp: Any, timeout_sec: float) -> None:
    """Best-effort tighten the underlying socket timeout on an open urllib/http.client response."""
    rem = max(0.05, float(timeout_sec))
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    for obj in (resp, fp, raw, getattr(raw, "_sock", None)):
        if obj is None:
            continue
        for target in (obj, getattr(obj, "_sock", None)):
            if target is not None and hasattr(target, "settimeout"):
                try:
                    target.settimeout(rem)
                except Exception:
                    pass


def _force_close_response(resp: Any) -> None:
    """Best-effort close response and raw socket to unblock a stalled read."""
    if resp is None:
        return
    try:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        raw_sock = getattr(raw, "_sock", None)
        if raw_sock is not None:
            raw_sock.close()
    except Exception:
        pass
    try:
        resp.close()
    except Exception:
        pass


def _http_request_json(
    base_url: str,
    api_key: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout_sec: float | int = 120,
    extra_headers: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
) -> Any:
    clean_base = _validate_base_url(base_url)
    url = clean_base + path
    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if extra_headers:
        items = extra_headers.items() if isinstance(extra_headers, dict) else extra_headers
        for hk, hv in items:
            if hk and hv is not None:
                headers[str(hk)] = str(hv)
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    eff_timeout = max(0.5, float(timeout_sec))
    deadline = time.monotonic() + eff_timeout
    done = threading.Event()
    timed_out = threading.Event()
    box: dict[str, Any] = {"raw": None, "exc": None, "http_err": None, "resp": None}

    def _worker() -> None:
        try:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("wall deadline reached before connect")
            with _urlopen_for(url, req, rem) as resp:
                box["resp"] = resp
                if timed_out.is_set():
                    return
                chunks: list[bytes] = []
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0 or timed_out.is_set():
                        raise TimeoutError("wall deadline exceeded while reading response")
                    _set_response_socket_timeout(resp, rem)
                    chunk = resp.read(16384)
                    if not chunk:
                        break
                    chunks.append(chunk)
                box["raw"] = b"".join(chunks).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                _set_response_socket_timeout(exc, min(3.0, max(0.2, deadline - time.monotonic())))
                err_body = exc.read(4096).decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            box["http_err"] = (exc, err_body)
        except BaseException as exc:
            box["exc"] = exc
        finally:
            box["resp"] = None
            done.set()

    worker_thread = threading.Thread(target=_worker, name="llm-worker-http", daemon=True)
    worker_thread.start()
    wait_sec = max(0.05, deadline - time.monotonic())
    if not done.wait(timeout=wait_sec):
        timed_out.set()
        _force_close_response(box.get("resp"))
        raise ProviderCallError(
            f"请求 {url} 超时（>{eff_timeout:g}s，墙钟硬中断）",
            status_code=None,
            kind="timeout",
        )

    if box["http_err"] is not None:
        exc, err_body = box["http_err"]
        hint = ""
        if exc.code == 401:
            hint = "（请核对 API key / api_key_file 配置）"
        elif exc.code == 429:
            hint = "（触发上游限流，请降低并发或换模型）"
        raise ProviderCallError(
            f"HTTP {exc.code} 请求 {path} 失败{hint}: {err_body}",
            status_code=exc.code,
            kind="http",
        ) from exc

    exc = box["exc"]
    if exc is not None:
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
                raise ProviderCallError(
                    f"请求 {url} 超时（>{eff_timeout:g}s）",
                    status_code=None,
                    kind="timeout",
                ) from exc
            extra = ""
            if _is_loopback_url(url):
                extra = "；请确认本地网关已启动且 base_url 可达"
            raise ProviderCallError(
                f"无法连接到 {url}: {reason}{extra}",
                status_code=None,
                kind="network",
            ) from exc
        if isinstance(exc, (TimeoutError, socket.timeout)):
            raise ProviderCallError(
                f"请求 {url} 超时（>{eff_timeout:g}s）",
                status_code=None,
                kind="timeout",
            ) from exc
        if isinstance(exc, (http.client.HTTPException, ConnectionError, OSError)):
            if timed_out.is_set():
                raise ProviderCallError(
                    f"请求 {url} 超时（>{eff_timeout:g}s，墙钟硬中断）",
                    status_code=None,
                    kind="timeout",
                ) from exc
            raise ProviderCallError(
                f"请求 {url} 连接中断: {exc}",
                status_code=None,
                kind="network",
            ) from exc
        raise exc

    raw = box["raw"] if box["raw"] is not None else ""
    try:
        return json.loads(raw)
    except Exception as exc:
        raise ProviderCallError(
            f"接口 {path} 返回了非 JSON 内容: {raw[:240]}",
            status_code=None,
            kind="invalid_response",
        ) from exc


def http_json(
    cfg: WorkerConfig,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout_sec_override: float | int | None = None,
) -> dict[str, Any]:
    eff_timeout = cfg.timeout_sec if timeout_sec_override is None else timeout_sec_override
    parsed = _http_request_json(
        cfg.base_url,
        cfg.api_key,
        path,
        method=method,
        payload=payload,
        timeout_sec=eff_timeout,
        extra_headers=cfg.extra_headers,
    )
    if not isinstance(parsed, dict):
        raise RuntimeError(f"接口 {path} 返回顶层非 JSON 对象")
    return parsed


def _build_chat_payload(
    model_id: str,
    messages: list[dict[str, Any]],
    *,
    params: ModelParams | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    response_format: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model_id,
        "messages": messages,
    }
    supports_temp = True if params is None else params.supports_temperature
    if supports_temp:
        eff_temp = temperature if temperature is not None else (
            params.temperature if (params and params.temperature is not None) else 0.2
        )
        body["temperature"] = eff_temp
    if params and params.top_p is not None:
        body["top_p"] = params.top_p

    if max_tokens is not None and params and params.max_tokens is not None:
        eff_max = min(max_tokens, params.max_tokens)
    elif max_tokens is not None:
        eff_max = max_tokens
    elif params and params.max_tokens is not None:
        eff_max = params.max_tokens
    else:
        eff_max = 4096

    tokens_field = (
        params.max_tokens_field
        if (params and params.max_tokens_field in ("max_tokens", "max_completion_tokens"))
        else "max_tokens"
    )
    body[tokens_field] = eff_max

    if params and params.reasoning_effort:
        body["reasoning_effort"] = params.reasoning_effort
    if response_format is not None:
        body["response_format"] = response_format
    if tools:
        body["tools"] = tools
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
    return body


# Process-local in-memory routing cooldown & round-robin cursors (never written to disk).
_ROUTING_LOCK = threading.Lock()
_HEALTH_COOLDOWN: dict[tuple[str, str], tuple[float, float, str]] = {}
_RR_CURSORS: dict[str, int] = {}


def reset_routing_state() -> None:
    """Clear process-local circuit-breaker cooldowns and round-robin cursors."""
    with _ROUTING_LOCK:
        _HEALTH_COOLDOWN.clear()
        _RR_CURSORS.clear()


def get_routing_health_snapshot() -> dict[str, dict[str, Any]]:
    """Return currently cooling (provider::model) entries in this process."""
    now = time.monotonic()
    snap: dict[str, dict[str, Any]] = {}
    with _ROUTING_LOCK:
        expired: list[tuple[str, str]] = []
        for key, (until_ts, _marked_ts, reason) in _HEALTH_COOLDOWN.items():
            rem = until_ts - now
            if rem <= 0:
                expired.append(key)
            else:
                snap[f"{key[0]}::{key[1]}"] = {
                    "provider": key[0],
                    "model": key[1],
                    "cooldown_remaining_sec": round(rem, 1),
                    "reason": reason,
                }
        for key in expired:
            _HEALTH_COOLDOWN.pop(key, None)
    return snap


def _get_cooldown_info(provider_id: str, model_id: str, now: float) -> tuple[bool, float, float, str]:
    key = (provider_id, model_id)
    with _ROUTING_LOCK:
        rec = _HEALTH_COOLDOWN.get(key)
        if not rec:
            return (False, 0.0, 0.0, "")
        until_ts, marked_ts, reason = rec
        if until_ts <= now:
            _HEALTH_COOLDOWN.pop(key, None)
            return (False, 0.0, 0.0, "")
        return (True, until_ts - now, marked_ts, reason)


def _mark_cooldown(provider_id: str, model_id: str, cooldown_sec: int, reason: str) -> None:
    if cooldown_sec <= 0:
        return
    now = time.monotonic()
    with _ROUTING_LOCK:
        _HEALTH_COOLDOWN[(provider_id, model_id)] = (now + cooldown_sec, now, reason[:240])


def _clear_cooldown(provider_id: str, model_id: str) -> None:
    with _ROUTING_LOCK:
        _HEALTH_COOLDOWN.pop((provider_id, model_id), None)


def _should_failover(exc: Exception, policy: FailoverPolicy) -> tuple[bool, int]:
    """Return (should_retry_next_candidate, cooldown_multiplier)."""
    if isinstance(exc, ProviderCallError):
        if exc.kind == "http":
            if exc.status_code in policy.retry_on_status:
                return (True, 1)
            if exc.status_code in policy.retry_on_channel_error:
                return (True, 2)
            return (False, 0)
        if exc.kind in ("network", "timeout", "invalid_response"):
            return (bool(policy.retry_on_network_error), 1)
        if exc.kind == "config":
            return (bool(policy.retry_on_channel_error), 2)
    return (False, 0)


def _resolve_candidate_worker_config(
    cfg: WorkerConfig,
    cand: RouteCandidate,
) -> WorkerConfig:
    if cand.provider == cfg.provider_id and (cand.timeout_sec is None or cand.timeout_sec == cfg.timeout_sec):
        return cfg
    if cand.provider == cfg.provider_id and cand.timeout_sec is not None:
        return WorkerConfig(
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            default_model=cand.model,
            allowed_models=cfg.allowed_models,
            timeout_sec=cand.timeout_sec,
            max_concurrency=cfg.max_concurrency,
            max_file_bytes=cfg.max_file_bytes,
            model_tiers=cfg.model_tiers,
            provider_id=cfg.provider_id,
            provider_name=cfg.provider_name,
            extra_headers=cfg.extra_headers,
            model_params=cfg.model_params,
            max_mcp_response_chars=cfg.max_mcp_response_chars,
            routing=cfg.routing,
            providers_snapshot=cfg.providers_snapshot,
            default_tier=cfg.default_tier,
            failover_override=cfg.failover_override,
            explicit_provider=cfg.explicit_provider,
            explicit_model=cfg.explicit_model,
            explicit_endpoint=cfg.explicit_endpoint,
        )
    pdata = cfg.get_provider_snapshot(cand.provider)
    if not pdata:
        raise ProviderCallError(
            f"路由候选引用了未配置的提供商 `{cand.provider}`",
            kind="config",
            provider_id=cand.provider,
            model_id=cand.model,
        )
    try:
        return _instantiate_provider_config(
            cand.provider,
            pdata,
            model_override=cand.model,
            timeout_override=cand.timeout_sec,
            require_model=True,
            use_global_env=False,
            routing=cfg.routing,
            providers_snapshot_tuple=cfg.providers_snapshot,
        )
    except Exception as exc:
        raise ProviderCallError(
            f"提供商 `{cand.provider}` 模型 `{cand.model}` 配置不可用: {exc}",
            kind="config",
            provider_id=cand.provider,
            model_id=cand.model,
        ) from exc


def _order_candidates_for_tier(
    tier_obj: RoutingTier,
    strategy: str,
    max_attempts: int,
) -> tuple[list[RouteCandidate], list[dict[str, Any]]]:
    """Order enabled candidates by strategy & process-local cooldown (with half-open probe)."""
    enabled = list(tier_obj.enabled_candidates())
    if not enabled:
        return ([], [])
    now = time.monotonic()
    healthy: list[RouteCandidate] = []
    cooling: list[tuple[float, float, str, RouteCandidate]] = []
    for c in enabled:
        in_cd, rem, marked_ts, reason = _get_cooldown_info(c.provider, c.model, now)
        if in_cd:
            cooling.append((marked_ts, rem, reason, c))
        else:
            healthy.append(c)

    if strategy == "round_robin" and len(healthy) > 1:
        with _ROUTING_LOCK:
            cur = _RR_CURSORS.get(tier_obj.key, 0) % len(healthy)
            _RR_CURSORS[tier_obj.key] = (cur + 1) % len(healthy)
        healthy = healthy[cur:] + healthy[:cur]

    cooling.sort(key=lambda item: item[0])
    skipped_notes: list[dict[str, Any]] = []
    if healthy:
        for _marked, rem, reason, c in cooling:
            skipped_notes.append({
                "provider": c.provider,
                "model": c.model,
                "ok": False,
                "skipped_cooldown": True,
                "cooldown_remaining_sec": round(rem, 1),
                "error": reason,
            })
        ordered = healthy + [c for _, _, _, c in cooling]
    else:
        ordered = [c for _, _, _, c in cooling]

    return (ordered[:max(1, max_attempts)], skipped_notes)


def _plan_route_candidates(
    cfg: WorkerConfig,
    *,
    model: str | None = None,
    tier: str | None = None,
    allow_failover: bool | None = None,
) -> tuple[list[RouteCandidate], str | None, FailoverPolicy, list[dict[str, Any]]]:
    """Resolve ordered candidate queue, active tier key, failover policy, and skipped cooldown notes."""
    routing = cfg.routing
    policy = routing.failover if routing else FailoverPolicy()
    eff_failover = allow_failover if allow_failover is not None else cfg.failover_override

    raw_tier = (tier or "").strip() or (cfg.default_tier if not (model or "").strip() else None)
    raw_model = (model or "").strip()

    # Case 1: Explicit model passed (or resolved via --model / LLM_WORKER_MODEL)
    if raw_model or (cfg.explicit_model and not raw_tier):
        spec_pid, clean_model = split_provider_model(raw_model or cfg.default_model)
        target_pid = spec_pid or cfg.provider_id
        primary = RouteCandidate(provider=target_pid, model=clean_model, enabled=True)

        explicit_fo = (
            bool(eff_failover)
            if eff_failover is not None
            else bool(routing.failover.explicit_model_failover if (routing and routing.enabled) else False)
        )
        if not explicit_fo or routing is None:
            return ([primary], None, policy, [])

        matches = routing.find_tiers_containing(spec_pid or target_pid, clean_model)
        if not matches and not spec_pid:
            matches = routing.find_tiers_containing(None, clean_model)
        if not matches:
            return ([primary], None, policy, [])

        tier_obj, idx = matches[0]
        enabled = list(tier_obj.enabled_candidates())
        matched_primary = enabled[idx]
        rest = [c for i, c in enumerate(enabled) if i != idx]
        now = time.monotonic()
        healthy_rest: list[RouteCandidate] = []
        cooling_rest: list[tuple[float, RouteCandidate]] = []
        for c in rest:
            in_cd, _rem, marked_ts, _reason = _get_cooldown_info(c.provider, c.model, now)
            if in_cd:
                cooling_rest.append((marked_ts, c))
            else:
                healthy_rest.append(c)
        cooling_rest.sort(key=lambda item: item[0])

        in_cd, rem, _marked, reason = _get_cooldown_info(matched_primary.provider, matched_primary.model, now)
        skipped: list[dict[str, Any]] = []
        if in_cd and healthy_rest:
            skipped.append({
                "provider": matched_primary.provider,
                "model": matched_primary.model,
                "ok": False,
                "skipped_cooldown": True,
                "cooldown_remaining_sec": round(rem, 1),
                "error": reason,
            })
            ordered = healthy_rest + [matched_primary] + [c for _, c in cooling_rest]
        else:
            ordered = [matched_primary] + healthy_rest + [c for _, c in cooling_rest]
        return (ordered[:max(1, policy.max_attempts)], tier_obj.key, policy, skipped)

    # Case 2: Tier routing (explicit `tier` or enabled `routing.default_tier`)
    target_tier_name = raw_tier
    if not target_tier_name and routing and routing.enabled and not cfg.explicit_provider and not cfg.explicit_endpoint:
        target_tier_name = routing.default_tier

    if target_tier_name:
        if routing is not None:
            tier_obj = routing.find_tier(target_tier_name)
            if tier_obj is not None:
                eff_strategy = tier_obj.strategy or routing.strategy
                max_att = 1 if eff_failover is False else policy.max_attempts
                ordered, skipped = _order_candidates_for_tier(tier_obj, eff_strategy, max_att)
                if ordered:
                    return (ordered, tier_obj.key, policy, skipped)
        low_key = target_tier_name.lower()
        for tkey, _label, tmodels in cfg.model_tiers:
            if (
                tkey.lower() == low_key
                or (low_key == "low" and "low" in tkey.lower())
                or (low_key == "mid" and "mid" in tkey.lower())
                or (low_key == "high" and "high" in tkey.lower())
            ):
                if tmodels:
                    return ([RouteCandidate(provider=cfg.provider_id, model=tmodels[0])], tkey, policy, [])
        raise ValueError(f"档位 `{target_tier_name}` 未配置可用候选模型，请在配置或 Web UI 中为该档位添加模型")

    # Case 3: Legacy direct v1/v2 default_model
    return ([RouteCandidate(provider=cfg.provider_id, model=cfg.default_model)], None, policy, [])


def _chat_completion_single(
    cfg: WorkerConfig,
    use_model: str,
    messages: list[dict[str, Any]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    timeout_override: float | int | None = None,
) -> dict[str, Any]:
    _enforce_allowed_model(use_model, cfg.allowed_models)
    mp = cfg.get_model_params(use_model)
    body = _build_chat_payload(
        use_model,
        messages,
        params=mp,
        temperature=temperature,
        max_tokens=max_tokens,
        tools=tools,
        tool_choice=tool_choice,
    )
    resp = http_json(
        cfg,
        "/chat/completions",
        method="POST",
        payload=body,
        timeout_sec_override=timeout_override,
    )
    choices = resp.get("choices") or []
    if not choices or not isinstance(choices, list):
        raise ProviderCallError(
            f"模型响应缺少 choices: {json.dumps(resp, ensure_ascii=False)[:300]}",
            status_code=None,
            kind="invalid_response",
            provider_id=cfg.provider_id,
            model_id=use_model,
        )
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "\n".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    content_str = (content or "").strip()
    raw_tcs = msg.get("tool_calls")
    tool_calls = raw_tcs if isinstance(raw_tcs, list) else []
    out: dict[str, Any] = {
        "provider_id": cfg.provider_id,
        "requested_model": use_model,
        "served_model": resp.get("model") or use_model,
        "content": content_str,
        "reasoning_content": (msg.get("reasoning_content") or "").strip(),
        "finish_reason": choices[0].get("finish_reason"),
        "usage": resp.get("usage") or {},
    }
    if tool_calls:
        out["tool_calls"] = tool_calls
    return out


def chat_completion(
    cfg: WorkerConfig,
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    tier: str | None = None,
    allow_failover: bool | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    total_timeout_sec: float | int | None = None,
) -> dict[str, Any]:
    candidates, active_tier, policy, skipped_notes = _plan_route_candidates(
        cfg,
        model=model,
        tier=tier,
        allow_failover=allow_failover,
    )
    attempts: list[dict[str, Any]] = list(skipped_notes)
    last_exc: Exception | None = None
    call_deadline = (
        time.monotonic() + max(0.5, float(total_timeout_sec))
        if (total_timeout_sec is not None and float(total_timeout_sec) > 0)
        else None
    )
    min_failover_rem = (
        min(10.0, max(0.5, float(total_timeout_sec) * 0.15))
        if call_deadline is not None
        else 0.0
    )

    def _summarize_attempts() -> str:
        parts: list[str] = []
        for a in attempts:
            tag = (
                a.get("status_code")
                or ("cooling" if a.get("skipped_cooldown") else ("budget" if a.get("skipped_budget") else "err"))
            )
            ms = a.get("elapsed_ms")
            suffix = f"/{ms}ms" if ms is not None else ""
            parts.append(f"{a['provider']}::{a['model']}({tag}{suffix})")
        return "; ".join(parts)

    for idx, cand in enumerate(candidates):
        att_t0 = time.monotonic()
        hop_timeout_override: float | None = None
        if call_deadline is not None:
            rem = call_deadline - time.monotonic()
            if rem <= 0 or (idx > 0 and rem < min_failover_rem):
                attempts.append({
                    "provider": cand.provider,
                    "model": cand.model,
                    "ok": False,
                    "skipped_budget": True,
                    "error": f"总超时预算不足（剩余 {max(0.0, rem):.1f}s）",
                })
                _log_mcp(
                    f"chat skip {cand.provider}::{cand.model} budget_exhausted rem={max(0.0, rem):.1f}s"
                )
                summary = _summarize_attempts()
                raise ProviderCallError(
                    f"调用已达总超时预算（>{float(total_timeout_sec):g}s）[{summary}]"
                    + (f"；最后错误: {last_exc}" if last_exc is not None else ""),
                    status_code=last_exc.status_code if isinstance(last_exc, ProviderCallError) else None,
                    kind="timeout",
                    provider_id=cand.provider,
                    model_id=cand.model,
                ) from last_exc

        try:
            cand_cfg = _resolve_candidate_worker_config(cfg, cand)
            if call_deadline is not None:
                rem = max(0.5, call_deadline - time.monotonic())
                hop_timeout_override = min(float(cand_cfg.timeout_sec), rem)
            eff_to = hop_timeout_override if hop_timeout_override is not None else float(cand_cfg.timeout_sec)
            _log_mcp(
                f"chat try[{idx + 1}/{len(candidates)}] {cand.provider}::{cand.model} timeout={eff_to:.1f}s"
            )
            out = _chat_completion_single(
                cand_cfg,
                cand.model,
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                tool_choice=tool_choice,
                timeout_override=hop_timeout_override,
            )
            elapsed_ms = int((time.monotonic() - att_t0) * 1000)
            _clear_cooldown(cand.provider, cand.model)
            attempts.append({
                "provider": cand.provider,
                "model": cand.model,
                "ok": True,
                "elapsed_ms": elapsed_ms,
            })
            _log_mcp(f"chat ok {cand.provider}::{cand.model} {elapsed_ms}ms")
            out["tier"] = active_tier
            out["failover_used"] = bool(idx > 0 or skipped_notes)
            out["attempts"] = attempts
            return out
        except Exception as exc:
            last_exc = exc
            elapsed_ms = int((time.monotonic() - att_t0) * 1000)
            retryable, mult = _should_failover(exc, policy)
            status_code = exc.status_code if isinstance(exc, ProviderCallError) else None
            attempts.append({
                "provider": cand.provider,
                "model": cand.model,
                "ok": False,
                "status_code": status_code,
                "elapsed_ms": elapsed_ms,
                "error": str(exc)[:220],
            })
            _log_mcp(
                f"chat fail {cand.provider}::{cand.model} {elapsed_ms}ms retryable={retryable} err={str(exc)[:160]}"
            )
            if retryable and mult > 0 and policy.cooldown_sec > 0:
                cd_sec = min(3600, policy.cooldown_sec * mult)
                _mark_cooldown(cand.provider, cand.model, cd_sec, str(exc))
            if not retryable or idx + 1 >= len(candidates):
                if len(attempts) > 1 and isinstance(exc, RuntimeError):
                    summary = _summarize_attempts()
                    raise ProviderCallError(
                        f"全部候选模型调用失败 [{summary}]；最后错误: {exc}",
                        status_code=status_code,
                        kind=exc.kind if isinstance(exc, ProviderCallError) else "unknown",
                        provider_id=cand.provider,
                        model_id=cand.model,
                    ) from exc
                raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("没有可用的候选模型")


def _parse_file_spec(raw: str) -> tuple[str, int | None, int | None]:
    """Parse 'path' or 'path:start-end' / 'path:start-' while preserving Windows drive letters."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("文件路径不能为空")
    if Path(s).expanduser().exists():
        return s, None, None
    m = re.match(r"^(.*):(\d+)-(\d*)$", s)
    if m:
        path_part = m.group(1).strip()
        start_ln = int(m.group(2))
        end_ln = int(m.group(3)) if m.group(3) else None
        if start_ln < 1:
            raise ValueError(f"起始行号必须 >= 1: {raw}")
        if end_ln is not None and end_ln < start_ln:
            raise ValueError(f"结束行号不能小于起始行号: {raw}")
        return path_part, start_ln, end_ln
    return s, None, None


def _load_ask_attachments(
    cfg: WorkerConfig,
    *,
    files: list[str] | None = None,
    file_ranges: list[dict[str, Any]] | None = None,
    root: str | None = None,
    max_total_bytes: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Read local files / line ranges in-process so the parent agent never ingests raw file text."""
    specs: list[tuple[str, int | None, int | None]] = []
    for raw in (files or []):
        if isinstance(raw, str) and raw.strip():
            specs.append(_parse_file_spec(raw))
    for item in (file_ranges or []):
        if not isinstance(item, dict):
            raise ValueError("file_ranges 元素必须是对象（包含 path 及可选 start_line / end_line / max_lines）")
        p_raw = str(item.get("path") or "").strip()
        if not p_raw:
            raise ValueError("file_ranges 条目缺少 path")
        start_ln = _coerce_optional_int(item.get("start_line"), 1)
        end_ln = _coerce_optional_int(item.get("end_line"), 1)
        max_lns = _coerce_optional_int(item.get("max_lines"), 1)
        if end_ln is None and max_lns is not None:
            base_s = start_ln or 1
            start_ln = base_s
            end_ln = base_s + max_lns - 1
        if start_ln is not None and end_ln is not None and end_ln < start_ln:
            raise ValueError(f"file_ranges 结束行号小于起始行号: {p_raw}")
        specs.append((p_raw, start_ln, end_ln))

    if not specs:
        return "", []

    base_root = Path(root).expanduser().resolve() if root else None
    cwd_root = Path.cwd().resolve()
    total_budget = max(8192, min(1024 * 1024, int(max_total_bytes or 240000)))
    per_file_cap = max(4096, cfg.max_file_bytes)
    raw_read_cap = max(per_file_cap * 8, 4 * 1024 * 1024)

    used_bytes = 0
    blocks: list[str] = []
    meta_list: list[dict[str, Any]] = []

    for raw_path, start_ln, end_ln in specs:
        p = Path(raw_path).expanduser()
        if base_root is not None:
            cand = (base_root / p).resolve() if not p.is_absolute() else p.resolve()
            if not cand.is_relative_to(base_root):
                raise ValueError(f"禁止越界读取 root 之外的文件: {raw_path}")
            display_path = cand.relative_to(base_root).as_posix()
        else:
            cand = (cwd_root / p).resolve() if not p.is_absolute() else p.resolve()
            try:
                display_path = cand.relative_to(cwd_root).as_posix()
            except ValueError:
                display_path = str(cand)

        if not cand.is_file():
            raise FileNotFoundError(f"附件文件不存在: {raw_path}")

        file_size = cand.stat().st_size
        with cand.open("rb") as fh:
            raw_bytes = fh.read(raw_read_cap + 1)
        if _is_binary_bytes(raw_bytes[:4096]):
            raise ValueError(f"二进制文件不支持作为文本附件读取: {display_path}")
        raw_truncated = len(raw_bytes) > raw_read_cap or file_size > raw_read_cap
        if len(raw_bytes) > raw_read_cap:
            raw_bytes = raw_bytes[:raw_read_cap]

        text = raw_bytes.decode("utf-8", errors="replace")
        all_lines = text.splitlines()
        total_lines = len(all_lines)

        eff_start = start_ln or 1
        eff_end = min(end_ln, total_lines) if end_ln is not None else total_lines
        if eff_start > total_lines and total_lines > 0:
            selected_lines: list[str] = []
        else:
            selected_lines = all_lines[eff_start - 1 : eff_end]

        remaining_total = max(0, total_budget - used_bytes)
        file_budget = min(per_file_cap, remaining_total)
        kept_lines: list[str] = []
        kept_bytes = 0
        truncated = raw_truncated

        if file_budget == 0 and selected_lines:
            truncated = True
        else:
            for offset, line in enumerate(selected_lines):
                ln_no = eff_start + offset
                rendered = f"{ln_no}: {line}"
                line_bytes = len(rendered.encode("utf-8")) + 1
                if kept_bytes + line_bytes > file_budget:
                    truncated = True
                    break
                kept_lines.append(rendered)
                kept_bytes += line_bytes

        actual_end = eff_start + len(kept_lines) - 1 if kept_lines else eff_start - 1

        used_bytes += kept_bytes
        meta_list.append({
            "path": display_path,
            "start_line": eff_start,
            "end_line": actual_end,
            "total_lines": total_lines,
            "bytes": kept_bytes,
            "truncated": truncated,
        })
        trunc_note = "，已按字节上限截断" if truncated else ""
        blocks.append(
            f"### 文件: `{display_path}` (L{eff_start}-L{actual_end} / 共 {total_lines} 行{trunc_note})\n"
            f"```\n" + "\n".join(kept_lines) + "\n```"
        )

    section = (
        "\n\n以下为本地自动读取的参考文件内容（带 1-based 行号，请基于真实代码行号作答）：\n\n"
        + "\n\n".join(blocks)
    )
    return section, meta_list


def run_ask(
    cfg: WorkerConfig,
    *,
    prompt: str,
    system: str | None = None,
    model: str | None = None,
    tier: str | None = None,
    allow_failover: bool | None = None,
    temperature: float | None = None,
    files: list[str] | None = None,
    file_ranges: list[dict[str, Any]] | None = None,
    root: str | None = None,
    max_total_bytes: int | None = None,
    total_timeout_sec: float | int | None = None,
) -> dict[str, Any]:
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise ValueError("prompt 不能为空")
    attach_text, attached_meta = _load_ask_attachments(
        cfg,
        files=files,
        file_ranges=file_ranges,
        root=root,
        max_total_bytes=max_total_bytes,
    )
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": str(system)})
    messages.append({"role": "user", "content": clean_prompt + attach_text})
    res = chat_completion(
        cfg,
        messages,
        model=model,
        tier=tier,
        allow_failover=allow_failover,
        temperature=temperature,
        total_timeout_sec=total_timeout_sec,
    )
    if attached_meta:
        res["attached_files"] = attached_meta
    return res


def extract_json_payload(text: str) -> Any:
    """Extract the first valid JSON object/array from model output (handles fences and <think>)."""
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    candidates: list[str] = []

    for match in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE):
        candidates.append(match.group(1).strip())
    candidates.append(cleaned)

    decoder = json.JSONDecoder()
    for cand in candidates:
        if not cand:
            continue
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            pass
        for idx, ch in enumerate(cand):
            if ch in "{[":
                try:
                    obj, _ = decoder.raw_decode(cand[idx:])
                    return obj
                except json.JSONDecodeError:
                    continue
    raise ValueError(f"无法从模型输出解析合法 JSON，原文片段: {cleaned[:300]}")


def atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".llm_worker_", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _decode_bytes(raw: bytes) -> str:
    """Decode subprocess bytes on Windows: prefer UTF-8, fall back to gb18030/cp936."""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _run_git(repo: Path, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "capture_output": True, "timeout": timeout}
    if _SUBPROCESS_CREATE_NO_WINDOW:
        kwargs["creationflags"] = _SUBPROCESS_CREATE_NO_WINDOW
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], **kwargs)
def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _read_text_with_limit(path: Path, max_bytes: int, *, strict_utf8: bool = False) -> tuple[str, bool]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if _is_binary_bytes(raw[:4096]):
        raise ValueError("二进制文件，已跳过")
    truncated = len(raw) > max_bytes or size > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    if strict_utf8:
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError(f"文件 {path.name} 非 UTF-8 编码，为防止写入损坏已拒绝自动编辑") from exc
    else:
        text = raw.decode("utf-8", errors="replace")
    return text, truncated


def _number_lines(text: str) -> str:
    return "\n".join(f"{idx}: {line}" for idx, line in enumerate(text.splitlines(), 1))


def _tier_of(cfg: WorkerConfig) -> dict[str, str]:
    """Map model id -> tier label, built from config `model_tiers`."""
    mapping: dict[str, str] = {}
    for _key, label, models in cfg.model_tiers:
        for m in models:
            mapping.setdefault(m, label)
    return mapping


def _now_iso_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_model_metadata(raw_item: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized model parameters from an OpenAI-compatible /models entry."""
    mid = str(raw_item.get("id") or "").strip()
    owned_by = str(raw_item.get("owned_by") or raw_item.get("provider") or "").strip()
    top_provider = raw_item.get("top_provider") if isinstance(raw_item.get("top_provider"), dict) else {}
    limits = raw_item.get("limits") if isinstance(raw_item.get("limits"), dict) else {}
    capabilities = raw_item.get("capabilities") if isinstance(raw_item.get("capabilities"), dict) else {}
    supported_params = raw_item.get("supported_parameters")
    sp_set = {str(x).strip().lower() for x in supported_params} if isinstance(supported_params, list) else set()

    ctx = None
    for cand in (
        raw_item.get("context_length"),
        raw_item.get("context_window"),
        raw_item.get("max_model_len"),
        raw_item.get("max_context_length"),
        raw_item.get("input_token_limit"),
        top_provider.get("context_length"),
        limits.get("context"),
    ):
        ctx = _coerce_optional_int(cand, 256)
        if ctx is not None:
            break

    max_out = None
    for cand in (
        raw_item.get("max_output_tokens"),
        raw_item.get("max_completion_tokens"),
        raw_item.get("max_tokens"),
        raw_item.get("output_token_limit"),
        top_provider.get("max_completion_tokens"),
        limits.get("output"),
    ):
        max_out = _coerce_optional_int(cand, 16)
        if max_out is not None:
            break

    supports_temp = True
    if sp_set and "temperature" not in sp_set:
        supports_temp = False

    supports_json: bool | None = None
    if sp_set:
        supports_json = ("response_format" in sp_set or "structured_outputs" in sp_set)
    elif "json_mode" in capabilities:
        supports_json = bool(capabilities.get("json_mode"))

    supports_tools: bool | None = None
    if sp_set:
        supports_tools = ("tools" in sp_set or "tool_choice" in sp_set or "functions" in sp_set)
    elif "tools" in capabilities:
        supports_tools = bool(capabilities.get("tools"))
    elif "function_calling" in capabilities:
        supports_tools = bool(capabilities.get("function_calling"))

    supports_reasoning = False
    if sp_set and ("reasoning" in sp_set or "include_reasoning" in sp_set or "reasoning_effort" in sp_set):
        supports_reasoning = True
    elif capabilities.get("reasoning") or raw_item.get("reasoning"):
        supports_reasoning = True

    tokens_field = "max_completion_tokens" if (
        sp_set and "max_completion_tokens" in sp_set and "max_tokens" not in sp_set
    ) else "max_tokens"

    has_meta = any(x is not None for x in (ctx, max_out)) or bool(sp_set) or bool(capabilities)
    params = ModelParams(
        context_window=ctx,
        max_tokens=max_out,
        max_tokens_field=tokens_field,
        temperature=0.2 if supports_temp else None,
        top_p=None,
        supports_temperature=supports_temp,
        supports_json_mode=supports_json,
        supports_tool_calling=supports_tools,
        supports_reasoning=supports_reasoning,
        reasoning_effort="",
        owned_by=owned_by,
        probe_source="api_metadata" if has_meta else "default",
        probed_at=_now_iso_utc(),
    )
    return {
        "id": mid,
        "owned_by": owned_by,
        "has_metadata": has_meta,
        "params": params.to_dict(),
    }


def _try_ollama_context(base_url: str, model_id: str, timeout_sec: int) -> int | None:
    """Best-effort context_length lookup for local Ollama servers (/api/show)."""
    parsed = urllib.parse.urlparse(base_url)
    if not _is_loopback_url(base_url) or parsed.port != 11434:
        return None
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    try:
        info = _http_request_json(
            root_url,
            "",
            "/api/show",
            method="POST",
            payload={"name": model_id},
            timeout_sec=min(5, timeout_sec),
        )
        if not isinstance(info, dict):
            return None
        mi = info.get("model_info")
        if isinstance(mi, dict):
            for k, v in mi.items():
                if str(k).endswith(".context_length"):
                    val = _coerce_optional_int(v, 256)
                    if val is not None:
                        return val
    except Exception:
        return None
    return None


def probe_provider_models(
    base_url: str,
    api_key: str,
    *,
    timeout_sec: int = 20,
    extra_headers: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
) -> dict[str, Any]:
    """Zero-token probe: fetch GET /models and extract all available model metadata."""
    t0 = time.perf_counter()
    data = _http_request_json(
        base_url,
        api_key,
        "/models",
        method="GET",
        timeout_sec=timeout_sec,
        extra_headers=extra_headers,
    )
    latency_ms = int((time.perf_counter() - t0) * 1000)

    if isinstance(data, list):
        raw_models = data
    elif isinstance(data, dict):
        raw_models = data.get("data") if isinstance(data.get("data"), list) else (
            data.get("models") if isinstance(data.get("models"), list) else []
        )
    else:
        raise RuntimeError("接口 /models 返回格式不受支持")

    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for entry in raw_models:
        if isinstance(entry, str):
            entry = {"id": entry}
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or entry.get("name") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        meta = _extract_model_metadata({**entry, "id": mid})
        if meta["params"]["context_window"] is None and _is_loopback_url(base_url):
            ollama_ctx = _try_ollama_context(base_url, mid, timeout_sec)
            if ollama_ctx is not None:
                meta["params"]["context_window"] = ollama_ctx
                meta["params"]["probe_source"] = "api_metadata"
                meta["has_metadata"] = True
        items.append(meta)

    items.sort(key=lambda x: x["id"])
    return {
        "ok": True,
        "base_url": _validate_base_url(base_url),
        "latency_ms": latency_ms,
        "count": len(items),
        "models": items,
    }


def _enrich_single_model_detail(
    base_url: str,
    api_key: str,
    model_id: str,
    params: dict[str, Any],
    *,
    timeout_sec: int,
    extra_headers: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
) -> dict[str, Any]:
    """Try GET /models/{model_id} to pick up per-model metadata if the gateway exposes it."""
    quoted = urllib.parse.quote(model_id, safe="")
    try:
        detail = _http_request_json(
            base_url,
            api_key,
            f"/models/{quoted}",
            method="GET",
            timeout_sec=min(8, timeout_sec),
            extra_headers=extra_headers,
        )
    except Exception:
        return params
    if not isinstance(detail, dict):
        return params
    extracted = _extract_model_metadata({**detail, "id": model_id})["params"]
    merged = dict(params)
    for key in ("context_window", "max_tokens", "owned_by"):
        if merged.get(key) in (None, "") and extracted.get(key) not in (None, ""):
            merged[key] = extracted[key]
    return merged


def probe_model_capabilities(
    base_url: str,
    api_key: str,
    model_id: str,
    *,
    timeout_sec: int = 25,
    extra_headers: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    test_json_mode: bool = True,
    test_tool_calling: bool = True,
    seed_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Active low-token probe to verify key access and detect compatible request parameters."""
    base_params = normalize_model_params(seed_params or {}).to_dict()
    base_params = _enrich_single_model_detail(
        base_url,
        api_key,
        model_id,
        base_params,
        timeout_sec=timeout_sec,
        extra_headers=extra_headers,
    )

    tokens_field = base_params.get("max_tokens_field") or "max_tokens"
    supports_temp = bool(base_params.get("supports_temperature", True))
    supports_reasoning = bool(base_params.get("supports_reasoning", False))
    supports_json = base_params.get("supports_json_mode")
    supports_tools = base_params.get("supports_tool_calling")

    probe_messages = [{"role": "user", "content": "Reply with OK."}]
    served_model = model_id
    usage: dict[str, Any] = {}
    latency_ms = 0
    last_err = ""
    succeeded = False

    for _attempt in range(3):
        body: dict[str, Any] = {
            "model": model_id,
            "messages": probe_messages,
            tokens_field: 16,
        }
        if supports_temp:
            body["temperature"] = 0.2
        t0 = time.perf_counter()
        try:
            resp = _http_request_json(
                base_url,
                api_key,
                "/chat/completions",
                method="POST",
                payload=body,
                timeout_sec=timeout_sec,
                extra_headers=extra_headers,
            )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            if not isinstance(resp, dict) or not (resp.get("choices") or []):
                raise RuntimeError("响应缺少 choices")
            served_model = str(resp.get("model") or model_id)
            usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
            msg = resp["choices"][0].get("message") or {}
            content_raw = msg.get("content") or ""
            if isinstance(content_raw, list):
                content_raw = "".join(str(p.get("text", "")) for p in content_raw if isinstance(p, dict))
            if msg.get("reasoning_content") or re.search(r"<think>", str(content_raw), re.IGNORECASE):
                supports_reasoning = True
            succeeded = True
            break
        except Exception as exc:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            last_err = str(exc)
            low = last_err.lower()
            retried = False
            if "http 400" in low or "invalid_request" in low or "unsupported" in low:
                if tokens_field == "max_tokens" and "max_completion_tokens" in low:
                    tokens_field = "max_completion_tokens"
                    retried = True
                if supports_temp and "temperature" in low and (
                    "unsupported" in low or "not supported" in low or "only" in low or "default" in low
                ):
                    supports_temp = False
                    retried = True
            if not retried:
                break

    if not succeeded:
        return {
            "id": model_id,
            "ok": False,
            "latency_ms": latency_ms,
            "error": last_err,
            "params": base_params,
        }

    if test_json_mode:
        jbody: dict[str, Any] = {
            "model": model_id,
            "messages": [{"role": "user", "content": 'Return JSON {"ok": true}'}],
            tokens_field: 24,
            "response_format": {"type": "json_object"},
        }
        if supports_temp:
            jbody["temperature"] = 0.0
        try:
            jresp = _http_request_json(
                base_url,
                api_key,
                "/chat/completions",
                method="POST",
                payload=jbody,
                timeout_sec=min(15, timeout_sec),
                extra_headers=extra_headers,
            )
            supports_json = bool(isinstance(jresp, dict) and (jresp.get("choices") or []))
        except Exception:
            supports_json = False

    if test_tool_calling:
        tbody: dict[str, Any] = {
            "model": model_id,
            "messages": [{"role": "user", "content": "Call the ping tool with msg='ok'."}],
            tokens_field: 32,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "ping",
                        "description": "Echo a short ping message.",
                        "parameters": {
                            "type": "object",
                            "properties": {"msg": {"type": "string"}},
                            "required": ["msg"],
                        },
                    },
                }
            ],
            "tool_choice": "auto",
        }
        if supports_temp:
            tbody["temperature"] = 0.0
        try:
            tresp = _http_request_json(
                base_url,
                api_key,
                "/chat/completions",
                method="POST",
                payload=tbody,
                timeout_sec=min(15, timeout_sec),
                extra_headers=extra_headers,
            )
            supports_tools = bool(isinstance(tresp, dict) and (tresp.get("choices") or []))
        except Exception:
            supports_tools = False

    final_params = ModelParams(
        context_window=_coerce_optional_int(base_params.get("context_window"), 256),
        max_tokens=_coerce_optional_int(base_params.get("max_tokens"), 16) or 4096,
        max_tokens_field=tokens_field,
        temperature=(base_params.get("temperature") if base_params.get("temperature") is not None else 0.2)
        if supports_temp
        else None,
        top_p=_coerce_optional_float(base_params.get("top_p"), 0.0, 1.0),
        supports_temperature=supports_temp,
        supports_json_mode=supports_json,
        supports_tool_calling=supports_tools,
        supports_reasoning=supports_reasoning,
        reasoning_effort=str(base_params.get("reasoning_effort") or ""),
        owned_by=str(base_params.get("owned_by") or ""),
        probe_source="live_probe",
        probed_at=_now_iso_utc(),
    ).to_dict()

    return {
        "id": model_id,
        "ok": True,
        "served_model": served_model,
        "latency_ms": latency_ms,
        "usage": usage,
        "params": final_params,
    }


def probe_models_batch(
    base_url: str,
    api_key: str,
    model_ids: list[str],
    *,
    timeout_sec: int = 25,
    extra_headers: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    test_json_mode: bool = True,
    test_tool_calling: bool = True,
    seed_map: dict[str, dict[str, Any]] | None = None,
    max_workers: int = 4,
) -> list[dict[str, Any]]:
    clean_ids: list[str] = []
    seen: set[str] = set()
    for mid in model_ids:
        s = str(mid).strip()
        if s and s not in seen:
            seen.add(s)
            clean_ids.append(s)
    if not clean_ids:
        return []
    workers = max(1, min(4, max_workers, len(clean_ids)))
    results_map: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        fut_map = {
            pool.submit(
                probe_model_capabilities,
                base_url,
                api_key,
                mid,
                timeout_sec=timeout_sec,
                extra_headers=extra_headers,
                test_json_mode=test_json_mode,
                test_tool_calling=test_tool_calling,
                seed_params=(seed_map or {}).get(mid),
            ): mid
            for mid in clean_ids
        }
        for fut in concurrent.futures.as_completed(fut_map):
            mid = fut_map[fut]
            try:
                results_map[mid] = fut.result()
            except Exception as exc:
                results_map[mid] = {"id": mid, "ok": False, "error": str(exc), "params": {}}
    return [results_map[mid] for mid in clean_ids]


def test_model_connection(
    base_url: str,
    api_key: str,
    model_id: str,
    *,
    params: dict[str, Any] | None = None,
    timeout_sec: int = 30,
    extra_headers: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    prompt: str = "Reply with OK and nothing else.",
) -> dict[str, Any]:
    mp = normalize_model_params(params or {})
    body = _build_chat_payload(
        model_id,
        [{"role": "user", "content": prompt}],
        params=mp,
        max_tokens=min(64, mp.max_tokens) if mp.max_tokens else 64,
    )
    t0 = time.perf_counter()
    resp = _http_request_json(
        base_url,
        api_key,
        "/chat/completions",
        method="POST",
        payload=body,
        timeout_sec=timeout_sec,
        extra_headers=extra_headers,
    )
    latency_ms = int((time.perf_counter() - t0) * 1000)
    if not isinstance(resp, dict) or not (resp.get("choices") or []):
        raise RuntimeError(f"模型响应缺少 choices: {json.dumps(resp, ensure_ascii=False)[:300]}")
    msg = resp["choices"][0].get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):
        content = "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return {
        "ok": True,
        "requested_model": model_id,
        "served_model": resp.get("model") or model_id,
        "latency_ms": latency_ms,
        "content": str(content).strip(),
        "reasoning_content": str(msg.get("reasoning_content") or "").strip(),
        "finish_reason": resp["choices"][0].get("finish_reason"),
        "usage": resp.get("usage") or {},
        "request_params": {k: v for k, v in body.items() if k != "messages"},
    }


def _build_routing_summary(cfg: WorkerConfig) -> dict[str, Any] | None:
    if cfg.routing is None:
        return None
    r = cfg.routing
    now = time.monotonic()
    tiers_out: list[dict[str, Any]] = []
    for t in r.tiers:
        cands_out: list[dict[str, Any]] = []
        for c in t.candidates:
            in_cd, rem, _marked, reason = _get_cooldown_info(c.provider, c.model, now)
            item = c.to_dict()
            item["in_cooldown"] = in_cd
            if in_cd:
                item["cooldown_remaining_sec"] = round(rem, 1)
                item["cooldown_reason"] = reason
            cands_out.append(item)
        tiers_out.append({
            "tier": t.key,
            "label": t.label,
            "aliases": list(t.aliases),
            "allow_auto_delegate": t.allow_auto_delegate,
            "strategy": t.strategy or r.strategy,
            "candidates": cands_out,
        })
    return {
        "enabled": r.enabled,
        "default_tier": r.default_tier,
        "strategy": r.strategy,
        "explicit_model_failover": r.failover.explicit_model_failover,
        "max_attempts": r.failover.max_attempts,
        "cooldown_sec": r.failover.cooldown_sec,
        "tiers": tiers_out,
        "configured_providers": [
            {"id": pid, "name": str(pdata.get("name") or pid)}
            for pid, pdata in cfg.providers_snapshot
        ],
    }


def list_models(cfg: WorkerConfig) -> dict[str, Any]:
    active_error: str | None = None
    all_ids: list[str] = []
    try:
        data = http_json(cfg, "/models", method="GET")
        raw_models = data.get("data") or []
        all_ids = sorted(
            {str(m.get("id")).strip() for m in raw_models if isinstance(m, dict) and m.get("id")}
        )
    except Exception as exc:
        if cfg.routing and cfg.routing.enabled:
            active_error = str(exc)
        else:
            raise

    tier_map = _tier_of(cfg)
    tiers = [
        {"tier": key, "label": label, "models": list(models)}
        for key, label, models in cfg.model_tiers
    ]
    params_map = {mid: mp.to_dict() for mid, mp in cfg.model_params}
    routing_summary = _build_routing_summary(cfg)

    if cfg.allowed_models:
        raw_set = set(all_ids)
        visible_ids = [m for m in cfg.allowed_models if m in raw_set]
        out: dict[str, Any] = {
            "provider": cfg.provider_id,
            "base_url": cfg.base_url,
            "default_model": cfg.default_model,
            "allowed_models": list(cfg.allowed_models),
            "tiers": tiers,
            "model_tier_labels": {m: tier_map[m] for m in visible_ids if m in tier_map},
            "model_params": {m: params_map[m] for m in visible_ids if m in params_map},
            "count": len(visible_ids),
            "models": visible_ids,
            "unavailable_allowed_models": [m for m in cfg.allowed_models if m not in raw_set],
            "filtered_out_count": len([m for m in all_ids if m not in cfg.allowed_models]),
        }
    else:
        out = {
            "provider": cfg.provider_id,
            "base_url": cfg.base_url,
            "default_model": cfg.default_model,
            "tiers": tiers,
            "model_tier_labels": {m: tier_map[m] for m in all_ids if m in tier_map},
            "model_params": {m: params_map[m] for m in all_ids if m in params_map},
            "count": len(all_ids),
            "models": all_ids,
        }
    if active_error:
        out["active_provider_error"] = active_error
    if routing_summary is not None:
        out["routing"] = routing_summary
    return out


def _collect_audit_targets(
    paths: list[str],
    *,
    root: str | None = None,
    git_diff: bool = False,
    extensions: list[str] | None = None,
) -> tuple[Path, list[Path]]:
    base_root = Path(root).resolve() if root else Path.cwd().resolve()
    ext_set = {
        e.lower() if e.startswith(".") else f".{e.lower()}"
        for e in (extensions or [])
        if e.strip()
    }
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if not rp.is_file():
            return
        if ext_set and rp.suffix.lower() not in ext_set:
            return
        if rp not in seen:
            seen.add(rp)
            found.append(rp)

    if git_diff:
        proc = _run_git(base_root, ["diff", "--name-only", "HEAD"], timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"git diff --name-only 失败: {_decode_bytes(proc.stderr).strip()}")
        for rel in _decode_bytes(proc.stdout).splitlines():
            rel = rel.strip()
            if rel:
                _add(base_root / rel)
        untracked = _run_git(base_root, ["ls-files", "--others", "--exclude-standard"], timeout=15)
        if untracked.returncode == 0:
            for rel in _decode_bytes(untracked.stdout).splitlines():
                rel = rel.strip()
                if rel:
                    _add(base_root / rel)

    for raw in paths:
        p = Path(raw)
        if not p.is_absolute():
            p = base_root / p
        if not p.exists():
            raise FileNotFoundError(f"审计路径不存在: {raw}")
        if p.is_file():
            _add(p)
        elif p.is_dir():
            for cur_root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS)
                for fn in sorted(files):
                    _add(Path(cur_root) / fn)

    return base_root, found


def run_audit(
    cfg: WorkerConfig,
    *,
    files: list[str],
    root: str | None = None,
    git_diff: bool = False,
    extensions: list[str] | None = None,
    checklist: list[str] | None = None,
    model: str | None = None,
    tier: str | None = None,
    allow_failover: bool | None = None,
    max_workers: int | None = None,
    output_path: str | None = None,
    total_timeout_sec: float | int | None = None,
) -> dict[str, Any]:
    base_root, targets = _collect_audit_targets(
        files, root=root, git_diff=git_diff, extensions=extensions
    )
    if not targets:
        raise ValueError("未找到任何待审计文件（检查路径、扩展名过滤或 git diff 状态）")

    rules = checklist if checklist else DEFAULT_AUDIT_CHECKLIST
    checklist_text = "\n".join(f"{i}. {item}" for i, item in enumerate(rules, 1))
    use_model = (model or cfg.default_model).strip()
    if model and "::" not in model and not (cfg.routing and cfg.routing.enabled):
        _enforce_allowed_model(use_model, cfg.allowed_models)
    workers = max(1, min(6, max_workers or cfg.max_concurrency))
    audit_deadline = (
        time.monotonic() + max(5.0, float(total_timeout_sec))
        if (total_timeout_sec is not None and float(total_timeout_sec) > 0)
        else None
    )

    system_prompt = (
        "你是代码静态审计助手。只输出一个合法 JSON 对象，不要输出 markdown 之外的多余解释。\n"
        "严格遵循以下输出 Schema：\n"
        '{\n'
        '  "summary": "一句话总结",\n'
        '  "findings": [\n'
        '    {\n'
        '      "severity": "high" | "medium" | "low",\n'
        '      "line": 12,\n'
        '      "category": "问题分类",\n'
        '      "issue": "问题描述",\n'
        '      "evidence": "对应的关键代码片段或行号依据",\n'
        '      "suggestion": "最小修复建议"\n'
        '    }\n'
        '  ]\n'
        '}\n'
        "只报告有真实代码依据的缺陷，禁止编造未看到的行号或符号；没有明显问题时 findings 返回 []。"
    )

    def _audit_one(target: Path) -> dict[str, Any]:
        try:
            rel = target.relative_to(base_root).as_posix()
        except ValueError:
            rel = str(target)
        try:
            text, truncated = _read_text_with_limit(target, cfg.max_file_bytes)
        except Exception as exc:
            return {"file": rel, "status": "skipped", "error": str(exc), "findings": []}

        numbered = _number_lines(text)
        note = "\n[注意: 文件因体积上限已截断]" if truncated else ""
        user_prompt = (
            f"请按以下审计清单审查文件 `{rel}`：{note}\n"
            f"{checklist_text}\n\n"
            f"文件内容（已带行号）：\n```\n{numbered}\n```"
        )
        try:
            rem_budget: float | None = None
            if audit_deadline is not None:
                rem_budget = audit_deadline - time.monotonic()
                if rem_budget <= 2.0:
                    return {"file": rel, "status": "error", "error": "批量审计总超时预算已耗尽", "findings": []}
            res = chat_completion(
                cfg,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model=model,
                tier=tier,
                allow_failover=allow_failover,
                temperature=0.1,
                max_tokens=4096,
                total_timeout_sec=rem_budget,
            )
            parsed = extract_json_payload(res["content"])
            if not isinstance(parsed, dict):
                raise ValueError("JSON 顶层不是对象")
            raw_findings = parsed.get("findings")
            if raw_findings is None:
                raw_findings = []
            if not isinstance(raw_findings, list):
                raise ValueError("findings 字段不是数组")
            norm_findings = []
            for item in raw_findings:
                if not isinstance(item, dict):
                    continue
                sev = str(item.get("severity") or "medium").lower()
                if sev not in ("high", "medium", "low"):
                    sev = "medium"
                norm_findings.append({
                    "severity": sev,
                    "line": item.get("line"),
                    "category": str(item.get("category") or ""),
                    "issue": str(item.get("issue") or ""),
                    "evidence": str(item.get("evidence") or ""),
                    "suggestion": str(item.get("suggestion") or ""),
                })
            return {
                "file": rel,
                "status": "ok",
                "truncated": truncated,
                "provider": res.get("provider_id"),
                "model": res.get("served_model") or res.get("requested_model"),
                "tier": res.get("tier"),
                "failover_used": bool(res.get("failover_used", False)),
                "summary": str(parsed.get("summary") or ""),
                "findings": norm_findings,
                "usage": res.get("usage") or {},
            }
        except Exception as exc:
            return {"file": rel, "status": "error", "error": str(exc), "findings": []}

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_audit_one, t) for t in targets]
        for fut in concurrent.futures.as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda r: r["file"])
    counts = {"high": 0, "medium": 0, "low": 0, "files_ok": 0, "files_error": 0, "files_skipped": 0}
    for r in results:
        if r["status"] == "ok":
            counts["files_ok"] += 1
        elif r["status"] == "error":
            counts["files_error"] += 1
        else:
            counts["files_skipped"] += 1
        for f in r.get("findings", []):
            counts[f["severity"]] += 1

    report = {
        "model": use_model,
        "tier": tier or cfg.default_tier,
        "root": str(base_root),
        "total_files": len(results),
        "counts": counts,
        "checklist": rules,
        "results": results,
    }

    if output_path:
        out_p = Path(output_path)
        if out_p.suffix.lower() == ".md":
            atomic_write_text(out_p, _render_audit_markdown(report))
        else:
            atomic_write_text(out_p, json.dumps(report, ensure_ascii=False, indent=2))
        report["output_path"] = str(out_p.resolve())

    return report


def _render_audit_markdown(report: dict[str, Any]) -> str:
    c = report["counts"]
    lines = [
        f"# 审计初筛报告 (`{report['model']}`)",
        "",
        f"- 根目录: `{report['root']}`",
        f"- 文件数: {report['total_files']}（成功 {c['files_ok']} / 失败 {c['files_error']} / 跳过 {c['files_skipped']}）",
        f"- 命中: High={c['high']} | Medium={c['medium']} | Low={c['low']}",
        "",
    ]
    for r in report["results"]:
        lines.append(f"## `{r['file']}` ({r['status']})")
        if r.get("error"):
            lines.append(f"- 错误: `{r['error']}`")
        if r.get("summary"):
            lines.append(f"- 总结: {r['summary']}")
        for f in r.get("findings", []):
            loc = f"L{f['line']}" if f.get("line") is not None else "L?"
            lines.append(
                f"- **[{f['severity'].upper()}]** `{loc}` ({f['category']}): {f['issue']}"
            )
            if f.get("evidence"):
                lines.append(f"  - 依据: `{f['evidence']}`")
            if f.get("suggestion"):
                lines.append(f"  - 建议: {f['suggestion']}")
        if r["status"] == "ok" and not r.get("findings"):
            lines.append("- 未报告明显问题。")
        lines.append("")
    return "\n".join(lines)


def _normalize_allowed_files(workdir: Path, allowed_files: list[str]) -> dict[str, Path]:
    if not allowed_files:
        raise ValueError("allowed_files 不能为空（安全边界：禁止无白名单写盘）")
    root_real = workdir.resolve()
    allowed: dict[str, Path] = {}
    for raw in allowed_files:
        raw_clean = raw.strip().replace("\\", "/")
        if not raw_clean:
            continue
        candidate = (root_real / raw_clean).resolve()
        if not candidate.is_relative_to(root_real):
            raise ValueError(f"禁止越界路径: {raw}")
        rel = candidate.relative_to(root_real).as_posix()
        allowed[rel.lower()] = candidate
    if not allowed:
        raise ValueError("allowed_files 解析后为空")
    return allowed


def _resolve_allowed(workdir: Path, allowed_map: dict[str, Path], raw_path: str) -> tuple[str, Path]:
    root_real = workdir.resolve()
    norm = raw_path.strip().replace("\\", "/")
    if not norm:
        raise ValueError("编辑条目包含空 file 路径")
    candidate = (root_real / norm).resolve()
    if not candidate.is_relative_to(root_real):
        raise ValueError(f"模型试图越界写入工作区之外: {raw_path}")
    rel = candidate.relative_to(root_real).as_posix()
    if rel.lower() not in allowed_map:
        raise ValueError(f"模型试图修改白名单外文件 `{rel}`（仅允许: {', '.join(sorted(allowed_map))}）")
    return rel, allowed_map[rel.lower()]


def _prepare_batch_edits(
    workdir: Path,
    allowed_map: dict[str, Path],
    payload: dict[str, Any],
    *,
    allow_noop: bool = False,
) -> dict[Path, tuple[str, str]]:
    """
    Validate and stage all edits in memory before touching disk.
    Returns {resolved_path: (rel_posix, new_content)}.
    """
    edits = payload.get("edits") or []
    new_files = payload.get("new_files") or []
    if not isinstance(edits, list) or not isinstance(new_files, list):
        raise ValueError("模型输出的 edits 和 new_files 必须是数组")
    if not edits and not new_files:
        if allow_noop and bool(payload.get("no_changes_needed")):
            return {}
        raise ValueError("模型未输出任何修改（edits 与 new_files 均为空）")

    staged: dict[Path, str] = {}
    rel_map: dict[Path, str] = {}

    for idx, nf in enumerate(new_files):
        if not isinstance(nf, dict):
            raise ValueError(f"new_files[{idx}] 不是对象")
        rel, target = _resolve_allowed(workdir, allowed_map, str(nf.get("file") or ""))
        content = nf.get("content")
        if not isinstance(content, str):
            raise ValueError(f"new_files[{idx}] ({rel}) 缺少字符串 content")
        overwrite = bool(nf.get("overwrite", False))
        if target.exists() and not overwrite:
            raise ValueError(f"new_files[{idx}] ({rel}) 已存在且未显式允许 overwrite；请用 edits 局部替换")
        staged[target] = content
        rel_map[target] = rel

    for idx, ed in enumerate(edits):
        if not isinstance(ed, dict):
            raise ValueError(f"edits[{idx}] 不是对象")
        rel, target = _resolve_allowed(workdir, allowed_map, str(ed.get("file") or ""))
        search = ed.get("search")
        replace = ed.get("replace")
        if not isinstance(search, str) or not isinstance(replace, str):
            raise ValueError(f"edits[{idx}] ({rel}) 的 search/replace 必须是字符串")
        if not search:
            raise ValueError(f"edits[{idx}] ({rel}) 的 search 不能为空")

        if target in staged:
            cur_text = staged[target]
        else:
            if not target.is_file():
                raise ValueError(f"edits[{idx}] 目标文件不存在: {rel}")
            try:
                cur_text = target.read_text(encoding="utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise ValueError(f"edits[{idx}] ({rel}) 非 UTF-8 编码，已拒绝写入") from exc

        # Normalize CRLF mismatch only if exact match fails, preserving target EOL style.
        eol = "\r\n" if "\r\n" in cur_text else "\n"
        count = cur_text.count(search)
        use_search = search
        use_replace = replace
        if count == 0 and ("\r\n" in cur_text or "\r\n" in search):
            norm_cur = cur_text.replace("\r\n", "\n")
            norm_search = search.replace("\r\n", "\n")
            norm_count = norm_cur.count(norm_search)
            if norm_count == 1:
                updated_norm = norm_cur.replace(norm_search, replace.replace("\r\n", "\n"), 1)
                staged[target] = updated_norm.replace("\n", eol) if eol == "\r\n" else updated_norm
                rel_map[target] = rel
                continue
            count = norm_count

        if count == 0:
            raise ValueError(f"edits[{idx}] ({rel}) 未找到匹配的 search 片段（请确保逐字完全匹配）")
        if count > 1:
            raise ValueError(f"edits[{idx}] ({rel}) 的 search 片段命中了 {count} 处，请提供更多上下文使其唯一")

        staged[target] = cur_text.replace(use_search, use_replace, 1)
        rel_map[target] = rel

    return {p: (rel_map[p], txt) for p, txt in staged.items()}


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, creationflags=_SUBPROCESS_CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def _run_check_cmd(workdir: Path, check_cmd: str, timeout_sec: int = 180) -> tuple[int, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    kwargs: dict[str, Any] = {
        "cwd": str(workdir), "shell": True, "env": env,
        "stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
    }
    if _SUBPROCESS_CREATE_NO_WINDOW:
        kwargs["creationflags"] = _SUBPROCESS_CREATE_NO_WINDOW
    proc = subprocess.Popen(check_cmd, **kwargs)
    try:
        out_b, err_b = proc.communicate(timeout=timeout_sec)
        stdout_s, stderr_s = _decode_bytes(out_b), _decode_bytes(err_b)
        combined = (stdout_s + ("\n" + stderr_s if stderr_s else "")).strip()
        rc = int(proc.returncode or 0)
    except subprocess.TimeoutExpired as exc:
        _terminate_process_tree(proc)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        out_part = _decode_bytes(exc.stdout) if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_part = _decode_bytes(exc.stderr) if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        joined_timeout_out = (out_part + "\n" + err_part).strip()
        combined = f"验收命令执行超时（>{timeout_sec}s）\n{joined_timeout_out}".strip()
        rc = 124
    if len(combined) > 8000:
        combined = "[...前面输出已截断...]\n" + combined[-8000:]
    return rc, combined


def _is_git_repo(workdir: Path) -> bool:
    try:
        p = _run_git(workdir, ["rev-parse", "--is-inside-work-tree"], timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return p.returncode == 0 and _decode_bytes(p.stdout).strip() == "true"


def run_compile_loop(
    cfg: WorkerConfig,
    *,
    workdir: str,
    allowed_files: list[str],
    task: str,
    check_cmd: str,
    max_iters: int = 3,
    model: str | None = None,
    tier: str | None = None,
    allow_failover: bool | None = None,
    dry_run: bool = False,
    baseline_check: bool = True,
    check_timeout_sec: int = 180,
    total_timeout_sec: float | int | None = None,
) -> dict[str, Any]:
    root = Path(workdir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"工作目录不存在: {root}")
    if not check_cmd.strip():
        raise ValueError("check_cmd 不能为空（必须提供确定的编译/测试验收命令）")

    max_iters = max(1, min(8, int(max_iters)))
    allowed_map = _normalize_allowed_files(root, allowed_files)
    use_model = (model or cfg.default_model).strip()
    if model and "::" not in model and not (cfg.routing and cfg.routing.enabled):
        _enforce_allowed_model(use_model, cfg.allowed_models)

    system_prompt = (
        "你是代码修改执行助手，只能修改明确允许的文件，并使验收命令通过。\n"
        "严格只输出一个合法 JSON 对象，格式如下：\n"
        "{\n"
        '  "plan": "简要说明改动思路",\n'
        '  "edits": [\n'
        '    {"file": "相对路径", "search": "文件中唯一存在的原文片段", "replace": "替换后的文本"}\n'
        "  ],\n"
        '  "new_files": [\n'
        '    {"file": "相对路径", "content": "完整文件内容", "overwrite": false}\n'
        "  ]\n"
        "}\n"
        "硬约束：\n"
        "1. 只能修改允许清单里的文件，严禁增删其他文件。\n"
        "2. 已有文件优先用 edits 做精确局部替换，search 必须和当前文件逐字一致且唯一命中。\n"
        "3. 新建文件放到 new_files（若需整文件覆盖已有小文件才设 overwrite=true）。\n"
        "4. 不要擅自删除无关注释、文档字符串或降级/跳过断言。"
    )

    loop_deadline = (
        time.monotonic() + max(10.0, float(total_timeout_sec))
        if (total_timeout_sec is not None and float(total_timeout_sec) > 0)
        else None
    )

    def _rem_loop_sec() -> float | None:
        return (loop_deadline - time.monotonic()) if loop_deadline is not None else None

    baseline_rc = None
    baseline_out = ""
    if baseline_check and not dry_run:
        rem = _rem_loop_sec()
        base_to = min(check_timeout_sec, max(5, int(rem - 5))) if rem is not None else check_timeout_sec
        baseline_rc, baseline_out = _run_check_cmd(root, check_cmd, timeout_sec=base_to)

    iter_logs: list[dict[str, Any]] = []
    changed_all: set[str] = set()
    last_feedback = ""
    if baseline_rc is not None:
        last_feedback = (
            f"基线验收命令 `{check_cmd}` 退出码: {baseline_rc}\n"
            f"输出:\n{baseline_out or '(无输出)'}"
        )

    final_rc = baseline_rc if baseline_rc is not None else -1
    final_out = baseline_out
    total_tokens = 0
    passed = False

    for it in range(1, max_iters + 1):
        file_blocks: list[str] = []
        for rel_lower, abs_p in sorted(allowed_map.items()):
            rel_show = abs_p.relative_to(root).as_posix()
            if abs_p.is_file():
                txt, trunc = _read_text_with_limit(abs_p, cfg.max_file_bytes, strict_utf8=True)
                if trunc:
                    raise ValueError(
                        f"可编辑白名单文件 `{rel_show}` 超过 max_file_bytes ({cfg.max_file_bytes})，拒绝截断编辑以防文件损坏"
                    )
                file_blocks.append(f"### `{rel_show}`\n```\n{txt}\n```")
            else:
                file_blocks.append(f"### `{rel_show}`\n（文件当前不存在，如需创建请用 new_files）")

        user_prompt = (
            f"任务契约：\n{task}\n\n"
            f"允许修改的文件白名单：\n"
            + "\n".join(f"- {p.relative_to(root).as_posix()}" for p in sorted(allowed_map.values()))
            + f"\n\n验收命令：`{check_cmd}`\n"
            + (f"\n上一轮状态/报错反馈（第 {it} 轮）：\n{last_feedback}\n" if last_feedback else "")
            + "\n当前文件内容：\n"
            + "\n\n".join(file_blocks)
        )

        entry: dict[str, Any] = {"iteration": it}
        rem_iter = _rem_loop_sec()
        if rem_iter is not None and rem_iter < 5.0:
            entry["status"] = "timeout"
            entry["error"] = f"编译循环总超时预算已耗尽（剩余 {max(0.0, rem_iter):.1f}s）"
            iter_logs.append(entry)
            break
        try:
            res = chat_completion(
                cfg,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model=model,
                tier=tier,
                allow_failover=allow_failover,
                temperature=0.15,
                max_tokens=8192,
                total_timeout_sec=(max(5.0, rem_iter - 3.0) if rem_iter is not None else None),
            )
            usage = res.get("usage") or {}
            total_tokens += int(usage.get("total_tokens") or 0)
            entry["provider"] = res.get("provider_id")
            entry["model"] = res.get("served_model") or res.get("requested_model")
            entry["failover_used"] = bool(res.get("failover_used", False))
            entry["usage"] = usage
            if not res["content"]:
                raise ValueError(
                    f"模型 content 为空（finish_reason={res.get('finish_reason')}，reasoning={res.get('reasoning_content', '')[:160]}）"
                )
            payload = extract_json_payload(res["content"])
            if not isinstance(payload, dict):
                raise ValueError("JSON 顶层必须是对象")
            entry["plan"] = str(payload.get("plan") or "")
            staged = _prepare_batch_edits(
                root, allowed_map, payload, allow_noop=(baseline_rc == 0)
            )
        except Exception as exc:
            entry["status"] = "edit_rejected"
            entry["error"] = str(exc)
            iter_logs.append(entry)
            last_feedback = f"你的上一轮输出未通过校验，未写入磁盘：{exc}\n请修正格式与 search 匹配后重新输出完整 JSON。"
            if dry_run:
                break
            continue

        if dry_run:
            entry["status"] = "dry_run_valid"
            entry["staged_files"] = [rel for rel, _ in staged.values()]
            iter_logs.append(entry)
            changed_all.update(entry["staged_files"])
            passed = True
            break

        if not staged and baseline_rc == 0:
            entry["status"] = "passed"
            entry["written_files"] = []
            iter_logs.append(entry)
            final_rc = 0
            passed = True
            break

        written_rels: list[str] = []
        for target_p, (rel_show, new_txt) in staged.items():
            atomic_write_text(target_p, new_txt)
            written_rels.append(rel_show)
            changed_all.add(rel_show)

        entry["written_files"] = written_rels
        rem_chk = _rem_loop_sec()
        chk_to = min(check_timeout_sec, max(5, int(rem_chk - 2))) if rem_chk is not None else check_timeout_sec
        rc, out = _run_check_cmd(root, check_cmd, timeout_sec=chk_to)
        final_rc = rc
        final_out = out
        entry["check_returncode"] = rc
        entry["check_output_tail"] = out[-2000:] if len(out) > 2000 else out

        if rc == 0:
            entry["status"] = "passed"
            iter_logs.append(entry)
            passed = True
            break

        entry["status"] = "check_failed"
        iter_logs.append(entry)
        last_feedback = f"已写入 {', '.join(written_rels)}，但验收命令 `{check_cmd}` 返回退出码 {rc}：\n{out or '(无输出)'}"

    git_stat = ""
    if _is_git_repo(root):
        try:
            gp = _run_git(root, ["status", "--short"], timeout=15)
            git_stat = _decode_bytes(gp.stdout).strip()
        except (subprocess.TimeoutExpired, OSError) as exc:
            git_stat = f"(git status 不可用: {exc})"

    return {
        "status": "dry_run_ok" if (dry_run and passed) else ("passed" if passed else "failed"),
        "model": use_model,
        "tier": tier or cfg.default_tier,
        "workdir": str(root),
        "check_cmd": check_cmd,
        "baseline_returncode": baseline_rc,
        "iterations_used": len(iter_logs),
        "max_iters": max_iters,
        "changed_files": sorted(changed_all),
        "last_check_returncode": final_rc,
        "last_check_output": final_out,
        "git_status_short": git_stat,
        "total_tokens": total_tokens,
        "iterations": iter_logs,
    }


def run_worktree(
    *,
    action: str,
    repo: str,
    name: str,
    base_ref: str = "HEAD",
    force: bool = False,
) -> dict[str, Any]:
    repo_p = Path(repo).resolve()
    if not repo_p.is_dir() or not _is_git_repo(repo_p):
        raise ValueError(f"不是有效的 Git 仓库: {repo_p}")
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,48}", name):
        raise ValueError(f"非法的 worktree 名称: {name!r}（仅允许字母/数字/._-，长度 1..48）")

    wt_dir = repo_p / ".worktrees" / name
    branch = f"worker/{name}"

    if action == "create":
        if wt_dir.exists():
            raise FileExistsError(f"worktree 已存在: {wt_dir}")
        exclude_file = repo_p / ".git" / "info" / "exclude"
        if exclude_file.parent.is_dir():
            cur_ex = exclude_file.read_text(encoding="utf-8", errors="ignore") if exclude_file.exists() else ""
            if ".worktrees/" not in cur_ex.splitlines():
                prefix = "\n" if cur_ex and not cur_ex.endswith("\n") else ""
                atomic_write_text(exclude_file, cur_ex + prefix + ".worktrees/\n")

        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        proc = _run_git(repo_p, ["worktree", "add", "-b", branch, str(wt_dir), base_ref], timeout=30)
        if proc.returncode != 0:
            msg = (_decode_bytes(proc.stderr) or _decode_bytes(proc.stdout)).strip()
            raise RuntimeError(f"创建 worktree 失败: {msg}")
        return {
            "action": "create",
            "repo": str(repo_p),
            "worktree": str(wt_dir),
            "branch": branch,
            "base_ref": base_ref,
        }

    if action == "diff":
        if not wt_dir.is_dir():
            raise FileNotFoundError(f"worktree 不存在: {wt_dir}")
        st = _run_git(wt_dir, ["status", "--short"], timeout=15)
        df = _run_git(wt_dir, ["diff", "HEAD"], timeout=30)
        ut = _run_git(wt_dir, ["ls-files", "--others", "--exclude-standard"], timeout=15)
        untracked = [ln.strip() for ln in _decode_bytes(ut.stdout).splitlines() if ln.strip()]
        return {
            "action": "diff",
            "worktree": str(wt_dir),
            "status_short": _decode_bytes(st.stdout).strip(),
            "untracked_files": untracked,
            "diff": _decode_bytes(df.stdout),
        }

    if action == "cleanup":
        args_rm = ["worktree", "remove"]
        if force:
            args_rm.append("--force")
        args_rm.append(str(wt_dir))
        proc = _run_git(repo_p, args_rm, timeout=30)
        if proc.returncode != 0:
            msg = (_decode_bytes(proc.stderr) or _decode_bytes(proc.stdout)).strip()
            raise RuntimeError(f"移除 worktree 失败: {msg}")
        b_flag = "-D" if force else "-d"
        bp = _run_git(repo_p, ["branch", b_flag, branch], timeout=15)
        return {
            "action": "cleanup",
            "removed": str(wt_dir),
            "branch": branch,
            "branch_deleted": bp.returncode == 0,
            "branch_note": (_decode_bytes(bp.stdout) + _decode_bytes(bp.stderr)).strip(),
        }

    raise ValueError(f"不支持的 worktree 操作: {action}")


# ---------------------------------------------------------------------- MCP Server

MCP_TOOLS = [
    {
        "name": "worker_list_models",
        "description": "查询已配置的 OpenAI 兼容网关可用模型，并按配置里的 model_tiers 标注各模型所属的成本/能力档位。白名单只作用于声明它的那个网关。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "可选，指定配置中的提供商 ID"},
                "base_url": {"type": "string", "description": "可选，覆盖网关 base_url"},
                "max_response_chars": {"type": "integer", "description": "可选，覆盖本次 MCP 回传字符预算上限（默认 4500）"},
            },
        },
    },
    {
        "name": "worker_ask",
        "description": "向子模型派发单轮轻/中量文本或代码分析任务（高难度架构/复杂排查禁派）。支持通过 files / file_ranges 让后台进程直接读取本地大文件并带行号发给子模型，父模型上下文零污染。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "具体任务提示词"},
                "system": {"type": "string", "description": "可选系统指令"},
                "files": {"type": "array", "items": {"type": "string"}, "description": "可选，后台直接读取的本地文件路径列表（支持 'path/file.h:1-800' 或 'path/file.h:801-' 行范围切片）"},
                "file_ranges": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "max_lines": {"type": "integer"},
                        },
                        "required": ["path"],
                    },
                    "description": "可选，结构化文件与行号范围列表（先按行切片再计字节预算）",
                },
                "root": {"type": "string", "description": "可选，解析 files 相对路径的根目录（传此项时强制禁止越界读取）"},
                "max_total_bytes": {"type": "integer", "description": "可选，所有附件合计字节上限（默认 240000）"},
                "provider": {"type": "string", "description": "可选，指定配置中的提供商 ID"},
                "tier": {"type": "string", "description": "可选，按上级路由档位派发（如 low / mid / high），自动按首选+备用顺序故障转移"},
                "model": {"type": "string", "description": "可选子模型 ID（支持 provider::model 跨源直连；默认直连不切备，除非配置开启 explicit_model_failover 或传 allow_failover=true）"},
                "allow_failover": {"type": "boolean", "description": "可选，单次覆盖是否允许自动切备"},
                "temperature": {"type": "number", "description": "采样温度，默认 0.2"},
                "max_response_chars": {"type": "integer", "description": "可选，覆盖本次 MCP 回传字符预算上限（默认 4500）"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "worker_audit",
        "description": "把代码文件、目录或 git diff 派给子模型并发初筛审计，返回结构化 JSON 问题列表供父模型复核。默认用低价中等能力模型，必要时可指定中价中等能力模型。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {"type": "array", "items": {"type": "string"}, "description": "待审计文件或目录列表"},
                "root": {"type": "string", "description": "工作区根目录（用于解析相对路径和 git diff）"},
                "git_diff": {"type": "boolean", "description": "是否自动纳入 git diff --name-only HEAD 变动文件"},
                "extensions": {"type": "array", "items": {"type": "string"}, "description": "可选，仅审计指定后缀如 ['.py', '.ts']"},
                "checklist": {"type": "array", "items": {"type": "string"}, "description": "可选，自定义审计清单条目"},
                "tier": {"type": "string", "description": "可选，按上级路由档位派发（如 low / mid），自动跨源容灾与冷却跳过"},
                "model": {"type": "string", "description": "可选子模型 ID（支持 provider::model，默认直连不切备）"},
                "provider": {"type": "string", "description": "可选，指定配置中的提供商 ID"},
                "allow_failover": {"type": "boolean", "description": "可选，单次覆盖是否允许自动切备"},
                "max_workers": {"type": "integer", "description": "并发数（1..6，默认 3）"},
                "output_path": {"type": "string", "description": "可选，将报告写入 .json 或 .md 文件"},
                "max_response_chars": {"type": "integer", "description": "可选，覆盖本次 MCP 回传字符预算上限（默认 4500）"},
            },
        },
    },
    {
        "name": "worker_compile_loop",
        "description": "在隔离工作目录（先用 worker_worktree 建分支）执行『改代码 -> 跑验收命令 -> 错误回传重试』闭环，仅限 allowed_files 白名单。简单修错用低价中等能力模型，中等局部联动用中价中等能力模型；高难度任务禁派，由父模型亲做。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {"type": "string", "description": "工作目录（建议为 git worktree 隔离路径）"},
                "allowed_files": {"type": "array", "items": {"type": "string"}, "description": "允许子模型修改的相对路径白名单"},
                "task": {"type": "string", "description": "明确的任务契约、接口约束与禁止事项"},
                "check_cmd": {"type": "string", "description": "确定性验收命令（如 pytest / cmake --build / npm run build）"},
                "max_iters": {"type": "integer", "description": "最大修复轮次（1..8，默认 3）"},
                "tier": {"type": "string", "description": "可选，按上级路由档位派发（如 low / mid），自动跨源故障转移"},
                "model": {"type": "string", "description": "可选子模型 ID（支持 provider::model，默认直连不切备）"},
                "provider": {"type": "string", "description": "可选，指定配置中的提供商 ID"},
                "allow_failover": {"type": "boolean", "description": "可选，单次覆盖是否允许自动切备"},
                "dry_run": {"type": "boolean", "description": "若为 true，只校验模型方案不写盘"},
                "baseline_check": {"type": "boolean", "description": "是否在首轮前先跑一次基线 check_cmd（默认 true）"},
                "max_response_chars": {"type": "integer", "description": "可选，覆盖本次 MCP 回传字符预算上限（默认 4500）"},
            },
            "required": ["workdir", "allowed_files", "task", "check_cmd"],
        },
    },
    {
        "name": "worker_worktree",
        "description": "管理用于隔离外部子模型改动的 Git worktree（create 创建 .worktrees/<name> / diff 查看待审差异 / cleanup 清理）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "diff", "cleanup"]},
                "repo": {"type": "string", "description": "主 Git 仓库根目录"},
                "name": {"type": "string", "description": "worktree 任务名（字母/数字/._-）"},
                "base_ref": {"type": "string", "description": "create 时的基线分支/提交，默认 HEAD"},
                "force": {"type": "boolean", "description": "cleanup 时是否强制移除未提交改动"},
                "max_response_chars": {"type": "integer", "description": "可选，覆盖本次 MCP 回传字符预算上限（默认 4500）"},
            },
            "required": ["action", "repo", "name"],
        },
    },
    {
        "name": "dispatch_subproject_task",
        "description": "派发受控自治子代理任务：自动隔离 worktree，在内部完成『自主只读探索 -> 白名单精确改码 -> 验收命令循环修复』多步闭环，全量 diff/日志落盘至 .llm-worker/runs/，只向父模型返回 <=1500 Token 精简交接摘要。高难度架构重构或高风险代码严禁下放。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "清晰的任务契约、接口约束与验收标准"},
                "repo": {"type": "string", "description": "主 Git 仓库根目录（默认自动创建隔离 .worktrees/<name>）"},
                "workdir": {"type": "string", "description": "可选，已有隔离工作目录（传此项时不自动新建 worktree）"},
                "allowed_files": {"type": "array", "items": {"type": "string"}, "description": "允许写入的精确相对路径白名单"},
                "allowed_globs": {"type": "array", "items": {"type": "string"}, "description": "允许写入的相对通配符白名单（如 ['src/foo/*.py', 'tests/test_*.py']）"},
                "check_cmd": {"type": "string", "description": "确定性验收命令（如 pytest / npm test）"},
                "tier": {"type": "string", "description": "可选主执行档位（如 low / mid），单步请求遇 429/5xx/断连时同档位自动横向切备"},
                "fallback_tier": {"type": "string", "description": "可选纵向升档目标档位（如 mid），逻辑受阻时自动升档一次（禁自动下放的高价档除外）"},
                "model": {"type": "string", "description": "可选主执行子模型 ID（支持 provider::model，默认直连不切备）"},
                "fallback_model": {"type": "string", "description": "可选同级/中价备援模型 ID（支持 provider::model），首模型受阻时自动升档一次（禁高价档）"},
                "provider": {"type": "string", "description": "可选，指定配置中的提供商 ID"},
                "allow_failover": {"type": "boolean", "description": "可选，单次覆盖是否允许同档位自动切备"},
                "max_steps": {"type": "integer", "description": "最大自治步数（1..24，默认 14）"},
                "max_tokens_budget": {"type": "integer", "description": "子代理单任务 Token 上限（默认 120000）"},
                "wall_timeout_sec": {"type": "integer", "description": "子代理墙钟超时秒数（默认 300）"},
                "auto_worktree": {"type": "boolean", "description": "传 repo 时是否自动创建隔离 worktree（写任务默认 true）"},
                "worktree_name": {"type": "string", "description": "可选自定义 worktree 名称"},
                "base_ref": {"type": "string", "description": "创建 worktree 时的基准提交/分支，默认 HEAD"},
                "protocol": {"type": "string", "enum": ["auto", "tools", "json"], "description": "子代理工具协议（默认 auto：支持原生 tools 则用之，400 自动回退 JSON 动作模式）"},
                "baseline_check": {"type": "boolean", "description": "是否首步前跑基线 check_cmd（默认 true）"},
                "dry_run": {"type": "boolean", "description": "若为 true，只校验写盘不真正落盘"},
                "read_only": {"type": "boolean", "description": "若为 true，以纯只读探索子代理运行（无需写白名单）"},
                "max_response_chars": {"type": "integer", "description": "可选，覆盖 MCP 回传字符预算上限（默认 4500）"},
            },
            "required": ["task"],
        },
    },
]


def _dispatch_mcp_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "worker_list_models":
        cfg = resolve_config(provider=args.get("provider"), base_url=args.get("base_url"), require_model=False)
        return list_models(cfg)

    mcp_budget = _get_mcp_total_timeout_sec()

    if name == "worker_ask":
        allow_fo = args.get("allow_failover") if "allow_failover" in args else None
        req_timeout = int(args["timeout_sec"]) if args.get("timeout_sec") is not None else None
        cfg = resolve_config(
            provider=args.get("provider"),
            model=args.get("model"),
            tier=args.get("tier"),
            allow_failover=allow_fo,
            timeout_sec=req_timeout,
        )
        temp_arg = float(args["temperature"]) if args.get("temperature") is not None else None
        return run_ask(
            cfg,
            prompt=str(args["prompt"]),
            system=args.get("system"),
            model=args.get("model"),
            tier=args.get("tier"),
            allow_failover=allow_fo,
            temperature=temp_arg,
            files=[str(x) for x in (args.get("files") or [])],
            file_ranges=args.get("file_ranges"),
            root=args.get("root"),
            max_total_bytes=args.get("max_total_bytes"),
            total_timeout_sec=mcp_budget,
        )

    if name == "worker_audit":
        allow_fo = args.get("allow_failover") if "allow_failover" in args else None
        cfg = resolve_config(
            provider=args.get("provider"),
            model=args.get("model"),
            tier=args.get("tier"),
            allow_failover=allow_fo,
        )
        return run_audit(
            cfg,
            files=[str(x) for x in (args.get("files") or [])],
            root=args.get("root"),
            git_diff=bool(args.get("git_diff", False)),
            extensions=args.get("extensions"),
            checklist=args.get("checklist"),
            model=args.get("model"),
            tier=args.get("tier"),
            allow_failover=allow_fo,
            max_workers=args.get("max_workers"),
            output_path=args.get("output_path"),
            total_timeout_sec=mcp_budget,
        )

    if name == "worker_compile_loop":
        allow_fo = args.get("allow_failover") if "allow_failover" in args else None
        cfg = resolve_config(
            provider=args.get("provider"),
            model=args.get("model"),
            tier=args.get("tier"),
            allow_failover=allow_fo,
        )
        return run_compile_loop(
            cfg,
            workdir=str(args["workdir"]),
            allowed_files=[str(x) for x in (args.get("allowed_files") or [])],
            task=str(args["task"]),
            check_cmd=str(args["check_cmd"]),
            max_iters=int(args.get("max_iters", 3)),
            model=args.get("model"),
            tier=args.get("tier"),
            allow_failover=allow_fo,
            dry_run=bool(args.get("dry_run", False)),
            baseline_check=bool(args.get("baseline_check", True)),
            total_timeout_sec=mcp_budget,
        )

    if name == "worker_worktree":
        return run_worktree(
            action=str(args["action"]),
            repo=str(args["repo"]),
            name=str(args["name"]),
            base_ref=str(args.get("base_ref") or "HEAD"),
            force=bool(args.get("force", False)),
        )

    if name == "dispatch_subproject_task":
        import llm_worker_agent
        allow_fo = args.get("allow_failover") if "allow_failover" in args else None
        cfg = resolve_config(
            provider=args.get("provider"),
            model=args.get("model"),
            tier=args.get("tier"),
            allow_failover=allow_fo,
        )
        return llm_worker_agent.dispatch_subproject_task(
            cfg,
            task=str(args["task"]),
            workdir=args.get("workdir"),
            repo=args.get("repo"),
            allowed_files=[str(x) for x in (args.get("allowed_files") or [])],
            allowed_globs=[str(x) for x in (args.get("allowed_globs") or [])],
            check_cmd=args.get("check_cmd"),
            model=args.get("model"),
            tier=args.get("tier"),
            fallback_model=args.get("fallback_model"),
            fallback_tier=args.get("fallback_tier"),
            allow_failover=allow_fo,
            max_steps=int(args.get("max_steps", 14)),
            max_tokens_budget=int(args.get("max_tokens_budget", 120000)),
            wall_timeout_sec=int(args.get("wall_timeout_sec", min(300, max(60, mcp_budget - 30)))),
            baseline_check=bool(args.get("baseline_check", True)),
            dry_run=bool(args.get("dry_run", False)),
            read_only=bool(args.get("read_only", False)),
            auto_worktree=args.get("auto_worktree"),
            worktree_name=args.get("worktree_name"),
            base_ref=str(args.get("base_ref") or "HEAD"),
            protocol=str(args.get("protocol") or "auto"),
        )

    raise ValueError(f"未知工具: {name}")


def run_mcp_server() -> int:
    global _IN_MCP_SERVER
    _IN_MCP_SERVER = True
    write_lock = threading.Lock()
    closed = threading.Event()
    _log_mcp(f"mcp start version=2.1.1 budget={_get_mcp_total_timeout_sec()}s")

    def _send(obj: dict[str, Any]) -> None:
        if closed.is_set():
            return
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with write_lock:
            if closed.is_set():
                return
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                closed.set()
                _log_mcp(f"mcp stdout closed: {exc}")

    def _ok(req_id: Any, result: Any) -> None:
        _send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _err(req_id: Any, code: int, msg: str) -> None:
        _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": msg}})

    def _handle(req: dict[str, Any]) -> None:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        is_notif = req_id is None

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2024-11-05"
                _ok(req_id, {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "llm-worker", "version": "2.1.1"},
                    "instructions": (
                        "External low/mid-tier sub-agent delegation bridge for offloading "
                        "large-file reading/extraction (worker_ask), parallel static audits "
                        "(worker_audit), and isolated bounded edits/tests (dispatch_subproject_task) "
                        "to save parent context and tokens. Prefer over native spawn_agent for "
                        "low/mid-complexity tasks; inspect schemas via ALL_TOOLS."
                    ),
                })
            elif method == "notifications/initialized":
                return
            elif method == "notifications/cancelled":
                _log_mcp(f"mcp cancelled id={params.get('requestId')} reason={params.get('reason')}")
                return
            elif method == "ping":
                _ok(req_id, {})
            elif method == "tools/list":
                _ok(req_id, {"tools": MCP_TOOLS})
            elif method == "tools/call":
                tool_name = params.get("name")
                tool_args = params.get("arguments") or {}
                t_call0 = time.monotonic()
                _log_mcp(f"mcp recv id={req_id} tool={tool_name} budget={_get_mcp_total_timeout_sec()}s")
                try:
                    res = _dispatch_mcp_tool(str(tool_name), tool_args)
                    max_chars = tool_args.get("max_response_chars")
                    if max_chars is None:
                        try:
                            cfg_budget = resolve_config(provider=tool_args.get("provider"), require_model=False)
                            max_chars = cfg_budget.max_mcp_response_chars
                        except Exception:
                            max_chars = int(os.environ.get("LLM_WORKER_MAX_MCP_CHARS") or 4500)
                    try:
                        import llm_worker_agent
                        base_dir = tool_args.get("workdir") or tool_args.get("repo") or tool_args.get("root")
                        text = llm_worker_agent.compact_mcp_response(
                            str(tool_name),
                            res,
                            max_chars=int(max_chars),
                            artifact_base_dir=base_dir,
                        )
                    except ImportError:
                        text = json.dumps(res, ensure_ascii=False, indent=2)
                    _log_mcp(f"mcp done id={req_id} tool={tool_name} ok=true elapsed={time.monotonic() - t_call0:.2f}s chars={len(text)}")
                    _ok(req_id, {"content": [{"type": "text", "text": text}]})
                except Exception as exc:
                    _log_mcp(f"mcp done id={req_id} tool={tool_name} ok=false elapsed={time.monotonic() - t_call0:.2f}s err={str(exc)[:180]}")
                    _ok(req_id, {
                        "content": [{"type": "text", "text": f"工具执行失败: {exc}"}],
                        "isError": True,
                    })
            else:
                if not is_notif:
                    _err(req_id, -32601, f"method not found: {method}")
        except Exception as exc:
            if not is_notif:
                _err(req_id, -32603, str(exc))

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    futures: list[concurrent.futures.Future[Any]] = []
    still_count = 0
    try:
        for raw_line in sys.stdin:
            if closed.is_set():
                break
            futures = [f for f in futures if not f.done()]
            s = raw_line.strip()
            if not s:
                continue
            try:
                req = json.loads(s)
            except Exception as exc:
                _log_mcp(f"invalid json line: {exc}")
                continue
            if not isinstance(req, dict):
                _log_mcp("ignored non-object jsonrpc payload")
                continue
            if req.get("method") == "tools/call":
                futures.append(pool.submit(_handle, req))
            else:
                _handle(req)
    except Exception as exc:
        _log_mcp(f"mcp stdin error: {exc}")
    finally:
        pending = [f for f in futures if not f.done()]
        _log_mcp(f"mcp stdin eof closed={closed.is_set()} pending={len(pending)}")
        if pending and not closed.is_set():
            _, still = concurrent.futures.wait(pending, timeout=10.0)
            still_count = len(still)
        else:
            still_count = len(pending)
        if still_count:
            _log_mcp(f"mcp shutdown with {still_count} still-running calls")
        pool.shutdown(wait=False, cancel_futures=True)
        _log_mcp("mcp exit")
        if still_count and __name__ == "__main__":
            try:
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(0)
    return 0


# ---------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="llm_worker",
        description="父模型–子模型调度桥：把轻/中等任务派给外部子模型（CLI + MCP）",
    )
    ap.add_argument("--mcp", action="store_true", help="以 MCP stdio 服务器模式运行")
    ap.add_argument("--provider", help="选择配置中的提供商 ID（默认使用 active_provider）")
    ap.add_argument("--tier", help="按上级路由档位派发（如 low / mid / high），自动跨源故障转移")
    ap.add_argument(
        "--model",
        help="覆盖默认子模型 ID（支持 provider::model 跨源直连；默认直连不切备）",
    )
    fo_group = ap.add_mutually_exclusive_group()
    fo_group.add_argument("--allow-failover", dest="allow_failover", action="store_true", default=None, help="强制允许本次调用故障自动切备")
    fo_group.add_argument("--no-failover", dest="allow_failover", action="store_false", help="强制禁用本次调用故障自动切备（严格直连）")
    ap.add_argument("--base-url", help="覆盖 OpenAI 兼容网关 base_url")
    ap.add_argument("--api-key", help="覆盖 API key（建议改用环境变量或 key 文件）")
    ap.add_argument("--key-file", help="API key 文件路径")
    ap.add_argument("--timeout", type=int, help="单次请求超时秒数")

    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("models", help="列出当前网关可用模型与默认配置")

    prb = sub.add_parser("probe", help="探测网关可用模型及对应参数（可选深度实测）")
    prb.add_argument("--deep", action="store_true", help="发送极短探针请求实测模型参数兼容性与延迟")
    prb.add_argument("--model", dest="probe_models", action="append", help="深度探测指定模型 ID（可重复）")
    prb.add_argument("--no-json-test", action="store_true", help="深度探测时跳过 json_object 模式测试")
    prb.add_argument("--no-tool-test", action="store_true", help="深度探测时跳过 Tool Calling 支持测试")

    ui = sub.add_parser("ui", help="启动本地 Web 可视化配置界面（提供商、模型参数与一键探测）")
    ui.add_argument("--port", type=int, default=0, help="监听端口（默认 0 自动分配空闲端口）")
    ui.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    ui.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    ui.add_argument("--config", dest="config_path", help="指定要编辑的配置文件路径")

    ask = sub.add_parser("ask", help="向子模型派发单轮问答/代码分析任务（支持本地直接读文件，父上下文零污染）")
    ask.add_argument("prompt", nargs="?", help="任务提示词（省略时传 - 从 stdin 读取）")
    ask.add_argument("--system", help="可选系统指令")
    ask.add_argument("--file", dest="ask_files", action="append", help="后台读取的本地文件（可重复，支持 path:start-end 切片）")
    ask.add_argument("--root", dest="ask_root", help="解析 --file 相对路径的根目录（禁止越界）")
    ask.add_argument("--max-total-bytes", type=int, help="所有附件合计字节上限（默认 240000）")
    ask.add_argument("--temperature", type=float, default=None)
    ask.add_argument("--tier", dest="sub_tier", help="可选，按上级路由档位派发")
    ask.add_argument("--model", dest="sub_model", help="可选，覆盖子模型 ID（支持 provider::model）")

    aud = sub.add_parser("audit", help="并发派发静态审计初筛")
    aud.add_argument("files", nargs="*", help="待审计的文件或目录")
    aud.add_argument("--root", help="基准根目录（默认 cwd）")
    aud.add_argument("--git-diff", action="store_true", help="自动加入 git diff --name-only HEAD 文件")
    aud.add_argument("--ext", action="append", help="仅审计指定后缀（可重复，如 --ext .py）")
    aud.add_argument("--rule", action="append", help="自定义审计清单条目（可重复）")
    aud.add_argument("--workers", type=int, help="并发数（1..6）")
    aud.add_argument("--output", help="输出报告路径（.json 或 .md）")
    aud.add_argument("--tier", dest="sub_tier", help="可选，按上级路由档位派发")
    aud.add_argument("--model", dest="sub_model", help="可选，覆盖子模型 ID（支持 provider::model）")

    cl = sub.add_parser("compile-loop", help="在白名单与隔离目录中运行『改代码 -> 验收命令』闭环")
    cl.add_argument("--workdir", required=True, help="目标工作目录（建议 git worktree）")
    cl.add_argument("--allow", action="append", required=True, help="允许修改的相对路径（可重复）")
    cl.add_argument("--task", required=True, help="任务契约与约束描述")
    cl.add_argument("--check", required=True, help="验收命令（如 pytest / cmake --build）")
    cl.add_argument("--max-iters", type=int, default=3)
    cl.add_argument("--dry-run", action="store_true", help="只校验模型输出的补丁，不落盘")
    cl.add_argument("--no-baseline", action="store_true", help="跳过首轮前的基线 check")
    cl.add_argument("--tier", dest="sub_tier", help="可选，按上级路由档位派发")
    cl.add_argument("--model", dest="sub_model", help="可选，覆盖子模型 ID（支持 provider::model）")

    ag = sub.add_parser("agent", help="派发受控自治子代理（自主只读探索 -> 白名单改码 -> 验收循环，产物落盘）")
    ag.add_argument("--repo", help="主 Git 仓库根目录（写任务默认自动创建隔离 worktree）")
    ag.add_argument("--workdir", help="已有隔离工作目录（传此项时不自动新建 worktree）")
    ag.add_argument("--allow", action="append", help="允许写入的相对路径白名单（可重复）")
    ag.add_argument("--allow-glob", action="append", help="允许写入的相对通配符白名单（可重复，如 'src/*.py'）")
    ag.add_argument("--task", required=True, help="任务契约与验收标准")
    ag.add_argument("--check", help="确定性验收命令（如 pytest / cmake --build）")
    ag.add_argument("--max-steps", type=int, default=14, help="最大步数（1..24，默认 14）")
    ag.add_argument("--max-tokens-budget", type=int, default=120000, help="Token 预算上限（默认 120000）")
    ag.add_argument("--wall-timeout", type=int, default=300, help="墙钟超时秒数（默认 300）")
    ag.add_argument("--tier", dest="sub_tier", help="可选主执行档位（如 low / mid）")
    ag.add_argument("--fallback-tier", help="可选纵向升档目标档位（如 mid），逻辑受阻时自动升档一次")
    ag.add_argument("--fallback-model", help="可选中价备援模型 ID（支持 provider::model），受阻时自动升档一次")
    ag.add_argument("--protocol", choices=["auto", "tools", "json"], default="auto", help="子代理工具协议")
    ag.add_argument("--worktree-name", help="可选自定义 worktree 名称")
    ag.add_argument("--base", default="HEAD", help="创建 worktree 时的基准提交/分支")
    ag.add_argument("--no-worktree", action="store_true", help="传 --repo 时不自动创建 worktree")
    ag.add_argument("--dry-run", action="store_true", help="只校验改码不真正落盘")
    ag.add_argument("--read-only", action="store_true", help="纯只读探索模式（禁止写盘）")
    ag.add_argument("--no-baseline", action="store_true", help="跳过首步前的基线 check")
    ag.add_argument("--model", dest="sub_model", help="可选，覆盖子模型 ID")

    wt = sub.add_parser("worktree", help="Git worktree 隔离辅助")
    wt.add_argument("action", choices=["create", "diff", "cleanup"])
    wt.add_argument("--repo", required=True, help="Git 仓库根目录")
    wt.add_argument("--name", required=True, help="worktree 任务名")
    wt.add_argument("--base", default="HEAD", help="create 时的基准提交/分支")
    wt.add_argument("--force", action="store_true", help="cleanup 时强制清理")

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.mcp:
        return run_mcp_server()
    if not args.cmd:
        ap.print_help()
        return 2

    try:
        if args.cmd == "worktree":
            out = run_worktree(
                action=args.action,
                repo=args.repo,
                name=args.name,
                base_ref=args.base,
                force=args.force,
            )
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "ui":
            try:
                import llm_worker_ui
            except ImportError as exc:
                raise RuntimeError(f"找不到 llm_worker_ui.py（需与 llm_worker.py 同目录）: {exc}") from exc
            return llm_worker_ui.run_ui_server(
                host=args.host,
                port=args.port,
                open_browser=not args.no_browser,
                config_path=args.config_path,
            )

        effective_model = getattr(args, "sub_model", None) or args.model
        effective_tier = getattr(args, "sub_tier", None) or args.tier
        cfg = resolve_config(
            provider=args.provider,
            model=effective_model,
            tier=effective_tier,
            allow_failover=args.allow_failover,
            base_url=args.base_url,
            api_key=args.api_key,
            key_file=args.key_file,
            timeout_sec=args.timeout,
            require_model=args.cmd not in ("models", "probe"),
        )

        if args.cmd == "models":
            print(json.dumps(list_models(cfg), ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "probe":
            discovered = probe_provider_models(
                cfg.base_url,
                cfg.api_key,
                timeout_sec=min(cfg.timeout_sec, 30),
                extra_headers=cfg.extra_headers,
            )
            if args.deep:
                seed_map = {m["id"]: m["params"] for m in discovered["models"]}
                target_ids = args.probe_models or (
                    [cfg.default_model] if cfg.default_model else [m["id"] for m in discovered["models"][:5]]
                )
                discovered["deep_probe"] = probe_models_batch(
                    cfg.base_url,
                    cfg.api_key,
                    target_ids,
                    timeout_sec=min(cfg.timeout_sec, 30),
                    extra_headers=cfg.extra_headers,
                    test_json_mode=not args.no_json_test,
                    test_tool_calling=not args.no_tool_test,
                    seed_map=seed_map,
                )
            print(json.dumps(discovered, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "ask":
            prompt = args.prompt
            if not prompt or prompt == "-":
                prompt = sys.stdin.read().strip()
            if not prompt:
                raise ValueError("prompt 不能为空")
            res = run_ask(
                cfg,
                prompt=prompt,
                system=args.system,
                model=effective_model,
                tier=effective_tier,
                allow_failover=args.allow_failover,
                temperature=args.temperature,
                files=args.ask_files or [],
                root=args.ask_root,
                max_total_bytes=args.max_total_bytes,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "audit":
            res = run_audit(
                cfg,
                files=args.files,
                root=args.root,
                git_diff=args.git_diff,
                extensions=args.ext,
                checklist=args.rule,
                model=effective_model,
                tier=effective_tier,
                allow_failover=args.allow_failover,
                max_workers=args.workers,
                output_path=args.output,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["counts"]["files_error"] == 0 else 1

        if args.cmd == "compile-loop":
            res = run_compile_loop(
                cfg,
                workdir=args.workdir,
                allowed_files=args.allow,
                task=args.task,
                check_cmd=args.check,
                max_iters=args.max_iters,
                model=effective_model,
                tier=effective_tier,
                allow_failover=args.allow_failover,
                dry_run=args.dry_run,
                baseline_check=not args.no_baseline,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["status"] in ("passed", "dry_run_ok") else 1

        if args.cmd == "agent":
            try:
                import llm_worker_agent
            except ImportError as exc:
                raise RuntimeError(f"找不到 llm_worker_agent.py（需与 llm_worker.py 同目录）: {exc}") from exc
            res = llm_worker_agent.dispatch_subproject_task(
                cfg,
                task=args.task,
                workdir=args.workdir,
                repo=args.repo,
                allowed_files=args.allow or [],
                allowed_globs=args.allow_glob or [],
                check_cmd=args.check,
                model=effective_model,
                tier=effective_tier,
                fallback_model=args.fallback_model,
                fallback_tier=args.fallback_tier,
                allow_failover=args.allow_failover,
                max_steps=args.max_steps,
                max_tokens_budget=args.max_tokens_budget,
                wall_timeout_sec=args.wall_timeout,
                baseline_check=not args.no_baseline,
                dry_run=args.dry_run,
                read_only=args.read_only,
                auto_worktree=False if args.no_worktree else None,
                worktree_name=args.worktree_name,
                base_ref=args.base,
                protocol=args.protocol,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["status"] in ("passed", "dry_run_ok", "completed") else 1

    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
