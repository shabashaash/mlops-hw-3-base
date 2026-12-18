"""deterministic stand ins for the model and the embedder, used by contract tests"""
import hashlib
import re

from nimbus.agent.llm import LlmError, Reply, ToolCall

WORD = re.compile(r"[0-9a-zA-Zа-яА-ЯёЁ]+")


class FakeEmbedder:
    """hashed bag of words, equal words give equal vectors, no network"""

    def __init__(self, dim=64, model="fake/embed"):
        self.dim = dim
        self.model = model
        self.calls = 0

    def embed(self, texts):
        self.calls += len(texts)
        out = []
        for text in texts:
            vec = [0.0] * self.dim
            for word in WORD.findall(text.lower()):
                digest = hashlib.sha256(word.encode("utf-8")).digest()
                idx = int.from_bytes(digest[:4], "big") % self.dim
                sign = 1.0 if digest[4] % 2 == 0 else -1.0
                vec[idx] += sign
            norm = sum(v * v for v in vec) ** 0.5 or 1.0
            out.append([v / norm for v in vec])
        return out


class FakeChat:
    """scripted planner and answer, the rules map a substring of the last message to tool calls"""

    def __init__(self, rules=None, answers=None, model="fake/model", fail_plan=False, fail_stream=False,
                 empty_answer=False, repeat_tool=None, delay=0.0):
        self.rules = rules or []
        self.answers = answers or []
        self.delay = delay
        self.fired = set()
        self.model = model
        self.fail_plan = fail_plan
        self.fail_stream = fail_stream
        self.empty_answer = empty_answer
        self.repeat_tool = repeat_tool
        self.last_usage = {}
        self.calls = []
        self.messages = []

    def _last_user(self, messages):
        for msg in reversed(messages):
            if msg.get("role") == "user":
                return msg.get("content") or ""
        return ""

    def complete(self, messages, tools=None, max_tokens=None):
        self.calls.append("complete")
        self.messages.append(messages)
        if self.fail_plan:
            raise LlmError("simulated planner failure")
        text = self._last_user(messages)
        planned = []
        for needle, calls in self.rules:
            if needle and needle in text and needle not in self.fired and not planned:
                planned = calls
                self.fired.add(needle)
        if self.repeat_tool is not None:
            planned = [self.repeat_tool]
        calls = [ToolCall(id=f"call-{i}", name=name, arguments=args) for i, (name, args) in enumerate(planned)]
        return Reply(content="", tool_calls=calls, usage={"prompt_tokens": 10, "completion_tokens": 5})

    def stream(self, messages, tools=None, max_tokens=None):
        self.calls.append("stream")
        self.messages.append(messages)
        if self.delay:
            import time

            time.sleep(self.delay)
        if self.fail_stream:
            raise LlmError("simulated stream failure")
        text = ""
        for needle, answer in self.answers:
            if needle in self._last_user(messages):
                text = answer
                break
        if self.empty_answer:
            text = ""
        self.last_usage = {"prompt_tokens": 20, "completion_tokens": 15}
        for i in range(0, len(text), 6):
            yield text[i : i + 6]
