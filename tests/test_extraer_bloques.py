"""
Tests de la detección de la sección CONTRATOS SOCIALES del boletín
(dependencias_externas/extraer_sociedades.py: separar_bloques_seccion y
extraer_bloques_seccion).

Correr desde la raíz del repo (solo biblioteca estándar, sin pytest):

    python -m unittest discover tests -v

Los tests de texto sintético corren siempre. Los de PDFs reales son opcionales
(leer un boletín completo con pdfplumber tarda ~1 minuto): se activan apuntando
BOLETIN_PDFS_PRUEBA a una carpeta con los PDFs, que se bajan de
https://boe.mendoza.gov.ar/default/public/publico/verpdf/<id_pdf> y deben tener
el id en el nombre (p. ej. b32629.pdf):

    BOLETIN_PDFS_PRUEBA=/ruta/a/pdfs python -m unittest discover tests -v
"""
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dependencias_externas"))

import extraer_sociedades as ex  # noqa: E402


# Boletín sintético con la estructura real (índice, Sección General, Sección
# Particular) y los dos casos que rompían la detección. Datos inventados.
INDICE_CON_PUNTOS = """\
INDICE
Sección General .............................................. 3
DECRETOS ..................................................... 4
Sección Particular ........................................... 47
CONTRATOS SOCIALES ........................................... 48
CONVOCATORIAS ................................................ 61
IRRIGACION Y MINAS ........................................... 65
"""

# Formato del índice desde noviembre de 2026: número de página sin puntos.
INDICE_SIN_PUNTOS = """\
INDICE
Sección General 3
DECRETOS 10
Sección Particular 45
CONTRATOS SOCIALES 46
CONVOCATORIAS 65
IRRIGACION Y MINAS 71
"""

SECCION_GENERAL = """\
DECRETOS
MINISTERIO DE HACIENDA
Decreto N° 100
Tabla de tasas:
Concepto Monto
Tasa A (*) $ 1.000
(*) Nota al pie de la tabla, no es un edicto.
"""

EDICTO_CON_DISPOSICIONES = """\
EJEMPLO UNO S.A.S. Comunícase la constitución de una sociedad por acciones
simplificada. Socios: Persona Inventada Uno, DNI 11.111.111. Capital: $1.000.000.
ARTÍCULO 12: Las resoluciones se adoptan por mayoría.
DISPOSICIONES TRANSITORIAS: En este acto los socios acuerdan fijar la sede
social en calle Falsa 123, Ciudad de Mendoza.
"""

EDICTO_CON_RESOLUCIONES = """\
EJEMPLO DOS S.R.L. Comunícase la constitución de una sociedad de
responsabilidad limitada. Capital: $500.000.
RESOLUCIONES SOCIALES
Las resoluciones se toman por mayoría de capital.
"""

EDICTO_TRES = """\
EJEMPLO TRES S.A. Comunícase la constitución de una sociedad anónima.
Capital: $30.000.000. Plazo: 99 años.
"""

# El "(*)" de adentro viene de un modelo de estatuto y no abre otro edicto. En el
# PDF aparece en medio de la línea, al principio (si el renglón corta justo
# antes) o al final de ella (si corta justo después).
EDICTOS_CON_MARCA_INTERNA = {
    "en medio de la linea": "representantes legales en forma indistinta (*). Administrador titular: Persona Dos.\n",
    "al principio de la linea": "representantes legales en forma indistinta\n(*). Administrador titular: Persona Dos.\n",
    "sola en la linea": "representantes legales en forma indistinta\n(*)\n. Administrador titular: Persona Dos.\n",
    "al final de la linea": "representantes legales en forma indistinta (*)\n. Administrador titular: Persona Dos.\n",
}

SECCION_SIGUIENTE = """\
CONVOCATORIAS
(*)
CLUB INVENTADO - Convoca a Asamblea General Ordinaria.
IRRIGACION Y MINAS
(*)
Expediente inventado.
"""


def armar_boletin(indice: str, siguiente: str = SECCION_SIGUIENTE) -> str:
    return (
        indice
        + SECCION_GENERAL
        + "CONTRATOS SOCIALES\n"
        + "(*)\n" + EDICTO_CON_DISPOSICIONES
        + "(*)\n" + EDICTO_CON_RESOLUCIONES
        + "(*)\n" + EDICTO_TRES
        + siguiente
    )


def nombres(bloques: list[str]) -> list[str]:
    return [b.strip().split(" S.")[0] for b in bloques]


