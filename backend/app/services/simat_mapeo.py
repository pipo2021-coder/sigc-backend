"""Pure mapping: SIGC case snapshot (`sync_simat.foto_caso`) -> SIMAT records.

No session, no SQL, no settings. Literals are the ones the SIMAT PHP form writes (see the
write contract). Child rows carry no parent id: `padre` names the row they take it from.
"""

import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from app.agents.llm import quitar_contactos
from app.services.sync_simat import IDENTIDAD_SIMAT

IDENTIDAD = {sigla: id_ for id_, sigla in IDENTIDAD_SIMAT.items()}
VERBO = {"DEMANDA": "Demanda a", "ACUERDO": "Acuerda con", "CONFLICTO": "En contra de"}
LETRA = {"DEMANDA": "D", "ACUERDO": "A", "CONFLICTO": "C"}
FASE = {
    "latente": "Latente",
    "manifiesta": "Manifiesta",
    "confrontacion": "Confrontacion",
    "violencia": "Violencia",
    "crisis": "Crisis",
}
TENDENCIA = {"crece": "Crece", "mantiene": "Mantiene", "decrece": "Decrece"}
ESTADO_PUNTO = {
    "pendiente": "EN PROCESO",
    "en_atencion": "EN PROCESO",
    "atendida": "CONCLUIDO",
    "cumplida": "CONCLUIDO",
    "incumplida": "NO ATENDIDO",
    "rechazada": "NO ATENDIDO",
}
ESTADO_COMPROMISO = {
    "pendiente": "EN PROCESO",
    "en_cumplimiento": "EN PROCESO",
    "cumplido": "CONCLUIDO",
    "incumplido": "NO ATENDIDO",
}
ACTIVO = {"vigilancia": "atendido", "cerrado": "atendido"}


@dataclass
class Fila:
    tabla: str
    objeto_tipo: str
    objeto_id: str | None
    valores: dict
    padre: str | None


@dataclass
class Registro:
    tipo: Literal["DEMANDA", "ACUERDO", "CONFLICTO"]
    objeto_id: str | None
    principal: dict
    hijas: list[Fila] = field(default_factory=list)


def _t(texto, largo: int | None = None) -> str:
    """Free text out to the SIMAT: contacts blanked (ruling K), cut to the column length.
    `largo` None = TEXT column: at most 65535 bytes of utf8mb4."""
    limpio = quitar_contactos(texto or "")
    if largo is None:
        return limpio.encode()[:65535].decode(errors="ignore")
    return limpio[:largo]


def _catalogo(texto, largo: int) -> str:
    """Upper case without accents, as the SIMAT catalogs write places."""
    sin = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return _t(sin.upper(), largo)


def _fecha(valor) -> str | None:
    return valor[:10] if valor else None


def _fecha_hora(valor) -> str | None:
    if not valor:
        return None
    return valor[:19].replace("T", " ") if len(valor) > 10 else f"{valor} 00:00:00"


def identificador(tipo: str, momento: datetime, usados: set[str]) -> str:
    """`<L><YYYY><M><D><H><m><s>` without zero padding, like the SIMAT form; +1 s on collision."""
    while True:
        m = momento
        ident = f"{LETRA[tipo]}{m.year}{m.month}{m.day}{m.hour}{m.minute}{m.second}"
        if ident not in usados:
            return ident
        momento += timedelta(seconds=1)


def _principal(foto, tipo, ahora, idusuario, institucion, fecha) -> dict:
    actores = foto.get("actores") or {}
    actor = "; ".join(actores.get("demandantes") or []) or foto.get("presentado_por") or ""
    actor1 = actores.get("demandado") or ""
    sigla = foto.get("viceministerio")
    ident = IDENTIDAD.get((sigla or "").upper())
    return {
        "tipo": tipo,
        "fecha": fecha,
        "Actor": _t(actor, 350),
        "Actor1": _t(actor1, 350),
        "descripcion": _t(f"{actor} {VERBO[tipo]} {actor1} por {foto.get('titulo') or ''}"),
        "activo": ACTIVO.get(foto.get("estado"), "activo"),
        "idusuario": idusuario,
        "alarmstate": "",
        "alarmfecha": "0000-00-00 00:00:00",
        "porquealarm": "",
        "institucion": institucion[:500],
        "identificadorcda": "",  # the writer picks it (needs the set of used ones)
        "detallecda": foto["codigo"],
        "bandera": "",
        "observacionbandera": "",
        "fecharegistro": ahora.strftime("%Y-%m-%d %H:%M:%S"),
        "identidad": ident,
        "entidadsigla": sigla[:100].upper() if ident else None,
    }


