import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parents[1]
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import llm_worker
import llm_worker_ui

LOOPBACK = "127.0.0.1"


class MockGatewayHandler(BaseHTTPRequestHandler):
    last_chat_bodies: list[dict] = []

    def log_message(self, fmt, *args):
        return

    def _send(self, code: int, obj: dict):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_key(self) -> bool:
        if self.headers.get("Authorization") != "Bearer test-secret-key":
            self._send(401, {"error": "invalid api key"})
            return False
        return True

    def do_GET(self):
        if not self._check_key():
            return
        if self.path == "/v1/models":
            self._send(200, {
                "object": "list",
                "data": [
                    {
                        "id": "model-standard",
                        "owned_by": "test-org",
                        "context_length": 131072,
                        "max_output_tokens": 8192,
                        "supported_parameters": ["temperature", "max_tokens", "response_format"],
                    },
                    {
                        "id": "model-reasoning-strict",
                        "owned_by": "test-org",
                    },
                ],
            })
            return
        if self.path == "/v1/models/model-reasoning-strict":
            self._send(200, {
                "id": "model-reasoning-strict",
                "context_window": 200000,
                "max_completion_tokens": 16384,
            })
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._check_key():
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.__class__.last_chat_bodies.append(body)
        model = body.get("model")

        if model == "model-reasoning-strict":
            if "max_tokens" in body:
                self._send(400, {"error": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."})
                return
            if "temperature" in body:
                self._send(400, {"error": "Unsupported value: 'temperature' does not support 0.2 with this model. Only the default value is supported."})
                return
            if body.get("response_format"):
                self._send(400, {"error": "response_format json_object not supported"})
                return
            self._send(200, {
                "model": "model-reasoning-strict-2026",
                "choices": [{
                    "message": {"content": "OK", "reasoning_content": "thinking..."},
                    "finish_reason": "stop",
                }],
                "usage": {"total_tokens": 12},
            })
            return

        self._send(200, {
            "model": model,
            "choices": [{
                "message": {"content": '{"ok": true}' if body.get("response_format") else "OK"},
                "finish_reason": "stop",
            }],
            "usage": {"total_tokens": 10},
        })


class LlmWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gw = ThreadingHTTPServer((LOOPBACK, 0), MockGatewayHandler)
        cls.gw_port = cls.gw.server_address[1]
        cls.gw_url = f"http://{LOOPBACK}:{cls.gw_port}/v1"
        cls.gw_thread = threading.Thread(target=cls.gw.serve_forever, daemon=True)
        cls.gw_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.gw.shutdown()
        cls.gw.server_close()

    def setUp(self):
        MockGatewayHandler.last_chat_bodies.clear()

    def test_v1_flat_config_backward_compat(self):
        with tempfile.TemporaryDirectory() as td:
            user_cfg = Path(td) / "user.json"
            skill_cfg = Path(td) / "skill.json"
            user_cfg.write_text(json.dumps({
                "base_url": self.gw_url,
                "api_key": "test-secret-key",
                "default_model": "model-standard",
                "allowed_models": ["model-standard"],
            }), encoding="utf-8")
            with mock.patch.object(llm_worker, "USER_CONFIG_PATH", user_cfg), \
                 mock.patch.object(llm_worker, "DEFAULT_CONFIG_PATH", skill_cfg), \
                 mock.patch.dict("os.environ", {}, clear=True):
                cfg = llm_worker.resolve_config()
                self.assertEqual(cfg.base_url, self.gw_url)
                self.assertEqual(cfg.default_model, "model-standard")
                self.assertEqual(cfg.allowed_models, ("model-standard",))

    def test_v2_multi_provider_and_model_params_runtime(self):
        with tempfile.TemporaryDirectory() as td:
            user_cfg = Path(td) / "user.json"
            skill_cfg = Path(td) / "skill.json"
            user_cfg.write_text(json.dumps({
                "schema_version": 2,
                "active_provider": "p2",
                "providers": {
                    "p1": {
                        "name": "P1",
                        "base_url": f"http://{LOOPBACK}:9999/v1",
                        "api_key": "other",
                        "default_model": "m1",
                    },
                    "p2": {
                        "name": "P2",
                        "base_url": self.gw_url,
                        "api_key": "test-secret-key",
                        "default_model": "model-reasoning-strict",
                        "models": {
                            "model-reasoning-strict": {
                                "context_window": 200000,
                                "max_tokens": 2048,
                                "max_tokens_field": "max_completion_tokens",
                                "supports_temperature": False,
                                "supports_reasoning": True,
                            }
                        },
                    },
                },
            }), encoding="utf-8")
            with mock.patch.object(llm_worker, "USER_CONFIG_PATH", user_cfg), \
                 mock.patch.object(llm_worker, "DEFAULT_CONFIG_PATH", skill_cfg), \
                 mock.patch.dict("os.environ", {}, clear=True):
                cfg = llm_worker.resolve_config()
                res = llm_worker.chat_completion(
                    cfg,
                    [{"role": "user", "content": "hi"}],
                    temperature=0.7,
                    max_tokens=8192,
                )
                self.assertEqual(res["content"], "OK")
                sent = MockGatewayHandler.last_chat_bodies[-1]
                self.assertNotIn("temperature", sent)
                self.assertNotIn("max_tokens", sent)
                self.assertEqual(sent["max_completion_tokens"], 2048)

    def test_probe_models_and_deep_fallback(self):
        discovered = llm_worker.probe_provider_models(self.gw_url, "test-secret-key")
        self.assertTrue(discovered["ok"])
        self.assertEqual(discovered["count"], 2)
        by_id = {m["id"]: m for m in discovered["models"]}
        self.assertEqual(by_id["model-standard"]["params"]["context_window"], 131072)
        self.assertEqual(by_id["model-standard"]["params"]["max_tokens"], 8192)
        self.assertEqual(by_id["model-standard"]["params"]["probe_source"], "api_metadata")

        deep = llm_worker.probe_models_batch(
            self.gw_url,
            "test-secret-key",
            ["model-standard", "model-reasoning-strict"],
            seed_map={k: v["params"] for k, v in by_id.items()},
        )
        d_map = {r["id"]: r for r in deep}
        self.assertTrue(d_map["model-standard"]["ok"])
        self.assertTrue(d_map["model-standard"]["params"]["supports_json_mode"])

        strict = d_map["model-reasoning-strict"]
        self.assertTrue(strict["ok"])
        self.assertEqual(strict["params"]["max_tokens_field"], "max_completion_tokens")
        self.assertFalse(strict["params"]["supports_temperature"])
        self.assertTrue(strict["params"]["supports_reasoning"])
        self.assertFalse(strict["params"]["supports_json_mode"])
        self.assertEqual(strict["params"]["context_window"], 200000)
        self.assertEqual(strict["params"]["max_tokens"], 16384)

    def test_ui_server_auth_masking_and_probe(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "ui_config.json"
            cfg_path.write_text(json.dumps({
                "schema_version": 2,
                "active_provider": "default",
                "providers": {
                    "default": {
                        "name": "LocalMock",
                        "base_url": self.gw_url,
                        "api_key": "test-secret-key",
                        "default_model": "model-standard",
                    }
                },
            }), encoding="utf-8")

            server, url, token = llm_worker_ui.create_ui_server(config_path=str(cfg_path))
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                # 1. Missing token rejected
                req_no_tok = urllib.request.Request(url + "api/config")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_no_tok, timeout=5)
                self.assertEqual(ctx.exception.code, 403)

                # 2. Valid token returns masked secret (never raw key)
                req_get = urllib.request.Request(url + "api/config", headers={"X-LLM-Worker-Token": token})
                with opener.open(req_get, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                prov = data["config"]["providers"]["default"]
                self.assertEqual(prov["api_key"], "")
                self.assertTrue(prov["has_api_key"])
                self.assertNotIn("test-secret-key", json.dumps(data))

                # 3. Probe using saved masked key succeeds
                probe_req = urllib.request.Request(
                    url + "api/probe/models",
                    data=json.dumps({
                        "target": "custom",
                        "provider_id": "default",
                        "provider": prov,
                    }).encode("utf-8"),
                    headers={"X-LLM-Worker-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(probe_req, timeout=5) as resp:
                    pres = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(pres["count"], 2)

                # 4. Save with api_key_action='keep' preserves raw key on disk
                prov["name"] = "LocalMock-Renamed"
                save_req = urllib.request.Request(
                    url + "api/config",
                    data=json.dumps({"target": "custom", "config": data["config"]}).encode("utf-8"),
                    headers={"X-LLM-Worker-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(save_req, timeout=5) as resp:
                    sres = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(sres["ok"])
                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["providers"]["default"]["name"], "LocalMock-Renamed")
                self.assertEqual(on_disk["providers"]["default"]["api_key"], "test-secret-key")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
