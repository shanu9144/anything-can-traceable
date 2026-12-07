"""Provider-independent LLM client for OpenAI-compatible Chat Completions endpoints (stdlib only).

Secrets are read at request time from the environment or a git-ignored env file and never stored in records.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..execution import redact
from .schemas import SchemaError, extract_json, validate

TRANSIENT_HTTP = {408, 409, 425, 429, 500, 502, 503, 504}


class LLMConfigError(RuntimeError):
    pass


class LLMError(RuntimeError):
    def __init__(self, message: str, category: str):
        super().__init__(message)
        self.category = category  # "transient", "provider", "structured_response", "budget"


@dataclass(frozen=True)
class LLMSettings:
    provider: str = "openai_compatible"
    base_url: str = ""
    model: str = ""
    auth_env_var: str = "LLM_API_KEY"
    base_url_env: str = "LLM_BASE_URL"
    model_env: str = "LLM_MODEL"
    env_file: Path | None = None
    timeout_seconds: int = 180
    max_retries: int = 3
    max_output_tokens: int = 8000
    temperature: float = 0.2
    request_budget: int = 80
    # Standard OpenAI `reasoning_effort` for reasoning models ("", "minimal", "low", "medium", "high").
    reasoning_effort: str = ""


def read_env_file(path: Path | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if path is None or not Path(path).is_file():
        return values
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _lookup(name: str, file_values: dict[str, str]) -> str | None:
    return os.environ.get(name) or file_values.get(name) or None


@dataclass
class ResolvedEndpoint:
    provider: str
    base_url: str
    model: str
    auth_env_var: str


def resolve(settings: LLMSettings) -> tuple[ResolvedEndpoint, str]:
    """Return the endpoint description and the secret (kept out of every record)."""
    if settings.provider not in ("openai_compatible", "ollama"):
        raise LLMConfigError(f"unsupported provider {settings.provider!r}; supported: openai_compatible, ollama")
    # ACT_LLM_ENV_FILE (set by scripts/wsl.sh) points at the single source-of-truth env file and takes precedence.
    override = os.environ.get("ACT_LLM_ENV_FILE")
    file_values = read_env_file(Path(override) if override else settings.env_file)
    base_url = settings.base_url or _lookup(settings.base_url_env, file_values)
    model = settings.model or _lookup(settings.model_env, file_values)
    key = "" if settings.provider == "ollama" else _lookup(settings.auth_env_var, file_values)
    missing = [n for n, v in ((settings.base_url_env + " / [llm].base_url", base_url),
                              (settings.model_env + " / [llm].model", model)) if not v]
    if settings.provider != "ollama" and not key:
        missing.append(settings.auth_env_var)
    if missing:
        raise LLMConfigError(
            "LLM configuration incomplete; missing: " + ", ".join(missing) + ". Set them in the environment or in "
            "the git-ignored env file (e.g. .env: LLM_BASE_URL=https://openrouter.ai/api/v1, "
            "LLM_MODEL=openrouter/free, LLM_API_KEY=<key>).")
    if not base_url.startswith("https://") and not base_url.startswith("http://localhost") \
            and not (settings.provider == "ollama" and base_url.startswith("http://127.0.0.1:")):
        raise LLMConfigError("LLM base URL must use https (except localhost Ollama)")
    if "openrouter.ai" in base_url and model.startswith("openrouter/") and model != "openrouter/free":
        model = model[len("openrouter/"):]
    return ResolvedEndpoint(settings.provider, base_url.rstrip("/"), model, settings.auth_env_var), key


@dataclass
class CallRecord:
    stage: str
    attempt: int
    model_requested: str
    model_reported: str | None
    request_id: str | None
    started_at: str
    latency_seconds: float
    status: str
    http_status: int | None
    usage: dict | None
    error: str | None
    request_sha256: str
    response_sha256: str | None
    request: list[dict] = field(default_factory=list)
    response_text: str | None = None
    completion_status: str | None = None
    gateway_request_id: str | None = None   # x-request-id header; key for GET /generation?id=
    cost_usd: float | None = None           # usage.cost, absent for Idempotency-Key requests
    ignored_parameters: Any = None          # informational x-experiential-ignored-parameters body field


Transport = Callable[[str, dict, dict, int], tuple[int, dict, str]]


def _backoff(status: int | None, headers: dict, attempt: int) -> float:
    """Honour Retry-After (capped); rate limits back off longer than other transient errors."""
    retry_after = {k.lower(): v for k, v in (headers or {}).items()}.get("retry-after")
    try:
        if retry_after is not None:
            return min(120.0, max(1.0, float(retry_after)))
    except ValueError:
        pass
    return min(120.0, 20.0 * attempt) if status == 429 else min(30.0, 2.0 ** attempt)


def gateway_get(base_url: str, api_key: str, path: str, timeout: int = 60) -> tuple[int, dict]:
    req = urllib.request.Request(f"{base_url.rstrip('/')}{path}",
                                 headers={"Authorization": f"Bearer {api_key}"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8", errors="replace") or "{}")


def read_usage_cost(endpoint: ResolvedEndpoint, api_key: str, request_id: str) -> tuple[float | None, dict | None]:
    """Resolve usage.cost through /generation?id=... when it wasn't present on the response."""
    status, data = gateway_get(endpoint.base_url, api_key, f"/generation?id={request_id}")
    if status != 200 or not isinstance(data, dict):
        return None, data if isinstance(data, dict) else None
    payload = data.get("data", data)
    usage = payload.get("usage") if isinstance(payload, dict) else None
    cost = usage.get("cost") if isinstance(usage, dict) else payload.get("cost") if isinstance(payload, dict) else None
    return (float(cost) if isinstance(cost, (int, float)) else None), data


