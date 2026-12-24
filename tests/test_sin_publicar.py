"""
Tests de las sociedades sin publicar (migración 074 de la app web): un socio
jurídico no se vincula a una sociedad que la web todavía no muestra, y una oculta
por habeas data nunca queda con el nombre escrito. Sin base de datos.

    python -m unittest discover tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cargar_incremental as ci  # noqa: E402
from transformaciones import resolver_socio_juridico  # noqa: E402
from normalizacion import normalizar_nombre  # noqa: E402

CUIT = "30712345671"


class CursorFalso:
    def __init__(self, publicada=True, oculta=False):
        self.publicada, self.oculta, self._fila = publicada, oculta, None

    def execute(self, sql, params=None):
        if "WHERE cuit = %s" in sql:
            self._fila = (7,) if params[0] == CUIT else None
        elif "WHERE nombre_normalizado = %s" in sql:
            self._fila = (7,) if params[0] == normalizar_nombre("Holding Andino S.A.") else None
        elif "NOT publicada AND NOT oculta" in sql:
            self._fila = (1,) if not self.publicada and not self.oculta else None
        else:
            self._fila = None

    def fetchone(self):
        return self._fila

    def fetchall(self):
        return []


class SocioJuridicoTest(unittest.TestCase):

    def test_publicada_se_vincula(self):
        self.assertEqual(resolver_socio_juridico(CursorFalso(), "Holding Andino S.A.", CUIT, {}), (7, None, None))

    def test_sin_publicar_guarda_nombre_y_cuit_del_edicto(self):
        cur = CursorFalso(publicada=False)
        self.assertEqual(resolver_socio_juridico(cur, "Holding Andino S.A.", CUIT, {}), (None, CUIT, "Holding Andino S.A."))
        self.assertEqual(resolver_socio_juridico(cur, "Holding Andino S.A.", None, {}), (None, None, "Holding Andino S.A."))

    def test_oculta_nunca_deja_el_nombre_escrito(self):
        for publicada in (True, False):
            cur = CursorFalso(publicada=publicada, oculta=True)
            self.assertEqual(resolver_socio_juridico(cur, "Holding Andino S.A.", CUIT, {}), (7, None, None))

    def test_publicada_mas_tarde_en_la_misma_corrida(self):
        cur, cache = CursorFalso(publicada=False), {}
        self.assertIsNone(resolver_socio_juridico(cur, "Holding Andino S.A.", CUIT, cache)[0])
        cur.publicada = True
        self.assertEqual(resolver_socio_juridico(cur, "Holding Andino S.A.", CUIT, cache)[0], 7)

    def test_desconocida_sigue_igual(self):
        self.assertEqual(resolver_socio_juridico(CursorFalso(), "Otra S.R.L.", None, {}), (None, None, "Otra S.R.L."))


class EsquemaTest(unittest.TestCase):

    def test_sin_la_migracion_074_corta_antes_de_extraer(self):
        with self.assertRaisesRegex(RuntimeError, "sociedades.publicada"):
            ci.verificar_esquema(CursorFalso())


if __name__ == "__main__":
    unittest.main()