def _demanda(foto, fecha) -> list[Fila]:
    hdr = foto.get("hdr")
    clave = "principal:DEMANDA"
    filas = [
        Fila(
            "demanda",
            "caso",
            None,
            {
                "tipopresentacion": "HR Externa" if hdr else "Carta",
                "citehrfechadoc": ((hdr or {}).get("nur") or "")[
                    :500
                ],  # an identifier, not free text
                "fecharecepcion": _fecha((hdr or {}).get("fecha")) or fecha,
                "ubicacion": "",
            },
            clave,
        )  # fmt: skip
    ]
    for d in foto["demandas"]:
        filas.append(
            Fila(
                "demandapunto",
                "demanda",
                d["id"],
                {
                    "puntonro": ("" if d["numero"] is None else str(d["numero"]))[:10],
                    "descripcionpto": _t(d["texto"]),
                    "resultadopto": "",
                    "fechaplazo": _fecha_hora(d.get("plazo")) or f"{fecha} 00:00:00",
                    "responsabledemandante": "",
                    "responsabledemandado": "",
                },
                clave,
            )  # fmt: skip
        )
        for r in d.get("respuestas", []):
            filas.append(
                Fila(
                    "demandaseguimiento",
                    "respuesta",
                    r["id"],
                    {
                        "fechasegdem": _fecha(r.get("fecha")) or fecha,
                        "estado": ESTADO_PUNTO.get(d["estado"], "EN PROCESO"),
                        "fuente": _t(r.get("entidad"), 500),
                        "referenciafuente": "",
                        "datoscontacto": "",
                        "seguimiento": _t(r.get("texto")),
                        "observaciones": "",
                    },
                    f"demandapunto:{d['id']}",
                )  # fmt: skip
            )
    return filas


def _acuerdo(foto, a, fecha) -> list[Fila]:
    clave = "principal:ACUERDO"
    firma = _fecha_hora(a.get("fecha_firma")) or f"{fecha} 00:00:00"
    lugar = (foto.get("municipio") or {}).get("nombre")
    filas = [
        Fila(
            "convenio",
            "acuerdo",
            a["id"],
            {
                "tipoconvenio": "Acuerdo",
                "fechafirma": firma,
                "lugarfirma": _t(lugar, 500),
                "respdemandante": "",
                "respdemandado": "",
                "fechavencimiento": None,
            },
            clave,
        )  # fmt: skip
    ]
    for n, c in enumerate(a["compromisos"], 1):
        filas.append(
            Fila(
                "conveniopunto",
                "compromiso",
                c["id"],
                {
                    "puntonro": str(n),
                    "fechaatencion": firma,
                    "plazoatencion": _fecha_hora(c.get("fecha_limite")) or firma,
                    "descripcionpunto": _t(c["texto"]),
                    "resultadoesperado": "",
                    "responsabledemandante": "",
                    "responsabledemandado": "",
                    "responsablemediador": "",
                    "institucion": _t(c.get("unidad"), 550) or None,
                },
                clave,
            )  # fmt: skip
        )
        for r in c.get("respuestas", []):
            filas.append(
                Fila(
                    "convenioseguimiento",
                    "respuesta",
                    r["id"],
                    {
                        "fechasegconv": _fecha_hora(r.get("fecha")) or firma,
                        "estado": ESTADO_COMPROMISO.get(c["estado"], "EN PROCESO"),
                        "fuente": _t(r.get("entidad"), 250),
                        "referenciafuente": "",
                        "datoscontacto": "",
                        "seguimientocumplimiento": _t(r.get("texto")),
                        "observaciones": "",
                    },
                    f"conveniopunto:{c['id']}",
                )  # fmt: skip
            )
    return filas


def _conflicto(foto, fecha, idusuario, institucion) -> list[Fila]:
    mun = foto.get("municipio") or {}
    return [
        Fila(
            "seguimiento",
            "seguimiento",
            s["id"],
            {
                "fechaseg": _fecha_hora(s.get("fecha")) or f"{fecha} 00:00:00",
                "ubicacion": "",
                "medidaspresion": _t(s.get("medida_presion"), 500),
                "situacionactual": _t(s.get("situacion")),
                "respuesta": "",
                "observaciones": "",
                "fase": FASE[s["fase"]],
                "tendencia": TENDENCIA.get(s.get("tendencia")),
                "idusuario": idusuario,
                "departamento": _catalogo(mun.get("departamento"), 200) or None,
                "municipio": _catalogo(mun.get("nombre"), 400) or None,
                "area": "",
                "fuente": _t(s.get("fuente") or s.get("fuente_tipo"), 500),
                "contactofuente": "",
                "institucion": institucion[:550],
            },
            "principal:CONFLICTO",
        )  # fmt: skip
        for s in foto.get("seguimientos", [])
        if s.get("fase") in FASE
    ]


def registros(foto: dict, ahora: datetime, idusuario: int, institucion: str) -> list[Registro]:
    fecha = _fecha(foto.get("fecha_inicio")) or ahora.date().isoformat()

    def principal(tipo, fecha_reg=fecha):
        return _principal(foto, tipo, ahora, idusuario, institucion, fecha_reg)

    salida = []
    if foto.get("demandas"):
        salida.append(Registro("DEMANDA", None, principal("DEMANDA"), _demanda(foto, fecha)))
    for a in foto.get("acuerdos", []):
        salida.append(
            Registro(
                "ACUERDO",
                a["id"],
                principal("ACUERDO", _fecha(a.get("fecha_firma")) or fecha),
                _acuerdo(foto, a, fecha),
            )  # fmt: skip
        )
    hijas = _conflicto(foto, fecha, idusuario, institucion)
    if hijas:
        salida.append(Registro("CONFLICTO", None, principal("CONFLICTO"), hijas))
    return salida
