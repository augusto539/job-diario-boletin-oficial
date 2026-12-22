"""
Tests de `resolver_sociedad`: la misma sociedad escrita de dos maneras no se crea
de nuevo, y dos sociedades distintas con nombre parecido no se unen. Sin base de
datos: un cursor falso responde las tres consultas sobre una lista de sociedades.
Los casos son pares reales medidos en producción el 22/12/2026.

    python -m unittest discover tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from transformaciones import resolver_sociedad  # noqa: E402
from normalizacion import normalizar_nombre, separar_forma_societaria  # noqa: E402

SAS = "Sociedad por Acciones Simplificada"
SA = "Sociedad Anonima"
SRL = "Sociedad de Responsabilidad Limitada"


class CursorFalso:
    def __init__(self, *sociedades):
        """Cada sociedad: (id, nombre, cuit, tipo)."""
        self.sociedades = [(i, normalizar_nombre(n), c, t) for i, n, c, t in sociedades]
        self._filas = []

    def execute(self, sql, params=None):
        valor = params[0]
        if "WHERE cuit = %s" in sql:
            self._filas = [(i,) for i, _, c, _ in self.sociedades if c == valor]
        elif "WHERE nombre_normalizado = %s" in sql:
            self._filas = [(i,) for i, n, _, _ in self.sociedades if n == valor]
        else:
            prefijo = valor.rstrip("%")
            self._filas = [s for s in self.sociedades
                           if s[1].replace(" Y ", " ").replace(" ", "").startswith(prefijo)]

    def fetchone(self):
        return self._filas[0] if self._filas else None

    def fetchall(self):
        return self._filas


def resolver(cur, nombre, cuit=None, tipo=None):
    return resolver_sociedad(cur, cuit, normalizar_nombre(nombre), {}, tipo=tipo)


class SepararFormaTest(unittest.TestCase):

    def test_corta_y_larga_dan_la_misma_forma(self):
        casos = {
            "SAS": ["X S.A.S.", "X Sociedad por Acciones Simplificada", "X SAS U",
                    "X Sociedad Anónima Simplificada S.A.S.", "X Sociedad por Acciones Simplificada (S.A.S.)",
                    "X Sociedad de Acciones Simplificada"],
            "SA": ["X S.A.", "X Sociedad Anónima", "X S.A.U.", "X Sociedad Anónima Unipersonal"],
            "SRL": ["X S.R.L.", "X Sociedad de Responsabilidad Limitada"],
        }
        for forma, nombres in casos.items():
            for nombre in nombres:
                with self.subTest(nombre=nombre):
                    self.assertEqual(separar_forma_societaria(nombre), ("X", forma))

    def test_ignora_puntuacion_espacios_y_la_y(self):
        self.assertEqual(separar_forma_societaria("Al&In S.A.S.")[0], separar_forma_societaria("Alin S.R.L.")[0])
        self.assertEqual(separar_forma_societaria("Terra Mater SAS"), separar_forma_societaria("Terramater SAS"))
        self.assertEqual(separar_forma_societaria("Pérez y Gómez S.A.")[0], "PEREZGOMEZ")

    def test_no_vacia_un_nombre_que_es_solo_la_forma_o_termina_parecido(self):
        self.assertEqual(separar_forma_societaria("Sociedad Anonima"), ("SOCIEDADANONIMA", None))
        self.assertEqual(separar_forma_societaria("Casa Rosa"), ("CASAROSA", None))


class ResolverSociedadTest(unittest.TestCase):

    def test_reconoce_la_forma_escrita_distinto(self):
        cur = CursorFalso((6761, "Envases Y Transportes Don Barcelona S.A.", "30717260399", SA),
                          (19769, "Huaraco Sociedad Anonima", None, SA),
                          (2318, "New Village Investments Sociedad Por Acciones Simplificada", None, SAS),
                          (7870, "Perla M.A.C. S.A.", "33717510149", SA))
        self.assertEqual(resolver(cur, "Envases y Transportes Don Barcelona Sociedad Anónima"), 6761)
        self.assertEqual(resolver(cur, "Huaraco S.A."), 19769)
        self.assertEqual(resolver(cur, "New Village Investments S.A.S."), 2318)
        self.assertEqual(resolver(cur, "Perla Mac Sociedad Anónima"), 7870)

    def test_otra_forma_societaria_no_se_une(self):
        cur = CursorFalso((857, "Transbord Arg S.A.S.", None, SAS))
        self.assertIsNone(resolver(cur, "Transbord Arg Sociedad de Responsabilidad Limitada"))

    def test_cuit_distinto_no_se_une(self):
        cur = CursorFalso((1, "Antn Sociedad Anonima", "30717790053", SA))
        self.assertIsNone(resolver(cur, "Antn S.A.", cuit="33718219839"))

    def test_sin_cuit_en_uno_de_los_dos_lados_si_se_une(self):
        cur = CursorFalso((1, "Lymav S.A.", "30716719282", SA), (2, "Beta S.A.", None, SA))
        self.assertEqual(resolver(cur, "Lymav Sociedad Anonima"), 1)
        self.assertEqual(resolver(cur, "Beta Sociedad Anonima", cuit="30000000007"), 2)

    def test_con_dos_candidatas_no_elige(self):
        cur = CursorFalso((1, "Gama S.A.", None, SA), (2, "Ga Ma S.A.", None, SA))
        self.assertIsNone(resolver(cur, "Gama Sociedad Anonima"))

    def test_nombre_sin_forma_usa_el_tipo(self):
        cur = CursorFalso((1, "Mime Wine", None, SAS))
        self.assertEqual(resolver(cur, "Mime Wine S.A.S."), 1)
        cur = CursorFalso((2, "Modos Group S.A.S.", None, SAS))
        self.assertEqual(resolver(cur, "Modos Group", tipo="S.A.S."), 2)
        self.assertIsNone(resolver(cur, "Modos Group"))
        self.assertIsNone(resolver(cur, "Modos Group", tipo="S.A."))

    def test_union_transitoria_y_asociaciones_solo_por_nombre_exacto(self):
        cur = CursorFalso((1, "Obras Andinas S.A.", None, SA))
        self.assertIsNone(resolver(cur, "Obras Andinas Sociedad Anonima", tipo="Union Transitoria"))

    def test_no_confunde_un_nombre_con_otro_que_empieza_igual(self):
        cur = CursorFalso((1, "Alfa Sur S.A.", None, SA))
        self.assertIsNone(resolver(cur, "Alfa Sociedad Anonima"))


if __name__ == "__main__":
    unittest.main()
