"""Native Google Gemini client.

Why this exists instead of pointing the OpenAI SDK at Gemini's
OpenAI-compatible endpoint (``/v1beta/openai/``):

* Google AI Studio now issues *authorization keys* (they start with ``AQ.``)
  instead of the older standard keys (``AIza...``), and the Gemini API has
  started refusing standard keys.
* The OpenAI SDK always sends the key as ``Authorization: Bearer <key>``.
  Google documents ``x-goog-api-key`` as the way to send a Gemini key, and
  the Bearer route has been reported to reject the new ``AQ.`` keys even when
  the same key works on the native API.

So the app was turning away keys that were perfectly valid. This client calls
the native REST API (``models/{model}:generateContent`` and
``models/{model}:batchEmbedContents``) with the key in ``x-goog-api-key`` only,
and exposes the two OpenAI-SDK shapes ``LLMClient`` already uses:
``client.chat.completions.create(...)`` and ``client.embeddings.create(...)``.
It needs only ``requests``, which is already a dependency.

The key is never put in a URL, so it cannot leak through logs or error text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import requests

from .config import clean_api_key

GEMINI_HOST = "generativelanguage.googleapis.com"
GEMINI_NATIVE_BASE = f"https://{GEMINI_HOST}/v1beta"
GEMINI_OPENAI_COMPAT_BASE = f"{GEMINI_NATIVE_BASE}/openai/"

# batchEmbedContents accepts at most 100 requests per call.
_EMBED_BATCH = 100

KEY_HELP_URL = "aistudio.google.com/apikey"


def is_gemini_endpoint(base_url: str | None) -> bool:
    return bool(base_url) and GEMINI_HOST in str(base_url)


def native_base(base_url: str | None) -> str:
    """Turn any Gemini base URL (including the OpenAI-compatible one) into the native one."""
    if not is_gemini_endpoint(base_url):
        return GEMINI_NATIVE_BASE
    url = str(base_url).rstrip("/")
    if url.endswith("/openai"):
        url = url[: -len("/openai")]
    return url


def _model_id(model: str) -> str:
    return model.split("/", 1)[1] if model.startswith("models/") else model


def _prefers_default_temperature(model: str) -> bool:
    """Gemini 3 and later are tuned for the default temperature of 1.0.

    Google's guidance is that lowering it can cause looping or degraded
    reasoning, so for those models the request leaves temperature unset.
    """
    match = re.search(r"gemini-(\d+)", model)
    return bool(match) and int(match.group(1)) >= 3


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

_AUTH_REASONS = {
    "API_KEY_INVALID",
    "API_KEY_EXPIRED",
    "ACCESS_TOKEN_TYPE_UNSUPPORTED",
    "API_KEY_SERVICE_BLOCKED",
    "SERVICE_DISABLED",
    "CREDENTIALS_MISSING",
}


class GeminiAPIError(RuntimeError):
    """A failed Gemini request, with a plain-language explanation attached."""

    def __init__(self, status: int, reason: str, message: str, model: str | None = None) -> None:
        self.status = status
        self.reason = reason or ""
        self.api_message = message or ""
        self.model = model
        super().__init__(self._describe())

    # LLMClient checks this before falling back to text matching, so an
    # auth failure is never retried just because its text contains a number.
    @property
    def retryable(self) -> bool:
        return self.status in (0, 429, 500, 502, 503, 504)

    @property
    def is_auth_error(self) -> bool:
        if self.reason in _AUTH_REASONS or self.status == 401:
            return True
        text = self.api_message.lower()
        return self.status in (400, 403) and ("api key" in text or "api_key" in text)

    def _describe(self) -> str:
        text = self.api_message.lower()
        head = f"Gemini API error {self.status}" + (f" ({self.reason})" if self.reason else "")

        if self.reason == "SERVICE_DISABLED" or "has not been used in project" in text:
            hint = ("The Gemini API is switched off for this key's Google Cloud project. "
                    f"Create a key at {KEY_HELP_URL}, which sets this up for you.")
        elif self.reason == "API_KEY_SERVICE_BLOCKED":
            hint = ("This key is locked to a different Google service, not the Gemini API. "
                    f"Create a Gemini key at {KEY_HELP_URL}.")
        elif self.reason == "API_KEY_EXPIRED":
            hint = f"This key has expired. Create a new one at {KEY_HELP_URL}."
        elif self.is_auth_error:
            hint = ("Google did not accept this key. Copy the whole key again from "
                    f"{KEY_HELP_URL}. Older keys that start with 'AIza' may no longer be "
                    "accepted by the Gemini API; if yours is one, create a new key there "
                    "(new keys start with 'AQ.').")
        elif self.status == 429:
            hint = ("Free-tier limit reached for this model. Wait a minute and try again, "
                    "or pick a Flash-Lite model, which allows more requests per day.")
        elif self.status == 404:
            hint = (f"Model '{self.model}' is not available to this key. Pick another model."
                    if self.model else "Not found.")
        elif "location is not supported" in text:
            hint = "The Gemini API is not available from this server's region."
        elif self.status == 0:
            hint = "Could not reach Google."
        else:
            hint = ""
        detail = self.api_message.strip()
        parts = [head + ":", hint, f"[Google says: {detail}]" if detail else ""]
        return " ".join(p for p in parts if p)

    @classmethod
    def from_response(cls, response: Any, model: str | None = None) -> GeminiAPIError:
        status = int(getattr(response, "status_code", 0) or 0)
        reason, message = "", ""
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001 - non-JSON error bodies happen behind proxies
            payload = None
        if isinstance(payload, list) and payload:
            payload = payload[0]
        if isinstance(payload, dict):
            err = payload.get("error", payload)
            if isinstance(err, dict):
                message = str(err.get("message", "") or "")
                reason = str(err.get("status", "") or "")
                for detail in err.get("details") or []:
                    if isinstance(detail, dict) and detail.get("reason"):
                        reason = str(detail["reason"])
                        break
        if not message:
            message = (getattr(response, "text", "") or "")[:300]
        return cls(status, reason, message, model=model)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class GeminiNativeClient:
    """Duck-types the parts of ``openai.OpenAI`` that ``LLMClient`` calls."""

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        timeout: float = 48.0,
        session: Any = None,
    ) -> None:
        self.api_key = clean_api_key(api_key)
        self.base_url = native_base(base_url)
        self.timeout = timeout
        self._session = session or requests.Session()
        self._schema_supported = True
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat_create))
        self.embeddings = SimpleNamespace(create=self._embed_create)

    # -- transport --------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        # Exactly one credential: sending the key twice (header plus Bearer or
        # ?key=) is itself rejected by Google.
        return {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

    def _request(self, method: str, path: str, *, body: Any = None, params: Any = None,
                 timeout: float | None = None, model: str | None = None) -> dict[str, Any]:
        url = f"{self.base_url}/{path}"
        try:
            response = self._session.request(
                method, url, headers=self._headers(), json=body, params=params,
                timeout=timeout or self.timeout,
            )
        except requests.Timeout as exc:
            raise GeminiAPIError(0, "TIMEOUT", f"request timed out ({type(exc).__name__})", model) from exc
        except requests.RequestException as exc:
            raise GeminiAPIError(0, "CONNECTION", f"connection error ({type(exc).__name__})", model) from exc
        if response.status_code >= 400:
            raise GeminiAPIError.from_response(response, model=model)
        try:
            return response.json()
        except ValueError as exc:
            raise GeminiAPIError(response.status_code, "BAD_RESPONSE", "response was not JSON", model) from exc

    # -- chat -------------------------------------------------------------

    def _chat_create(self, **kwargs: Any) -> Any:
        model = _model_id(kwargs["model"])
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for message in kwargs.get("messages") or []:
            role = message.get("role", "user")
            text = message.get("content") or ""
            if not isinstance(text, str):
                text = str(text)
            if role in ("system", "developer"):
                system_parts.append(text)
            else:
                contents.append({
                    "role": "model" if role == "assistant" else "user",
                    "parts": [{"text": text}],
                })
        if not contents:
            contents = [{"role": "user", "parts": [{"text": " "}]}]

        body: dict[str, Any] = {"contents": contents}
        if system_parts:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        config: dict[str, Any] = {}
        temperature = kwargs.get("temperature")
        if temperature is not None and not _prefers_default_temperature(model):
            config["temperature"] = temperature
        max_out = kwargs.get("max_tokens") or kwargs.get("max_completion_tokens")
        if max_out:
            config["maxOutputTokens"] = int(max_out)
        response_format = kwargs.get("response_format") or {}
        if response_format.get("type") in ("json_schema", "json_object"):
            config["responseMimeType"] = "application/json"
            schema = (response_format.get("json_schema") or {}).get("schema")
            if schema and self._schema_supported:
                config["responseJsonSchema"] = schema
        if config:
            body["generationConfig"] = config

        timeout = kwargs.get("timeout")
        path = f"models/{model}:generateContent"
        try:
            data = self._request("POST", path, body=body, timeout=timeout, model=model)
        except GeminiAPIError as exc:
            # A schema Gemini cannot express: keep JSON mode, drop the schema,
            # and remember so later calls skip the failing attempt.
            if "responseJsonSchema" in config and exc.status == 400 and "schema" in exc.api_message.lower():
                self._schema_supported = False
                plain = {k: v for k, v in config.items() if k != "responseJsonSchema"}
                data = self._request("POST", path, body={**body, "generationConfig": plain},
                                     timeout=timeout, model=model)
            else:
                raise
        return self._to_chat_response(data, model)

    @staticmethod
    def _to_chat_response(data: dict[str, Any], model: str) -> Any:
        candidates = data.get("candidates") or []
        if not candidates:
            block = (data.get("promptFeedback") or {}).get("blockReason") or "no candidates"
            raise GeminiAPIError(200, "BLOCKED", f"Gemini returned no answer ({block})", model)
        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        # Thought summaries are marked "thought": true and are not the answer.
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
        meta = data.get("usageMetadata") or {}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0)
        return SimpleNamespace(
            model=model,
            choices=[SimpleNamespace(
                index=0,
                message=SimpleNamespace(role="assistant", content=text),
                finish_reason=candidate.get("finishReason"),
            )],
            usage=SimpleNamespace(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
        )

    # -- embeddings -------------------------------------------------------

    def _embed_create(self, *, model: str, input: Sequence[str] | str, **_: Any) -> Any:  # noqa: A002
        model = _model_id(model)
        texts = [input] if isinstance(input, str) else list(input)
        vectors: list[list[float]] = []
        prompt_tokens = 0
        for start in range(0, len(texts), _EMBED_BATCH):
            batch = texts[start : start + _EMBED_BATCH]
            body = {"requests": [
                {"model": f"models/{model}", "content": {"parts": [{"text": t or " "}]}}
                for t in batch
            ]}
            data = self._request("POST", f"models/{model}:batchEmbedContents", body=body, model=model)
            embeddings = data.get("embeddings") or []
            if len(embeddings) != len(batch):
                raise GeminiAPIError(200, "BAD_RESPONSE",
                                     f"expected {len(batch)} embeddings, got {len(embeddings)}", model)
            vectors.extend(list(e.get("values") or []) for e in embeddings)
            prompt_tokens += int((data.get("usageMetadata") or {}).get("promptTokenCount") or 0)
        return SimpleNamespace(
            data=[SimpleNamespace(index=i, embedding=v) for i, v in enumerate(vectors)],
            usage=SimpleNamespace(prompt_tokens=prompt_tokens),
        )

    # -- key check --------------------------------------------------------

    def list_models(self, timeout: float = 15.0) -> list[str]:
        """Model ids this key can call ``generateContent`` on.

        A cheap request that needs a valid key, so it doubles as a key check
        that does not spend any of the free-tier generation allowance.
        """
        names: list[str] = []
        token = None
        for _ in range(5):
            params: dict[str, Any] = {"pageSize": 1000}
            if token:
                params["pageToken"] = token
            data = self._request("GET", "models", params=params, timeout=timeout)
            for item in data.get("models") or []:
                methods = item.get("supportedGenerationMethods")
                if methods is None or "generateContent" in methods:
                    names.append(_model_id(str(item.get("name", ""))))
            token = data.get("nextPageToken")
            if not token:
                break
        return [n for n in names if n]


def check_api_key(api_key: str, base_url: str | None = None, session: Any = None) -> list[str]:
    """Raise ``GeminiAPIError`` if Google refuses the key; else return usable model ids."""
    return GeminiNativeClient(api_key, base_url, session=session).list_models()


_NOT_CHAT = ("embedding", "tts", "image", "live", "audio", "transcribe", "robotics",
             "computer-use", "banana", "omni", "lyria", "veo", "imagen", "aqa", "translate")


def chat_models(available: Sequence[str], preferred: Sequence[str]) -> list[str]:
    """Preferred models the key can use, in preferred order; else any text model it can use."""
    have = set(available)
    picked = [m for m in preferred if m in have]
    if picked:
        return picked
    return sorted(m for m in available
                  if m.startswith("gemini-") and not any(tag in m for tag in _NOT_CHAT))
