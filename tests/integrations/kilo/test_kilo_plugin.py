"""The Kilo Code plugin copies daedalus limits into the Kilo config."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[3] / "integrations" / "kilo" / "daedalus.js"
KEY = "sk-test"
ROWS = [
  {
    "id": "daedalus/auto",
    "object": "model",
    "owned_by": "daedalus",
    "max_input_tokens": 262144,
    "max_output_tokens": 32768,
    "supports_function_calling": True,
    "supports_reasoning": True,
    "supported_efforts": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
  },
  {
    "id": "gemini/gemini-3.7-flash",
    "object": "model",
    "owned_by": "daedalus",
    "max_input_tokens": 1048576,
    "supports_reasoning": False,
    "supports_vision": True,
  },
]
DRIVER = """
const mod = await import(process.argv[1]);
const hooks = [];
for (const plugin of new Set(Object.values(mod))) hooks.push(await plugin({}));
const config = JSON.parse(process.argv[2]);
for (const hook of hooks) await hook.config?.(config);
console.log(JSON.stringify(config));
"""


class Stub(BaseHTTPRequestHandler):
  def do_GET(self) -> None:
    allowed = self.headers.get("Authorization") == f"Bearer {KEY}"
    body = json.dumps({"object": "list", "data": ROWS} if allowed else {}).encode()
    self.send_response(200 if allowed else 401)
    self.send_header("Content-Type", "application/json")
    self.end_headers()
    self.wfile.write(body)

  def log_message(self, *args: object) -> None:
    pass


def provider(base: str, options: dict | None = None) -> dict:
  return {
    "provider": {
      "daedalus": {
        "options": {"baseURL": base, **(options or {})},
        "models": {
          "daedalus/auto": {"limit": {"context": 1, "input": 5, "output": 9}},
          "gemini/gemini-3.7-flash": {"name": "Flash"},
          "missing/model": {"name": "Kept"},
        },
      },
      "other": {"options": {"baseURL": base}, "models": {"daedalus-like": {}}},
    }
  }


def run(config: dict, data: str, env_key: str = "") -> tuple[dict, str]:
  env = {**os.environ, "XDG_DATA_HOME": data, "DAEDALUS_API_KEY": env_key}
  done = subprocess.run(
    ["node", "--input-type=module", "-e", DRIVER, PLUGIN.as_uri(), json.dumps(config)],
    capture_output=True,
    text=True,
    env=env,
    timeout=30,
    check=True,
  )
  return json.loads(done.stdout)["provider"], done.stderr


def test_patch(base: str, data: str) -> None:
  found, log = run(provider(base, {"apiKey": KEY}), data)
  models = found["daedalus"]["models"]
  expected_variants = {
    "none": {"reasoningEffort": "none"},
    "minimal": {"reasoningEffort": "minimal"},
    "low": {"reasoningEffort": "low"},
    "medium": {"reasoningEffort": "medium"},
    "high": {"reasoningEffort": "high"},
    "xhigh": {"reasoningEffort": "xhigh"},
    "max": {"reasoningEffort": "max"},
  }
  assert models["daedalus/auto"] == {
    "limit": {"context": 262144, "output": 262144},
    "reasoning": True,
    "tool_call": True,
    "variants": expected_variants,
  }, models["daedalus/auto"]
  flash = models["gemini/gemini-3.7-flash"]
  assert flash["limit"] == {"context": 1048576, "output": 1048576}, flash
  assert flash["modalities"] == {"input": ["text", "image"]} and flash["attachment"], (
    flash
  )
  assert flash["reasoning"] is False and flash["name"] == "Flash", flash
  assert "variants" not in flash, "flash row has no supported_efforts"
  assert models["missing/model"] == {"name": "Kept"}, "a model daedalus does not list"
  assert found["other"]["models"] == {"daedalus-like": {}}, "not a daedalus provider"
  assert "patched 2 models" in log, log


def test_keys(base: str, data: str) -> None:
  kilo = Path(data) / "kilo"
  kilo.mkdir()
  (kilo / "auth.json").write_text(json.dumps({"daedalus": {"type": "api", "key": KEY}}))
  found, _ = run(provider(base), data)
  assert "limit" in found["daedalus"]["models"]["gemini/gemini-3.7-flash"], "auth store"
  (kilo / "auth.json").unlink()
  found, _ = run(provider(base), data, env_key=KEY)
  assert "limit" in found["daedalus"]["models"]["gemini/gemini-3.7-flash"], "variable"


def test_fail_open(base: str, data: str) -> None:
  config = provider(base, {"apiKey": "sk-wrong"})
  found, log = run(config, data)
  assert found == config["provider"], "no change on an error"
  assert "fail open GET" in log and "HTTP 401" in log, log


def test_preserves_user_variants(base: str, data: str) -> None:
  user_variants = {
    "custom-low": {"reasoningEffort": "low"},
    "custom-high": {"reasoningEffort": "high"},
  }
  config = provider(base, {"apiKey": KEY})
  config["provider"]["daedalus"]["models"]["daedalus/auto"]["variants"] = user_variants
  found, _ = run(config, data)
  assert found["daedalus"]["models"]["daedalus/auto"]["variants"] == user_variants, (
    "user variants preserved"
  )


@pytest.fixture(scope="module")
def base():
  if shutil.which("node") is None:
    pytest.skip("no node")
  server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  yield f"http://127.0.0.1:{server.server_address[1]}/v1"
  server.shutdown()


@pytest.fixture(scope="module")
def data(tmp_path_factory: pytest.TempPathFactory) -> str:
  return str(tmp_path_factory.mktemp("kilo"))
