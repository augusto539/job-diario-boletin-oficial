"""
Tests de las reglas de `completar_cuit.py`: qué CUIT del Registro Nacional se
acepta para una sociedad cargada sin él, y qué queda para revisar. Sin base.

    python -m unittest discover tests -v
"""
import sys
import unittest
from collections import defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import completar_cuit as cc  # noqa: E402

# CUIT inventados con dígito verificador correcto.
CUIT_A, CUIT_B = "30711111115", "30722222220"


def con_dv(base: str) -> str:
    """El CUIT válido que empieza con esos 10 dígitos."""
    return next(base + str(d) for d in range(10) if cc.cuit_valido(base + str(d)))


def sociedad(norm, constitucion=date(2026, 7, 1), publicada=date(2026, 7, 20), id=1):
    return cc.Sociedad(id, norm.title(), norm, constitucion, publicada)


def indices(*registros):
    por_nombre, por_base = defaultdict(list), defaultdict(list)
    for r in registros:
        por_nombre[r.nombre].append(r)
        base, forma = cc.separar_forma(r.nombre)
        if forma:
            por_base[(base, forma)].append(r)
    return por_nombre, por_base


def decidir(s, *registros):
    r = cc.decidir(s, *indices(*registros))
    return r.estado, r.detalle, r.registro and r.registro.cuit


class SepararFormaTest(unittest.TestCase):
    def test_reconoce_las_variantes(self):
        for nombre, esperado in {
            "LOS ALAMOS SAS": ("LOS ALAMOS", "SAS"),
            "LOS ALAMOS SOCIEDAD POR ACCIONES SIMPLIFICADA": ("LOS ALAMOS", "SAS"),
            "LOS ALAMOS SOCIEDAD POR ACCION SIMPLIFICADA": ("LOS ALAMOS", "SAS"),
            "LOS ALAMOS SOCIEDAD ANONIMA": ("LOS ALAMOS", "SA"),
            "LOS ALAMOS SOCIEDAD DE RESPONSABILIDAD LIMITADA": ("LOS ALAMOS", "SRL"),
            "LOS ALAMOS": ("LOS ALAMOS", None),
            "CASA SA": ("CASA", "SA"),
            "SAS": ("SAS", None),  # sin nombre no hay nada que separar
            "OASA": ("OASA", None),  # solo palabras completas
        }.items():
            self.assertEqual(cc.separar_forma(nombre), esperado, nombre)


class DecidirTest(unittest.TestCase):
    def test_nombre_exacto_con_la_misma_fecha(self):
        r = cc.Registro(CUIT_A, "ALFA SAS", date(2026, 7, 1))
        self.assertEqual(decidir(sociedad("ALFA SAS"), r), ("aceptado", "nombre exacto", CUIT_A))

    def test_constitucion_mal_cargada_pero_el_registro_cierra_con_la_publicacion(self):
        # La base tiene la fecha de nacimiento de un socio.
        s = sociedad("ALFA SAS", constitucion=date(1981, 7, 8))
        self.assertEqual(decidir(s, cc.Registro(CUIT_A, "ALFA SAS", date(2026, 6, 28)))[0], "aceptado")

    def test_homonima_vieja_queda_para_revisar(self):
        r = cc.Registro(CUIT_A, "ALFA SAS", date(2019, 3, 1))
        self.assertEqual(decidir(sociedad("ALFA SAS"), r)[0], "revisar")

    def test_registro_sin_fecha_queda_para_revisar(self):
        self.assertEqual(decidir(sociedad("ALFA SAS"), cc.Registro(CUIT_A, "ALFA SAS", None))[0], "revisar")

    def test_dos_cuit_con_el_mismo_nombre_queda_para_revisar(self):
        rs = [cc.Registro(c, "ALFA SAS", date(2026, 7, 1)) for c in (CUIT_A, CUIT_B)]
        self.assertEqual(decidir(sociedad("ALFA SAS"), *rs)[0], "revisar")

    def test_otra_forma_de_escribir_el_mismo_tipo(self):
        r = cc.Registro(CUIT_A, "ALFA SAS", date(2026, 7, 3))
        s = sociedad("ALFA SOCIEDAD POR ACCIONES SIMPLIFICADA")
        self.assertEqual(decidir(s, r), ("aceptado", "nombre sin forma", CUIT_A))

    def test_mismo_nombre_pero_otro_tipo_no_es_la_misma(self):
        r = cc.Registro(CUIT_A, "ALFA SRL", date(2026, 7, 1))
        self.assertEqual(decidir(sociedad("ALFA SAS"), r)[0], "no está")

    def test_sin_forma_exige_fecha_mas_cercana(self):
        r = cc.Registro(CUIT_A, "ALFA SAS", date(2026, 5, 1))
        self.assertEqual(decidir(sociedad("ALFA SOCIEDAD POR ACCIONES SIMPLIFICADA"), r)[0], "no está")

    def test_no_esta_en_el_registro(self):
        self.assertEqual(decidir(sociedad("ALFA SAS"))[0], "no está")


class DescartarChoquesTest(unittest.TestCase):
    def aceptado(self, id, cuit):
        return cc.Resultado(sociedad("ALFA SAS", id=id), "aceptado", "nombre exacto",
                            cc.Registro(cuit, "ALFA SAS", date(2026, 7, 1)))

    def test_cuit_ya_usado_repetido_o_invalido(self):
        usado, repetido, libre = con_dv("3071000001"), con_dv("3071000002"), con_dv("3071000003")
        invalido = libre[:-1] + str((int(libre[-1]) + 1) % 10)
        rs = [self.aceptado(1, usado), self.aceptado(2, repetido), self.aceptado(3, repetido),
              self.aceptado(4, libre), self.aceptado(5, invalido)]
        cc.descartar_choques(rs, {usado: 99})
        self.assertEqual([r.estado for r in rs], ["revisar", "revisar", "revisar", "aceptado", "revisar"])
        self.assertIn("99", rs[0].detalle)


if __name__ == "__main__":
    unittest.main()
