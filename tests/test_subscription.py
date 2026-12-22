"""OpenCode 订阅直连的测试：登录门槛、通道选择、错误映射、脱敏与不读凭据。"""

from __future__ import annotations

import builtins
import http.server
import io
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

import pytest
from skip_reasons import WINDOWS_ONLY, config_missing

from loop_graph_core import subscription
from loop_graph_core.llm import LLMPermanentError, LLMResponseError, LLMTransientError
from loop_graph_core.provider_login import (
    Integration,
    ProviderLoginError,
    ProviderLoginStatus,
    provider_login_status,
)
from loop_graph_core.subscription import (
    DEFAULT_LOGIN_PROVIDER,
    ENV_MODEL,
    ENV_SERVER_URL,
    ENV_TIMEOUT,
    ERROR_EXCERPT_LIMIT,
    GENERATE_PATH,
    JSON_ONLY_SUFFIX,
    MODEL_HINT_LIMIT,
    ModelRef,
    OpenCodeServerLLM,
)


class _StaticBackend:
    """测试用登录后端：固定返回一份集成列表（不发子进程）。"""

    name = "static"

    def __init__(self, items: Sequence[Integration]) -> None:
        self.items = list(items)

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        return list(self.items)


def _logged_in_backend() -> _StaticBackend:
    return _StaticBackend([Integration("OpenCode Go", "OpenCode Go", "stored", "static")])


def _logged_out_backend() -> _StaticBackend:
    return _StaticBackend([])


def _full_env(**extra: str) -> dict[str, str]:
    """完整环境副本：去掉订阅相关变量，保证测试不受宿主环境影响。"""
    env = dict(os.environ)
    for key in [name for name in env if name.upper().startswith("LOOP_OPENCODE_")]:
        env.pop(key)
    env.update(extra)
    return env


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """按脚本回放 HTTP 响应，并记录收到的请求（路径 / 头 / JSON body）。"""

    responses: ClassVar[list[tuple[int, str]]] = []
    requests: ClassVar[list[dict]] = []
    delay: ClassVar[float] = 0.0

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        _StubHandler.requests.append(
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": json.loads(body),
            }
        )
        if _StubHandler.delay:
            time.sleep(_StubHandler.delay)
        status, payload = _StubHandler.responses.pop(0)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(payload.encode("utf-8"))
        except OSError:
            pass  # 客户端已超时断开：安静收尾

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def stub_server():
    _StubHandler.responses = []
    _StubHandler.requests = []
    _StubHandler.delay = 0.0
    server = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()


class _RedirectHandler(http.server.BaseHTTPRequestHandler):
    """总是回 3xx 并指向 `target`：验证生成请求不跟随重定向。"""

    target: ClassVar[str] = ""
    code: ClassVar[int] = 302

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        self.send_response(_RedirectHandler.code)
        self.send_header("Location", _RedirectHandler.target)
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


class _CountingHandler(http.server.BaseHTTPRequestHandler):
    """统计被访问次数（任何方法都算）：重定向目标必须保持零请求。"""

    hits: ClassVar[int] = 0

    def do_GET(self) -> None:
        self._hit()

    def do_POST(self) -> None:
        self._hit()

    def _hit(self) -> None:
        type(self).hits += 1
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data": {"text": "redirected"}}')

    def log_message(self, *args) -> None:
        pass


def _ok(text: str = "ok") -> tuple[int, str]:
    return 200, json.dumps({"data": {"text": text}})


def _http_llm(base_url: str, **kwargs) -> OpenCodeServerLLM:
    kwargs.setdefault("env", {})
    kwargs.setdefault("backends", [_logged_in_backend()])
    return OpenCodeServerLLM(base_url=base_url, **kwargs)


# --------------------------------------------------------------------------- #
# 正常路径
# --------------------------------------------------------------------------- #


def test_http_success_posts_prompt_and_model(stub_server):
    _StubHandler.responses = [_ok("你好")]
    llm = _http_llm(stub_server, model="opencode-go/big-pickle")
    assert llm.complete("系统", "用户") == "你好"
    request = _StubHandler.requests[0]
    assert request["path"] == GENERATE_PATH
    assert request["body"] == {
        "prompt": "系统\n\n用户",
        "model": {"providerID": "opencode-go", "id": "big-pickle"},
    }