class SepararBloquesSeccionTest(unittest.TestCase):

    def test_disposiciones_transitorias_no_corta_la_seccion(self):
        # Antes "\n\s*DISPOSICIONES[\s\n]" matcheaba "DISPOSICIONES TRANSITORIAS:"
        # del primer estatuto y devolvía un solo bloque.
        bloques = ex.separar_bloques_seccion(armar_boletin(INDICE_CON_PUNTOS))
        self.assertEqual(nombres(bloques), ["EJEMPLO UNO", "EJEMPLO DOS", "EJEMPLO TRES"])
        self.assertIn("DISPOSICIONES TRANSITORIAS:", bloques[0])

    def test_titulo_dentro_de_un_estatuto_no_corta(self):
        bloques = ex.separar_bloques_seccion(armar_boletin(INDICE_CON_PUNTOS))
        self.assertIn("RESOLUCIONES SOCIALES", bloques[1])

    def test_corta_en_la_seccion_siguiente(self):
        bloques = ex.separar_bloques_seccion(armar_boletin(INDICE_CON_PUNTOS))
        self.assertNotIn("CONVOCATORIAS", bloques[-1])
        self.assertNotIn("CLUB INVENTADO", "".join(bloques))

    def test_indice_sin_puntos_no_se_toma_como_titulo(self):
        # Con "CONTRATOS SOCIALES 46" (sin puntos) se tomaba el índice como
        # título y la sección arrancaba en el primer "(*)" posterior: la nota
        # al pie de la tabla del decreto.
        bloques = ex.separar_bloques_seccion(armar_boletin(INDICE_SIN_PUNTOS))
        self.assertEqual(nombres(bloques), ["EJEMPLO UNO", "EJEMPLO DOS", "EJEMPLO TRES"])
        self.assertNotIn("Nota al pie", "".join(bloques))

    def test_sin_convocatorias_corta_en_otra_seccion(self):
        siguiente = "REMATES\n(*)\nRemate inventado.\nCONCURSOS Y QUIEBRAS\n(*)\nAutos inventados.\n"
        bloques = ex.separar_bloques_seccion(armar_boletin(INDICE_CON_PUNTOS, siguiente))
        self.assertEqual(len(bloques), 3)
        self.assertNotIn("Remate inventado", "".join(bloques))

    def test_titulo_compuesto_como_irrigacion_y_minas(self):
        siguiente = "IRRIGACION Y MINAS\nExpediente inventado sin asterisco.\n"
        bloques = ex.separar_bloques_seccion(armar_boletin(INDICE_CON_PUNTOS, siguiente))
        self.assertEqual(len(bloques), 3)
        self.assertNotIn("Expediente inventado", "".join(bloques))

    def test_sin_seccion_siguiente_va_hasta_el_final(self):
        bloques = ex.separar_bloques_seccion(armar_boletin(INDICE_CON_PUNTOS, ""))
        self.assertEqual(len(bloques), 3)

    def test_marca_dentro_de_un_edicto_no_lo_parte(self):
        # Antes salían 3 bloques: el del medio era ". Administrador titular: ...",
        # sin nombre de sociedad, y Claude le ponía el del edicto vecino.
        for caso, organo in EDICTOS_CON_MARCA_INTERNA.items():
            with self.subTest(caso=caso):
                texto = (
                    INDICE_CON_PUNTOS + SECCION_GENERAL + "CONTRATOS SOCIALES\n"
                    + "(*)\nEJEMPLO CUATRO S.A.S. Comunícase la constitución. 7.- Los administradores son\n" + organo
                    + "8.- Prescinde del órgano de fiscalización.\n"
                    + "(*)\n" + EDICTO_TRES + SECCION_SIGUIENTE
                )
                bloques = ex.separar_bloques_seccion(texto)
                self.assertEqual(nombres(bloques), ["EJEMPLO CUATRO", "EJEMPLO TRES"])
                self.assertIn("Administrador titular: Persona Dos", bloques[0])
                self.assertIn("Prescinde del órgano", bloques[0])

    def test_edicto_que_empieza_en_la_linea_de_la_marca(self):
        texto = armar_boletin(INDICE_CON_PUNTOS).replace("(*)\nEJEMPLO", "(*) EJEMPLO")
        self.assertEqual(nombres(ex.separar_bloques_seccion(texto)), ["EJEMPLO UNO", "EJEMPLO DOS", "EJEMPLO TRES"])

    def test_sin_contratos_sociales(self):
        texto = INDICE_CON_PUNTOS.replace("CONTRATOS SOCIALES", "OTRA COSA") + SECCION_GENERAL
        self.assertEqual(ex.separar_bloques_seccion(texto), [])

    def test_solo_entrada_de_indice(self):
        self.assertEqual(ex.separar_bloques_seccion(INDICE_SIN_PUNTOS + SECCION_GENERAL), [])


# Boletines reales donde se perdían edictos (diagnóstico de diciembre 2026).
# id_pdf -> (bloques esperados, nombres que antes faltaban en la base).
# El 30/11 (32728) no tenía constituciones perdidas, pero también se cortaba.
PDFS_REALES = {
    "32629": (14, ["BLOCK TRAINING", "IANAGRO GLOBAL", "FRIO DEL OESTE", "FILO VERDE"]),    # 06/07/2026
    "32635": (20, ["GEALTEC", "AGROQUINTE", "LAVALLEFIX", "GRUPO DOCA", "NEXOLTA",
                   "AREON ENERGY", "FRIO Y PAN"]),                                          # 16/07/2026
    "32728": (17, []),                                                                      # 30/11/2026
    "32729": (14, ["COTTON PROJECT", "ZERO GROUP", "SOSQASA"]),                             # 01/12/2026
}


@unittest.skipUnless(os.getenv("BOLETIN_PDFS_PRUEBA"), "BOLETIN_PDFS_PRUEBA no está seteada")
class ExtraerBloquesPdfRealTest(unittest.TestCase):

    def _buscar_pdf(self, id_pdf: str) -> Path:
        carpeta = Path(os.environ["BOLETIN_PDFS_PRUEBA"])
        for ruta in carpeta.glob("*.pdf"):
            if re.search(rf"(?<!\d){id_pdf}(?!\d)", ruta.name):
                return ruta
        self.skipTest(f"no está el PDF {id_pdf} en {carpeta}")

    def test_pdfs_reales(self):
        for id_pdf, (esperados, faltantes) in PDFS_REALES.items():
            with self.subTest(id_pdf=id_pdf):
                bloques = ex.extraer_bloques_seccion(str(self._buscar_pdf(id_pdf)))
                self.assertEqual(len(bloques), esperados)
                texto = ex.limpiar_texto(" ".join(bloques)).upper()
                for nombre in faltantes:
                    self.assertIn(nombre, texto.replace("Í", "I"))
                self.assertNotIn("\nCONVOCATORIAS\n", "\n".join(bloques))


if __name__ == "__main__":
    unittest.main()
