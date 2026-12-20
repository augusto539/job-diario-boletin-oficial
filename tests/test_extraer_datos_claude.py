"""
Tests del manejo de errores de `extraer_datos_claude` (extraer_sociedades.py):
una llamada que falla por infraestructura NO puede devolverse como "sin
sociedades" (perdía los 2 edictos del grupo y dejaba el boletín marcado como
procesado). Sin red ni API: el cliente es falso y `time.sleep` no espera.

    python -m unittest discover tests -v
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dependencias_externas"))

import extraer_sociedades as ex  # noqa: E402

_REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def _resp(status: int) -> httpx.Response:
    return httpx.Response(status, request=_REQ)


def error_status(clase, status: int, body=None):
    return clase("error", response=_resp(status), body=body)


JSON_OK = '{"nombre": "Alfa S.A.S.", "tipo": "S.A.S.", "tipo_acto": "Constitución"}'


def respuesta(texto: str):
    return SimpleNamespace(
        content=[SimpleNamespace(text=texto)], stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5,
                              cache_creation_input_tokens=0, cache_read_input_tokens=0),
    )


class ClienteFalso:
    """messages.create devuelve/lanza, en orden, lo que se le pasa."""
    def __init__(self, *secuencia):
        self.secuencia = list(secuencia)
        self.llamadas = 0
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.llamadas += 1
        item = self.secuencia.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def correr(*secuencia):
    cliente = ClienteFalso(*secuencia)
    with mock.patch.object(ex, "get_client", return_value=cliente), mock.patch.object(ex.time, "sleep"):
        try:
            resultado = ex.extraer_datos_claude(["bloque uno " * 10, "bloque dos " * 10], "01/12/2026", "32729")
            return cliente, resultado, None
        except Exception as e:  # noqa: BLE001
            return cliente, None, e


class ErroresDeLaApiTest(unittest.TestCase):

    def test_respuesta_correcta(self):
        cliente, resultado, error = correr(respuesta(JSON_OK))
        self.assertIsNone(error)
        self.assertEqual(resultado[0]["Nombre de la sociedad"], "Alfa S.A.S.")

    def test_rate_limit_agotado_propaga(self):
        err = error_status(anthropic.RateLimitError, 429)
        cliente, _, error = correr(err, err, err)
        self.assertIsInstance(error, ex.ErrorLlamadaClaude)
        self.assertEqual(cliente.llamadas, ex.MAX_REINTENTOS)

    def test_rate_limit_pasajero_se_recupera(self):
        err = error_status(anthropic.RateLimitError, 429)
        cliente, resultado, error = correr(err, respuesta(JSON_OK))
        self.assertIsNone(error)
        self.assertEqual(cliente.llamadas, 2)

    def test_error_5xx_se_reintenta_y_si_persiste_propaga(self):
        err = error_status(anthropic.InternalServerError, 529)
        cliente, _, error = correr(err, err, err)
        self.assertIsInstance(error, ex.ErrorLlamadaClaude)
        self.assertEqual(cliente.llamadas, ex.MAX_REINTENTOS)

    def test_error_5xx_pasajero_se_recupera(self):
        err = error_status(anthropic.InternalServerError, 500)
        cliente, resultado, error = correr(err, err, respuesta(JSON_OK))
        self.assertIsNone(error)
        self.assertEqual(cliente.llamadas, 3)

    def test_conexion_agotada_propaga(self):
        err = anthropic.APIConnectionError(request=_REQ)
        _, _, error = correr(err, err, err)
        self.assertIsInstance(error, ex.ErrorLlamadaClaude)

    def test_clave_invalida_propaga_sin_reintentar(self):
        cliente, _, error = correr(error_status(anthropic.AuthenticationError, 401))
        self.assertIsInstance(error, ex.ErrorLlamadaClaude)
        self.assertEqual(cliente.llamadas, 1)

    def test_error_inesperado_propaga(self):
        _, _, error = correr(ValueError("algo raro"))
        self.assertIsInstance(error, ex.ErrorLlamadaClaude)

    def test_sin_creditos_sigue_propagando_el_error_original(self):
        # Lo atiende el bucle principal (corta toda la corrida): no debe quedar envuelto.
        err = error_status(anthropic.PermissionDeniedError, 403)
        _, _, error = correr(err)
        self.assertIsInstance(error, anthropic.PermissionDeniedError)

        cuerpo = {"error": {"message": "Your credit balance is too low"}}
        err = error_status(anthropic.BadRequestError, 400, body=cuerpo)
        _, _, error = correr(err)
        self.assertIsInstance(error, anthropic.BadRequestError)

    def test_400_que_no_es_de_creditos_no_traba_el_boletin(self):
        # Determinista: reintentar o propagar dejaría el boletín pendiente para siempre.
        cliente, resultado, error = correr(error_status(anthropic.BadRequestError, 400, body={"error": {"message": "otra cosa"}}))
        self.assertIsNone(error)
        self.assertEqual(resultado[0]["Nombre de la sociedad"], "")
        self.assertEqual(cliente.llamadas, 1)

    def test_respuesta_sin_json_se_reintenta_y_si_persiste_devuelve_vacia(self):
        cliente, resultado, error = correr(respuesta("no puedo"), respuesta("no puedo"), respuesta("no puedo"))
        self.assertIsNone(error)
        self.assertEqual(resultado[0]["Nombre de la sociedad"], "")
        self.assertEqual(cliente.llamadas, ex.MAX_REINTENTOS)

    def test_respuesta_sin_json_pasajera_se_recupera(self):
        cliente, resultado, error = correr(respuesta("no puedo"), respuesta(JSON_OK))
        self.assertIsNone(error)
        self.assertEqual(resultado[0]["Nombre de la sociedad"], "Alfa S.A.S.")


if __name__ == "__main__":
    unittest.main()
