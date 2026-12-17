"""Resolve SIMAT place names to INE codes, only ever returning codes from the catalog."""

from dataclasses import dataclass

from rapidfuzz import fuzz, process

from app.agents.normalizer import config
from app.agents.normalizer.rules import canon
from app.models.base import Alcance


@dataclass
class GeoMatch:
    municipio_ine: str | None
    departamento: str | None
    alcance: Alcance | None
    confianza: float
    problema: str | None = None  # set when a human must decide


class GeoResolver:
    def __init__(self, municipios: list[tuple[str, str, str]], threshold: int):
        """municipios: (codigo_ine, nombre, departamento) rows from the INE catalog."""
        self.threshold = threshold
        self.deps = {canon(d): d for _, _, d in municipios}
        self.by_dep: dict[str, dict[str, str]] = {}
        self.dep_of: dict[str, str] = {}
        self.todos: dict[str, str] = {}
        for code, nombre, dep in municipios:
            self.by_dep.setdefault(dep, {})[code] = canon(nombre)
            self.dep_of[code] = dep
            self.todos[code] = canon(nombre)

    def departamento(self, value: str | None) -> tuple[str | None, float]:
        if not value:
            return None, 0.0
        value = config.DEPARTAMENTO_ALIAS.get(canon(value), value)
        hit = process.extractOne(canon(value), list(self.deps), scorer=fuzz.ratio)
        if hit and hit[1] >= self.threshold:
            return self.deps[hit[0]], hit[1] / 100
        return None, 0.0

    def resolve(self, departamento: str | None, municipio: str | None) -> GeoMatch:
        alias = config.MUNICIPIO_ALIAS.get(canon(municipio or ""))
        if alias:  # a full name settles a repeated one, unless the department contradicts it
            dado = self.departamento(departamento)[0]
            if dado is None or canon(dado) == alias[0]:
                departamento, municipio = alias
        dep_c = canon(departamento or "")
        mun_c = canon(municipio or "")
        if dep_c in config.ALL_PLACES or (not dep_c and mun_c in config.ALL_PLACES):
            return GeoMatch(None, None, Alcance.nacional, 1.0)
        dep, dep_score = self.departamento(departamento)
        if dep is None:
            # No usable department: accept the municipality only if its name is unique in Bolivia.
            if not mun_c or mun_c in config.ALL_PLACES:
                return GeoMatch(None, None, None, 0.0, "departamento_no_reconocido")
            code, score, problema = self._municipio(mun_c, self.todos)
            if code is None:
                return GeoMatch(None, None, None, 0.0, "departamento_no_reconocido")
            return GeoMatch(code, self.dep_of[code], Alcance.municipal, score / 100)
        if not mun_c or mun_c in config.ALL_PLACES:
            return GeoMatch(None, dep, Alcance.departamental, dep_score)

        code, score, problema = self._municipio(mun_c, self.by_dep[dep])
        if code is None:
            return GeoMatch(None, dep, None, 0.0, problema)
        return GeoMatch(code, dep, Alcance.municipal, min(score, dep_score * 100) / 100)

    def _municipio(self, mun_c: str, candidates: dict[str, str]) -> tuple[str | None, float, str]:
        hits = process.extract(mun_c, candidates, scorer=fuzz.token_set_ratio, limit=3)
        hits = [h for h in hits if h[1] >= self.threshold]
        if not hits:
            return None, 0.0, "municipio_no_reconocido"
        best = [h for h in hits if h[1] == hits[0][1]]
        if len(best) > 1:
            # Prefer an exact name; otherwise the tie is for a human to break.
            exact = [h for h in best if h[0] == mun_c]
            if len(exact) != 1:
                return None, 0.0, "municipio_ambiguo"
            best = exact
        _, score, code = best[0]
        return code, score, ""
