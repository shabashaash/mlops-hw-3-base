"""openai compatible client for chat, tool calls and embeddings"""
import json
import time
from dataclasses import dataclass, field

import httpx


class LlmError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    raw: str = ""
    broken: bool = False


@dataclass
class Reply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


def _sleep(attempt):
    time.sleep(min(2.0 * (attempt + 1), 8.0))


def _headers(api_key):
    head = {"Content-Type": "application/json"}
    if api_key:
        head["Authorization"] = f"Bearer {api_key}"
    return head


def _parse_tool_calls(raw):
    """a truncated argument string is kept as broken, the agent answers with a controlled error"""
    calls = []
    for item in raw or []:
        fn = item.get("function") or {}
        args = fn.get("arguments") or "{}"
        text = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
        call_id = item.get("id") or ""
        name = fn.get("name") or ""
        try:
            parsed = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            calls.append(ToolCall(id=call_id, name=name, arguments={}, raw=text, broken=True))
            continue
        if not isinstance(parsed, dict):
            calls.append(ToolCall(id=call_id, name=name, arguments={}, raw=text, broken=True))
            continue
        calls.append(ToolCall(id=call_id, name=name, arguments=parsed, raw=text))
    return calls


class ChatClient:
    """tool calling and streaming over /chat/completions"""

    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self.model = cfg.model
        self.base_url = cfg.base_url.rstrip("/")
        self.api_key = cfg.api_key
        self.timeout = float(cfg.timeout_s)
        self.retries = int(cfg.max_retries)
        # set by the engine for the answer call, reasoning models answer with a lower effort there
        self.final_effort = None
        self.rate_limited = 0
        self._client = client or httpx.Client(timeout=self.timeout)

    def _post(self, body, stream=False):
        last = None
        for attempt in range(self.retries + 1):
            try:
                req = self._client.build_request(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=_headers(self.api_key),
                    json=body,
                )
                resp = self._client.send(req, stream=stream)
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = None
                    if resp.status_code == 429:
                        self.rate_limited += 1
                        header = resp.headers.get("retry-after")
                        if header and header.isdigit():
                            wait = min(float(header), float(self.cfg.retry_after_max_s))
                    resp.close()
                    last = LlmError(f"provider status {resp.status_code}", resp.status_code)
                    if attempt < self.retries:
                        if wait is not None:
                            time.sleep(wait)
                        else:
                            _sleep(attempt)
                        continue
                    raise last
                if resp.status_code >= 400:
                    text = resp.text[:400]
                    resp.close()
                    raise LlmError(f"provider status {resp.status_code}: {text}", resp.status_code)
                return resp
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last = LlmError(f"provider transport error: {exc}")
                if attempt < self.retries:
                    _sleep(attempt)
                    continue
                raise last
        raise last or LlmError("provider call failed")

    def complete(self, messages, tools=None, max_tokens=None):
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": float(self.cfg.temperature),
            "max_tokens": int(max_tokens or self.cfg.max_output_tokens),
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if self.final_effort:
            body["reasoning"] = {"effort": self.final_effort}
        resp = self._post(body)
        try:
            data = resp.json()
        finally:
            resp.close()
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        return Reply(
            content=msg.get("content") or "",
            tool_calls=_parse_tool_calls(msg.get("tool_calls") or []),
            usage=data.get("usage") or {},
        )

    def stream(self, messages, tools=None, max_tokens=None):
        """yields text pieces, usage is exposed in self.last_usage"""
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": float(self.cfg.temperature),
            "max_tokens": int(max_tokens or self.cfg.max_output_tokens),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if self.final_effort:
            body["reasoning"] = {"effort": self.final_effort}
        self.last_usage = {}
        resp = self._post(body, stream=True)
        try:
            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    self.last_usage = chunk["usage"]
                for choice in chunk.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        yield piece
        finally:
            resp.close()


class Embedder:
    def __init__(self, cfg, client=None):
        self.model = cfg.model
        self.base_url = cfg.base_url.rstrip("/")
        self.api_key = cfg.api_key
        self.dim = int(cfg.dim)
        self.retries = int(cfg.max_retries)
        self._client = client or httpx.Client(timeout=float(cfg.timeout_s))

    def embed(self, texts):
        if not texts:
            return []
        body = {"model": self.model, "input": texts}
        last = None
        for attempt in range(self.retries + 1):
            try:
                resp = self._client.post(
                    f"{self.base_url}/embeddings",
                    headers=_headers(self.api_key),
                    json=body,
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    last = LlmError(f"embedding status {resp.status_code}", resp.status_code)
                    if attempt < self.retries:
                        _sleep(attempt)
                        continue
                    raise last
                if resp.status_code >= 400:
                    raise LlmError(f"embedding status {resp.status_code}: {resp.text[:300]}", resp.status_code)
                data = resp.json()["data"]
                vectors = [row["embedding"] for row in sorted(data, key=lambda r: r.get("index", 0))]
                if len(vectors) != len(texts):
                    raise LlmError("embedding count mismatch")
                return [_unit(v) for v in vectors]
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last = LlmError(f"embedding transport error: {exc}")
                if attempt < self.retries:
                    _sleep(attempt)
                    continue
                raise last
        raise last or LlmError("embedding call failed")


def _unit(vec):
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]
