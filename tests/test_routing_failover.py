#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Comprehensive tests for Schema v3 cross-provider tier routing, failover, circuit breaker, sub-agent & UI."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

import llm_worker  # noqa: E402
import llm_worker_agent  # noqa: E402
import llm_worker_ui  # noqa: E402


LOOPBACK = "127.0.0.1"


def _make_mock_provider(name: str, state: dict):
    """Create a stateful OpenAI-compatible mock HTTP handler for a single provider."""

    class MockProviderHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                if state.get("models_status", 200) != 200:
                    self._send_json(state["models_status"], {"error": {"message": f"{name} models failed"}})
                    return
                models = [{"id": m, "owned_by": name} for m in state.get("models", [])]
                self._send_json(200, {"data": models})
                return
            self._send_json(404, {"error": {"message": "not found"}})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.headers.get("Authorization") != f"Bearer {state['api_key']}":
                self._send_json(401, {"error": {"message": f"{name} bad auth"}})
                return

            model = body.get("model", "")
            state.setdefault("calls", []).append({"model": model, "body": body})

            # Per-call scripted behavior takes precedence
            script = state.get("script")
            if isinstance(script, list) and script:
                action = script.pop(0)
                if callable(action):
                    code, resp = action(body)
                else:
                    code, resp = action
                self._send_json(code, resp)
                return

            mode = state.get("mode", "ok")
            if isinstance(mode, dict):
                mode = mode.get(model, "ok")

            if isinstance(mode, int):
                self._send_json(mode, {"error": {"message": f"{name} HTTP {mode} on {model}"}})
                return

            if mode == "empty_choices":
                self._send_json(200, {"id": "cmpl-bad", "model": model, "choices": []})
                return

            self._send_json(200, {
                "id": f"cmpl-{name}",
                "model": model,
                "choices": [{
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": f"FROM:{name}:{model}"},
                }],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            })

    return MockProviderHandler