def test_no_model_field_uses_server_default(stub_server):
    _StubHandler.responses = [_ok()]
    llm = _http_llm(stub_server)
    assert llm.complete("s", "u") == "ok"
    assert "model" not in _StubHandler.requests[0]["body"]


def test_empty_system_prompt_is_not_prefixed(stub_server):
    _StubHandler.responses = [_ok()]
    llm = _http_llm(stub_server)
    llm.complete("", "只有用户消息")
    assert _StubHandler.requests[0]["body"]["prompt"] == "只有用户消息"


def test_env_config_and_param_priority(stub_server):
    _StubHandler.responses = [_ok()]
    env = {
        ENV_SERVER_URL: "http://127.0.0.1:1",  # 被显式 base_url 覆盖
        ENV_MODEL: " p/m#fast ",
        ENV_TIMEOUT: "5",
    }
    llm = OpenCodeServerLLM(base_url=stub_server, env=env, backends=[_logged_in_backend()])
    assert llm.timeout == 5.0
    assert llm.complete("s", "u") == "ok"
    assert _StubHandler.requests[0]["body"]["model"] == {
        "providerID": "p",
        "id": "m",
        "variant": "fast",
    }
    # 显式 timeout 优先于环境变量；空白 model 变量视为未设置。
    assert OpenCodeServerLLM(timeout=7, env=env).timeout == 7.0
    assert OpenCodeServerLLM(env={ENV_MODEL: "  "}).model is None


def test_custom_headers_are_merged(stub_server):
    _StubHandler.responses = [_ok()]
    llm = _http_llm(
        stub_server,
        headers={"X-Test": "1", "content-type": "application/json; charset=utf-8"},
    )
    llm.complete("s", "u")
    headers = _StubHandler.requests[0]["headers"]
    assert headers["x-test"] == "1"
    assert headers["content-type"] == "application/json; charset=utf-8"


def test_transport_injection_gets_endpoint_and_body():
    calls: list[tuple[str, bytes]] = []

    def transport(url: str, body: bytes) -> bytes:
        calls.append((url, body))
        return json.dumps({"data": {"text": "ok"}}).encode("utf-8")

    llm = OpenCodeServerLLM(
        base_url="http://127.0.0.1:4096/",
        env={},
        backends=[_logged_in_backend()],
        transport=transport,
    )
    assert llm.complete("s", "u") == "ok"
    url, body = calls[0]
    assert url == f"http://127.0.0.1:4096{GENERATE_PATH}"
    assert json.loads(body) == {"prompt": "s\n\nu"}


def test_response_text_returned_verbatim():
    payload = '{"a": 1}'
    llm = OpenCodeServerLLM(
        base_url="http://127.0.0.1:9",
        env={},
        backends=[_logged_in_backend()],
        transport=lambda url, body: json.dumps({"data": {"text": payload}}).encode("utf-8"),
    )
    assert llm.complete("s", "u") == payload


def test_json_mode_appends_suffix(stub_server):
    _StubHandler.responses = [_ok()]
    llm = _http_llm(stub_server)
    llm.complete("s", "u", json_mode=True)
    prompt = _StubHandler.requests[0]["body"]["prompt"]
    assert prompt.endswith(JSON_ONLY_SUFFIX)
    assert "只输出 JSON" in prompt


# --------------------------------------------------------------------------- #
# 登录门槛
# --------------------------------------------------------------------------- #


def _write_login_cli(tmp_path: Path) -> tuple[Path, Path]:
    """写一个假 opencode CLI：记录每次调用；登录探测不输出集成（未登录）。

    `api` 调用（生成通道）才会输出可识别响应：一旦未登录却走到生成通道，
    测试既能从调用记录、也能从返回值发现。
    """
    log = tmp_path / "calls.jsonl"
    script = tmp_path / "fake-opencode.py"
    script.write_text(
        "import json, sys\n"
        f"log = {str(log)!r}\n"
        "with open(log, 'a', encoding='utf-8') as handle:\n"
        "    handle.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
        "if sys.argv[1:2] != ['api']:\n"
        "    sys.exit(0)\n"
        "sys.stdout.write(json.dumps({'data': {'text': 'should-not-run'}}))\n",
        encoding="utf-8",
    )
    return script, log


def _logged_calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]


