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
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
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

SKILL_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SKILL_DIR / "config.json"
USER_CONFIG_PATH = Path(os.environ.get("LLM_WORKER_CONFIG") or (Path.home() / ".config" / "llm-worker" / "config.json")).expanduser()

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
class WorkerConfig:
    base_url: str
    api_key: str
    default_model: str
    allowed_models: tuple[str, ...]
    timeout_sec: int
    max_concurrency: int
    max_file_bytes: int
    model_tiers: tuple[tuple[str, str, tuple[str, ...]], ...] = ()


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
    user_cfg: dict[str, Any],
    skill_cfg: dict[str, Any],
) -> tuple[str, ...]:
    """Pick the model whitelist that applies to `resolved_url`.

    A whitelist is bound to the endpoint declared next to it in the same config file:
    point the bridge at a different gateway and it stops applying, so unrelated provider
    model names are never rejected by accident. A whitelist declared without a
    `base_url` is treated as an explicit opt-in for whatever endpoint is in use.
    User config wins over the shipped template.
    """
    for source_name, cfg in (
        (str(USER_CONFIG_PATH), user_cfg),
        (str(DEFAULT_CONFIG_PATH), skill_cfg),
    ):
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


def resolve_config(
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    key_file: str | None = None,
    timeout_sec: int | None = None,
) -> WorkerConfig:
    """Resolve config with precedence: explicit args > env > user config > skill default config."""
    skill_cfg = _load_json_file(DEFAULT_CONFIG_PATH, required=False)
    user_cfg = _load_json_file(USER_CONFIG_PATH, required=False)
    merged: dict[str, Any] = {**skill_cfg, **user_cfg}

    raw_url = (
        (base_url or "").strip()
        or os.environ.get("LLM_WORKER_BASE_URL", "").strip()
        or str(merged.get("base_url") or "").strip()
    )
    if not raw_url:
        raise ValueError(
            "未配置 base_url：请设置环境变量 LLM_WORKER_BASE_URL、传入 --base-url，"
            "或在用户配置文件中填写 base_url"
        )
    resolved_url = _validate_base_url(raw_url)
    allowed_models = _resolve_whitelist(resolved_url, user_cfg, skill_cfg)

    resolved_model = (
        (model or "").strip()
        or os.environ.get("LLM_WORKER_MODEL", "").strip()
        or str(merged.get("default_model") or "").strip()
    )
    if not resolved_model:
        raise ValueError(
            "未配置模型：请在调用时传 --model、设置环境变量 LLM_WORKER_MODEL，"
            "或在配置文件中填写 default_model"
        )
    _enforce_allowed_model(resolved_model, allowed_models)

    resolved_timeout = int(
        timeout_sec
        if timeout_sec is not None
        else (os.environ.get("LLM_WORKER_TIMEOUT_SEC") or merged.get("timeout_sec") or 120)
    )
    if resolved_timeout <= 0:
        raise ValueError(f"timeout_sec 必须大于 0，当前为 {resolved_timeout}")

    max_conc = max(1, min(8, int(merged.get("max_concurrency") or 3)))
    max_bytes = max(4096, int(merged.get("max_file_bytes") or 160000))

    env_key_name = str(merged.get("api_key_env") or "LLM_WORKER_API_KEY").strip()
    resolved_key = (
        (api_key or "").strip()
        or (os.environ.get(env_key_name, "") if env_key_name else "").strip()
        or os.environ.get("LLM_WORKER_API_KEY", "").strip()
        or str(merged.get("api_key") or "").strip()
    )
    if not resolved_key:
        kf_raw = (
            (key_file or "").strip()
            or os.environ.get("LLM_WORKER_KEY_FILE", "").strip()
            or str(merged.get("api_key_file") or "").strip()
        )
        if kf_raw:
            kf = Path(kf_raw).expanduser()
            if not kf.is_file():
                raise FileNotFoundError(
                    f"找不到 API key 文件: {kf}；请检查网关密钥或设置环境变量 LLM_WORKER_API_KEY"
                )
            resolved_key = kf.read_text(encoding="utf-8", errors="replace").strip()

    if not resolved_key:
        raise ValueError("未能获取 API key：请传入 --api-key、设置 LLM_WORKER_API_KEY 或配置 api_key_file")

    return WorkerConfig(
        base_url=resolved_url,
        api_key=resolved_key,
        default_model=resolved_model,
        allowed_models=allowed_models,
        timeout_sec=resolved_timeout,
        max_concurrency=max_conc,
        max_file_bytes=max_bytes,
        model_tiers=_normalize_model_tiers(merged.get("model_tiers")),
    )


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _urlopen_for(url: str, req: urllib.request.Request, timeout: int):
    # Bypass system HTTP proxies for loopback gateways so 127.0.0.1 calls never get hijacked.
    if _is_loopback_url(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def http_json(
    cfg: WorkerConfig,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = cfg.base_url + path
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Accept": "application/json",
    }
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with _urlopen_for(url, req, cfg.timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        hint = ""
        if exc.code == 401:
            hint = "（请核对 API key / api_key_file 配置）"
        elif exc.code == 429:
            hint = "（触发上游限流，请降低并发或换模型）"
        raise RuntimeError(f"HTTP {exc.code} 请求 {path} 失败{hint}: {err_body}") from exc
    except urllib.error.URLError as exc:
        extra = ""
        if _is_loopback_url(url):
            extra = "；请确认本地网关已启动且 base_url 可达"
        raise RuntimeError(f"无法连接到 {url}: {exc.reason}{extra}") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"请求 {url} 超时（>{cfg.timeout_sec}s）") from exc

    try:
        parsed = json.loads(raw)
    except Exception as exc:
        raise RuntimeError(f"接口 {path} 返回了非 JSON 内容: {raw[:240]}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"接口 {path} 返回顶层非 JSON 对象")
    return parsed


def chat_completion(
    cfg: WorkerConfig,
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = 4096,
) -> dict[str, Any]:
    use_model = (model or cfg.default_model).strip()
    _enforce_allowed_model(use_model, cfg.allowed_models)
    body: dict[str, Any] = {
        "model": use_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    resp = http_json(cfg, "/chat/completions", method="POST", payload=body)
    choices = resp.get("choices") or []
    if not choices or not isinstance(choices, list):
        raise RuntimeError(f"模型响应缺少 choices: {json.dumps(resp, ensure_ascii=False)[:300]}")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "\n".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    content_str = (content or "").strip()
    return {
        "requested_model": use_model,
        "served_model": resp.get("model") or use_model,
        "content": content_str,
        "reasoning_content": (msg.get("reasoning_content") or "").strip(),
        "finish_reason": choices[0].get("finish_reason"),
        "usage": resp.get("usage") or {},
    }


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
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", "-C", str(repo), *args],
        capture_output=True,
        timeout=timeout,
    )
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


def list_models(cfg: WorkerConfig) -> dict[str, Any]:
    data = http_json(cfg, "/models", method="GET")
    raw_models = data.get("data") or []
    all_ids = sorted(
        {str(m.get("id")).strip() for m in raw_models if isinstance(m, dict) and m.get("id")}
    )
    tier_map = _tier_of(cfg)
    tiers = [
        {"tier": key, "label": label, "models": list(models)}
        for key, label, models in cfg.model_tiers
    ]
    if cfg.allowed_models:
        raw_set = set(all_ids)
        visible_ids = [m for m in cfg.allowed_models if m in raw_set]
        return {
            "base_url": cfg.base_url,
            "default_model": cfg.default_model,
            "allowed_models": list(cfg.allowed_models),
            "tiers": tiers,
            "model_tier_labels": {m: tier_map[m] for m in visible_ids if m in tier_map},
            "count": len(visible_ids),
            "models": visible_ids,
            "unavailable_allowed_models": [m for m in cfg.allowed_models if m not in raw_set],
            "filtered_out_count": len([m for m in all_ids if m not in cfg.allowed_models]),
        }
    return {
        "base_url": cfg.base_url,
        "default_model": cfg.default_model,
        "tiers": tiers,
        "model_tier_labels": {m: tier_map[m] for m in all_ids if m in tier_map},
        "count": len(all_ids),
        "models": all_ids,
    }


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
    max_workers: int | None = None,
    output_path: str | None = None,
) -> dict[str, Any]:
    base_root, targets = _collect_audit_targets(
        files, root=root, git_diff=git_diff, extensions=extensions
    )
    if not targets:
        raise ValueError("未找到任何待审计文件（检查路径、扩展名过滤或 git diff 状态）")

    rules = checklist if checklist else DEFAULT_AUDIT_CHECKLIST
    checklist_text = "\n".join(f"{i}. {item}" for i, item in enumerate(rules, 1))
    use_model = (model or cfg.default_model).strip()
    _enforce_allowed_model(use_model, cfg.allowed_models)
    workers = max(1, min(6, max_workers or cfg.max_concurrency))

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
            res = chat_completion(
                cfg,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model=use_model,
                temperature=0.1,
                max_tokens=4096,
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


def _run_check_cmd(workdir: Path, check_cmd: str, timeout_sec: int = 180) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            check_cmd,
            cwd=str(workdir),
            shell=True,
            capture_output=True,
            timeout=timeout_sec,
        )
        stdout_s = _decode_bytes(proc.stdout)
        stderr_s = _decode_bytes(proc.stderr)
        combined = (stdout_s + ("\n" + stderr_s if stderr_s else "")).strip()
        rc = proc.returncode
    except subprocess.TimeoutExpired as exc:
        out_part = _decode_bytes(exc.stdout) if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_part = _decode_bytes(exc.stderr) if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        joined_timeout_out = (out_part + "\n" + err_part).strip()
        combined = f"验收命令执行超时（>{timeout_sec}s）\n{joined_timeout_out}".strip()
        rc = 124
    if len(combined) > 8000:
        combined = "[...前面输出已截断...]\n" + combined[-8000:]
    return rc, combined


def _is_git_repo(workdir: Path) -> bool:
    p = _run_git(workdir, ["rev-parse", "--is-inside-work-tree"], timeout=10)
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
    dry_run: bool = False,
    baseline_check: bool = True,
    check_timeout_sec: int = 180,
) -> dict[str, Any]:
    root = Path(workdir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"工作目录不存在: {root}")
    if not check_cmd.strip():
        raise ValueError("check_cmd 不能为空（必须提供确定的编译/测试验收命令）")

    max_iters = max(1, min(8, int(max_iters)))
    allowed_map = _normalize_allowed_files(root, allowed_files)
    use_model = (model or cfg.default_model).strip()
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

    baseline_rc = None
    baseline_out = ""
    if baseline_check and not dry_run:
        baseline_rc, baseline_out = _run_check_cmd(root, check_cmd, timeout_sec=check_timeout_sec)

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
        try:
            res = chat_completion(
                cfg,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model=use_model,
                temperature=0.15,
                max_tokens=8192,
            )
            usage = res.get("usage") or {}
            total_tokens += int(usage.get("total_tokens") or 0)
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
        rc, out = _run_check_cmd(root, check_cmd, timeout_sec=check_timeout_sec)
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
        gp = _run_git(root, ["status", "--short"], timeout=15)
        git_stat = _decode_bytes(gp.stdout).strip()

    return {
        "status": "dry_run_ok" if (dry_run and passed) else ("passed" if passed else "failed"),
        "model": use_model,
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
                "base_url": {"type": "string", "description": "可选，覆盖网关 base_url"},
            },
        },
    },
    {
        "name": "worker_ask",
        "description": "向子模型派发单轮轻/中量文本或分析任务（高难度架构/复杂排查禁派）。按档位选模型：轻任务用低价中等能力模型，中等局部任务用中价中等能力模型。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "具体任务提示词"},
                "system": {"type": "string", "description": "可选系统指令"},
                "model": {"type": "string", "description": "可选子模型 ID，须在网关可用列表内（默认取配置中的 default_model）"},
                "temperature": {"type": "number", "description": "采样温度，默认 0.2"},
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
                "model": {"type": "string", "description": "可选子模型 ID，须在网关可用列表内（默认取配置中的 default_model）"},
                "max_workers": {"type": "integer", "description": "并发数（1..6，默认 3）"},
                "output_path": {"type": "string", "description": "可选，将报告写入 .json 或 .md 文件"},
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
                "model": {"type": "string", "description": "可选子模型 ID，须在网关可用列表内（默认取配置中的 default_model）"},
                "dry_run": {"type": "boolean", "description": "若为 true，只校验模型方案不写盘"},
                "baseline_check": {"type": "boolean", "description": "是否在首轮前先跑一次基线 check_cmd（默认 true）"},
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
            },
            "required": ["action", "repo", "name"],
        },
    },
]


