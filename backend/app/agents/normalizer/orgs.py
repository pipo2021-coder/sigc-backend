"""Group actor-name variants into organizations; flag names that look like people."""

import logging
import re
from dataclasses import dataclass, field
from typing import Protocol

from rapidfuzz import fuzz

from app.agents.normalizer import config
from app.agents.normalizer.rules import canon, fix_text
from app.services.salud import medir

log = logging.getLogger("sigc.agents.normalizer")

_SPLIT = re.compile(r"\s*[;\n/]\s*")
_PAREN_SIGLA = re.compile(r"\(([A-Za-z.]{2,12})\)")

# Union-find edges keep the weakest evidence, which sets the cluster's confidence.
CONFIANZA = {"igual": 0.95, "sigla": 0.85, "similar": 0.8, "embedding": 0.7}


class Embedder(Protocol):
    def encode(self, texts: list[str]) -> list[list[float]]:
        """Return L2-normalized vectors, one per text."""
        ...


class LiteLLMEmbedder:
    """Embeddings through LiteLLM (SPEC: LLM gateway). OpenAI returns unit-length vectors, also
    when `dimensions` shortens them to the 1024 of the vector(1024) columns."""

    def __init__(self, model: str, dimensions: int, api_key: str | None = None):
        self.model, self.dimensions, self.api_key = model, dimensions, api_key

    def encode(self, texts: list[str]) -> list[list[float]]:
        import litellm

        vectors: list[list[float]] = []
        for i in range(0, len(texts), 512):
            with medir("embeddings"):
                resp = litellm.embedding(
                    model=self.model,
                    input=texts[i : i + 512],
                    dimensions=self.dimensions,
                    api_key=self.api_key,
                    num_retries=3,
                    timeout=60,
                )
            vectors += [item["embedding"] for item in resp.data]
        return vectors


def split_actors(value: str | None) -> list[str]:
    if not value:
        return []
    return [n for n in (fix_text(p).strip(" .,-") for p in _SPLIT.split(value)) if n]


def sigla_explicit(name: str) -> str | None:
    """ "VDADI", "V.D.A.D.I." or "Viceministerio ... (VDADI)"."""
    if m := _PAREN_SIGLA.search(name):
        return m.group(1).replace(".", "").upper()
    name = name.strip()
    if re.fullmatch(r"[A-Za-z](?:\.\s?[A-Za-z]){1,11}\.?", name):
        return re.sub(r"[.\s]", "", name).upper()
    # SIMAT stores names in uppercase, so only a single short token counts as an acronym.
    if re.fullmatch(r"[A-Z]{2,8}", name):
        return name
    return None


def initials(name: str) -> str | None:
    words = [w for w in canon(_PAREN_SIGLA.sub("", name)).split() if w not in config.STOPWORDS]
    return "".join(w[0] for w in words) if len(words) >= 2 else None


def looks_like_person(name: str) -> bool:
    words = canon(name).split()
    if not words or sigla_explicit(name):
        return False
    if words[0] in config.PERSON_TITLES:
        return True
    if any(w in config.ORG_WORDS for w in words) or any(c.isdigit() for c in name):
        return False
    return 2 <= len(words) <= 4


@dataclass
class Cluster:
    nombre_normalizado: str
    sigla: str | None
    variantes: list[str]
    reglas: set[str] = field(default_factory=set)

    @property
    def confianza(self) -> float:
        return min((CONFIANZA[r] for r in self.reglas), default=CONFIANZA["igual"])


class _UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        self.parent[rb] = ra
        return True


def cluster_organizations(
    names: list[str],
    fuzzy_threshold: int,
    embedder: Embedder | None = None,
    embedding_threshold: float = 0.9,
) -> list[Cluster]:
    """names: distinct, already text-fixed organization names (people excluded)."""
    n = len(names)
    keys = [canon(x) for x in names]
    cores = [" ".join(w for w in k.split() if w not in config.STOPWORDS) for k in keys]
    explicit = [sigla_explicit(x) for x in names]
    inits = [initials(x) for x in names]
    uf = _UnionFind(n)
    edges: list[tuple[int, int, str]] = []

    def link(a: int, b: int, regla: str) -> None:
        if uf.union(a, b):
            edges.append((a, b, regla))

    for i in range(n):
        for j in range(i + 1, n):
            if keys[i] == keys[j]:
                link(i, j, "igual")
            elif explicit[i] and explicit[i] in (explicit[j], inits[j]):
                link(i, j, "sigla")
            elif explicit[j] and explicit[j] == inits[i]:
                link(i, j, "sigla")
            elif (
                not explicit[i]
                and not explicit[j]
                and fuzz.token_sort_ratio(cores[i], cores[j]) >= fuzzy_threshold
            ):
                link(i, j, "similar")

    if embedder is not None:
        full = [i for i in range(n) if not explicit[i] or _PAREN_SIGLA.search(names[i])]
        vectors = embedder.encode([names[i] for i in full]) if full else []
        for a in range(len(full)):
            for b in range(a + 1, len(full)):
                sim = sum(x * y for x, y in zip(vectors[a], vectors[b], strict=True))
                if sim >= embedding_threshold:
                    link(full[a], full[b], "embedding")

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(uf.find(i), []).append(i)
    clusters = []
    for members in groups.values():
        reglas = {r for a, b, r in edges if uf.find(a) == uf.find(members[0])}
        long_names = [names[i] for i in members if not sigla_explicit(names[i])]
        long_names += [
            _PAREN_SIGLA.sub("", names[i]).strip() for i in members if _PAREN_SIGLA.search(names[i])
        ]
        # Longest name wins; on ties, the one that kept its accents.
        nombre = max(
            long_names or [names[i] for i in members],
            key=lambda x: (len(x), sum(not c.isascii() for c in x)),
        )
        sigla = next((explicit[i] for i in members if explicit[i]), None)
        clusters.append(Cluster(nombre, sigla, sorted({names[i] for i in members}), reglas))
    return clusters