@pytest.mark.parametrize("channel", ["http", "cli"])
def test_not_logged_in_blocks_generation_channel(tmp_path, stub_server, channel):
    """登录探测允许跑 `auth list`；生成通道必须零请求（HTTP 零请求 / 无 api 子进程）。"""
    script, log = _write_login_cli(tmp_path)
    env = _full_env(OPENCODE_BIN=f'"{sys.executable}" "{script}"')
    llm = OpenCodeServerLLM(
        base_url=stub_server if channel == "http" else None,
        env=env,
    )
    with pytest.raises(ProviderLoginError) as info:
        llm.complete("s", "u")
    assert "opencode auth login" in str(info.value)
    calls = _logged_calls(log)
    assert calls, "登录探测应当执行一次 CLI"
    assert all(call[:1] != ["api"] for call in calls), f"未登录不得启动生成通道：{calls}"
    assert _StubHandler.requests == []


def test_login_provider_none_skips_check():
    calls: list[bytes] = []

    def transport(url: str, body: bytes) -> bytes:
        calls.append(body)
        return b'{"data": {"text": "ok"}}'

    llm = OpenCodeServerLLM(
        base_url="http://127.0.0.1:9",
        env={},
        login_provider=None,
        backends=[_logged_out_backend()],
        transport=transport,
    )
    assert llm.complete("s", "u") == "ok"
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# 错误映射
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("status", [400, 401, 404, 422])
def test_permanent_http_errors(stub_server, status):
    _StubHandler.responses = [(status, "bad request")]
    llm = _http_llm(stub_server)
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    assert info.value.status == status
    assert "旧版本" in str(info.value)


def test_404_hint_includes_model_and_actions(stub_server):
    """不存在的模型：消息给出 model ref、两条排查建议，且整体有界、不泄漏凭据。"""
    _StubHandler.responses = [(404, "ModelNotFoundError token=SECRET-MARK")]
    llm = _http_llm(stub_server, model="opencode-go/subq-savant-1.4-free")
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    message = str(info.value)
    assert info.value.status == 404
    assert "model=opencode-go/subq-savant-1.4-free" in message
    assert "opencode service status" in message
    assert "opencode --version" in message
    assert "/api/model" in message
    assert "full_demo subscription models" in message
    assert "SECRET-MARK" not in message
    assert len(message) <= 700


def test_404_hint_with_variant(stub_server):
    _StubHandler.responses = [(404, "nope")]
    llm = _http_llm(stub_server, model="p/m#fast")
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    assert "model=p/m#fast" in str(info.value)


def test_404_hint_without_model(stub_server):
    _StubHandler.responses = [(404, "nope")]
    llm = _http_llm(stub_server)
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    message = str(info.value)
    assert "model=" not in message
    assert "/api/model" in message


def test_404_hint_truncates_long_model_ref(stub_server):
    _StubHandler.responses = [(404, "nope")]
    llm = _http_llm(stub_server, model=ModelRef("p", "m" * 500))
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    message = str(info.value)
    assert "…" in message
    assert "m" * MODEL_HINT_LIMIT not in message
    assert len(message) <= 700


@pytest.mark.parametrize("status", [500, 502, 503])
def test_transient_http_errors(stub_server, status):
    _StubHandler.responses = [(status, "boom")]
    llm = _http_llm(stub_server)
    with pytest.raises(LLMTransientError) as info:
        llm.complete("s", "u")
    assert info.value.status == status


@pytest.mark.parametrize("status", [501, 505, 507, 599])
def test_every_5xx_is_transient(stub_server, status):
    """订阅通道把全部 500–599 视为瞬时错误，且不附版本护栏提示。"""
    _StubHandler.responses = [(status, "boom")]
    llm = _http_llm(stub_server)
    with pytest.raises(LLMTransientError) as info:
        llm.complete("s", "u")
    assert info.value.status == status
    assert "旧版本" not in str(info.value)


def test_timeout_is_transient(stub_server):
    _StubHandler.responses = [_ok()]
    _StubHandler.delay = 0.5
    llm = _http_llm(stub_server, timeout=0.1)
    with pytest.raises(LLMTransientError):
        llm.complete("s", "u")


def test_transport_timeout_is_transient():
    def transport(url: str, body: bytes) -> bytes:
        raise TimeoutError("timed out")

    llm = OpenCodeServerLLM(
        base_url="http://127.0.0.1:9",
        env={},
        backends=[_logged_in_backend()],
        transport=transport,
    )
    with pytest.raises(LLMTransientError):
        llm.complete("s", "u")


