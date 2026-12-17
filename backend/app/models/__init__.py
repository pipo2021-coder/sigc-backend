# Registered here so any code that touches the models is audited (project rule).
import app.core.audit  # noqa: E402, F401, I001
from app.models.alerta import Alerta
from app.models.gasto_ia import GastoIA
from app.models.analisis import (
    AnalisisParecidos,
    AnalisisProyectos,
    RecomendacionCaso,
    SemaforoMunicipio,
    CifraDiaria,
)
from app.models.aprendizaje import (
    AprobacionAutomatica,
    Configuracion,
    Etiqueta,
    MuestraRevision,
)
from app.models.auditoria import Auditoria
from app.models.base import Base
from app.models.borrador import BorradorRespuesta
from app.models.caso import Caso, CasoActor, CasoHdr
from app.models.abc import ReporteAbc
from app.models.medios import FuenteMedio, Noticia
from app.models.cargo import Cargo, NivelCargo
from app.models.catalogs import (
    EstadoCaso,
    EvaluacionRespuesta,
    Fase,
    MedidaPresion,
    Ministerio,
    FuenteSeguimiento,
    MotivoDevolucion,
    MotivoIncumplimiento,
    Municipio,
    Sector,
    Tendencia,
    TipoDocumento,
    TipoEvento,
    TipoOrganizacion,
)
from app.models.contacto import Contacto
from app.models.demanda import Acuerdo, Compromiso, Demanda, Respuesta
from app.models.documento import CasoDocumento, Documento
from app.models.entidad import Entidad
from app.models.escalamiento import Aviso, Escalamiento
from app.models.evento import Evento, Seguimiento, TipoDialogo
from app.models.feriado import Feriado
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.models.sala import Sala
from app.models.salud import ConsultaIntegracion
from app.models.servicio import Servicio
from app.models.historial import Palanca, RiesgoHistorial
from app.models.invitacion import Invitacion
from app.models.red_vial import TramoVial
from app.models.conocimiento import Conocimiento
from app.models.organizacion import Organizacion
from app.models.persona import Persona
from app.models.propuesta import Propuesta
from app.models.proyecto import Proyecto
from app.models.staging import (
    StagingCodiceDocumento,
    StagingPrismaProyecto,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
)
from app.models.sync import SimatDiferencia, SimatVinculo, SyncSimat, SyncSimatEnvio
from app.models.usuario import Usuario

__all__ = [
    "Feriado",
    "Persona",
    "SimatDiferencia",
    "SimatVinculo",
    "SyncSimatEnvio",
    "AprobacionAutomatica",
    "Configuracion",
    "Etiqueta",
    "MuestraRevision",
    "AnalisisParecidos",
    "AnalisisProyectos",
    "SemaforoMunicipio",
    "CifraDiaria",
    "RecomendacionCaso",
    "TipoDialogo",
    "Acuerdo",
    "Alerta",
    "GastoIA",
    "Auditoria",
    "Aviso",
    "Base",
    "BorradorRespuesta",
    "Cargo",
    "Caso",
    "CasoActor",
    "Compromiso",
    "ConsultaIntegracion",
    "Demanda",
    "CasoDocumento",
    "CasoHdr",
    "Documento",
    "Entidad",
    "Escalamiento",
    "EstadoCaso",
    "EvaluacionRespuesta",
    "Ministerio",
    "Contacto",
    "Evento",
    "GrupoWhatsapp",
    "Sala",
    "Servicio",
    "TramoVial",
    "Fase",
    "FuenteMedio",
    "ReporteAbc",
    "Noticia",
    "Invitacion",
    "MedidaPresion",
    "FuenteSeguimiento",
    "MotivoDevolucion",
    "MotivoIncumplimiento",
    "Municipio",
    "NivelCargo",
    "Conocimiento",
    "Organizacion",
    "Palanca",
    "Propuesta",
    "Proyecto",
    "Respuesta",
    "RiesgoHistorial",
    "Sector",
    "Seguimiento",
    "StagingCodiceDocumento",
    "StagingPrismaProyecto",
    "StagingSimatCaso",
    "StagingSimatPunto",
    "StagingSimatPuntoSeguimiento",
    "StagingSimatSeguimiento",
    "SyncSimat",
    "Tendencia",
    "TipoDocumento",
    "TipoEvento",
    "TipoOrganizacion",
    "Usuario",
]