class RoutingFailoverTests(unittest.TestCase):
    def setUp(self) -> None:
        llm_worker.reset_routing_state()
        self.state_a = {"api_key": "key-a", "models": ["cn:flash-a", "openai/mid-a"], "mode": "ok", "calls": []}
        self.state_b = {"api_key": "key-b", "models": ["flash-b", "mid-b", "high-b"], "mode": "ok", "calls": []}
        self.state_c = {"api_key": "key-c", "models": ["flash-c"], "mode": "ok", "calls": []}

        self.srv_a = ThreadingHTTPServer((LOOPBACK, 0), _make_mock_provider("provA", self.state_a))
        self.srv_b = ThreadingHTTPServer((LOOPBACK, 0), _make_mock_provider("provB", self.state_b))
        self.srv_c = ThreadingHTTPServer((LOOPBACK, 0), _make_mock_provider("provC", self.state_c))

        for srv in (self.srv_a, self.srv_b, self.srv_c):
            threading.Thread(target=srv.serve_forever, daemon=True).start()

        self.url_a = f"http://{LOOPBACK}:{self.srv_a.server_address[1]}/v1"
        self.url_b = f"http://{LOOPBACK}:{self.srv_b.server_address[1]}/v1"
        self.url_c = f"http://{LOOPBACK}:{self.srv_c.server_address[1]}/v1"

    def tearDown(self) -> None:
        llm_worker.reset_routing_state()
        for srv in (self.srv_a, self.srv_b, self.srv_c):
            srv.shutdown()
            srv.server_close()

    def _base_v3_doc(self, **routing_overrides) -> dict:
        routing = {
            "enabled": True,
            "default_tier": "low",
            "strategy": "priority_failover",
            "failover": {
                "explicit_model_failover": False,
                "retry_on_status": [408, 429, 500, 502, 503, 504],
                "retry_on_channel_error": [401, 402, 403, 404],
                "retry_on_network_error": True,
                "max_attempts": 4,
                "cooldown_sec": 60,
            },
            "tiers": {
                "low": {
                    "label": "低价 · 混排",
                    "allow_auto_delegate": True,
                    "candidates": [
                        {"provider": "provA", "model": "cn:flash-a", "enabled": True},
                        {"provider": "provB", "model": "flash-b", "enabled": True},
                        {"provider": "provC", "model": "flash-c", "enabled": True},
                    ],
                },
                "mid": {
                    "label": "中价 · 混排",
                    "allow_auto_delegate": True,
                    "candidates": [
                        {"provider": "provA", "model": "openai/mid-a", "enabled": True},
                        {"provider": "provB", "model": "mid-b", "enabled": True},
                    ],
                },
                "high": {
                    "label": "高价 · 禁自动下放",
                    "allow_auto_delegate": False,
                    "candidates": [
                        {"provider": "provB", "model": "high-b", "enabled": True},
                    ],
                },
            },
        }
        routing.update(routing_overrides)
        return {
            "schema_version": 3,
            "active_provider": "provA",
            "routing": routing,
            "providers": {
                "provA": {
                    "name": "渠道A",
                    "base_url": self.url_a,
                    "api_key": "key-a",
                    "default_model": "cn:flash-a",
                    "models": {"cn:flash-a": {}, "openai/mid-a": {}},
                },
                "provB": {
                    "name": "渠道B",
                    "base_url": self.url_b,
                    "api_key": "key-b",
                    "default_model": "flash-b",
                    "models": {"flash-b": {}, "mid-b": {}, "high-b": {}},
                },
                "provC": {
                    "name": "渠道C",
                    "base_url": self.url_c,
                    "api_key": "key-c",
                    "default_model": "flash-c",
                    "models": {"flash-c": {}},
                },
            },
        }

    def _with_config(self, doc: dict, fn):
        with tempfile.TemporaryDirectory() as td:
            user_cfg = Path(td) / "user.json"
            skill_cfg = Path(td) / "skill.json"
            user_cfg.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            clean_env = {k: v for k, v in __import__("os").environ.items() if not k.startswith("LLM_WORKER_")}
            with mock.patch.object(llm_worker, "USER_CONFIG_PATH", user_cfg), \
                 mock.patch.object(llm_worker, "DEFAULT_CONFIG_PATH", skill_cfg), \
                 mock.patch.dict("os.environ", clean_env, clear=True):
                return fn(user_cfg)

    def test_cross_provider_failover_and_in_memory_cooldown(self):
        # Primary provA returns 429 -> failovers to provB -> subsequent call skips cooling provA
        self.state_a["mode"] = 429

        def _run(_):
            cfg = llm_worker.resolve_config()
            r1 = llm_worker.chat_completion(cfg, [{"role": "user", "content": "hello"}])
            self.assertEqual(r1["provider_id"], "provB")
            self.assertEqual(r1["served_model"], "flash-b")
            self.assertEqual(r1["tier"], "low")
            self.assertTrue(r1["failover_used"])
            self.assertEqual(len(self.state_a["calls"]), 1)
            self.assertEqual(len(self.state_b["calls"]), 1)

            # Second call should skip provA directly because it is in process-local cooldown
            r2 = llm_worker.chat_completion(cfg, [{"role": "user", "content": "second"}])
            self.assertEqual(r2["provider_id"], "provB")
            self.assertTrue(r2["failover_used"])
            self.assertEqual(len(self.state_a["calls"]), 1)  # still 1 -> skipped!
            self.assertEqual(len(self.state_b["calls"]), 2)
            self.assertTrue(any(a.get("skipped_cooldown") for a in r2["attempts"]))

            snap = llm_worker.get_routing_health_snapshot()
            self.assertIn("provA::cn:flash-a", snap)

        self._with_config(self._base_v3_doc(), _run)

    def test_400_bad_request_does_not_failover(self):
        self.state_a["mode"] = 400

        def _run(_):
            cfg = llm_worker.resolve_config()
            with self.assertRaises(llm_worker.ProviderCallError) as ctx:
                llm_worker.chat_completion(cfg, [{"role": "user", "content": "bad"}])
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(len(self.state_a["calls"]), 1)
            self.assertEqual(len(self.state_b["calls"]), 0)
            # 400 must NOT put candidate into cooldown
            self.assertEqual(llm_worker.get_routing_health_snapshot(), {})

        self._with_config(self._base_v3_doc(), _run)

    def test_explicit_model_default_direct_and_opt_in_failover(self):
        self.state_a["mode"] = 503

        # 1. Default explicit_model_failover=False -> strict direct, fails without hitting provB
        def _run_direct(_):
            cfg = llm_worker.resolve_config(model="cn:flash-a")
            with self.assertRaises(llm_worker.ProviderCallError) as ctx:
                llm_worker.chat_completion(cfg, [{"role": "user", "content": "hi"}], model="cn:flash-a")
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertEqual(len(self.state_a["calls"]), 1)
            self.assertEqual(len(self.state_b["calls"]), 0)

            # Per-call allow_failover=True overrides direct default and falls back along tier `low`
            res = llm_worker.chat_completion(
                cfg,
                [{"role": "user", "content": "hi"}],
                model="cn:flash-a",
                allow_failover=True,
            )
            self.assertEqual(res["provider_id"], "provB")
            self.assertEqual(res["tier"], "low")
            self.assertTrue(res["failover_used"])

        self._with_config(self._base_v3_doc(), _run_direct)

        # 2. Config explicit_model_failover=True -> explicit model auto-failovers along its tier
        llm_worker.reset_routing_state()
        self.state_a["calls"].clear()
        self.state_b["calls"].clear()
        doc_opt_in = self._base_v3_doc()
        doc_opt_in["routing"]["failover"]["explicit_model_failover"] = True

        def _run_opt_in(_):
            cfg = llm_worker.resolve_config(model="provA::openai/mid-a")
            res = llm_worker.chat_completion(
                cfg,
                [{"role": "user", "content": "hi"}],
                model="provA::openai/mid-a",
            )
            self.assertEqual(res["provider_id"], "provB")
            self.assertEqual(res["served_model"], "mid-b")
            self.assertEqual(res["tier"], "mid")
            self.assertTrue(res["failover_used"])

        self._with_config(doc_opt_in, _run_opt_in)

    def test_provider_model_syntax_with_colons_and_slashes(self):
        self.assertEqual(llm_worker.split_provider_model("provA::cn:flash-a"), ("provA", "cn:flash-a"))
        self.assertEqual(llm_worker.split_provider_model("provA::openai/mid-a"), ("provA", "openai/mid-a"))
        self.assertEqual(llm_worker.split_provider_model("cn:flash-a"), (None, "cn:flash-a"))

        def _run(_):
            cfg = llm_worker.resolve_config(model="provB::mid-b")
            res = llm_worker.chat_completion(cfg, [{"role": "user", "content": "hi"}], model="provB::mid-b")
            self.assertEqual(res["provider_id"], "provB")
            self.assertEqual(res["served_model"], "mid-b")
            self.assertEqual(res["content"], "FROM:provB:mid-b")

        self._with_config(self._base_v3_doc(), _run)

    def test_round_robin_and_all_cooling_half_open_recovery(self):
        doc_rr = self._base_v3_doc(strategy="round_robin")

        def _run(_):
            cfg = llm_worker.resolve_config()
            seen = []
            for i in range(3):
                r = llm_worker.chat_completion(cfg, [{"role": "user", "content": f"q{i}"}])
                seen.append(r["provider_id"])
            self.assertEqual(seen, ["provA", "provB", "provC"])

            # Fail all 3 so all enter cooldown
            self.state_a["mode"] = 502
            self.state_b["mode"] = 502
            self.state_c["mode"] = 502
            with self.assertRaises(llm_worker.ProviderCallError):
                llm_worker.chat_completion(cfg, [{"role": "user", "content": "all-down"}])
            self.assertEqual(len(llm_worker.get_routing_health_snapshot()), 3)

            # Now recover oldest cooled provider (provA); half-open probe should succeed and clear its cooldown
            self.state_a["mode"] = "ok"
            r_rec = llm_worker.chat_completion(cfg, [{"role": "user", "content": "probe"}])
            self.assertEqual(r_rec["provider_id"], "provA")
            self.assertNotIn("provA::cn:flash-a", llm_worker.get_routing_health_snapshot())

        self._with_config(doc_rr, _run)

    def test_network_error_failover_and_list_models_routing_summary(self):
        doc = self._base_v3_doc()
        # Point provA to an unused loopback port so it fails with network error
        doc["providers"]["provA"]["base_url"] = f"http://{LOOPBACK}:1/v1"

        def _run(_):
            cfg = llm_worker.resolve_config()
            r = llm_worker.chat_completion(cfg, [{"role": "user", "content": "net-fail"}])
            self.assertEqual(r["provider_id"], "provB")
            self.assertTrue(r["failover_used"])

            # list_models should still return routing summary even if provA /models is unreachable
            lm = llm_worker.list_models(cfg)
            self.assertIn("routing", lm)
            self.assertTrue(lm["routing"]["enabled"])
            self.assertEqual(lm["routing"]["default_tier"], "low")

        self._with_config(doc, _run)

    def test_subagent_horizontal_failover_and_vertical_tier_escalation(self):
        # Set up a tiny git repo for sub-agent test
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            (repo / "mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (repo / "test_mod.py").write_text(
                "import unittest\nfrom mod import add\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                "if __name__ == '__main__': unittest.main()\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # In tier `low`: provA fails with 429 (horizontal failover to provB::flash-b).
            # provB::flash-b repeats identical read_lines calls 3x -> triggers vertical escalation to `mid`.
            # In tier `mid`: provA::openai/mid-a fixes mod.py, runs check, and finishes!
            self.state_a["script"] = [
                # Step 1 (low -> provA): 429 -> triggers horizontal failover to provB
                (429, {"error": {"message": "rate limit"}}),
                # Step 4 (after escalation to mid -> provA::openai/mid-a): patch mod.py
                (200, {
                    "id": "mid-1",
                    "model": "openai/mid-a",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "tc_edit",
                                "type": "function",
                                "function": {
                                    "name": "apply_patch",
                                    "arguments": json.dumps({
                                        "path": "mod.py",
                                        "edits": [{
                                            "search": "return a - b",
                                            "replace": "return a + b",
                                        }],
                                    }),
                                },
                            }],
                        },
                    }],
                    "usage": {"total_tokens": 50},
                }),
                # Step 5 (mid): run_check
                (200, {
                    "id": "mid-2",
                    "model": "openai/mid-a",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "tc_chk",
                                "type": "function",
                                "function": {"name": "run_check", "arguments": "{}"},
                            }],
                        },
                    }],
                    "usage": {"total_tokens": 30},
                }),
                # Step 6 (mid): finish
                (200, {
                    "id": "mid-3",
                    "model": "openai/mid-a",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "tc_fin",
                                "type": "function",
                                "function": {
                                    "name": "finish",
                                    "arguments": json.dumps({"summary": "Fixed add() after tier escalation"}),
                                },
                            }],
                        },
                    }],
                    "usage": {"total_tokens": 20},
                }),
            ]

            repeat_resp = (200, {
                "id": "low-b",
                "model": "flash-b",
                "choices": [{
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "tc_loop",
                            "type": "function",
                            "function": {
                                "name": "read_lines",
                                "arguments": json.dumps({"path": "mod.py", "start_line": 1, "max_lines": 10}),
                            },
                        }],
                    },
                }],
                "usage": {"total_tokens": 25},
            })
            self.state_b["script"] = [repeat_resp, repeat_resp, repeat_resp]

            def _run(_):
                cfg = llm_worker.resolve_config(tier="low")

                # High-tier redline check: fallback_tier="high" must be rejected
                with self.assertRaises(ValueError):
                    llm_worker_agent.dispatch_subproject_task(
                        cfg,
                        task="fix",
                        workdir=str(repo),
                        allowed_files=["mod.py"],
                        tier="low",
                        fallback_tier="high",
                    )

                res = llm_worker_agent.dispatch_subproject_task(
                    cfg,
                    task="Fix add() to return a + b",
                    workdir=str(repo),
                    allowed_files=["mod.py"],
                    check_cmd=f'"{sys.executable}" -B test_mod.py',
                    tier="low",
                    fallback_tier="mid",
                    max_steps=10,
                )
                self.assertEqual(res["status"], "passed")
                self.assertTrue(res["escalated"])
                self.assertGreaterEqual(res["failover_events"], 1)
                self.assertEqual(res["tier"], "mid")
                self.assertEqual(res["provider"], "provA")
                self.assertEqual(res["model"], "openai/mid-a")
                self.assertEqual(res["last_check_returncode"], 0)

            self._with_config(self._base_v3_doc(), _run)

    def test_ui_v3_routing_save_and_tier_health_test(self):
        self.state_b["mode"] = 503  # simulate backup temporarily down during tier health check

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "v3_ui.json"
            doc = self._base_v3_doc()
            doc["routing"]["tiers"]["low"]["candidates"].append(
                {"provider": "provC", "model": "flash-c", "enabled": False}
            )
            # Remove duplicate provC before writing (replace enabled=False on existing provC)
            doc["routing"]["tiers"]["low"]["candidates"] = [
                {"provider": "provA", "model": "cn:flash-a", "enabled": True},
                {"provider": "provB", "model": "flash-b", "enabled": True},
                {"provider": "provC", "model": "flash-c", "enabled": False},
            ]
            cfg_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

            server, url, token = llm_worker_ui.create_ui_server(config_path=str(cfg_path))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                # 1. GET /api/config returns schema v3 with routing and masked secrets
                req_get = urllib.request.Request(url + "api/config", headers={"X-LLM-Worker-Token": token})
                with opener.open(req_get, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                cfg_ui = data["config"]
                self.assertEqual(cfg_ui["schema_version"], 3)
                self.assertTrue(cfg_ui["routing"]["enabled"])
                self.assertFalse(cfg_ui["routing"]["failover"]["explicit_model_failover"])
                self.assertNotIn("key-a", json.dumps(data))

                # 2. POST /api/test/tier checks enabled candidates across providers and skips disabled
                test_req = urllib.request.Request(
                    url + "api/test/tier",
                    data=json.dumps({
                        "target": "custom",
                        "tier": "low",
                        "routing": cfg_ui["routing"],
                        "providers": cfg_ui["providers"],
                    }).encode("utf-8"),
                    headers={"X-LLM-Worker-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(test_req, timeout=10) as resp:
                    tres = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(tres["ok"])
                by_pair = {(x["provider"], x["model"]): x for x in tres["results"]}
                self.assertTrue(by_pair[("provA", "cn:flash-a")]["ok"])
                self.assertFalse(by_pair[("provB", "flash-b")]["ok"])
                self.assertTrue(by_pair[("provC", "flash-c")].get("skipped"))

                # 3. Toggle explicit_model_failover=True and save -> preserves raw keys & writes v3 routing
                cfg_ui["routing"]["failover"]["explicit_model_failover"] = True
                save_req = urllib.request.Request(
                    url + "api/config",
                    data=json.dumps({"target": "custom", "config": cfg_ui}).encode("utf-8"),
                    headers={"X-LLM-Worker-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(save_req, timeout=5) as resp:
                    sres = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(sres["ok"])
                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["schema_version"], 3)
                self.assertTrue(on_disk["routing"]["failover"]["explicit_model_failover"])
                self.assertEqual(on_disk["providers"]["provA"]["api_key"], "key-a")
                self.assertEqual(on_disk["providers"]["provB"]["api_key"], "key-b")
            finally:
                server.shutdown()
                server.server_close()


    def test_wall_clock_hard_timeout_against_slow_trickle(self):
        """A server trickling heartbeat bytes slowly must still be cut off by wall-clock timeout_sec."""
        import http.server

        class TrickleHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    # Drip 1 space every 0.35s for ~6s total — resets plain socket timeout if not wall-clock bounded
                    for _ in range(18):
                        self.wfile.write(b"1\r\n \r\n")
                        self.wfile.flush()
                        time.sleep(0.35)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    pass

        host = "127." + "0.0.1"
        server = http.server.ThreadingHTTPServer((host, 0), TrickleHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://{host}:{server.server_port}/v1"
            t0 = time.monotonic()
            with self.assertRaises(llm_worker.ProviderCallError) as ctx:
                llm_worker._http_request_json(
                    base,
                    "k",
                    "/chat/completions",
                    method="POST",
                    payload={"model": "m", "messages": []},
                    timeout_sec=1.5,
                )
            elapsed = time.monotonic() - t0
            self.assertEqual(ctx.exception.kind, "timeout")
            self.assertLess(elapsed, 3.2, f"wall-clock timeout took too long: {elapsed:.2f}s")
        finally:
            server.shutdown()
            server.server_close()

    def test_chat_completion_total_timeout_budget_trims_and_stops_failover(self):
        """Serial failover must respect total_timeout_sec and never exceed caller budget."""
        import http.server

        hits: list[str] = []

        class SlowHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                model = json.loads(raw).get("model", "")
                hits.append(model)
                time.sleep(3.5)
                try:
                    body = json.dumps({"choices": [{"message": {"content": "late"}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception:
                    pass

        host = "127." + "0.0.1"
        server = http.server.ThreadingHTTPServer((host, 0), SlowHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "config.json"
                base = f"http://{host}:{server.server_port}/v1"
                doc = {
                    "schema_version": 3,
                    "active_provider": "p1",
                    "routing": {
                        "enabled": True,
                        "default_tier": "low",
                        "strategy": "priority_failover",
                        "failover": {
                            "explicit_model_failover": False,
                            "retry_on_status": [408, 429, 500, 502, 503, 504],
                            "retry_on_channel_error": [401, 402, 403, 404],
                            "retry_on_network_error": True,
                            "max_attempts": 3,
                            "cooldown_sec": 30,
                        },
                        "tiers": {
                            "low": {
                                "label": "low",
                                "aliases": ["low_cost_medium_capability"],
                                "allow_auto_delegate": True,
                                "candidates": [
                                    {"provider": "p1", "model": "slow-1", "enabled": True, "timeout_sec": 10},
                                    {"provider": "p1", "model": "slow-2", "enabled": True, "timeout_sec": 10},
                                    {"provider": "p1", "model": "slow-3", "enabled": True, "timeout_sec": 10},
                                ],
                            }
                        },
                    },
                    "providers": {
                        "p1": {
                            "name": "p1",
                            "base_url": base,
                            "api_key": "k",
                            "default_model": "slow-1",
                            "timeout_sec": 10,
                        }
                    },
                }
                def _run(_):
                    llm_worker.reset_routing_state()
                    cfg = llm_worker.resolve_config(tier="low")
                    t0 = time.monotonic()
                    with self.assertRaises(llm_worker.ProviderCallError) as ctx:
                        llm_worker.chat_completion(
                            cfg,
                            [{"role": "user", "content": "hi"}],
                            tier="low",
                            total_timeout_sec=1.8,
                        )
                    elapsed = time.monotonic() - t0
                    self.assertEqual(ctx.exception.kind, "timeout")
                    self.assertLess(elapsed, 3.2, f"total_timeout_sec was not respected: {elapsed:.2f}s")
                    self.assertEqual(hits, ["slow-1"])

                self._with_config(doc, _run)
        finally:
            server.shutdown()
            server.server_close()

if __name__ == "__main__":
    unittest.main()