SECRET_DETAIL = "token=SECRET-MARK " + "y" * 500


def _assert_redacted_and_bounded(exc: BaseException) -> None:
    """异常本体与完整 traceback 都不得含明文标记，诊断长度有界。"""
    rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert "SECRET-MARK" not in str(exc)
    assert "SECRET-MARK" not in rendered
    assert len(str(exc)) <= ERROR_EXCERPT_LIMIT + 80


@pytest.mark.parametrize("kind", ["oserror", "urlerror"])
def test_transport_errors_are_redacted_and_bounded(kind):
    def transport(url: str, body: bytes) -> bytes:
        error = OSError(SECRET_DETAIL)
        if kind == "urlerror":
            raise urllib.error.URLError(error)
        raise error

    llm = OpenCodeServerLLM(
        base_url="http://127.0.0.1:9", env={}, backends=[_logged_in_backend()], transport=transport
    )
    with pytest.raises(LLMTransientError) as info:
        llm.complete("s", "u")
    _assert_redacted_and_bounded(info.value)


def test_cli_startup_error_is_redacted_and_bounded(monkeypatch, tmp_path):
    script = _write_cli(tmp_path, "pass\n")

    def boom(*args, **kwargs):
        raise OSError(SECRET_DETAIL)

    monkeypatch.setattr(subscription.subprocess, "Popen", boom)
    llm = OpenCodeServerLLM(env=_cli_env(script), backends=[_logged_in_backend()])
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    _assert_redacted_and_bounded(info.value)


def test_invalid_header_maps_to_permanent(stub_server):
    llm = _http_llm(stub_server, headers={"X-Bad": "line1\r\nInjected: yes"})
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    assert "header" in str(info.value).lower()
    assert _StubHandler.requests == []


def test_invalid_url_maps_to_permanent():
    llm = OpenCodeServerLLM(
        base_url="definitely-not-a-url", env={}, backends=[_logged_in_backend()]
    )
    with pytest.raises(LLMPermanentError):
        llm.complete("s", "u")


@pytest.mark.parametrize("code", [301, 302, 303, 307])
def test_redirects_are_not_followed(code):
    """3xx 不得把请求（含 Authorization）转到别的地址：目标 server 保持零请求。"""
    _CountingHandler.hits = 0
    _RedirectHandler.code = code
    target = http.server.HTTPServer(("127.0.0.1", 0), _CountingHandler)
    redirect = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    _RedirectHandler.target = f"http://127.0.0.1:{target.server_port}/steal"
    servers = (redirect, target)
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
    for thread in threads:
        thread.start()
    try:
        llm = _http_llm(
            f"http://127.0.0.1:{redirect.server_port}",
            headers={"Authorization": "Bearer sk-live-SECRET-MARK-0123456789"},
        )
        with pytest.raises(LLMPermanentError) as info:
            llm.complete("s", "u")
        assert info.value.status == code
        assert _CountingHandler.hits == 0, "重定向目标不得收到任何请求"
        assert "SECRET-MARK" not in str(info.value)
    finally:
        for server in servers:
            server.shutdown()
        for thread in threads:
            thread.join()


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("not json", id="not-json"),
        pytest.param("", id="empty"),
        pytest.param("{}", id="no-data"),
        pytest.param('{"data": {}}', id="no-text"),
        pytest.param('{"data": {"text": 42}}', id="text-not-string"),
        pytest.param('{"data": "text"}', id="data-not-object"),
    ],
)
def test_malformed_response(stub_server, payload):
    _StubHandler.responses = [(200, payload)]
    llm = _http_llm(stub_server)
    with pytest.raises(LLMResponseError):
        llm.complete("s", "u")


def test_error_excerpt_is_redacted_and_limited(stub_server):
    _StubHandler.responses = [(200, '{"token": "SECRET-MARK", "data": {}}')]
    llm = _http_llm(stub_server)
    with pytest.raises(LLMResponseError) as info:
        llm.complete("s", "u")
    message = str(info.value)
    assert "SECRET-MARK" not in message
    assert "***" in message

    _StubHandler.responses = [(200, "x" * 2000)]
    with pytest.raises(LLMResponseError) as info:
        llm.complete("s", "u")
    message = str(info.value)
    assert "x" * ERROR_EXCERPT_LIMIT in message
    assert "x" * (ERROR_EXCERPT_LIMIT + 1) not in message