def _dispatch_mcp_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "worker_list_models":
        cfg = resolve_config(base_url=args.get("base_url"))
        return list_models(cfg)

    if name == "worker_ask":
        cfg = resolve_config(model=args.get("model"))
        messages = []
        if args.get("system"):
            messages.append({"role": "system", "content": str(args["system"])})
        messages.append({"role": "user", "content": str(args["prompt"])})
        return chat_completion(
            cfg,
            messages,
            model=args.get("model"),
            temperature=float(args.get("temperature", 0.2)),
        )

    if name == "worker_audit":
        cfg = resolve_config(model=args.get("model"))
        return run_audit(
            cfg,
            files=[str(x) for x in (args.get("files") or [])],
            root=args.get("root"),
            git_diff=bool(args.get("git_diff", False)),
            extensions=args.get("extensions"),
            checklist=args.get("checklist"),
            model=args.get("model"),
            max_workers=args.get("max_workers"),
            output_path=args.get("output_path"),
        )

    if name == "worker_compile_loop":
        cfg = resolve_config(model=args.get("model"))
        return run_compile_loop(
            cfg,
            workdir=str(args["workdir"]),
            allowed_files=[str(x) for x in (args.get("allowed_files") or [])],
            task=str(args["task"]),
            check_cmd=str(args["check_cmd"]),
            max_iters=int(args.get("max_iters", 3)),
            model=args.get("model"),
            dry_run=bool(args.get("dry_run", False)),
            baseline_check=bool(args.get("baseline_check", True)),
        )

    if name == "worker_worktree":
        return run_worktree(
            action=str(args["action"]),
            repo=str(args["repo"]),
            name=str(args["name"]),
            base_ref=str(args.get("base_ref") or "HEAD"),
            force=bool(args.get("force", False)),
        )

    raise ValueError(f"未知工具: {name}")


