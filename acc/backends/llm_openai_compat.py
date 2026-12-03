"""Universal OpenAI-compatible inference backend (ACC-LLM-Independence).

This backend implements the ``LLMBackend`` protocol against **any** provider
that exposes the OpenAI Chat Completions API (``/v1/chat/completions``).

Verified provider compatibility
--------------------------------

.. list-table::
   :widths: 25 55 20
   :header-rows: 1

   * - Provider
     - ``base_url``
     - ``api_key_env``
   * - OpenAI
     - ``https://api.openai.com/v1``
     - ``OPENAI_API_KEY``
   * - Azure OpenAI
     - ``https://{resource}.openai.azure.com/openai/v1``
     - ``AZURE_OPENAI_API_KEY``
   * - Groq
     - ``https://api.groq.com/openai/v1``
     - ``GROQ_API_KEY``
   * - Gemini (compat proxy)
     - ``https://generativelanguage.googleapis.com/v1beta/openai``
     - ``GEMINI_API_KEY``
   * - OpenRouter
     - ``https://openrouter.ai/api/v1``
     - ``OPENROUTER_API_KEY``
   * - HuggingFace TGI / Inference API
     - ``https://api-inference.huggingface.co/v1``
     - ``HF_TOKEN``
   * - Together AI
     - ``https://api.together.xyz/v1``
     - ``TOGETHER_API_KEY``
   * - Fireworks AI
     - ``https://api.fireworks.ai/inference/v1``
     - ``FIREWORKS_API_KEY``
   * - vLLM (local)
     - ``http://localhost:8000/v1``
     - *(empty — no auth)*
   * - LM Studio
     - ``http://localhost:1234/v1``
     - *(empty — no auth)*
   * - Anyscale
     - ``https://api.endpoints.anyscale.com/v1``
     - ``ANYSCALE_API_KEY``

Configuration (acc-config.yaml)
--------------------------------

.. code-block:: yaml

   llm:
     backend: openai_compat
     base_url: https://api.groq.com/openai/v1
     model: llama-3.3-70b-versatile
     api_key_env: GROQ_API_KEY

Or via environment variables::

    ACC_LLM_BACKEND=openai_compat
    ACC_LLM_BASE_URL=https://api.groq.com/openai/v1
    ACC_LLM_MODEL=llama-3.3-70b-versatile
    ACC_LLM_API_KEY_ENV=GROQ_API_KEY
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx

from acc import secret_source
from acc.backends import BackendConnectionError, LLMCallError

logger = logging.getLogger(__name__)

# HTTP status codes that warrant a retry with exponential back-off.
_RETRYABLE_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})


_CONTROL_TOKEN_RE = re.compile(r"(<\|[a-z_]{1,24}\|>)")
"""Model control tokens (`20260913-the-marker-channel`, MC-04).