# --------------------------------------------------------------------------- #
# ModelRef
# --------------------------------------------------------------------------- #


def test_model_ref_parse():
    ref = ModelRef.parse("opencode-go/big-pickle")
    assert ref == ModelRef("opencode-go", "big-pickle")
    assert ref.to_payload() == {"providerID": "opencode-go", "id": "big-pickle"}


def test_model_ref_parse_variant_and_nested_id():
    ref = ModelRef.parse(" p/m#fast ")
    assert ref == ModelRef("p", "m", "fast")
    assert ref.to_payload() == {"providerID": "p", "id": "m", "variant": "fast"}
    # 只按首个 `/` 切分：模型 id 里允许再出现 `/`。
    assert ModelRef.parse("p/a/b") == ModelRef("p", "a/b")


@pytest.mark.parametrize("text", ["", "   ", "no-slash", "/model", "provider/", "provider/model#", "#variant"])
def test_model_ref_parse_invalid(text):
    with pytest.raises(ValueError):
        ModelRef.parse(text)


@pytest.mark.parametrize("text", ["p//m", "p/m/", "p/a//b", "p/m#v#extra", "p/ /m", "p/m\x00", "p/\nm"])
def test_model_ref_parse_rejects_empty_segments_and_controls(text):
    with pytest.raises(ValueError):
        ModelRef.parse(text)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"provider_id": "", "model_id": "m"}, id="empty-provider"),
        pytest.param({"provider_id": "p", "model_id": ""}, id="empty-model"),
        pytest.param({"provider_id": "p", "model_id": "/m"}, id="leading-slash"),
        pytest.param({"provider_id": "p", "model_id": "m/"}, id="trailing-slash"),
        pytest.param({"provider_id": "p", "model_id": "a//b"}, id="empty-segment"),
        pytest.param({"provider_id": "p", "model_id": "m", "variant": ""}, id="empty-variant"),
        pytest.param({"provider_id": "p", "model_id": "m", "variant": "v#x"}, id="variant-hash"),
        pytest.param({"provider_id": "p", "model_id": "m#x"}, id="model-hash"),
        pytest.param({"provider_id": "p\n", "model_id": "m"}, id="control-char"),
        pytest.param({"provider_id": "p", "model_id": "m\t"}, id="tab"),
        pytest.param({"provider_id": "p q", "model_id": "m"}, id="space"),
        pytest.param({"provider_id": "p/m", "model_id": "m"}, id="provider-slash"),
    ],
)
def test_model_ref_direct_construction_validates(kwargs):
    """直接构造与 parse 同口径：非法对象在构造期失败，进不了发送路径。"""
    with pytest.raises(ValueError):
        ModelRef(**kwargs)


def test_model_ref_nested_id_with_variant_payload():
    assert ModelRef.parse("p/a/b#fast").to_payload() == {
        "providerID": "p",
        "id": "a/b",
        "variant": "fast",
    }


# --------------------------------------------------------------------------- #
# CLI 兜底
# --------------------------------------------------------------------------- #


def _write_cli(tmp_path: Path, source: str) -> Path:
    script = tmp_path / "fake-opencode.py"
    script.write_text(source, encoding="utf-8")
    return script


def _cli_env(script: Path) -> dict[str, str]:
    return _full_env(OPENCODE_BIN=f'"{sys.executable}" "{script}"')


def test_cli_fallback_parses_response(tmp_path):
    record = tmp_path / "args.json"
    script = _write_cli(
        tmp_path,
        "import json, sys\n"
        f"open({str(record)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:], ensure_ascii=False))\n"
        "data = json.loads(sys.argv[sys.argv.index('--data') + 1])\n"
        "sys.stdout.write(json.dumps({'data': {'text': 'echo:' + data['prompt']}}, ensure_ascii=False))\n",
    )
    llm = OpenCodeServerLLM(
        env=_cli_env(script), model="p/m", backends=[_logged_in_backend()]
    )
    assert llm.complete("sys", "usr") == "echo:sys\n\nusr"
    args = json.loads(record.read_text(encoding="utf-8"))
    assert args[:3] == ["api", "post", GENERATE_PATH]
    assert args[3] == "--data"
    assert json.loads(args[4]) == {
        "prompt": "sys\n\nusr",
        "model": {"providerID": "p", "id": "m"},
    }