def run_mcp_server() -> int:
    write_lock = threading.Lock()

    def _send(obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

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
                    "serverInfo": {"name": "llm-worker", "version": "1.0.0"},
                })
            elif method == "notifications/initialized":
                return
            elif method == "ping":
                _ok(req_id, {})
            elif method == "tools/list":
                _ok(req_id, {"tools": MCP_TOOLS})
            elif method == "tools/call":
                tool_name = params.get("name")
                tool_args = params.get("arguments") or {}
                try:
                    res = _dispatch_mcp_tool(str(tool_name), tool_args)
                    text = json.dumps(res, ensure_ascii=False, indent=2)
                    _ok(req_id, {"content": [{"type": "text", "text": text}]})
                except Exception as exc:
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

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures: list[concurrent.futures.Future[Any]] = []
        for raw_line in sys.stdin:
            s = raw_line.strip()
            if not s:
                continue
            try:
                req = json.loads(s)
            except Exception as exc:
                sys.stderr.write(f"[llm-worker] invalid json line: {exc}\n")
                sys.stderr.flush()
                continue
            if not isinstance(req, dict):
                sys.stderr.write("[llm-worker] ignored non-object jsonrpc payload\n")
                sys.stderr.flush()
                continue
            if req.get("method") == "tools/call":
                futures.append(pool.submit(_handle, req))
            else:
                _handle(req)
        for fut in futures:
            fut.result()
    return 0