def http_transport(url: str, headers: dict, payload: dict, timeout: int) -> tuple[int, dict, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read().decode("utf-8", errors="replace")


class LLMClient:
    def __init__(self, settings: LLMSettings, sink: Callable[[CallRecord], None] | None = None,
                 transport: Transport | None = None):
        self.endpoint, self._secret = resolve(settings)
        self.settings = settings
        self.sink = sink or (lambda record: None)
        self.transport = transport or http_transport
        self.requests_made = 0

    def describe(self) -> dict:
        return {**asdict(self.endpoint), "timeout_seconds": self.settings.timeout_seconds,
                "max_retries": self.settings.max_retries, "max_output_tokens": self.settings.max_output_tokens,
                "temperature": self.settings.temperature, "request_budget": self.settings.request_budget,
                "reasoning_effort": self.settings.reasoning_effort or None}

    def _redact(self, text: str) -> str:
        return redact(text, [self._secret])

    def complete_json(self, stage: str, messages: list[dict], schema: dict | None,
                      check: Callable[[Any], None] | None = None) -> tuple[Any, list[CallRecord]]:
        """Request a JSON reply; validate it; retry transient errors and malformed replies (bounded)."""
        records: list[CallRecord] = []
        conversation = list(messages)
        last_error = "no attempt made"
        for attempt in range(1, self.settings.max_retries + 2):
            if self.requests_made >= self.settings.request_budget:
                raise LLMError(f"model request budget ({self.settings.request_budget}) exhausted", "budget")
            self.requests_made += 1
            if self.settings.provider == "ollama":
                payload = {"model": self.endpoint.model, "messages": conversation, "stream": False,
                           "think": False, "options": {
                               "temperature": self.settings.temperature,
                               "num_predict": self.settings.max_output_tokens,
                               "num_ctx": 8192}}
                if schema is not None:
                    payload["format"] = schema
                url = self.endpoint.base_url.removesuffix("/v1").rstrip("/") + "/api/chat"
            else:
                payload = {"model": self.endpoint.model, "messages": conversation,
                           "temperature": self.settings.temperature, "max_tokens": self.settings.max_output_tokens}
                if self.settings.reasoning_effort:
                    payload["reasoning_effort"] = self.settings.reasoning_effort
                url = f"{self.endpoint.base_url}/chat/completions"
            headers = {"Content-Type": "application/json", "User-Agent": "anything-can-traceable/0.0.1"}
            if self._secret:
                headers["Authorization"] = f"Bearer {self._secret}"
            request_json = json.dumps(conversation, ensure_ascii=False)
            started = datetime.now(timezone.utc).isoformat()
            t0 = time.monotonic()
            status, body, err = None, "", None
            try:
                status, resp_headers, body = self.transport(url, headers,
                                                            payload, self.settings.timeout_seconds)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                resp_headers, err = {}, f"{type(exc).__name__}: {exc}"
            latency = round(time.monotonic() - t0, 3)
            record = CallRecord(stage=stage, attempt=attempt, model_requested=self.endpoint.model,
                                model_reported=None, request_id=None, started_at=started, latency_seconds=latency,
                                status="error", http_status=status, usage=None, error=None,
                                request_sha256=hashlib.sha256(request_json.encode()).hexdigest(),
                                response_sha256=None, request=json.loads(self._redact(request_json)))
            records.append(record)
            if err or status is None or status in TRANSIENT_HTTP:
                record.error = self._redact(err or f"HTTP {status}: {body[:500]}")
                record.status = "transient_error"
                last_error = record.error
                self.sink(record)
                time.sleep(_backoff(status, resp_headers, attempt))
                continue
            if status >= 400:
                record.error = self._redact(f"HTTP {status}: {body[:1000]}")
                self.sink(record)
                raise LLMError(record.error, "provider")
            try:
                data = json.loads(body)
                if self.settings.provider == "ollama":
                    content = (data.get("message") or {}).get("content") or ""
                else:
                    content = data["choices"][0]["message"].get("content") or ""
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                record.error = self._redact(f"unexpected provider payload: {exc}: {body[:500]}")
                record.status = "transient_error"
                last_error = record.error
                self.sink(record)
                continue
            record.model_reported = data.get("model")
            if self.settings.provider == "ollama":
                record.completion_status = data.get("done_reason") or ("complete" if data.get("done") else None)
            else:
                try:
                    record.completion_status = data["choices"][0].get("finish_reason")
                except (KeyError, IndexError, TypeError):
                    record.completion_status = None
            lowered = {k.lower(): v for k, v in (resp_headers or {}).items()}
            record.gateway_request_id = lowered.get("x-request-id")
            record.request_id = data.get("id") or record.gateway_request_id
            if self.settings.provider == "ollama":
                record.usage = {"prompt_tokens": data.get("prompt_eval_count"),
                                "completion_tokens": data.get("eval_count"),
                                "total_tokens": (data.get("prompt_eval_count") or 0) + (data.get("eval_count") or 0)}
            else:
                record.usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
            cost = (record.usage or {}).get("cost")
            record.cost_usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
            record.ignored_parameters = data.get("x-experiential-ignored-parameters")
            record.response_text = self._redact(content)
            record.response_sha256 = hashlib.sha256(content.encode()).hexdigest()
            if record.completion_status in {"length", "max_tokens"}:
                record.status = "invalid_response"
                record.error = "model completion ended at the output token limit; response may be truncated"
                last_error = record.error
                self.sink(record)
                conversation = list(messages) + [
                    {"role": "assistant", "content": content[:6000]},
                    {"role": "user", "content": "The prior response was truncated at the output limit. Return a "
                                                        "complete JSON object within the token budget."}]
                continue
            details = (record.usage or {}).get("completion_tokens_details") or {}
            if not content.strip() and details.get("reasoning_tokens") and \
                    details.get("reasoning_tokens") >= (record.usage or {}).get("completion_tokens", 0):
                record.status = "invalid_response"
                record.error = ("empty reply: hidden reasoning consumed the whole output budget "
                                f"({details.get('reasoning_tokens')} tokens); raise llm.max_output_tokens or "
                                "lower llm.reasoning_effort")
                last_error = record.error
                self.sink(record)
                continue
            try:
                if schema is None:
                    record.status = "ok"
                    self.sink(record)
                    return content, records
                parsed = extract_json(content)
                validate(parsed, schema)
                if check:
                    check(parsed)
            except SchemaError as exc:
                record.status = "invalid_response"
                record.error = self._redact(str(exc))[:1000]
                last_error = record.error
                self.sink(record)
                conversation = list(messages) + [
                    {"role": "assistant", "content": content[:6000]},
                    {"role": "user", "content": f"Your reply was rejected by the validator: {record.error}\n"
                                                "Reply again with ONLY a corrected JSON object matching the schema."}]
                continue
            record.status = "ok"
            self.sink(record)
            return parsed, records
        raise LLMError(f"{stage}: no valid response after {len(records)} attempts; last error: {last_error}",
                       "structured_response")


class StageModelRouter:
    """Route generation stages to configured models while sharing one request budget and evidence sink."""
    def __init__(self, settings: LLMSettings, models: dict[str, str], sink=None,
                 transport: Transport | None = None):
        self.settings = settings
        self.models = {key: value for key, value in models.items() if value}
        self._configured_transport = transport
        self.clients = {name: LLMClient(replace(settings, model=model), transport=transport)
                        for name, model in self.models.items()}
        self.default = LLMClient(settings, transport=transport)
        self._sink = sink or (lambda record: None)
        self.sink = self._sink

    @property
    def requests_made(self) -> int:
        return self.default.requests_made + sum(c.requests_made for c in self.clients.values())

    @property
    def sink(self):
        return self._sink

    @sink.setter
    def sink(self, value):
        self._sink = value
        if hasattr(self, "default"):
            self.default.sink = value
            for client in self.clients.values():
                client.sink = value

    def describe(self) -> dict:
        return {**self.default.describe(), "stage_models": dict(self.models)}

    def _release_other_ollama_models(self, selected_model: str) -> None:
        """Free inactive configured Ollama models before switching to a different local model."""
        if self.settings.provider != "ollama" or self._configured_transport is not None:
            return
        models = set(self.models.values()) | {self.default.endpoint.model}
        inactive = models - {selected_model}
        if not inactive:
            return
        url = self.default.endpoint.base_url.removesuffix("/v1").rstrip("/") + "/api/generate"
        headers = {"Content-Type": "application/json", "User-Agent": "anything-can-traceable/0.0.1"}
        for model in sorted(inactive):
            try:
                self.default.transport(url, headers, {"model": model, "keep_alive": 0}, timeout=10)
            except (urllib.error.URLError, TimeoutError, OSError):
                # The selected request remains authoritative; provider errors are recorded there.
                continue

    def complete_json(self, stage: str, *args, **kwargs):
        if self.requests_made >= self.settings.request_budget:
            raise LLMError(f"model request budget ({self.settings.request_budget}) exhausted", "budget")
        route = ("discovery" if stage.startswith("discovery:") else
                 "test_generation" if stage == "test_plan" or stage == "tests" else
                 "implementation" if stage in {"solution", "specification", "novelty_review"} else None)
        client = self.clients.get(route, self.default)
        self._release_other_ollama_models(client.endpoint.model)
        remaining = self.settings.request_budget - self.requests_made
        original = client.settings
        # Each routed client keeps its own cumulative request counter; add it to the current
        # remaining global capacity before asking that client to enforce its local limit.
        client.settings = replace(self.settings, model=client.endpoint.model,
                                  request_budget=client.requests_made + remaining)
        try:
            return client.complete_json(stage, *args, **kwargs)
        finally:
            client.settings = original