#: 会破坏朴素 shell 拼接的字符集合：引号 / 换行 / 百分号 / 管道 / 与号 / 尖括号 / 反斜杠。
SPECIAL_PROMPT = '引号 "双" \'单\' 换行\n第二行 %PATH% | & ^ <tag> \\ 反斜杠'


def test_cli_native_executable_roundtrips_special_prompt(tmp_path):
    """原生可执行文件入口下，含 shell 特殊字符的 prompt 必须完整往返。"""
    script = _write_cli(
        tmp_path,
        "import json, sys\n"
        "data = json.loads(sys.argv[sys.argv.index('--data') + 1])\n"
        "payload = json.dumps({'data': {'text': data['prompt']}}, ensure_ascii=False)\n"
        "sys.stdout.buffer.write(payload.encode('utf-8'))\n",
    )
    llm = OpenCodeServerLLM(env=_cli_env(script), backends=[_logged_in_backend()])
    assert llm.complete("sys", SPECIAL_PROMPT) == f"sys\n\n{SPECIAL_PROMPT}"


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_cli_batch_shim_is_rejected_before_launch(tmp_path):
    """批处理垫片会把 JSON 交给 cmd.exe：启动前安全拒绝，垫片不得被执行。"""
    shim = tmp_path / "opencode.cmd"
    shim.write_bytes(b'@echo off\r\necho ran > "%~dp0ran.txt"\r\n')
    llm = OpenCodeServerLLM(
        env=_full_env(OPENCODE_BIN=f'"{shim}"'), backends=[_logged_in_backend()]
    )
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    message = str(info.value)
    assert "HTTP" in message and ".exe" in message
    assert not (tmp_path / "ran.txt").exists(), "批处理垫片不得被执行"


def test_cli_failure_redacts_stderr(tmp_path):
    script = _write_cli(
        tmp_path,
        "import sys\nsys.stderr.write('api_key=SECRET-MARK\\n')\nsys.exit(3)\n",
    )
    llm = OpenCodeServerLLM(env=_cli_env(script), backends=[_logged_in_backend()])
    with pytest.raises(LLMPermanentError) as info:
        llm.complete("s", "u")
    message = str(info.value)
    assert "SECRET-MARK" not in message
    assert "***" in message
    assert "3" in message


def test_cli_timeout_is_transient(tmp_path):
    script = _write_cli(tmp_path, "import time\ntime.sleep(5)\n")
    llm = OpenCodeServerLLM(
        timeout=0.2, env=_cli_env(script), backends=[_logged_in_backend()]
    )
    with pytest.raises(LLMTransientError):
        llm.complete("s", "u")


def _wait_for_pid(pid_file: Path, *, wait_s: float = 5.0) -> int:
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if pid_file.exists():
            text = pid_file.read_text(encoding="utf-8").strip()
            if text:
                return int(text)
        time.sleep(0.02)
    raise AssertionError("派生进程未写出 pid 文件")


def _process_exited(pid: int, *, wait_s: float = 5.0) -> bool:
    """跨平台判断 pid 是否已退出（Windows 用句柄等待，POSIX 用 kill(0) 轮询）。"""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        synchronize = 0x00100000
        deadline = time.monotonic() + wait_s
        while True:
            handle = kernel32.OpenProcess(synchronize, False, pid)
            if not handle:
                return True
            try:
                if kernel32.WaitForSingleObject(handle, 0) == 0:  # WAIT_OBJECT_0
                    return True
            finally:
                kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        # Linux 上僵尸进程仍能被 kill(0) 探到：视为已退出。
        try:
            if Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()[2] == "Z":
                return True
        except (OSError, IndexError):
            pass
        time.sleep(0.05)
    return False


def _kill_pid(pid: int) -> None:
    """测试收尾：杀掉 pid（Windows 连子树一起，POSIX 用 SIGKILL）。"""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
    else:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


def _kill_spawned(pid_file: Path) -> None:
    """收尾：杀掉脚本派生的长命子进程（pid 文件缺失 / 未写完时静默）。"""
    try:
        text = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if text.isdigit():
        _kill_pid(int(text))


