from datetime import date
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Secrets never appear in repr(), so tracebacks and logs that print the settings cannot leak them.
Secreto = Field(default=None, repr=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    database_url: str = Field(default="postgresql+asyncpg://sigc:sigc@db:5432/sigc", repr=False)
    redis_url: str = "redis://redis:6379/0"

    session_ttl_minutes: int = 480
    session_ttl_pantalla_minutes: int = 43200  # TVs stay logged in for 30 days
    session_cookie: str = "sigc_session"
    cookie_secure: bool = True
    max_login_attempts: int = 5
    lockout_minutes: int = 15

    log_level: str = "INFO"
    # Development only: file holding the simulated date (YYYY-MM-DD). Refused when produccion.
    sigc_reloj_archivo: str | None = None
    sigc_entorno: str = "desarrollo"
    log_file: str = "/var/log/sigc/sigc.log"

    catalogs_dir: str = "/data/catalogs"
    # crisis-room screens poll the shared state this often
    sala_sondeo_ms: int = Field(1000, ge=250)
    capas_dir: str = "/data/capas"  # map reference layers (make capas)

    # ABC transitabilidad (read-only HTTP service); token is read-only.
    abc_activo: bool = False
    # Days without news after which the system asks "is the blockade still on?" (never lifts it).
    bloqueo_sin_novedad_dias: int = Field(3, ge=1)
    abc_api_url: str = ""
    abc_api_token: str = ""

    # Recommender (Hoy, autoridad): off until its evals are measured (spec §4.4)
    recomendador_activo: bool = False
    # Consultor (Hoy): read-only Q&A, off until its evals are measured (make eval-consultor)
    consultor_activo: bool = False
    # Questions each user may ask the consultor per La Paz day (B4-29); up to 2 model calls each
    consultor_preguntas_por_dia: int = Field(30, ge=0)

    # Media monitor (Sprint 10): news sites read every 15 min (Beat), politely.
    medios_activo: bool = True  # false = the Beat tasks return without reading
    medios_leer_minuto: str = "*/15"  # crontab minute field of medios.leer
    medios_detectar_minuto: str = "2,17,32,47"  # two minutes after each read
    medios_pausa_ms: int = 750
    medios_max_por_corrida: int = 30
    # Notes that reach the model per detector run; the rest wait as `nueva`. Notes, not calls:
    # with MEDIOS_TRIAJE=sombra each note makes two calls (Sonnet and Haiku).
    medios_max_ia_por_corrida: int = 40
    # A note that waited longer than this for the detector (run cap, budget out, provider down)
    # is no longer news: it becomes `vencida` unread. «Reprocesar» sends it anyway.
    medios_vida_cola_horas: int = Field(72, ge=1)
    medios_ventana_horas: int = 6
    medios_min_cuerpo: int = 120  # shorter text is a stub, not an article
    # Haiku before Sonnet: sombra = stored only (measuring), activo = its "no" skips Sonnet
    medios_triaje: Literal["apagado", "sombra", "activo"] = "apagado"
    medios_modelo_triaje: str = "anthropic/claude-haiku-5-5"

    # Normalizer agent (SPEC §4)
    normalizer_geo_threshold: int = 90  # rapidfuzz score to accept a municipality match
    normalizer_org_fuzzy_threshold: int = 92
    normalizer_org_embedding_threshold: float = 0.90
    # Changing the model makes stored vectors incomparable: re-embed everything if you do.
    embedding_model: str = "text-embedding-3-large"
    embedding_dimensions: int = 1024  # matches the vector(1024) columns
    embeddings_enabled: bool = True
    openai_api_key: str | None = Secreto

    # LLM for the agents that read text. Chosen over gpt-5.4-mini in the 2026-10-29 eval run
    # (evals/comparar.py); embeddings stay on OpenAI.
    llm_model: str = "anthropic/claude-sonnet-5-5"
    llm_timeout_seconds: int = 60
    llm_concurrency: int = 8
    # Detector: a CÓDICE reference needs one of these (accent/case-insensitive) to reach the LLM.
    detector_lote: int = 150  # unevaluated documents per run; the rest wait for the next one
    detector_palabras: str = (
        "pliego,petitorio,acta,acuerdo,convenio,demanda,bloqueo,movilizaci,conflicto,"
        "paro,marcha,toma,huelga,reclamo,protesta"
    )
    # Past corrections go to the agents as examples; off until a baseline run exists.
    ejemplos_activos: bool = False
    # Monthly AI budget (USD): alerts at 80 % and 100 %; the investigator stops at 100 %.
    ia_presupuesto_mensual_usd: float = 100.0
    ia_precio_busqueda: float = 0.01  # USD per web search
    pasada_tope_usd: float = 40.0  # hard cap of scripts/pasada_historica.py, across re-runs
    # Deadlines agent: days before a due date that raise a `por_vencer` alert (SPEC §4).
    alertas_dias_aviso: int = 5
    # SIMAT `principal.institucion` of the cases this ministry owns (SPEC §5: 131 of 192).
    simat_institucion_propia: str = "Ministerio de Desarrollo Productivo, Rural y Agua"

    # SIMAT MySQL, read-only (project rule)
    simat_db_host: str | None = None
    simat_db_port: int = 3306
    simat_db_name: str = "prevmujerch"
    simat_db_user: str | None = None
    simat_db_password: str | None = Secreto

    # Local SIMAT copy the sprint-9 sender writes to (service `simat`, never the real one)
    simat_escritura_host: str | None = None
    simat_escritura_port: int = 3306
    simat_escritura_name: str = "prevmujerch"
    simat_escritura_user: str | None = None
    simat_escritura_password: str | None = Secreto
    simat_envio_activo: bool = False
    simat_usuario_id: int = 0  # SIMAT user the SIGC writes as (idusuario)
    simat_institucion_texto: str = "Ministerio de Desarrollo Productivo, Rural y Agua"

    # PRISMA PostgreSQL, read-only session (project rule); see integrations/prisma.
    prisma_db_host: str | None = None
    prisma_db_port: int = 5432
    prisma_db_name: str | None = None
    prisma_db_user: str | None = None
    prisma_db_password: str | None = Secreto

    # HR database mdpyep-core, read-only session; only the unit tree and cargo names are read.
    core_db_host: str | None = None
    core_db_port: int = 5432
    core_db_name: str | None = None
    core_db_user: str | None = None
    core_db_password: str | None = Secreto
    # A read below this share of the loaded projects marks nobody absent (empty-read guard).
    prisma_carga_minima: float = 0.9
    # Case investment panorama: zone radius, stuck-disbursement gap, demand affinity threshold.
    prisma_radio_km: float = 25
    prisma_desembolso_puntos: int = 20
    prisma_afinidad_umbral: float = 0.55

    # CÓDICE MariaDB, read-only through the guard in integrations/codice (project rule).
    # CODICE_ENTIDADES maps each database to its `entidades.id` (1 = ministry, 9 = EMAPA).
    codice_db_host: str | None = None
    codice_db_port: int = 3306
    codice_db_user: str | None = None
    codice_db_password: str | None = Secreto
    codice_db_names: str = "codice2,codice_emapa"
    codice_entidades: str = "codice2:1,codice_emapa:9"
    # Offices CÓDICE still lists but D.S. 5675 (13/08/2026) dropped; their descendants go too.
    # First load of external documents starts here; later runs continue from the watermark.
    codice_desde: date = date(2026, 1, 1)
    codice_unidades_excluidas: str = ""
    # Comma-separated CÓDICE office ids of the mesa de entrada: never the "area that attended".
    codice_oficinas_ingreso: str = ""
    # CÓDICE v2 (PostgreSQL), same guard. Active only when the host is set.
    codice_v2_db_host: str | None = None
    codice_v2_db_port: int = 5432
    codice_v2_db_name: str = "codice_v2"
    codice_v2_db_user: str | None = None
    codice_v2_db_password: str | None = Secreto
    codice_v2_desde: date = date(2026, 11, 9)  # go-live: first day read from v2
    codice_v2_sigla: str = "MDPMAyA"  # institucion.sigla in v2, as spelled in every codigo_hr
    # MinIO holding the v2 attachments (read-only; the CA bundle verifies its TLS certificate).
    minio_endpoint: str = "minio.example.internal:9000"
    minio_access_key: str | None = None
    minio_secret_key: str | None = Secreto
    minio_bucket: str = "codice-v2"
    minio_ca_bundle: str = "/run/secrets/ca.pem"
    minio_timeout: int = 60

    # Suggested internal deadline, in business days. `feriados`: comma-separated ISO dates.
    plazo_interno_antes: int = 3
    plazo_riesgo_alto: int = 3
    plazo_riesgo_medio: int = 7
    plazo_riesgo_bajo: int = 15
    feriados: str = ""

    # Calculated risk weights (they add up to 1; plan 4c-4 ruling 9).
    riesgo_peso_fase: float = 0.4
    riesgo_peso_tendencia: float = 0.15
    riesgo_peso_reactivaciones: float = 0.2
    riesgo_peso_incumplidos: float = 0.15
    riesgo_peso_vencidos: float = 0.1

    # CÓDICE scans (SFTP, read-only user). The server takes ~60 s to accept a connection.
    # Public, non-secret connection data (the private key is the only secret); OpenBao may
    # override any of these.
    escaneos_ssh_host: str | None = None
    escaneos_ssh_user: str = ""
    escaneos_ssh_key: str = "/run/secrets/escaneos_key"
    # Pinned SSH host key (set via environment).
    escaneos_ssh_hostkey: str = ""
    escaneos_base: str = ""
    escaneos_timeout: int = 120

    # Uploaded / downloaded documents (content-addressed files) and OCR limits.
    documentos_dir: str = "/var/lib/sigc/documentos"
    documento_max_bytes: int = 25 * 1024 * 1024
    ocr_max_paginas: int = 20

    admin_email: str | None = None
    admin_password: str | None = Secreto
    admin_nombre: str = "Administrador SIGC"
    admin_institucion: str = "Ministerio de Producción Sostenible, Medio Ambiente y Agua"

    # Alert e-mail (sprint 4). Without SMTP_HOST nothing is sent; in development it is Mailpit.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = Secreto
    smtp_starttls: bool = True
    smtp_from: str = "SIGC <no-responder@sigc.local>"
    sigc_url: str = "http://localhost:8080"  # links in the e-mails
    # La Paz hour of the daily report to the authority; with the retry limit below it becomes
    # a crontab range, so both are hours of the day and the limit comes after the report
    reporte_urgente_hora: int = Field(7, ge=0, le=23)
    # html = three parts (summary, cases, blockades) with the plain text inside; texto = that
    # plain text alone; actual = the old one-paragraph-per-case report; parte = the situation
    # report (thresholds below)
    reporte_urgente_formato: Literal["actual", "texto", "html", "parte", "tablero"] = "html"
    reporte_parte_max_casos: int = Field(5, ge=1)
    reporte_parte_sostenido_dias: int = Field(7, ge=1)
    reporte_parte_vence_horas: int = Field(48, ge=1)
    reporte_parte_viene_horas: int = Field(72, ge=1)
    reporte_parte_detenido_dias: int = Field(5, ge=1)
    # Attach a PDF to the html report: page 1 the one-page dashboard, then the three parts
    reporte_urgente_pdf: bool = True
    # The report waits for the day's recommender run, at most this many minutes after its hour
    reporte_espera_recomendador_min: int = Field(20, ge=0)
    # La Paz hour from which a missing report / group copy is no longer retried (B4-09)
    reporte_reintento_hasta_hora: int = Field(12, ge=0, le=23)

    @model_validator(mode="after")
    def _ventana_de_reintento(self):
        if self.reporte_reintento_hasta_hora <= self.reporte_urgente_hora:
            raise ValueError(
                "REPORTE_REINTENTO_HASTA_HORA debe ser posterior a REPORTE_URGENTE_HORA "
                f"({self.reporte_reintento_hasta_hora} <= {self.reporte_urgente_hora}): "
                "sin esa ventana el reporte que falla no se reintenta"
            )
        return self

    # Escalation avisos by WhatsApp (Evolution API, send only). Test instance until the
    # ministry number is decided.
    evolution_api_url: str | None = None
    evolution_instance_name: str | None = None
    evolution_api_key: str | None = Secreto
    # Obsolete: groups live in table grupo_whatsapp. Read only by migration 0086 (copies it
    # to the 'autoridades' row); remove with that migration's squash.
    whatsapp_grupo_reportes: str | None = None
    # Failed deliveries wait 15 min, 30 min, 1 h… (6 h at most) between attempts: 8 attempts
    # cover about 20 hours before the aviso turns `error` and the admin is alerted.
    avisos_max_intentos: int = 8
    # Go-live date of the escalation ladder: unset, nothing new opens; deadlines before it never do.
    escalamiento_desde: date | None = None
    # Working days a rung waits for an action before the next one is notified (Álvaro 2026-10-29).
    escalamiento_dias_habiles: int = 7
    # Hour (La Paz) from which the daily reminder of points at the top goes out, business days only.
    escalamiento_recordatorio_hora: int = Field(9, ge=0, le=23)
    # The ladder opens, climbs and notifies only on business days (no weekends, no holidays of
    # the `feriado` catalog) between these hours of La Paz; what falls outside waits for the
    # next opening. Avisos about a pressure event (a blockade) go out at once. False = any
    # day, any hour (tests and simulations with the dev clock).
    escalamiento_solo_habil: bool = True
    escalamiento_hora_inicio: int = Field(8, ge=0, le=23)
    escalamiento_hora_fin: int = Field(18, ge=1, le=24)
    # Business days a system-approved case waits before the SIMAT, unless an analyst confirms it.
    simat_espera_automatica_dias: int = 1
    # Cut-off of the SIMAT sending (B5-20): cases created in the SIGC before this day never
    # travel (demo and test data). Without it nothing is queued or sent, even switched on.
    simat_envio_desde: date | None = None

    @field_validator("simat_envio_desde", mode="before")
    @classmethod
    def _corte_vacio(cls, v):
        return v or None  # `SIMAT_ENVIO_DESDE=` left blank in the env file: no cut-off

    # Pre-electoral windows (YYYY-MM-DD:YYYY-MM-DD, comma-separated) that add the risk modifier.
    riesgo_preelectoral: str = ""
    riesgo_parecidos_umbral: float = 0.6
    riesgo_ventana_dias: int = 42  # an open case this long after a risk proposal counts as calm
    riesgo_diario_max: int = 200  # daily sweep cap: cases sent to the risk agent per day
    riesgo_activo: bool = True  # false = the risk tasks return without calling the model (B3-20)
    # false = the reading of PRISMA projects neither reads nor enqueues; what is stored is still
    # served (B5-13)
    lectura_proyectos_activo: bool = True
    # Readings the hourly sweep enqueues per run, one a minute; the rest wait for the next run.
    lectura_proyectos_max_por_corrida: int = Field(20, ge=1)


settings = Settings()
