"""Editable rule data for the normalizer. Changing it means bumping VERSION."""

# v2: organizations clustered with OpenAI embeddings (text-embedding-3-large) instead of bge-m3.
# v3: follow-ups older than their case are antecedents, not doubtful dates; agreement points and
#     point follow-ups are normalized too.
VERSION = "reglas_v3"

# Whole-field values that are known test data in the SIMAT (SPEC §6). Compared after
# trimming, case-insensitively.
TEST_VALUES = frozenset(
    {
        "FASDFASDFASD",
        "ASFD",
        "SDFA",
        "SFAD",
        "JHGVHGFHG",
        "ASDF",
        "ASDFG",
        "QWERTY",
        "PRUEBA",
        "TEST",
        "XXX",
        "XXXX",
    }
)
# Per-field placeholders that mean "no value" rather than a test record.
EMPTY_VALUES = {"medidaspresion": {"0", "-", "NINGUNA"}}

# A record whose main field is test data is excluded instead of normalized.
MAIN_FIELDS = {
    "staging_simat_caso": ("descripcion", "ActorDemandante"),
    "staging_simat_seguimiento": ("situacionactual",),
    "staging_simat_punto": (),
    "staging_simat_punto_seguimiento": ("seguimiento", "seguimientocumplimiento"),
}

MIN_YEAR = 2000
ALL_PLACES = {"TODOS", "TODAS", "TODO EL PAIS", "NACIONAL"}
# Abbreviations seen in the SIMAT, compared after canon().
DEPARTAMENTO_ALIAS = {
    "CBBA": "COCHABAMBA",
    "LPZ": "LA PAZ",
    "LP": "LA PAZ",
    "SCZ": "SANTA CRUZ",
    "STA CRUZ": "SANTA CRUZ",
    "CHUQ": "CHUQUISACA",
    "TJA": "TARIJA",
    "PTS": "POTOSI",
    "PTI": "POTOSI",
    "ORU": "ORURO",
}
# Usual full names of INE municipalities whose short name repeats across departments:
# (department, INE name). Deterministic, never guessed (project rule).
MUNICIPIO_ALIAS = {
    "SAN IGNACIO DE VELASCO": ("SANTA CRUZ", "SAN IGNACIO"),
    "SAN IGNACIO DE MOXOS": ("BENI", "SAN IGNACIO"),
    "SAN PEDRO DE BUENA VISTA": ("POTOSI", "SAN PEDRO"),
    "SANTA ROSA DEL SARA": ("SANTA CRUZ", "SANTA ROSA"),
    "SANTA ROSA DE YACUMA": ("BENI", "SANTA ROSA"),
    "SANTA ROSA DEL ABUNA": ("PANDO", "SANTA ROSA"),
}
CONTACT_FIELDS = {"contacto_fuente", "datoscontacto"}

# Words that mark an organization; a short name with none of them may be a person.
ORG_WORDS = frozenset(
    """ASOCIACION ASAMBLEA AYLLU CAMARA CABILDO CENTRAL CENTRO CIUDADANOS CIVICO COMITE COMUNIDAD
    COMUNIDADES COMUNARIOS CONFEDERACION CONSEJO COOPERATIVA COORDINADORA DIRECCION DIRECTORIO
    EMPRESA ENTIDAD FEDERACION FRENTE GOBERNACION GOBIERNO GREMIO GREMIALES INSTITUTO JUNTA
    MANCOMUNIDAD MARKA MINISTERIO MOVIMIENTO MUNICIPIO MUNICIPAL ALCALDIA NACION ORGANIZACION
    PRODUCTORES PUEBLO REGANTES RED SECTOR SERVICIO SINDICATO SINDICATOS SUBCENTRAL TRABAJADORES
    TRANSPORTISTAS TRANSPORTE UNION UNIVERSIDAD VECINOS VICEMINISTERIO AUTONOMO""".split()
)
PERSON_TITLES = frozenset({"SR", "SRA", "SRTA", "DON", "DONA", "LIC", "ING", "DR", "DRA", "PROF"})
STOPWORDS = frozenset({"DE", "DEL", "LA", "LAS", "LOS", "EL", "Y", "E", "EN", "PARA", "POR", "A"})
