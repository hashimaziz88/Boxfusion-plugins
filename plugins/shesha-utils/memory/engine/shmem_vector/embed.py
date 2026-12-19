"""Embedders. Ollama over local HTTP is the default; a fake one makes tests deterministic."""
from __future__ import annotations

import hashlib
import json
import math
import re
import urllib.error
import urllib.request

DEFAULT_HOST = "http://127.0.0.1:11434"


class Unavailable(RuntimeError):
    pass


class OllamaEmbedder:
    def __init__(self, model: str, host: str = DEFAULT_HOST, batch: int = 32):
        self.model, self.host, self.batch = model, host.rstrip("/"), batch

    def _post(self, path: str, body: dict, timeout: int = 300):
        req = urllib.request.Request(self.host + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise Unavailable(f"Ollama at {self.host}: {exc}") from exc

    def available(self) -> bool:
        try:
            with urllib.request.urlopen(self.host + "/api/tags", timeout=5) as resp:
                names = [m["name"] for m in json.loads(resp.read().decode("utf-8")).get("models", [])]
        except (urllib.error.URLError, OSError, ValueError):
            return False
        return any(n == self.model or n.split(":")[0] == self.model.split(":")[0] for n in names)

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch):
            res = self._post("/api/embed", {"model": self.model, "input": texts[i:i + self.batch]})
            out.extend(res["embeddings"])
        return out


class FakeEmbedder:
    """Deterministic bag-of-words hashing into 64 dimensions. For tests only."""
    model = "fake-hash-64"

    def available(self) -> bool:
        return True

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * 64
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out
