"""
Tests de `descartar_fecha_imposible` (extraer_sociedades.py): cuando el edicto no
dice la fecha del contrato, el modelo la completaba con la de nacimiento de un
socio. Todos los datos son inventados. Sin red ni API.

    python -m unittest discover tests -v
"""
import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dependencias_externas"))

import extraer_sociedades as ex  # noqa: E402

BOLETIN = "10/06/2024"


def fila(**datos):
    base = {"nombre": "Alfa S.A.S.", "tipo": "S.A.S.", "tipo_acto": "Constitución"}
    return ex._dict_a_sociedad({**base, **datos}, BOLETIN)["Fecha del acto"]


class FechaImposibleTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_fecha_normal_se_conserva(self):
        self.assertEqual(fila(fecha_acto="3/6/2024", fechas_nacimiento_socios="01/02/1980"), "03/06/2024")

    def test_mismo_dia_del_boletin_se_conserva(self):
        self.assertEqual(fila(fecha_acto=BOLETIN), BOLETIN)

    def test_sin_fecha_queda_vacia(self):
        self.assertEqual(fila(), "")

    def test_nacimiento_de_un_socio(self):
        self.assertEqual(fila(fecha_acto="05/04/1985", fechas_nacimiento_socios="01/02/1980; 05/04/1985"), "")

    def test_nacimiento_en_otro_formato(self):
        # Menos de 18 años: solo lo puede descartar la comparación con el socio.
        self.assertEqual(fila(tipo="S.A.", fecha_acto="05/04/2008",
                              fechas_nacimiento_socios="; 5 de abril de 2008"), "")

    def test_nacimiento_en_un_acto_que_no_es_constitucion(self):
        self.assertEqual(fila(tipo_acto="Aumento de capital", fecha_acto="05/04/1985",
                              fechas_nacimiento_socios="05/04/1985"), "")

    def test_nacimiento_no_informado_como_tal(self):
        self.assertEqual(fila(tipo="S.R.L.", fecha_acto="05/04/1985"), "")

    def test_limite_de_18_anios(self):
        self.assertEqual(fila(tipo="S.A.", fecha_acto="10/06/2006"), "")
        self.assertEqual(fila(tipo="S.A.", fecha_acto="11/06/2006"), "11/06/2006")

    def test_29_de_febrero(self):
        self.assertEqual(fila(tipo="S.A.", fecha_acto="29/02/2004"), "")
        self.assertEqual(fila(tipo="S.A.", fecha_acto="29/02/2008"), "29/02/2008")

    def test_constitucion_posterior_al_boletin(self):
        self.assertEqual(fila(fecha_acto="11/06/2024"), "")

    def test_asamblea_futura_se_conserva(self):
        self.assertEqual(fila(tipo_acto="Convocatoria a asamblea", fecha_acto="30/06/2024"), "30/06/2024")

    def test_sas_anterior_a_la_ley(self):
        self.assertEqual(fila(fecha_acto="11/04/2017"), "")
        self.assertEqual(fila(fecha_acto="12/04/2017"), "12/04/2017")
        self.assertEqual(fila(tipo="S.R.L.", fecha_acto="11/04/2017"), "11/04/2017")

    def test_sucursal_de_sociedad_extranjera_antigua(self):
        self.assertEqual(fila(tipo="Sucursal Extranjera", tipo_acto="Inscripción de sucursal",
                              fecha_acto="05/12/1990"), "05/12/1990")

    def test_fecha_ilegible_no_rompe(self):
        self.assertEqual(fila(fecha_acto="sin datos"), "sin datos")
        self.assertEqual(fila(fecha_acto="31/02/2024"), "31/02/2024")

    def test_el_aviso_no_muestra_la_fecha(self):
        logging.disable(logging.NOTSET)
        with self.assertLogs(level="WARNING") as log:
            fila(fecha_acto="05/04/1985", fechas_nacimiento_socios="05/04/1985")
        self.assertNotIn("1985", " ".join(log.output))


if __name__ == "__main__":
    unittest.main()
