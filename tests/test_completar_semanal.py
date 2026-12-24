"""
Tests del paso que completa los CUIT al final del job semanal: qué escribe, qué
pasa si algo falla y qué dice el mail. Sin base: la conexión es de mentira.

    python -m unittest discover tests -v
"""
import contextlib
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import completar_cuit as cc  # noqa: E402
from arca_semanal import completar, config, resumen  # noqa: E402


def resultado(estado, id=1):
    s = cc.Sociedad(id, "Prueba SAS", "PRUEBA SAS", date(2026, 7, 1), date(2026, 7, 20))
    r = cc.Registro("30711111115", "PRUEBA SAS", date(2026, 7, 1)) if estado == "aceptado" else None
    return cc.Resultado(s, estado, "", r)


class CompletarTest(unittest.TestCase):
    def setUp(self):
        self.pila = contextlib.ExitStack()
        self.addCleanup(self.pila.close)
        self.dir = Path(self.pila.enter_context(tempfile.TemporaryDirectory()))
        self.conn = mock.MagicMock(closed=0)
        self.cur = self.conn.cursor.return_value.__enter__.return_value
        # El cursor de verdad no se traga las excepciones al salir del with.
        self.conn.cursor.return_value.__exit__.return_value = False
        self.cur.fetchone.return_value = (True,)
        self.poner(completar.base, "conectar", return_value=self.conn)
        self.poner(config, "CUIT_DIR", self.dir)
        self.poner(config, "COMPLETAR_CUIT", True)
        self.poner(config, "CUIT_TOPE", 5)
        self.poner(cc, "preparar_cambios",
                   side_effect=lambda cur, a: [{"actividades": [("1", "1", "AC")]} for _ in a])
        self.aplicar = self.poner(cc, "aplicar", side_effect=lambda cur, c: len(c))

    def poner(self, objeto, nombre, *args, **kw):
        return self.pila.enter_context(mock.patch.object(objeto, nombre, *args, **kw))

    def correr(self, *resultados):
        self.poner(cc, "analizar", return_value=list(resultados))
        return completar.completar()

    def test_completa_y_deja_la_lista(self):
        inf = self.correr(resultado("aceptado"), resultado("revisar", 2), resultado("no está", 3))
        self.assertEqual((inf["estado"], inf["completadas"], inf["con_actividad"], inf["revisar"], inf["no_estan"]),
                         ("ok", 1, 1, 1, 1))
        self.conn.commit.assert_called_once()
        self.assertEqual([p.name for p in self.dir.iterdir()], [inf["informe"]])

    def test_sin_novedades_no_escribe(self):
        inf = self.correr(resultado("no está"))
        self.assertEqual((inf["estado"], inf["completadas"]), ("ok", 0))
        self.aplicar.assert_not_called()
        self.conn.commit.assert_not_called()
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_mas_que_el_tope_no_aplica(self):
        inf = self.correr(*(resultado("aceptado", i) for i in range(6)))
        self.assertEqual(inf["estado"], "abortada")
        self.aplicar.assert_not_called()
        self.conn.commit.assert_not_called()

    def test_un_error_deshace_y_no_deja_lista(self):
        self.aplicar.side_effect = RuntimeError("cambió desde el análisis")
        inf = self.correr(resultado("aceptado"))
        self.assertEqual(inf["estado"], "error")
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called()
        self.conn.close.assert_called_once()
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_no_corre_junto_con_el_job_diario(self):
        self.cur.fetchone.return_value = (False,)
        inf = self.correr(resultado("aceptado"))
        self.assertEqual(inf["estado"], "error")
        self.aplicar.assert_not_called()

    def test_apagado_no_se_conecta(self):
        self.poner(config, "COMPLETAR_CUIT", False)
        self.assertEqual(completar.completar(), {"estado": "apagado"})
        completar.base.conectar.assert_not_called()


class ResumenTest(unittest.TestCase):
    PADRON = [{"fuente": "afip", "estado": "sin_cambios", "tipo": "semanal"}]

    def test_cuenta_lo_completado(self):
        asunto, cuerpo = resumen.armar(self.PADRON, None, {
            "estado": "ok", "completadas": 12, "con_actividad": 9, "revisar": 3, "no_estan": 40, "informe": "x.csv"})
        self.assertIn("CUIT completados", asunto)
        self.assertIn("Completadas: 12 (9 con actividad)", cuerpo)

    def test_un_problema_pide_revisar(self):
        asunto, cuerpo = resumen.armar(self.PADRON, None, {"estado": "abortada", "motivo": "tope"})
        self.assertIn("REVISAR", asunto)
        self.assertIn("Motivo: tope", cuerpo)

    def test_apagado_no_aparece(self):
        asunto, cuerpo = resumen.armar(self.PADRON)
        self.assertIn("sin cambios", asunto)
        self.assertNotIn("CUIT de sociedades", cuerpo)


if __name__ == "__main__":
    unittest.main()