gpt-oss speaks the harmony format, which structures a reply as
``<|start|>{role}<|channel|>{channel}<|message|>{content}<|end|>``.  Some of
that arrives in the ``content`` field verbatim, and ACC handed it to the
channel unchanged -- cosmetic on a benchmark, not cosmetic in front of an
operator.  Seen on lighthouse as ``<|channel|>commentary<|message|>[MCP: ...]``.
"""


def strip_control_tokens(text: "str | None") -> str:
    """Return *text* without a model's control-token scaffolding.

    Keeps the text before the first control token plus each segment that follows
    a ``<|message|>``, and drops the rest -- so the channel *names*
    (``commentary``, ``final``) go with the delimiters rather than being left
    behind as stray words.  A no-op for any model that emits none, which is
    every other model ACC talks to.

    A message on the ``analysis`` channel is the model's reasoning, not its
    answer, and is dropped: kept, it stood in front of the answer
    (``We will compute 17*3 = 51.51``).  The channel is the first word after
    ``<|channel|>`` and belongs to the one message that follows it.  Every
    other channel is kept -- ``commentary`` carries the tool markers.  When
    nothing else is left the analysis text is returned after all: an empty
    reply does not stay empty downstream (``_extract_output_text`` dumps the
    response dict in its place), and the reasoning is the model's only text.

    ``None`` becomes ``""``: a provider may answer with a null content (gpt-oss
    does when it replies on a tool-call channel), and that used to reach
    ``json.loads`` and raise ``TypeError`` out of the backend, ending the task
    as blocked.
    """
    if not text:
        return ""
    if "<|" not in text:
        return text
    # The capture group makes split() return [text, token, text, token, text...].
    parts = _CONTROL_TOKEN_RE.split(text)
    kept = [parts[0]]   # the text before any control token is content
    analysis: list[str] = []
    channel = ""        # named by <|channel|>, used by the next <|message|>
    for token, segment in zip(parts[1::2], parts[2::2]):
        if token == "<|channel|>":
            channel = (segment.split() or [""])[0]
        elif token == "<|message|>":
            (analysis if channel == "analysis" else kept).append(segment)
            channel = ""
    return "".join(kept).strip() or "".join(analysis).strip()


def _user_parts(user: str, content: list[dict] | None) -> Any:
    """The user turn: plain text, or text then images as data URLs.

    `20260830-attachment-delivery-path` -- the blocks arrive in the Messages API
    shape ``acc.attachments`` builds; Chat Completions takes an ``image_url``.
    """
    if not content:
        return user
    parts: list[dict[str, Any]] = [{"type": "text", "text": user}]
    for block in content:
        source = block.get("source") or {}
        parts.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:{source.get('media_type', '')};base64,{source.get('data', '')}",
            },
        })
    return parts


class OpenAICompatBackend:
    """OpenAI Chat Completions-compatible inference backend with retry/back-off.

    This class is the primary recommended backend for all non-Anthropic, non-Ollama
    inference.  It is a strict superset of the existing ``VLLMBackend`` — the
    ``vllm`` backend choice is retained for backward compatibility but now delegates
    its universal-field resolution to the same pattern.

    Args:
        base_url: Root URL of the OpenAI-compatible endpoint (no trailing slash).
        model: Model identifier string (provider-specific).
        api_key_env: Name of the env var that holds the Bearer token.
                     Empty string = no ``Authorization`` header sent.
        embedding_model_path: Local path for sentence-transformers embedding model.
                              Used by :meth:`embed` when the provider does not offer
                              a ``/v1/embeddings`` endpoint or for consistency with
                              the rest of ACC's embedding pipeline.
        timeout_s: Per-request HTTP timeout in seconds.
        max_retries: Maximum number of retry attempts on retryable errors.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key_env: str = "",
        embedding_model_path: str = "/app/models/all-MiniLM-L6-v2",
        timeout_s: int = 120,
        max_retries: int = 3,
        accepts_images: bool | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # F2b -- only a model DECLARED to take images gets them: the gateway
        # would forward an image to a text-only model, which then answers as
        # if it had seen nothing. Undeclared is refused.
        self._accepts_images = accepts_images
        self._model = model
        self._api_key = secret_source.get(api_key_env) if api_key_env else ""
        self._api_key_env = api_key_env
        self._embedding_model_path = embedding_model_path
        self._timeout_s = timeout_s
        self._max_retries = max_retries
        # Lazy-loaded sentence-transformers embedder (avoids import at module level)
        self._embedder: Any = None

    # ------------------------------------------------------------------
    # LLMBackend Protocol implementation
    # ------------------------------------------------------------------

    async def complete(
        self,
        system: str,
        user: str,
        response_schema: dict | None = None,
        cache_prefix: bool = False,  # PR-CA2: ignored — provider/proxy-dependent
        *,
        content: list[dict] | None = None,
    ) -> dict:
        """POST to ``{base_url}/chat/completions`` (OpenAI Chat Completions format).

        Retries on :data:`_RETRYABLE_STATUS` responses with exponential back-off
        (1 s, 2 s, 4 s, …).

        Args:
            system: System prompt text.
            user: User turn content.
            response_schema: Optional JSON Schema dict.  When provided, requests
                ``response_format.type = json_schema`` structured output.  Falls
                back gracefully to ``json_object`` mode on providers that do not
                support the full schema parameter.
            content: image blocks from :func:`acc.attachments.content_blocks`;
                sent as ``image_url`` data URLs after the text, the Chat
                Completions shape for vision input.

        Returns:
            Parsed response dict.  The ``content`` key holds the text output;
            ``usage`` (when present from the provider) holds token counts.

        Raises:
            :class:`~acc.backends.LLMCallError`: On non-2xx responses after all
                retries are exhausted.
            :class:`~acc.backends.BackendConnectionError`: When the endpoint is
                unreachable (network error before any HTTP exchange).
        """
        if content and self._accepts_images is not True:
            from acc.backends import ContentNotSupported  # noqa: PLC0415

            raise ContentNotSupported(
                "openai_compat", model=self._model or "?", declared=self._accepts_images,
            )
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": _user_parts(user, content)},
            ],
        }
        if response_schema is not None:
            # Prefer full JSON-schema structured output; providers that don't
            # support this will return a 400 — callers should not pass a schema
            # for those providers, or handle the error and retry without it.
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "acc_response",
                    "strict": True,
                    "schema": response_schema,
                },
            }

        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=float(self._timeout_s)) as client:
                    resp = await client.post(
                        f"{self._base_url}/chat/completions",
                        headers=self._headers(),
                        json=payload,
                    )

                if resp.status_code in _RETRYABLE_STATUS:
                    backoff = 2 ** (attempt - 1)  # 1 s, 2 s, 4 s
                    logger.warning(
                        "openai_compat: HTTP %s on attempt %s/%s — retrying in %ss "
                        "(model=%s base_url=%s)",
                        resp.status_code,
                        attempt,
                        self._max_retries,
                        backoff,
                        self._model,
                        self._base_url,
                    )
                    last_exc = LLMCallError(
                        f"HTTP {resp.status_code} (retryable)",
                        retryable=True,
                        status_code=resp.status_code,
                    )
                    await asyncio.sleep(backoff)
                    continue

                if resp.status_code < 200 or resp.status_code >= 300:
                    raise LLMCallError(
                        f"HTTP {resp.status_code}: {resp.text[:500]}",
                        retryable=False,
                        status_code=resp.status_code,
                    )

                data = resp.json()
                # OpenSpec ``20260918-mlflow-shaped-spans`` — what the gateway
                # says it served, for the LLM span (``gen_ai.response.model``,
                # finish reason).  Kept beside the response rather than in it:
                # the returned dict may be the model's own JSON object.  The
                # backend is shared with the reflection loop, so this is
                # telemetry-grade (last writer wins), never control flow.
                try:
                    _choice = (data.get("choices") or [{}])[0]
                    self.last_response_meta = {
                        "request_model": self._model,
                        "response_model": str(data.get("model") or ""),
                        "finish_reason": str(_choice.get("finish_reason") or ""),
                    }
                except Exception:  # pragma: no cover — defensive
                    self.last_response_meta = {}
                # MC-04: strip the model's control-token scaffolding, and
                # treat a null content as empty rather than letting it reach
                # json.loads() and raise out of the backend.
                content = strip_control_tokens(
                    data["choices"][0]["message"].get("content")
                )
                usage = data.get("usage", {})
                # Only a JSON *object* is the model's own dict.  A reply such
                # as ``408`` or ``"yes"`` is valid JSON too, but it is text —
                # treating it as a dict crashed the task (bb3, v0.26.0).
                try:
                    parsed = json.loads(content)
                except (json.JSONDecodeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    parsed.setdefault("usage", usage)
                    return parsed
                return {"content": content, "usage": usage}

            except httpx.ConnectError as exc:
                raise BackendConnectionError(
                    f"openai_compat: cannot reach {self._base_url}: {exc}"
                ) from exc
            except httpx.TimeoutException as exc:
                timeout_err = LLMCallError(
                    f"openai_compat: request timed out after {self._timeout_s}s",
                    retryable=True,
                    status_code=None,
                )
                if attempt == self._max_retries:
                    raise timeout_err from exc
                logger.warning(
                    "openai_compat: timeout on attempt %s/%s — retrying",
                    attempt,
                    self._max_retries,
                )
                last_exc = timeout_err
                await asyncio.sleep(2 ** (attempt - 1))
                continue
            except httpx.HTTPError as exc:
                # A broken transport mid-request (``RemoteProtocolError``:
                # "Server disconnected without sending a response", a
                # ``ReadError``…) is what a gateway under load does now and
                # then.  Retry like a timeout; when the attempts are gone
                # raise the typed error so the task loop ends the task
                # instead of the exception escaping the bus callback.
                transport_err = LLMCallError(
                    f"openai_compat: transport error talking to {self._base_url}: "
                    f"{type(exc).__name__}: {exc}",
                    retryable=True,
                    status_code=None,
                )
                if attempt == self._max_retries:
                    raise transport_err from exc
                logger.warning(
                    "openai_compat: %s on attempt %s/%s — retrying",
                    type(exc).__name__, attempt, self._max_retries,
                )
                last_exc = transport_err
                await asyncio.sleep(2 ** (attempt - 1))
                continue

        # All attempts exhausted
        if last_exc is not None:
            raise last_exc
        raise LLMCallError(
            "openai_compat: all retries exhausted",
            retryable=False,
            status_code=None,
        )

    async def embed(self, text: str) -> list[float]:
        """Return a dense embedding vector using a local sentence-transformers model.

        Embedding is always performed locally (sentence-transformers) rather than
        via the provider's ``/v1/embeddings`` endpoint.  This ensures:

        * Consistent embedding dimensionality (384-dim ``all-MiniLM-L6-v2``) across
          all providers — critical for centroid drift scoring.
        * No extra API costs or rate-limit pressure on the inference provider.
        * Works for providers that don't offer an embeddings endpoint (e.g. Groq).

        The embedder is lazy-loaded on first call to avoid importing
        ``sentence_transformers`` at module import time.
        """
        if self._embedder is None:
            from sentence_transformers import SentenceTransformer  # noqa: PLC0415
            self._embedder = SentenceTransformer(self._embedding_model_path)
        return self._embedder.encode(text).tolist()

    async def health(self) -> bool:
        """Check that the endpoint is reachable by calling ``GET /models``.

        Returns:
            ``True`` when the server responds with any 2xx status;
            ``False`` on connection error or non-2xx status.

        Note:
            Not all providers implement ``GET /models``.  A 404 response is
            treated as "reachable" (server is up, just no model list endpoint).
        """
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    f"{self._base_url}/models",
                    headers=self._headers(),
                )
            return resp.status_code < 500
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        """Build request headers.  Re-reads the key on each call so that
        rotation takes effect without restarting the agent -- which, since F3,
        is true: a mounted Secret (``ACC_SECRET_SOURCE=mounted``) changes under
        a running process, where an environment variable never did."""
        key = secret_source.get(self._api_key_env) if self._api_key_env else self._api_key
        h: dict[str, str] = {"Content-Type": "application/json"}
        if key:
            h["Authorization"] = f"Bearer {key}"
        return h

    @property
    def _embedding_model_path(self) -> str:
        return self.__embedding_model_path

    @_embedding_model_path.setter
    def _embedding_model_path(self, value: str) -> None:
        self.__embedding_model_path = value