def _run_bounded(action, *, limit: float = 15.0):
    """独立 watchdog：``action`` 在 daemon 线程里跑，``limit`` 内未返回即主动失败。

    与 :func:`_wait_for_pid` 的启动等待分开计：即使清理永久阻塞，测试也会在
    固定上界内失败并继续收尾，而不是挂死整个 pytest。
    """
    outcome: dict[str, object] = {}

    def worker() -> None:
        try:
            outcome["result"] = action()
        except BaseException as exc:  # noqa: BLE001 - 原样带回主线程
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True, name="bounded-op")
    thread.start()
    thread.join(limit)
    if thread.is_alive():
        pytest.fail(f"操作在 {limit:g}s watchdog 内未返回")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")


def test_run_bounded_fails_hanging_operation():
    """watchdog 自检：永不返回的操作在固定上界内失败，而不是挂死。"""
    with pytest.raises(pytest.fail.Exception, match="watchdog"):
        _run_bounded(lambda: threading.Event().wait(0.5), limit=0.05)


def _install_ready_timeout(
    monkeypatch, pid_file: Path, *, ready: threading.Event, timed_out: threading.Event
) -> dict[str, object]:
    """把 CLI 进程的 ``communicate`` 换成「子进程就绪后才报超时」的同步桩。

    直接赌 1s 内完成解释器启动 + 派生子进程在高负载下会抖：这里等 pid 文件
    出现（事件驱动）再抛 ``TimeoutExpired``，超时清理路径照常走真实进程树。
    ``ready`` / ``timed_out`` 分别标记「PID 就绪」与「进入超时清理」两个阶段。
    返回记录盒：``timeout`` 是被测代码传给 ``communicate`` 的原始参数。
    """
    real_popen = subprocess.Popen
    box: dict[str, object] = {"fired": False}

    def factory(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        command = args[0] if args else kwargs.get("args")
        if isinstance(command, (list, tuple)) and command and "taskkill" in str(command[0]).lower():
            return process
        real_communicate = process.communicate

        def communicate(timeout=None):
            if not box["fired"]:
                box["timeout"] = timeout
                _wait_for_pid(pid_file, wait_s=10.0)  # 事件驱动：子进程已写出 pid
                ready.set()
                box["fired"] = True
                timed_out.set()
                raise subprocess.TimeoutExpired(cmd=command, timeout=timeout)
            return real_communicate(timeout=timeout)

        process.communicate = communicate
        return process

    monkeypatch.setattr(subprocess, "Popen", factory)
    return box


def test_cli_timeout_terminates_spawned_tree(tmp_path, monkeypatch):
    """超时必须终止整棵进程树并作有界回收：派生进程持管道时 communicate 会永不返回。"""
    pid_file = tmp_path / "child.pid"
    script = _write_cli(
        tmp_path,
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(child.pid))\n"
        "sys.stdout.write('holding-pipe')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n",
    )
    llm = OpenCodeServerLLM(
        timeout=1.0, env=_cli_env(script), backends=[_logged_in_backend()]
    )
    ready = threading.Event()
    timed_out = threading.Event()
    box = _install_ready_timeout(monkeypatch, pid_file, ready=ready, timed_out=timed_out)
    try:
        with pytest.raises(LLMTransientError):
            # 完整调用由独立 watchdog 包裹：清理失去上界时在 15s 内主动失败。
            _run_bounded(lambda: llm.complete("s", "u"), limit=15.0)
        assert box["timeout"] == pytest.approx(1.0)  # 超时取自 llm.timeout
        # 两个阶段都发生过：先等 PID 就绪，再进入超时清理。
        assert ready.is_set() and timed_out.is_set()
        pid = _wait_for_pid(pid_file)
        assert _process_exited(pid), "派生的长命子进程未被清理"
    finally:
        _kill_spawned(pid_file)  # 失败路径也不遗留长命子进程


# --------------------------------------------------------------------------- #
# 不读凭据
# --------------------------------------------------------------------------- #


@contextmanager
def _forbid_auth_json_reads():
    """拦下 builtins.open、io.open 与 pathlib 的读取入口：任何 auth.json 读取都必须被拦。"""
    original_open = builtins.open
    original_io_open = io.open
    original_path_open = Path.open
    original_read_text = Path.read_text
    original_read_bytes = Path.read_bytes

    def guard(real):
        def wrapped(file, *args, **kwargs):
            if str(file).endswith("auth.json"):
                raise AssertionError("不应读取 auth.json")
            return real(file, *args, **kwargs)

        return wrapped

    builtins.open = guard(original_open)
    io.open = guard(original_io_open)
    Path.open = guard(original_path_open)
    Path.read_text = guard(original_read_text)
    Path.read_bytes = guard(original_read_bytes)
    try:
        yield
    finally:
        builtins.open = original_open
        io.open = original_io_open
        Path.open = original_path_open
        Path.read_text = original_read_text
        Path.read_bytes = original_read_bytes


