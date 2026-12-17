"""The test session never talks to the real mail server nor to the real Evolution API: the
autouse fixtures of conftest put a fake in place of `smtplib.SMTP` everywhere the app can reach
it and switch the WhatsApp endpoint off. A test that needs one sets its own fake."""

import inspect
import smtplib

from app.core.config import settings
from app.services import envio_avisos, invitaciones, notificaciones
from tests.conftest import SmtpFalso


def test_no_test_can_open_a_real_smtp_connection():
    assert smtplib.SMTP is SmtpFalso  # whoever builds it at call time (enlaces.invitar)
    # ...and whoever took the class as a default argument when the module was imported
    for fn in (
        notificaciones.enviar_pendientes,
        invitaciones.crear_invitacion,
        envio_avisos.enviar_avisos,
    ):
        assert inspect.signature(fn).parameters["smtp"].default is SmtpFalso, fn.__qualname__


def test_no_test_starts_with_a_whatsapp_endpoint():
    assert not settings.evolution_api_url and not settings.whatsapp_grupo_reportes
