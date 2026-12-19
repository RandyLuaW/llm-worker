#!/usr/bin/env python3
"""Controlled autonomous sub-agent & MCP response budget / artifact offloading for llm-worker.

Zero third-party Python dependencies (Python stdlib only).

Key responsibilities:
1. Artifact offloading + hard MCP response budget (~1,200-1,500 tokens / 4,500 chars default)
   so bulky diffs, audit findings, and build logs never bloat the parent agent's context.
2. Controlled autonomous sub-agent (`dispatch_subproject_task`) that runs multi-step
   explore -> edit -> check -> fix loops inside an isolated git worktree with:
   - Read-only exploration across the worktree (`list_dir`, `search_text`, `read_lines`,
     `git_status`, `git_diff`).
   - Strictly whitelisted atomic writes (`allowed_files` / `allowed_globs`).
   - Deterministic verification (`run_check` restricted to the parent-supplied `check_cmd`).
   - Adaptive protocol: native OpenAI `tools` calling with automatic fallback to JSON action mode.
   - Circuit breakers: `max_steps`, `max_tokens_budget`, `wall_timeout_sec`, repeat-call
     and stalled-check-failure detection, plus optional single-step fallback model escalation.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import llm_worker  # noqa: E402

DEFAULT_MAX_MCP_RESPONSE_CHARS = 4500
MIN_MCP_RESPONSE_CHARS = 1000
MAX_MCP_RESPONSE_CHARS = 32000

_SUBAGENT_TOOL_RESULT_CHAR_CAP = 6000
_SUBAGENT_MAX_HISTORY_MESSAGES = 20


# ---------------------------------------------------------------------- Artifact Offloading & MCP Budget

def _utc_run_id(prefix: str = "run") -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{prefix}-{ts}-{secrets.token_hex(3)}"


def _ensure_git_exclude(repo_or_workdir: Path, pattern: str) -> None:
    """Add pattern to .git/info/exclude when inside a git repo (handles linked worktrees too)."""
    try:
        proc = llm_worker._run_git(repo_or_workdir, ["rev-parse", "--git-common-dir"], timeout=10)
        if proc.returncode != 0:
            return
        raw_dir = llm_worker._decode_bytes(proc.stdout).strip()
        if not raw_dir:
            return
        common_dir = Path(raw_dir)
        if not common_dir.is_absolute():
            common_dir = (repo_or_workdir / common_dir).resolve()
        exclude_file = common_dir / "info" / "exclude"
        if not exclude_file.parent.is_dir():
            return
        cur = exclude_file.read_text(encoding="utf-8", errors="ignore") if exclude_file.exists() else ""
        if pattern not in cur.splitlines():
            prefix = "\n" if cur and not cur.endswith("\n") else ""
            llm_worker.atomic_write_text(exclude_file, cur + prefix + pattern + "\n")
    except Exception:
        return


def _resolve_runs_root(base_dir: Path | str | None) -> Path:
    if base_dir:
        p = Path(base_dir).expanduser().resolve()
        if p.is_dir():
            if llm_worker._is_git_repo(p):
                _ensure_git_exclude(p, ".llm-worker/")
            return p / ".llm-worker" / "runs"
    return Path(tempfile.gettempdir()) / "llm-worker" / "runs"


def save_run_artifacts(
    base_dir: Path | str | None,
    *,
    prefix: str,
    result: Any,
    summary_md: str | None = None,
    diff_text: str | None = None,
    check_log: str | None = None,
    trace: list[dict[str, Any]] | None = None,
    run_id: str | None = None,
) -> dict[str, str]:
    rid = run_id or _utc_run_id(prefix)
    run_dir = _resolve_runs_root(base_dir) / rid
    run_dir.mkdir(parents=True, exist_ok=True)

    paths: dict[str, str] = {"run_dir": str(run_dir)}

    res_path = run_dir / "result.json"
    llm_worker.atomic_write_text(res_path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    paths["result_json"] = str(res_path)

    if summary_md is not None:
        sum_path = run_dir / "summary.md"
        llm_worker.atomic_write_text(sum_path, summary_md)
        paths["summary_md"] = str(sum_path)

    if diff_text is not None:
        diff_path = run_dir / "diff.patch"
        llm_worker.atomic_write_text(diff_path, diff_text)
        paths["diff_patch"] = str(diff_path)

    if check_log is not None:
        chk_path = run_dir / "check.log"
        llm_worker.atomic_write_text(chk_path, check_log)
        paths["check_log"] = str(chk_path)

    if trace is not None:
        tr_path = run_dir / "trace.jsonl"
        lines = [json.dumps(item, ensure_ascii=False) for item in trace]
        llm_worker.atomic_write_text(tr_path, "\n".join(lines) + ("\n" if lines else ""))
        paths["trace_jsonl"] = str(tr_path)

    return paths


def _truncate_text(
    text: str,
    max_chars: int,
    *,
    tail_mode: bool = False,
    head_ratio: float = 0.65,
    omission_hint: str = "",
) -> str:
    if not text or len(text) <= max_chars:
        return text
    if max_chars <= 40:
        return text[:max_chars]
    if tail_mode:
        keep = max_chars - 24
        return f"...(已截断前部，详见日志)...\n{text[-keep:]}"
    suffix = f"，{omission_hint}" if omission_hint else ""
    marker_reserve = 36 + len(suffix)
    avail = max_chars - marker_reserve
    if avail >= 80:
        head = max(30, int(avail * head_ratio))
        tail = max(30, avail - head)
        omitted = max(0, len(text) - head - tail)
        return f"{text[:head]}\n...(中间省略 {omitted} 字符{suffix})...\n{text[-tail:]}"
    return text[: max_chars - 20] + "...(已截断)"


def _summarize_diff_stat(diff_text: str) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    cur_file: str | None = None
    adds = 0
    dels = 0
    total_adds = 0
    total_dels = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if cur_file is not None:
                files.append({"file": cur_file, "added": adds, "deleted": dels})
            parts = line.split(" ")
            cur_file = parts[-1][2:] if len(parts) >= 4 and parts[-1].startswith("b/") else parts[-1]
            adds = 0
            dels = 0
        elif line.startswith("+") and not line.startswith("+++"):
            adds += 1
            total_adds += 1
        elif line.startswith("-") and not line.startswith("---"):
            dels += 1
            total_dels += 1
    if cur_file is not None:
        files.append({"file": cur_file, "added": adds, "deleted": dels})
    return {
        "files_changed": len(files),
        "insertions": total_adds,
        "deletions": total_dels,
        "files": files[:30],
    }


def _compact_audit_result(result: dict[str, Any], artifacts: dict[str, str], max_chars: int) -> dict[str, Any]:
    highlights: list[dict[str, Any]] = []
    total_findings = 0
    for file_res in result.get("results") or []:
        if not isinstance(file_res, dict):
            continue
        fname = str(file_res.get("file") or "")
        for item in file_res.get("findings") or []:
            if not isinstance(item, dict):
                continue
            total_findings += 1
            highlights.append({
                "file": fname,
                "severity": item.get("severity", "medium"),
                "line": item.get("line"),
                "category": str(item.get("category") or "")[:40],
                "issue": str(item.get("issue") or "")[:140],
            })
    sev_order = {"high": 0, "medium": 1, "low": 2}
    highlights.sort(key=lambda x: (sev_order.get(str(x.get("severity")), 9), x["file"], x.get("line") or 0))
    cap = 12 if max_chars >= 3500 else 6
    shown = highlights[:cap]
    error_files = [
        {"file": r.get("file"), "error": str(r.get("error") or "")[:120]}
        for r in (result.get("results") or [])
        if isinstance(r, dict) and r.get("status") == "error"
    ][:8]
    return {
        "truncated_for_mcp": True,
        "model": result.get("model"),
        "root": result.get("root"),
        "total_files": result.get("total_files"),
        "counts": result.get("counts"),
        "top_findings": shown,
        "omitted_findings_count": max(0, total_findings - len(shown)),
        "error_files": error_files,
        "output_path": result.get("output_path"),
        "artifacts": artifacts,
        "hint": "完整审计结果已写入本地 artifacts.result_json / artifacts.summary_md，按需读取。",
    }


def _compact_compile_loop_result(result: dict[str, Any], artifacts: dict[str, str], max_chars: int) -> dict[str, Any]:
    compact_iters = []
    for it in result.get("iterations") or []:
        if not isinstance(it, dict):
            continue
        compact_iters.append({
            "iteration": it.get("iteration"),
            "status": it.get("status"),
            "written_files": it.get("written_files") or it.get("staged_files") or [],
            "check_returncode": it.get("check_returncode"),
            "error": _truncate_text(str(it.get("error") or ""), 200) if it.get("error") else "",
        })
    return {
        "truncated_for_mcp": True,
        "status": result.get("status"),
        "model": result.get("model"),
        "tier": result.get("tier"),
        "workdir": result.get("workdir"),
        "check_cmd": result.get("check_cmd"),
        "iterations_used": result.get("iterations_used"),
        "max_iters": result.get("max_iters"),
        "changed_files": result.get("changed_files") or [],
        "last_check_returncode": result.get("last_check_returncode"),
        "last_check_output_tail": _truncate_text(
            str(result.get("last_check_output") or ""),
            min(1200, max_chars // 3),
            head_ratio=0.4,
            omission_hint="完整日志见 artifacts.check_log",
        ),
        "git_status_short": _truncate_text(str(result.get("git_status_short") or ""), 500),
        "total_tokens": result.get("total_tokens"),
        "iterations": compact_iters,
        "artifacts": artifacts,
        "hint": "完整验收日志与每轮详情已写入本地 artifacts，按需查阅。",
    }


def _compact_worktree_result(result: dict[str, Any], artifacts: dict[str, str], max_chars: int) -> dict[str, Any]:
    diff_text = str(result.get("diff") or "")
    return {
        "truncated_for_mcp": True,
        "action": result.get("action"),
        "worktree": result.get("worktree"),
        "status_short": _truncate_text(str(result.get("status_short") or ""), 600),
        "untracked_files": (result.get("untracked_files") or [])[:30],
        "diff_stat": _summarize_diff_stat(diff_text),
        "diff_total_chars": len(diff_text),
        "diff_preview": _truncate_text(diff_text, min(900, max_chars // 4)),
        "artifacts": artifacts,
        "hint": "完整 diff 已落盘至 artifacts.diff_patch，父模型审阅时请按需读取该文件。",
    }


def _compact_ask_result(result: dict[str, Any], artifacts: dict[str, str], max_chars: int) -> dict[str, Any]:
    return {
        "truncated_for_mcp": True,
        "provider_id": result.get("provider_id"),
        "tier": result.get("tier"),
        "failover_used": result.get("failover_used"),
        "requested_model": result.get("requested_model"),
        "served_model": result.get("served_model"),
        "finish_reason": result.get("finish_reason"),
        "usage": result.get("usage"),
        "content_total_chars": len(str(result.get("content") or "")),
        "content_preview": _truncate_text(str(result.get("content") or ""), min(2200, max_chars // 2)),
        "artifacts": artifacts,
        "hint": "完整回答已落盘至 artifacts.summary_md / artifacts.result_json，按需查阅。",
    }


def _hard_fit_json(obj: Any, max_chars: int, artifacts: dict[str, str] | None) -> str:
    """Serialize obj to JSON guaranteed to fit within max_chars."""
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    if len(text) <= max_chars:
        return text
    compact_text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(compact_text) <= max_chars:
        return compact_text

    # Trim long string fields & long list fields inside dict
    if isinstance(obj, dict):
        shrunk: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, str) and len(v) > 300:
                shrunk[k] = _truncate_text(v, 300)
            elif isinstance(v, list) and len(v) > 8:
                shrunk[k] = v[:8] + [f"...(+{len(v) - 8} more)"]
            else:
                shrunk[k] = v
        compact_text = json.dumps(shrunk, ensure_ascii=False, separators=(",", ":"))
        if len(compact_text) <= max_chars:
            return compact_text

    # Ultimate minimal envelope pointing strictly to saved artifacts
    minimal = {
        "truncated_for_mcp": True,
        "status": obj.get("status") if isinstance(obj, dict) else "ok",
        "artifacts": artifacts or (obj.get("artifacts") if isinstance(obj, dict) else {}),
        "note": "输出超过 MCP 响应预算上限，完整结果已保存至本地 artifacts 文件。",
    }
    out = json.dumps(minimal, ensure_ascii=False, separators=(",", ":"))
    if len(out) <= max_chars:
        return out
    return out[: max(0, max_chars - 3)] + "..."


def compact_mcp_response(
    tool_name: str,
    result: Any,
    *,
    max_chars: int = DEFAULT_MAX_MCP_RESPONSE_CHARS,
    artifact_base_dir: Path | str | None = None,
) -> str:
    """Enforce the MCP response length budget, offloading bulky payloads to local files."""
    budget = max(MIN_MCP_RESPONSE_CHARS, min(MAX_MCP_RESPONSE_CHARS, int(max_chars or DEFAULT_MAX_MCP_RESPONSE_CHARS)))
    raw_text = json.dumps(result, ensure_ascii=False, indent=2)
    if len(raw_text) <= budget:
        return raw_text

    base_dir = artifact_base_dir
    if base_dir is None and isinstance(result, dict):
        base_dir = result.get("workdir") or result.get("worktree") or result.get("root")

    existing_artifacts = result.get("artifacts") if isinstance(result, dict) and isinstance(result.get("artifacts"), dict) else None
    artifacts = existing_artifacts

    if artifacts is None:
        summary_md: str | None = None
        diff_text: str | None = None
        check_log: str | None = None
        if isinstance(result, dict):
            if tool_name == "worker_audit":
                summary_md = llm_worker._render_audit_markdown(result)
            elif tool_name == "worker_worktree" and result.get("action") == "diff":
                diff_text = str(result.get("diff") or "")
            elif tool_name == "worker_compile_loop":
                check_log = str(result.get("last_check_output") or "")
            elif tool_name == "worker_ask":
                summary_md = str(result.get("content") or "")
        artifacts = save_run_artifacts(
            base_dir,
            prefix=tool_name.replace("worker_", ""),
            result=result,
            summary_md=summary_md,
            diff_text=diff_text,
            check_log=check_log,
        )

    if isinstance(result, dict):
        if tool_name == "worker_audit":
            compacted = _compact_audit_result(result, artifacts, budget)
        elif tool_name == "worker_compile_loop":
            compacted = _compact_compile_loop_result(result, artifacts, budget)
        elif tool_name == "worker_worktree" and result.get("action") == "diff":
            compacted = _compact_worktree_result(result, artifacts, budget)
        elif tool_name == "worker_ask":
            compacted = _compact_ask_result(result, artifacts, budget)
        else:
            compacted = dict(result)
            compacted["truncated_for_mcp"] = True
            compacted["artifacts"] = artifacts
    else:
        compacted = {"truncated_for_mcp": True, "artifacts": artifacts}

    return _hard_fit_json(compacted, budget, artifacts)


# ---------------------------------------------------------------------- Controlled Autonomous Sub-Agent

class _WritePolicy:
    """Enforces strict write boundaries inside workdir via allowed_files and allowed_globs."""

    def __init__(
        self,
        workdir: Path,
        allowed_files: list[str] | None = None,
        allowed_globs: list[str] | None = None,
        read_only: bool = False,
    ) -> None:
        self.root = workdir.resolve()
        self.read_only = read_only
        self.exact_files: dict[str, Path] = {}
        self.globs: list[str] = []

        if not read_only:
            for raw in (allowed_files or []):
                clean = raw.strip().replace("\\", "/").lstrip("./")
                if not clean:
                    continue
                cand = (self.root / clean).resolve()
                if not cand.is_relative_to(self.root):
                    raise ValueError(f"禁止越界路径: {raw}")
                rel = cand.relative_to(self.root).as_posix()
                if self._is_forbidden_rel(rel):
                    raise ValueError(f"禁止修改受保护路径: {rel}")
                self.exact_files[rel.lower()] = cand

            for raw_g in (allowed_globs or []):
                g = raw_g.strip().replace("\\", "/").lstrip("./")
                if not g:
                    continue
                if ".." in Path(g).parts or g.startswith("/"):
                    raise ValueError(f"非法的 allowed_globs 模式: {raw_g}")
                self.globs.append(g)

            if not self.exact_files and not self.globs:
                raise ValueError("安全边界：非 read_only 模式下必须至少提供 allowed_files 或 allowed_globs 白名单")

    @staticmethod
    def _is_forbidden_rel(rel: str) -> bool:
        parts = [p.lower() for p in Path(rel).parts]
        return any(p in (".git", ".worktrees", ".llm-worker") for p in parts)

    def resolve_read(self, raw_path: str) -> tuple[str, Path]:
        clean = (raw_path or "").strip().replace("\\", "/")
        if not clean:
            raise ValueError("路径不能为空")
        cand = (self.root / clean).resolve()
        if not cand.is_relative_to(self.root):
            raise ValueError(f"禁止越界读取路径: {raw_path}")
        rel = cand.relative_to(self.root).as_posix()
        if ".git" in [p.lower() for p in Path(rel).parts]:
            raise ValueError("禁止读取 .git 目录内部文件")
        return rel, cand

    def resolve_write(self, raw_path: str) -> tuple[str, Path]:
        if self.read_only:
            raise ValueError("当前任务为 read_only 模式，禁止任何写盘操作")
        clean = (raw_path or "").strip().replace("\\", "/").lstrip("./")
        if not clean:
            raise ValueError("写入路径不能为空")
        cand = (self.root / clean).resolve()
        if not cand.is_relative_to(self.root):
            raise ValueError(f"禁止越界写入路径: {raw_path}")
        rel = cand.relative_to(self.root).as_posix()
        if self._is_forbidden_rel(rel):
            raise ValueError(f"禁止写入受保护目录: {rel}")
        if rel.lower() in self.exact_files:
            return rel, self.exact_files[rel.lower()]
        for g in self.globs:
            if fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel.lower(), g.lower()):
                return rel, cand
        raise ValueError(
            f"路径 `{rel}` 不在写入白名单内（allowed_files={list(self.exact_files.keys())}, allowed_globs={self.globs}）"
        )


def _subagent_tool_schemas(*, read_only: bool, has_check: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "list_dir",
                "description": "列出工作区内指定相对目录的文件和子目录（自动忽略 .git/node_modules 等目录）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "相对路径，默认 '.'"},
                        "max_entries": {"type": "integer", "description": "最多返回条目数（默认 80）"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_text",
                "description": "在工作区文本文件中搜索关键字或正则（跳过二进制和忽略目录）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "搜索关键字或正则表达式"},
                        "under": {"type": "string", "description": "搜索子目录，默认 '.'"},
                        "glob": {"type": "string", "description": "文件名通配符，如 '*.py'，默认 '*'"},
                        "regex": {"type": "boolean", "description": "是否按正则匹配，默认 false"},
                        "max_matches": {"type": "integer", "description": "最大返回命中行（默认 40）"},
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_lines",
                "description": "按 1-based 行号范围读取工作区内文件的内容。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "文件相对路径"},
                        "start_line": {"type": "integer", "description": "起始行号（从 1 开始）"},
                        "max_lines": {"type": "integer", "description": "读取行数上限（默认 150，最大 250）"},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "git_status",
                "description": "查看当前工作区的 git status --short。",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "git_diff",
                "description": "查看当前工作区相对 HEAD 的 git diff（可指定单文件）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "可选，只看指定相对路径的 diff"},
                    },
                },
            },
        },
    ]
    if not read_only:
        tools.append({
            "type": "function",
            "function": {
                "name": "apply_patch",
                "description": "对白名单内已有 UTF-8 文件执行精确搜索替换（search 必须唯一匹配原文件）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "白名单内文件相对路径"},
                        "edits": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "search": {"type": "string", "description": "原文中必须唯一匹配的精确片段"},
                                    "replace": {"type": "string", "description": "替换后的新片段"},
                                },
                                "required": ["search", "replace"],
                            },
                        },
                    },
                    "required": ["path", "edits"],
                },
            },
        })
        tools.append({
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "创建或整文件覆写白名单内 UTF-8 文件（仅限白名单允许路径）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "白名单内文件相对路径"},
                        "content": {"type": "string", "description": "完整 UTF-8 文件内容"},
                    },
                    "required": ["path", "content"],
                },
            },
        })
    if has_check:
        tools.append({
            "type": "function",
            "function": {
                "name": "run_check",
                "description": "执行父模型指定的确定性验收命令（check_cmd），获取退出码与输出。",
                "parameters": {"type": "object", "properties": {}},
            },
        })
    tools.append({
        "type": "function",
        "function": {
            "name": "finish",
            "description": "任务完成并已通过验收（或确认无法完成需要上报父模型）时调用，提交简明交接总结。",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "完成了哪些改动、核心定位或发现的简要说明"},
                    "verification_note": {"type": "string", "description": "验收结果说明"},
                    "give_up": {"type": "boolean", "description": "若确认遇到超出能力/权限阻塞需交回父模型，置 true"},
                },
                "required": ["summary"],
            },
        },
    })
    return tools


def _is_tools_unsupported_error(err_msg: str) -> bool:
    low = (err_msg or "").lower()
    if "http 400" not in low and "http 422" not in low and "unsupported" not in low and "invalid" not in low:
        return False
    return any(k in low for k in ("tool", "function", "tool_choice", "tools"))


def _fingerprint_error(text: str) -> str:
    norm = re.sub(r"\s+", " ", (text or "").strip())[-1000:]
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _pick_tier_label(cfg: llm_worker.WorkerConfig, model_id: str) -> str:
    spec_pid, clean_model = llm_worker.split_provider_model(model_id)
    for key, _label, models in cfg.model_tiers:
        if clean_model in models:
            return key
    if cfg.routing:
        matches = cfg.routing.find_tiers_containing(spec_pid, clean_model)
        if matches:
            return matches[0][0].key
    return ""


def _is_forbidden_escalation_target(
    cfg: llm_worker.WorkerConfig,
    *,
    model_id: str | None = None,
    tier_name: str | None = None,
) -> bool:
    if tier_name:
        low = tier_name.strip().lower()
        if cfg.routing:
            t_obj = cfg.routing.find_tier(tier_name)
            if t_obj is not None:
                return not t_obj.allow_auto_delegate
        return low in ("high", "high_cost_strong_capability")
    if model_id:
        spec_pid, clean_model = llm_worker.split_provider_model(model_id)
        if cfg.routing:
            matches = cfg.routing.find_tiers_containing(spec_pid, clean_model)
            if matches:
                return all(not t.allow_auto_delegate for t, _idx in matches)
        return _pick_tier_label(cfg, clean_model) == "high_cost_strong_capability"
    return False


def _build_handoff_markdown(report: dict[str, Any], diff_text: str) -> str:
    lines = [
        f"# LLM Worker 子代理交接单 (`{report['run_id']}`)",
        "",
        f"- **状态**: `{report['status']}` (`stop_reason={report.get('stop_reason') or 'completed'}`)",
        f"- **工作目录**: `{report['workdir']}`",
    ]
    if report.get("worktree_branch"):
        lines.append(f"- **隔离分支**: `{report['worktree_branch']}`")
    lines.extend([
        f"- **执行模型**: `{report['model']}`"
        + (f"（已升档自 `{report['initial_model']}`）" if report.get("escalated") else ""),
        f"- **协议 / 步数 / 耗时 / Token**: `{report['protocol_used']}` | {report['steps_used']}/{report['max_steps']} 步 | {report['elapsed_sec']}s | {report['total_tokens']} tokens",
        f"- **变更文件**: {', '.join(f'`{f}`' for f in report.get('changed_files') or []) or '(无)'}",
        f"- **最后验收退出码**: `{report.get('last_check_returncode')}`",
        "",
        "## 子代理总结",
        report.get("summary") or "(无)",
        "",
    ])
    if report.get("verification_note"):
        lines.extend(["## 验收说明", report["verification_note"], ""])
    if diff_text:
        stat = _summarize_diff_stat(diff_text)
        lines.extend([
            "## Diff 概览",
            f"- 修改文件数: {stat['files_changed']} (+{stat['insertions']} / -{stat['deletions']})",
            "",
        ])
    if report.get("last_check_output"):
        lines.extend([
            "## 最后一次验收输出（头尾摘录）",
            "```",
            _truncate_text(report["last_check_output"], 3000, head_ratio=0.4, omission_hint="完整日志见 check.log"),
            "```",
            "",
        ])
    return "\n".join(lines)


def dispatch_subproject_task(
    cfg: llm_worker.WorkerConfig,
    *,
    task: str,
    workdir: str | None = None,
    repo: str | None = None,
    allowed_files: list[str] | None = None,
    allowed_globs: list[str] | None = None,
    check_cmd: str | None = None,
    model: str | None = None,
    tier: str | None = None,
    fallback_model: str | None = None,
    fallback_tier: str | None = None,
    allow_failover: bool | None = None,
    max_steps: int = 14,
    max_tokens_budget: int = 120000,
    wall_timeout_sec: int = 300,
    check_timeout_sec: int = 180,
    baseline_check: bool = True,
    dry_run: bool = False,
    read_only: bool = False,
    auto_worktree: bool | None = None,
    worktree_name: str | None = None,
    base_ref: str = "HEAD",
    protocol: str = "auto",
) -> dict[str, Any]:
    """Run a controlled autonomous sub-agent loop (explore -> edit -> check -> fix) and offload full artifacts."""
    t_start = time.monotonic()
    run_id = _utc_run_id("task")

    clean_model = (model or "").strip() or None
    clean_tier = (tier or "").strip() or (cfg.default_tier if not clean_model else None)
    if not clean_model and not clean_tier and not (cfg.routing and cfg.routing.enabled):
        clean_model = cfg.default_model
    if clean_model and "::" not in clean_model and not (cfg.routing and cfg.routing.enabled):
        llm_worker._enforce_allowed_model(clean_model, cfg.allowed_models)
    use_model = clean_model or (f"tier:{clean_tier}" if clean_tier else cfg.default_model)

    fb_tier = (fallback_tier or "").strip() or None
    if fb_tier:
        if _is_forbidden_escalation_target(cfg, tier_name=fb_tier):
            raise ValueError(f"安全红线：禁止将高价强能力/禁自动下放档位 `{fb_tier}` 设为子代理自动升档目标")
        if cfg.routing:
            t_obj = cfg.routing.find_tier(fb_tier)
            if t_obj is None or not t_obj.enabled_candidates():
                raise ValueError(f"升档目标档位 `{fb_tier}` 未配置可用候选模型")
            fb_tier = t_obj.key

    fb_model = (fallback_model or "").strip() or None
    if fb_model:
        if "::" not in fb_model and not (cfg.routing and cfg.routing.enabled):
            llm_worker._enforce_allowed_model(fb_model, cfg.allowed_models)
        if _is_forbidden_escalation_target(cfg, model_id=fb_model):
            raise ValueError(f"安全红线：禁止将高价强能力档位模型 `{fb_model}` 设为子代理自动升档目标")

    max_steps = max(1, min(24, int(max_steps)))
    max_tokens_budget = max(4000, min(500000, int(max_tokens_budget)))
    wall_timeout_sec = max(30, min(1800, int(wall_timeout_sec)))
    check_timeout_sec = max(10, min(600, int(check_timeout_sec)))
    wall_deadline = t_start + wall_timeout_sec

    def _remaining_wall(reserve_sec: float = 0.0) -> float:
        return max(0.0, wall_deadline - time.monotonic() - reserve_sec)

    # 1. Resolve workdir / optional auto worktree isolation
    wt_created = False
    wt_branch = ""
    wt_name_used = ""
    artifact_root_dir: Path
    if workdir:
        root = Path(workdir).expanduser().resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"workdir 不存在: {root}")
        artifact_root_dir = Path(repo).expanduser().resolve() if repo else root
    elif repo:
        repo_p = Path(repo).expanduser().resolve()
        if not repo_p.is_dir():
            raise FileNotFoundError(f"repo 不存在: {repo_p}")
        artifact_root_dir = repo_p
        should_wt = (not read_only) if auto_worktree is None else bool(auto_worktree)
        if should_wt:
            wt_name_used = (worktree_name or run_id).strip()
            wt_info = llm_worker.run_worktree(
                action="create",
                repo=str(repo_p),
                name=wt_name_used,
                base_ref=base_ref,
            )
            root = Path(wt_info["worktree"]).resolve()
            wt_created = True
            wt_branch = str(wt_info.get("branch") or "")
        else:
            root = repo_p
    else:
        raise ValueError("必须提供 workdir 或 repo 参数")

    policy = _WritePolicy(root, allowed_files=allowed_files, allowed_globs=allowed_globs, read_only=read_only)

    # 2. Optional baseline check
    clean_check_cmd = (check_cmd or "").strip() or None
    baseline_rc: int | None = None
    last_check_rc: int | None = None
    last_check_out = ""
    if clean_check_cmd and baseline_check and not read_only:
        base_check_to = min(check_timeout_sec, max(5, int(_remaining_wall(5.0))))
        baseline_rc, last_check_out = llm_worker._run_check_cmd(root, clean_check_cmd, timeout_sec=base_check_to)
        last_check_rc = baseline_rc

    # 3. Tool runtime state
    changed_files: set[str] = set()
    dirty_since_last_check = False
    check_runs = 0
    last_fail_fp = ""
    consecutive_same_fail = 0
    trace: list[dict[str, Any]] = []

    def _exec_tool(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """Execute one sandbox tool. Returns (observation_text, finish_signal_or_None)."""
        nonlocal last_check_rc, last_check_out, dirty_since_last_check, check_runs
        nonlocal last_fail_fp, consecutive_same_fail

        if not isinstance(args, dict):
            args = {}

        if name == "list_dir":
            rel_in = str(args.get("path") or ".").strip() or "."
            max_entries = max(1, min(200, int(args.get("max_entries") or 80)))
            if rel_in in (".", "./"):
                target = root
                rel_show = "."
            else:
                rel_show, target = policy.resolve_read(rel_in)
            if not target.is_dir():
                raise ValueError(f"不是目录: {rel_show}")
            entries = []
            for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                if entry.name in llm_worker.IGNORE_DIRS or entry.name == ".llm-worker":
                    continue
                entries.append(entry.name + ("/" if entry.is_dir() else ""))
                if len(entries) >= max_entries:
                    break
            return json.dumps({"path": rel_show, "entries": entries}, ensure_ascii=False), None

        if name == "search_text":
            query = str(args.get("query") or "")
            if not query:
                raise ValueError("search_text 缺少 query")
            under = str(args.get("under") or ".").strip() or "."
            glob_pat = str(args.get("glob") or "*").strip() or "*"
            use_regex = bool(args.get("regex", False))
            max_matches = max(1, min(80, int(args.get("max_matches") or 40)))
            base_dir = root if under in (".", "./") else policy.resolve_read(under)[1]
            if not base_dir.exists():
                raise ValueError(f"目录/文件不存在: {under}")
            compiled = re.compile(query, re.IGNORECASE) if use_regex else None
            q_low = query.lower()
            matches: list[dict[str, Any]] = []

            def _scan_file(fp: Path) -> None:
                if len(matches) >= max_matches:
                    return
                if not fnmatch.fnmatch(fp.name, glob_pat):
                    return
                try:
                    txt, _trunc = llm_worker._read_text_with_limit(fp, cfg.max_file_bytes)
                except Exception:
                    return
                rel = fp.relative_to(root).as_posix()
                for ln_no, ln in enumerate(txt.splitlines(), 1):
                    hit = bool(compiled.search(ln)) if compiled else (q_low in ln.lower())
                    if hit:
                        matches.append({"file": rel, "line": ln_no, "text": ln[:200]})
                        if len(matches) >= max_matches:
                            return

            if base_dir.is_file():
                _scan_file(base_dir)
            else:
                for cur_r, dirs, files in os.walk(base_dir):
                    dirs[:] = sorted(d for d in dirs if d not in llm_worker.IGNORE_DIRS and d != ".llm-worker")
                    for fn in sorted(files):
                        _scan_file(Path(cur_r) / fn)
                        if len(matches) >= max_matches:
                            break
                    if len(matches) >= max_matches:
                        break
            return json.dumps({"count": len(matches), "matches": matches}, ensure_ascii=False), None

        if name == "read_lines":
            rel, target = policy.resolve_read(str(args.get("path") or ""))
            if not target.is_file():
                raise ValueError(f"文件不存在: {rel}")
            start = max(1, int(args.get("start_line") or 1))
            max_lines = max(1, min(250, int(args.get("max_lines") or 150)))
            txt, truncated = llm_worker._read_text_with_limit(target, cfg.max_file_bytes)
            all_lines = txt.splitlines()
            total_lines = len(all_lines)
            slice_lines = all_lines[start - 1 : start - 1 + max_lines]
            numbered = "\n".join(f"{idx}: {ln}" for idx, ln in enumerate(slice_lines, start))
            return json.dumps({
                "path": rel,
                "start_line": start,
                "end_line": start + len(slice_lines) - 1 if slice_lines else start - 1,
                "total_lines": total_lines,
                "truncated_bytes": truncated,
                "content": numbered,
            }, ensure_ascii=False), None

        if name == "git_status":
            if not llm_worker._is_git_repo(root):
                return json.dumps({"git_repo": False, "status": ""}, ensure_ascii=False), None
            st = llm_worker._run_git(root, ["status", "--short"], timeout=15)
            return json.dumps({"status": llm_worker._decode_bytes(st.stdout).strip()}, ensure_ascii=False), None

        if name == "git_diff":
            if not llm_worker._is_git_repo(root):
                return json.dumps({"git_repo": False, "diff": ""}, ensure_ascii=False), None
            git_args = ["diff", "HEAD"]
            if args.get("path"):
                rel, _ = policy.resolve_read(str(args["path"]))
                git_args.extend(["--", rel])
            df = llm_worker._run_git(root, git_args, timeout=20)
            diff_str = llm_worker._decode_bytes(df.stdout)
            return json.dumps({
                "total_chars": len(diff_str),
                "diff": _truncate_text(diff_str, 5000),
            }, ensure_ascii=False), None

        if name == "apply_patch":
            rel, target = policy.resolve_write(str(args.get("path") or ""))
            if not target.is_file():
                raise ValueError(f"apply_patch 目标文件不存在（新建文件请用 write_file）: {rel}")
            edits = args.get("edits")
            if not isinstance(edits, list) or not edits:
                raise ValueError("apply_patch 的 edits 必须是非空数组")
            orig_text, truncated = llm_worker._read_text_with_limit(target, cfg.max_file_bytes, strict_utf8=True)
            if truncated:
                raise ValueError(f"文件 {rel} 超过 max_file_bytes，拒绝自动修改")
            new_text = orig_text
            for idx, ed in enumerate(edits, 1):
                if not isinstance(ed, dict) or "search" not in ed or "replace" not in ed:
                    raise ValueError(f"edits[{idx}] 必须包含 search 和 replace")
                s = str(ed["search"])
                r = str(ed["replace"])
                if not s:
                    raise ValueError(f"edits[{idx}].search 不能为空")
                cnt = new_text.count(s)
                if cnt == 0 and "\r\n" in new_text and "\r\n" not in s:
                    s_crlf = s.replace("\n", "\r\n")
                    r_crlf = r.replace("\r\n", "\n").replace("\n", "\r\n")
                    cnt_crlf = new_text.count(s_crlf)
                    if cnt_crlf == 1:
                        s, r, cnt = s_crlf, r_crlf, 1
                    elif cnt_crlf > 1:
                        cnt = cnt_crlf
                if cnt == 0:
                    raise ValueError(f"edits[{idx}] 在 {rel} 中未找到精确匹配片段")
                if cnt > 1:
                    raise ValueError(f"edits[{idx}] 在 {rel} 中匹配到 {cnt} 处，请提供更长上下文确保唯一")
                new_text = new_text.replace(s, r, 1)
            if not dry_run:
                llm_worker.atomic_write_text(target, new_text)
            changed_files.add(rel)
            dirty_since_last_check = True
            return json.dumps({
                "ok": True,
                "path": rel,
                "edits_applied": len(edits),
                "dry_run": dry_run,
            }, ensure_ascii=False), None

        if name == "write_file":
            rel, target = policy.resolve_write(str(args.get("path") or ""))
            content = args.get("content")
            if not isinstance(content, str):
                raise ValueError("write_file 的 content 必须是字符串")
            if len(content.encode("utf-8")) > cfg.max_file_bytes:
                raise ValueError(f"write_file 内容超过 max_file_bytes ({cfg.max_file_bytes})")
            if not dry_run:
                llm_worker.atomic_write_text(target, content)
            changed_files.add(rel)
            dirty_since_last_check = True
            return json.dumps({
                "ok": True,
                "path": rel,
                "bytes": len(content.encode("utf-8")),
                "dry_run": dry_run,
            }, ensure_ascii=False), None

        if name == "run_check":
            if not clean_check_cmd:
                raise ValueError("本次任务未配置 check_cmd")
            eff_chk_to = min(check_timeout_sec, max(5, int(_remaining_wall(5.0))))
            rc, out = llm_worker._run_check_cmd(root, clean_check_cmd, timeout_sec=eff_chk_to)
            check_runs += 1
            last_check_rc = rc
            last_check_out = out
            if rc == 0:
                dirty_since_last_check = False
                last_fail_fp = ""
                consecutive_same_fail = 0
            else:
                fp = _fingerprint_error(out)
                if fp == last_fail_fp:
                    consecutive_same_fail += 1
                else:
                    last_fail_fp = fp
                    consecutive_same_fail = 1
            return json.dumps({
                "returncode": rc,
                "passed": rc == 0,
                "output_tail": _truncate_text(out, 4500, head_ratio=0.4, omission_hint="保留首错与尾部汇总"),
            }, ensure_ascii=False), None

        if name == "finish":
            summary = str(args.get("summary") or "").strip()
            ver_note = str(args.get("verification_note") or "").strip()
            give_up = bool(args.get("give_up", False))
            if not give_up and clean_check_cmd and not dry_run and not read_only:
                if last_check_rc != 0 or dirty_since_last_check:
                    eff_fin_to = min(check_timeout_sec, max(5, int(_remaining_wall(5.0))))
                    rc, out = llm_worker._run_check_cmd(root, clean_check_cmd, timeout_sec=eff_fin_to)
                    check_runs += 1
                    last_check_rc = rc
                    last_check_out = out
                    if rc == 0:
                        dirty_since_last_check = False
                        last_fail_fp = ""
                        consecutive_same_fail = 0
                    else:
                        fp = _fingerprint_error(out)
                        if fp == last_fail_fp:
                            consecutive_same_fail += 1
                        else:
                            last_fail_fp = fp
                            consecutive_same_fail = 1
                        return json.dumps({
                            "finish_rejected": True,
                            "reason": f"验收命令 `{clean_check_cmd}` 尚未通过（退出码 {rc}），请继续修复后再调用 finish。",
                            "output_tail": _truncate_text(out, 3500, head_ratio=0.4, omission_hint="保留首错与尾部汇总"),
                        }, ensure_ascii=False), None
            return json.dumps({"accepted": True}, ensure_ascii=False), {
                "summary": summary,
                "verification_note": ver_note,
                "give_up": give_up,
            }

        raise ValueError(f"未知工具: {name}")

    # 4. Determine initial protocol (native OpenAI tools vs JSON action loop)
    _, plain_use_model = llm_worker.split_provider_model(clean_model or cfg.default_model)
    mp = cfg.get_model_params(plain_use_model)
    proto = (protocol or "auto").strip().lower()
    if proto == "json":
        use_native_tools = False
    elif proto == "tools":
        use_native_tools = True
    else:
        use_native_tools = True if (mp is None or mp.supports_tool_calling is not False) else False

    tool_schemas = _subagent_tool_schemas(read_only=read_only, has_check=bool(clean_check_cmd))
    tool_names = [t["function"]["name"] for t in tool_schemas]

    allow_desc = (
        "（只读模式，禁止写盘）"
        if read_only
        else f"allowed_files={sorted(policy.exact_files.keys())}, allowed_globs={policy.globs}"
    )

    def _build_system_prompt(native_tools: bool) -> str:
        base = (
            "你是受控代码子代理，在隔离工作目录中自主完成父模型分派的局部子任务。\n"
            f"- 写入白名单边界：{allow_desc}（读取工作区其他代码不受限，但严禁越出工作区）。\n"
            + (f"- 确定性验收命令：`{clean_check_cmd}`。修改完成后必须运行 `run_check` 确认通过再调用 `finish`。\n" if clean_check_cmd else "")
            + "- 高效原则：先搜索定位相关文件和行号，精准阅读所需片段，做最小干净修改，不要盲目全盘重写。\n"
            + "- 若遇到连续报错无法突破或超出权限边界，调用 `finish(give_up=true, summary=...)` 及时交回父模型，不要原地打转。\n"
        )
        if not native_tools:
            base += (
                "\n由于当前模式使用 JSON 动作协议，每轮请严格只输出一个 JSON 对象，格式如下：\n"
                '{"thought": "一句话说明下一步原因", "action": "<工具名>", "args": { ... }}\n'
                f"可用工具名：{', '.join(tool_names)}\n"
                "工具参数说明：\n"
                + "\n".join(
                    f"- {t['function']['name']}: {t['function']['description']} 参数={json.dumps(t['function']['parameters'].get('properties', {}), ensure_ascii=False)}"
                    for t in tool_schemas
                )
            )
        return base

    init_user = f"任务契约：\n{task}\n\n工作目录：`{root}`\n"
    if baseline_rc is not None:
        init_user += f"\n基线验收命令 `{clean_check_cmd}` 退出码: {baseline_rc}\n"
        if baseline_rc != 0 and last_check_out:
            init_user += f"基线输出（头尾摘录）：\n{_truncate_text(last_check_out, 2200, head_ratio=0.4, omission_hint='保留首错与尾部汇总')}\n"
    init_user += "\n请开始自主探索并完成任务。"

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _build_system_prompt(use_native_tools)},
        {"role": "user", "content": init_user},
    ]

    # 5. Sub-agent main loop
    active_model: str | None = clean_model
    active_tier: str | None = clean_tier
    last_served_model = clean_model or cfg.default_model
    last_served_provider = cfg.provider_id
    failover_events = 0
    escalated = False
    total_tokens = 0
    steps_used = 0
    status = "failed"
    stop_reason = ""
    final_summary = ""
    final_ver_note = ""
    last_call_sig = ""
    repeat_call_count = 0

    def _prune_messages() -> None:
        if len(messages) <= _SUBAGENT_MAX_HISTORY_MESSAGES:
            return
        head = messages[:2]
        tail = messages[-14:]
        # Ensure we don't start tail with an orphaned tool message
        while tail and tail[0].get("role") == "tool":
            tail.pop(0)
        digest = (
            f"[上下文压缩提示] 前序已完成 {steps_used} 步；当前已改文件: {sorted(changed_files)}；"
            f"最近验收退出码: {last_check_rc}。请基于最新状态继续。"
        )
        messages[:] = head + [{"role": "user", "content": digest}] + tail

    def _try_escalate(reason_desc: str) -> bool:
        nonlocal active_model, active_tier, escalated, consecutive_same_fail, repeat_call_count, last_call_sig
        if escalated:
            return False
        target_desc = ""
        if fb_tier and fb_tier != active_tier:
            active_tier = fb_tier
            active_model = None
            target_desc = f"tier:{fb_tier}"
            trace.append({"step": steps_used, "event": "escalated", "to_tier": fb_tier, "reason": reason_desc})
        elif fb_model and fb_model != active_model:
            active_model = fb_model
            active_tier = None
            target_desc = fb_model
            trace.append({"step": steps_used, "event": "escalated", "to_model": fb_model, "reason": reason_desc})
        else:
            return False
        escalated = True
        consecutive_same_fail = 0
        repeat_call_count = 0
        last_call_sig = ""
        messages.append({
            "role": "user",
            "content": (
                f"[模型升档交接] 前序模型因 `{reason_desc}` 受阻，现已切换到备援目标 `{target_desc}`。\n"
                f"当前已修改文件: {sorted(changed_files)}；最近验收退出码: {last_check_rc}。\n"
                "请先用 git_diff / read_lines 核对当前改动，换思路解决阻塞问题。"
            ),
        })
        return True

    for step in range(1, max_steps + 1):
        step_rem = _remaining_wall(5.0)
        if (time.monotonic() - t_start) >= wall_timeout_sec or step_rem < 5.0:
            stop_reason = "wall_timeout"
            break
        if total_tokens >= max_tokens_budget:
            stop_reason = "token_budget_exceeded"
            break

        steps_used = step
        _prune_messages()

        # Call model (horizontal failover inside active_tier + native tools -> JSON fallback on 400)
        try:
            res = llm_worker.chat_completion(
                cfg,
                messages,
                model=active_model,
                tier=active_tier,
                allow_failover=allow_failover,
                temperature=0.15,
                max_tokens=4096,
                tools=tool_schemas if use_native_tools else None,
                tool_choice="auto" if use_native_tools else None,
                total_timeout_sec=step_rem,
            )
        except Exception as exc:
            if use_native_tools and proto == "auto" and _is_tools_unsupported_error(str(exc)):
                use_native_tools = False
                messages[0] = {"role": "system", "content": _build_system_prompt(False)}
                trace.append({"step": step, "event": "protocol_fallback", "to": "json", "error": str(exc)[:200]})
                fb_rem = _remaining_wall(3.0)
                if fb_rem < 3.0:
                    stop_reason = "wall_timeout"
                    break
                res = llm_worker.chat_completion(
                    cfg,
                    messages,
                    model=active_model,
                    tier=active_tier,
                    allow_failover=allow_failover,
                    temperature=0.15,
                    max_tokens=4096,
                    total_timeout_sec=fb_rem,
                )
            elif (
                isinstance(exc, llm_worker.ProviderCallError)
                and exc.kind == "timeout"
                and (time.monotonic() - t_start) >= max(1.0, wall_timeout_sec - 6.0)
            ):
                stop_reason = "wall_timeout"
                trace.append({"step": step, "event": "wall_timeout", "error": str(exc)[:400]})
                break
            else:
                stop_reason = f"llm_error: {str(exc)[:200]}"
                trace.append({"step": step, "event": "llm_error", "error": str(exc)[:400]})
                break

        last_served_model = str(res.get("served_model") or res.get("requested_model") or last_served_model)
        last_served_provider = str(res.get("provider_id") or last_served_provider)
        if res.get("failover_used"):
            failover_events += 1
            trace.append({
                "step": step,
                "event": "channel_failover",
                "provider": last_served_provider,
                "model": last_served_model,
                "tier": res.get("tier") or active_tier,
            })

        usage = res.get("usage") or {}
        total_tokens += int(usage.get("total_tokens") or 0)

        # Parse actions
        calls_to_run: list[tuple[str | None, str, dict[str, Any]]] = []
        raw_tool_calls = res.get("tool_calls") or []
        if use_native_tools and raw_tool_calls:
            # Append assistant message preserving tool_calls
            asst_msg: dict[str, Any] = {
                "role": "assistant",
                "content": res.get("content") or "",
                "tool_calls": raw_tool_calls,
            }
            messages.append(asst_msg)
            for tc in raw_tool_calls[:6]:
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "").strip()
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    parsed_args = raw_args
                else:
                    try:
                        parsed_args = json.loads(str(raw_args or "{}"))
                    except Exception:
                        parsed_args = {}
                calls_to_run.append((str(tc.get("id") or f"call_{step}"), tname, parsed_args))
        else:
            content = str(res.get("content") or "")
            messages.append({"role": "assistant", "content": content})
            if not content:
                messages.append({"role": "user", "content": "上一轮输出为空，请调用工具或输出合法 JSON 动作对象。"})
                trace.append({"step": step, "event": "empty_response"})
                continue
            try:
                payload = llm_worker.extract_json_payload(content)
                if not isinstance(payload, dict) or not payload.get("action"):
                    raise ValueError("JSON 必须包含 action 字段")
                tname = str(payload["action"]).strip()
                targs = payload.get("args") if isinstance(payload.get("args"), dict) else {}
                calls_to_run.append((None, tname, targs))
            except Exception as exc:
                if use_native_tools:
                    # Model replied with plain text without calling a tool -> nudge it
                    messages.append({
                        "role": "user",
                        "content": "请通过工具调用执行操作；若已完成全部修改并验收通过，请调用 `finish` 工具提交总结。",
                    })
                else:
                    messages.append({
                        "role": "user",
                        "content": f"无法解析 JSON 动作（{exc}）。请严格只输出一个形如 {{\"thought\":\"...\",\"action\":\"...\",\"args\":{{}}}} 的 JSON 对象。",
                    })
                trace.append({"step": step, "event": "parse_nudge", "error": str(exc)[:200]})
                continue

        finished = False
        tripped = False
        for call_id, tname, targs in calls_to_run:
            call_sig = hashlib.sha1(
                f"{tname}:{json.dumps(targs, sort_keys=True, ensure_ascii=False)}".encode("utf-8", errors="ignore")
            ).hexdigest()[:12]
            if call_sig == last_call_sig:
                repeat_call_count += 1
            else:
                last_call_sig = call_sig
                repeat_call_count = 1

            if repeat_call_count >= 3:
                if _try_escalate("repeated_tool_call"):
                    break
                stop_reason = "repeated_tool_call"
                tripped = True
                break

            try:
                obs, fin_sig = _exec_tool(tname, targs)
                ok_flag = True
            except Exception as exc:
                obs = json.dumps({"error": str(exc)}, ensure_ascii=False)
                fin_sig = None
                ok_flag = False

            if repeat_call_count == 2 and fin_sig is None:
                obs += "\n[警告] 你刚刚重复了完全相同的工具调用，请勿原地打转，换思路推进或调用 finish(give_up=true)。"

            clipped_obs = _truncate_text(obs, _SUBAGENT_TOOL_RESULT_CHAR_CAP)
            trace.append({
                "step": step,
                "provider": last_served_provider,
                "model": active_model or last_served_model,
                "tool": tname,
                "args_keys": sorted(targs.keys()) if isinstance(targs, dict) else [],
                "ok": ok_flag,
                "obs_preview": clipped_obs[:240],
            })

            if call_id is not None:
                messages.append({"role": "tool", "tool_call_id": call_id, "content": clipped_obs})
            else:
                messages.append({"role": "user", "content": f"工具 `{tname}` 执行结果：\n{clipped_obs}"})

            if fin_sig is not None:
                final_summary = fin_sig.get("summary") or ""
                final_ver_note = fin_sig.get("verification_note") or ""
                if fin_sig.get("give_up"):
                    status = "escalated_to_parent"
                    stop_reason = "agent_give_up"
                elif dry_run:
                    status = "dry_run_ok"
                    stop_reason = "completed"
                elif read_only:
                    status = "completed"
                    stop_reason = "completed"
                else:
                    status = "passed" if (not clean_check_cmd or last_check_rc == 0) else "failed"
                    stop_reason = "completed"
                finished = True
                break

            if consecutive_same_fail >= 2:
                if _try_escalate("stalled_check_failure"):
                    break
                stop_reason = "stalled_check_failure"
                tripped = True
                break

        if finished or tripped:
            break
    else:
        if not stop_reason:
            stop_reason = "max_steps"

    # 6. Collect final git diff & status and save all artifacts
    git_stat = ""
    diff_text = ""
    if llm_worker._is_git_repo(root):
        st = llm_worker._run_git(root, ["status", "--short"], timeout=15)
        git_stat = llm_worker._decode_bytes(st.stdout).strip()
        df = llm_worker._run_git(root, ["diff", "HEAD"], timeout=30)
        diff_text = llm_worker._decode_bytes(df.stdout)

    elapsed_sec = round(time.monotonic() - t_start, 2)
    reported_model = active_model or last_served_model
    full_report: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "stop_reason": stop_reason,
        "provider": last_served_provider,
        "model": reported_model,
        "tier": active_tier,
        "initial_model": use_model,
        "failover_events": failover_events,
        "escalated": escalated,
        "protocol_used": "tools" if use_native_tools else "json",
        "workdir": str(root),
        "worktree_created": wt_created,
        "worktree_name": wt_name_used,
        "worktree_branch": wt_branch,
        "read_only": read_only,
        "dry_run": dry_run,
        "check_cmd": clean_check_cmd,
        "baseline_returncode": baseline_rc,
        "last_check_returncode": last_check_rc,
        "check_runs": check_runs,
        "steps_used": steps_used,
        "max_steps": max_steps,
        "elapsed_sec": elapsed_sec,
        "total_tokens": total_tokens,
        "changed_files": sorted(changed_files),
        "git_status_short": git_stat,
        "diff_stat": _summarize_diff_stat(diff_text) if diff_text else {"files_changed": 0, "insertions": 0, "deletions": 0, "files": []},
        "summary": final_summary,
        "verification_note": final_ver_note,
        "last_check_output": last_check_out,
    }

    summary_md = _build_handoff_markdown(full_report, diff_text)
    artifacts = save_run_artifacts(
        artifact_root_dir,
        prefix="task",
        run_id=run_id,
        result=full_report,
        summary_md=summary_md,
        diff_text=diff_text if diff_text else None,
        check_log=last_check_out if last_check_out else None,
        trace=trace,
    )

    # Return compact parent-friendly summary (full details are already safely offloaded in artifacts)
    compact_return: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "stop_reason": stop_reason,
        "provider": last_served_provider,
        "model": reported_model,
        "tier": active_tier,
        "failover_events": failover_events,
        "escalated": escalated,
        "protocol_used": "tools" if use_native_tools else "json",
        "workdir": str(root),
        "worktree_created": wt_created,
        "worktree_branch": wt_branch,
        "steps_used": steps_used,
        "max_steps": max_steps,
        "elapsed_sec": elapsed_sec,
        "total_tokens": total_tokens,
        "changed_files": sorted(changed_files),
        "diff_stat": full_report["diff_stat"],
        "last_check_returncode": last_check_rc,
        "summary": _truncate_text(final_summary, 900),
        "verification_note": _truncate_text(final_ver_note, 300),
        "last_check_output_tail": _truncate_text(last_check_out, 900, head_ratio=0.4, omission_hint="完整日志见 artifacts.check_log") if last_check_rc not in (None, 0) else "",
        "artifacts": artifacts,
    }
    return compact_return