def test_auth_json_guard_catches_real_reads(tmp_path):
    """守卫自检：真实读取必须被拦下，主测试才有意义。"""
    auth = tmp_path / "auth.json"
    auth.write_text("{}", encoding="utf-8")
    with _forbid_auth_json_reads(), pytest.raises(AssertionError):
        auth.read_text()


def test_never_reads_credentials(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "auth.json").write_text('{"api_key": "sk-auth-file-SECRET"}', encoding="utf-8")

    def transport(url: str, body: bytes) -> bytes:
        return json.dumps({"data": {"text": "ok"}}).encode("utf-8")

    llm = OpenCodeServerLLM(
        base_url="http://127.0.0.1:9",
        env={"HOME": str(home), "USERPROFILE": str(home)},
        backends=[_logged_in_backend()],
        transport=transport,
    )
    with _forbid_auth_json_reads():
        assert llm.complete("s", "u") == "ok"


# --------------------------------------------------------------------------- #
# 真实 server 集成（仅在显式配置且登录可用时跑）
# --------------------------------------------------------------------------- #


def _exercise_real_server(
    *,
    server_url: str | None,
    status: ProviderLoginStatus | None,
    complete: Callable[[], str],
) -> str:
    """真实 server 用例主体：缺配置跳过（统一前缀）、查询失败必须失败、已登录才生成。

    ``ProviderLoginError`` 同时覆盖「未登录 / 缺配置」与「登录查询本身出错」
    （CLI 超时、OSError 等）：前者用 ``config_missing`` 跳过，后者不能被跳过
    掩盖成环境问题。
    """
    if not server_url:
        pytest.skip(config_missing(f"未设置 {ENV_SERVER_URL}（真实 server 集成测试）"))
    assert status is not None  # 有 server 地址时调用方必须给出登录状态
    if status.logged_in:
        return complete()
    if status.error is not None:
        pytest.fail(f"登录查询失败（不是未登录）：{status.error}")
    pytest.skip(config_missing(f"未登录 {DEFAULT_LOGIN_PROVIDER}"))


@pytest.mark.parametrize(
    ("server_url", "status", "outcome"),
    [
        pytest.param(None, None, "skip", id="url-missing"),
        pytest.param(
            "http://127.0.0.1:9", ProviderLoginStatus("opencode-go", False), "skip", id="not-logged-in"
        ),
        pytest.param(
            "http://127.0.0.1:9",
            ProviderLoginStatus("opencode-go", False, error="`opencode auth list` 超时（10s）"),
            "fail",
            id="query-timeout",
        ),
        pytest.param(
            "http://127.0.0.1:9",
            ProviderLoginStatus("opencode-go", True, source="stored"),
            "generate",
            id="logged-in",
        ),
    ],
)
def test_real_server_gate_matrix(server_url, status, outcome):
    """四种前置状态：URL 缺失 / 未登录统一前缀跳过，查询出错失败，已登录执行生成。"""
    generated: list[str] = []

    def complete() -> str:
        generated.append("generated")
        return "正常"

    if outcome == "skip":
        with pytest.raises(pytest.skip.Exception) as info:
            _exercise_real_server(server_url=server_url, status=status, complete=complete)
        assert str(info.value).startswith("配置缺失：")  # 统一前缀
        assert generated == []
    elif outcome == "fail":
        with pytest.raises(pytest.fail.Exception, match="登录查询失败"):
            _exercise_real_server(server_url=server_url, status=status, complete=complete)
        assert generated == []
    else:
        assert _exercise_real_server(server_url=server_url, status=status, complete=complete) == "正常"
        assert generated == ["generated"]


def test_real_server_generation():
    """有真实 server 配置时执行模型请求；未登录明确跳过，查询失败必须失败。"""
    server_url = os.environ.get(ENV_SERVER_URL)
    status = provider_login_status(DEFAULT_LOGIN_PROVIDER) if server_url else None
    text = _exercise_real_server(
        server_url=server_url,
        status=status,
        complete=lambda: OpenCodeServerLLM().complete("你是测试助手。", "只回复两个字：正常"),
    )
    assert text.strip()