# ---------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="llm_worker",
        description="父模型–子模型调度桥：把轻/中等任务派给外部子模型（CLI + MCP）",
    )
    ap.add_argument("--mcp", action="store_true", help="以 MCP stdio 服务器模式运行")
    ap.add_argument(
        "--model",
        help="覆盖默认子模型 ID（须在网关可用列表内）",
    )
    ap.add_argument("--base-url", help="覆盖 OpenAI 兼容网关 base_url")
    ap.add_argument("--api-key", help="覆盖 API key（建议改用环境变量或 key 文件）")
    ap.add_argument("--key-file", help="API key 文件路径")
    ap.add_argument("--timeout", type=int, help="单次请求超时秒数")

    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("models", help="列出当前网关可用模型与默认配置")

    ask = sub.add_parser("ask", help="向子模型派发单轮问答/分析任务")
    ask.add_argument("prompt", nargs="?", help="任务提示词（省略时传 - 从 stdin 读取）")
    ask.add_argument("--system", help="可选系统指令")
    ask.add_argument("--temperature", type=float, default=0.2)
    ask.add_argument("--model", dest="sub_model", help="可选，覆盖子模型 ID")

    aud = sub.add_parser("audit", help="并发派发静态审计初筛")
    aud.add_argument("files", nargs="*", help="待审计的文件或目录")
    aud.add_argument("--root", help="基准根目录（默认 cwd）")
    aud.add_argument("--git-diff", action="store_true", help="自动加入 git diff --name-only HEAD 文件")
    aud.add_argument("--ext", action="append", help="仅审计指定后缀（可重复，如 --ext .py）")
    aud.add_argument("--rule", action="append", help="自定义审计清单条目（可重复）")
    aud.add_argument("--workers", type=int, help="并发数（1..6）")
    aud.add_argument("--output", help="输出报告路径（.json 或 .md）")
    aud.add_argument("--model", dest="sub_model", help="可选，覆盖子模型 ID")

    cl = sub.add_parser("compile-loop", help="在白名单与隔离目录中运行『改代码 -> 验收命令』闭环")
    cl.add_argument("--workdir", required=True, help="目标工作目录（建议 git worktree）")
    cl.add_argument("--allow", action="append", required=True, help="允许修改的相对路径（可重复）")
    cl.add_argument("--task", required=True, help="任务契约与约束描述")
    cl.add_argument("--check", required=True, help="验收命令（如 pytest / cmake --build）")
    cl.add_argument("--max-iters", type=int, default=3)
    cl.add_argument("--dry-run", action="store_true", help="只校验模型输出的补丁，不落盘")
    cl.add_argument("--no-baseline", action="store_true", help="跳过首轮前的基线 check")
    cl.add_argument("--model", dest="sub_model", help="可选，覆盖子模型 ID")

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

        effective_model = getattr(args, "sub_model", None) or args.model
        cfg = resolve_config(
            model=effective_model,
            base_url=args.base_url,
            api_key=args.api_key,
            key_file=args.key_file,
            timeout_sec=args.timeout,
        )

        if args.cmd == "models":
            print(json.dumps(list_models(cfg), ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "ask":
            prompt = args.prompt
            if not prompt or prompt == "-":
                prompt = sys.stdin.read().strip()
            if not prompt:
                raise ValueError("prompt 不能为空")
            res = chat_completion(
                cfg,
                ([{"role": "system", "content": args.system}] if args.system else [])
                + [{"role": "user", "content": prompt}],
                model=effective_model,
                temperature=args.temperature,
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
                dry_run=args.dry_run,
                baseline_check=not args.no_baseline,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["status"] in ("passed", "dry_run_ok") else 1

    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
