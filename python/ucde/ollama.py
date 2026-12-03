"""Explicit generation and embeddings through a trusted loopback Ollama service."""

from collections.abc import Sequence
import http.client
from ipaddress import ip_address
import json
from math import isfinite
import socket
from threading import Timer
from time import monotonic
from urllib.parse import urlsplit

from .model import ValidationError, checked_text, checked_vector


DEFAULT_URL = "http://127.0.0.1:11434"
DEFAULT_TIMEOUT = 120.0
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class OllamaError(RuntimeError):
    """The local Ollama service failed or returned an invalid response."""


def _loopback_address(url: str) -> tuple[str, int]:
    try:
        if any(character.isspace() or ord(character) < 32 or character in "?#%" for character in url):
            raise ValueError
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.path not in ("", "/") or "@" in parts.netloc:
            raise ValueError
        host = parts.hostname
        if host is None:
            raise ValueError
        address = ip_address(host)
        port = parts.port if parts.port is not None else 11434
        if not address.is_loopback or port == 0:
            raise ValueError
    except (TypeError, ValueError) as error:
        raise ValueError("Ollama URL must be an HTTP origin with a numeric loopback address") from error
    return str(address), port


def _stop_socket(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        # The HTTP response may already have disposed of its socket.
        pass


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _finite_json_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


class OllamaClient:
    """Access an operator-configured service. Disable Ollama cloud for offline use."""

    def __init__(self, url: str = DEFAULT_URL, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._host, self._port = _loopback_address(url)
        if type(timeout) not in (int, float) or not 0 < timeout <= 600:
            raise ValueError("Ollama timeout must be greater than zero and at most 600 seconds")
        self._timeout = timeout

    def _request(self, path: str, payload: dict | None, deadline: float) -> dict:
        body = None if payload is None else json.dumps(payload, allow_nan=False).encode("utf-8")
        if body is not None and len(body) > MAX_REQUEST_BYTES:
            raise ValueError("Ollama request is too large")
        connection = None
        watchdog = None
        try:
            # HTTPConnection uses no environment proxy and does not follow redirects.
            connection = http.client.HTTPConnection(self._host, self._port, timeout=_remaining(deadline))
            connection.connect()
            # A socket timeout alone would restart after each successful read.
            # Interrupt the socket at the overall deadline, including during header parsing.
            watchdog = Timer(_remaining(deadline), _stop_socket, args=(connection.sock,))
            watchdog.daemon = True
            watchdog.start()
            headers = {"Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise OllamaError(f"Ollama {path} returned HTTP {response.status}")
                length = response.length
                if length is not None and length > MAX_RESPONSE_BYTES:
                    raise OllamaError("Ollama response is too large")
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                _remaining(deadline)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise OllamaError("Ollama response is too large")
                if length is not None and len(raw) != length:
                    raise OllamaError("Ollama response ended early")
        except TimeoutError as error:
            raise OllamaError(f"Ollama {path} timed out") from error
        except (OSError, http.client.HTTPException) as error:
            if monotonic() >= deadline:
                raise OllamaError(f"Ollama {path} timed out") from error
            raise OllamaError(f"Ollama {path} failed to communicate with the loopback service") from error
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if connection is not None:
                connection.close()

        try:
            data = json.loads(raw.decode("utf-8"), parse_float=_finite_json_number, parse_constant=_finite_json_number)
        except (ValueError, RecursionError) as error:
            raise OllamaError(f"Ollama {path} returned invalid JSON") from error
        if not isinstance(data, dict) or "error" in data:
            raise OllamaError(f"Ollama {path} returned an invalid response")
        return data

    def _local_model(self, model: str, deadline: float) -> None:
        checked_text(model, "model")
        if model != model.strip():
            raise ValueError("Ollama model names cannot have surrounding whitespace")
        if model.lower().endswith((":cloud", "-cloud")):
            raise ValueError("Ollama cloud model references are unsupported")
        metadata = self._request("/api/show", {"model": model}, deadline)
        if metadata.get("remote_host") or metadata.get("remote_model"):
            raise OllamaError("Ollama model metadata identifies a remote model")
        if "model_info" not in metadata and "details" not in metadata:
            raise OllamaError("Ollama returned invalid model metadata")

    def list_models(self) -> list[dict]:
        """Return model metadata reported by the daemon."""
        data = self._request("/api/tags", None, monotonic() + self._timeout)
        models = data.get("models")
        if not isinstance(models, list) or any(
            not isinstance(model, dict) or not isinstance(model.get("name"), str) for model in models
        ):
            raise OllamaError("Ollama returned an invalid model list")
        return models

    def generate(self, model: str, prompt: str) -> dict:
        """Return completed native generation JSON, including any runtime metrics."""
        checked_text(prompt, "prompt", 65536)
        deadline = monotonic() + self._timeout
        self._local_model(model, deadline)
        result = self._request("/api/generate", {"model": model, "prompt": prompt, "stream": False}, deadline)
        if result.get("done") is not True or not isinstance(result.get("response"), str):
            raise OllamaError("Ollama returned an invalid generation response")
        return result

    def embed(self, model: str, texts: str | Sequence[str]) -> list[list[float]]:
        """Create an ordered list of embeddings for explicitly provided text."""
        inputs = [texts] if isinstance(texts, str) else texts
        if not isinstance(inputs, (list, tuple)) or not 1 <= len(inputs) <= 64:
            raise ValueError("Ollama embedding input must contain 1 to 64 texts")
        for item in inputs:
            checked_text(item, "embedding text", 65536)
        deadline = monotonic() + self._timeout
        self._local_model(model, deadline)
        data = self._request("/api/embed", {"model": model, "input": inputs, "truncate": False}, deadline)
        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(inputs):
            raise OllamaError("Ollama returned the wrong number of embeddings")
        vectors = []
        try:
            for vector in embeddings:
                normalized = checked_vector(vector, "ollama")
                if normalized is None:
                    raise ValidationError("missing embedding")
                vectors.append(list(normalized))
        except ValidationError as error:
            raise OllamaError("Ollama returned an invalid embedding vector") from error
        if any(len(vector) != len(vectors[0]) for vector in vectors):
            raise OllamaError("Ollama returned embeddings with inconsistent dimensions")
        return vectors
