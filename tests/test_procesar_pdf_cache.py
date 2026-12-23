"""
Orden de las llamadas de `procesar_pdf`: la primera va sola (escribe el caché del
system prompt) y las demás salen en paralelo cuando esa terminó. Sin red ni PDF.
"""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dependencias_externas"))

import extraer_sociedades as ex  # noqa: E402


def correr(n_bloques: int, falla_en: int | None = None):
    """Devuelve (sociedades, llamadas, máximo en paralelo, terminadas al arrancar cada una)."""
    lock = threading.Lock()
    estado = {"activas": 0, "maximo": 0, "terminadas": 0}
    llamadas: list[list[str]] = []
    terminadas_al_arrancar: list[int] = []

    def falsa(grupo, fecha, id_boletin):
        with lock:
            llamadas.append(grupo)
            n = len(llamadas)
            terminadas_al_arrancar.append(estado["terminadas"])
            estado["activas"] += 1
            estado["maximo"] = max(estado["maximo"], estado["activas"])
        time.sleep(0.03)
        with lock:
            estado["activas"] -= 1
            estado["terminadas"] += 1
        if falla_en == n:
            raise ex.ErrorLlamadaClaude("caída")
        return [{"Nombre de la sociedad": b.split()[0]} for b in grupo]

    bloques = [f"S{i:02d} " + "texto del edicto " * 5 for i in range(n_bloques)]
    with mock.patch.object(ex, "extraer_bloques_seccion", return_value=bloques), \
            mock.patch.object(ex, "limpiar_encabezados", side_effect=lambda t: t), \
            mock.patch.object(ex, "limpiar_texto", side_effect=lambda t: t), \
            mock.patch.object(ex, "extraer_datos_claude", side_effect=falsa):
        try:
            salida = ex.procesar_pdf("x.pdf", "01/12/2026", "1")
        except ex.ErrorLlamadaClaude as e:
            salida = e
    return salida, llamadas, estado["maximo"], terminadas_al_arrancar


class PrimeraLlamadaSolaTest(unittest.TestCase):

    def test_la_primera_termina_antes_que_arranque_el_resto(self):
        salida, llamadas, maximo, terminadas = correr(17)
        self.assertEqual(len(llamadas), 9)
        self.assertEqual(terminadas[0], 0)
        self.assertTrue(all(t >= 1 for t in terminadas[1:]))
        self.assertGreater(maximo, 1)  # el resto sigue en paralelo
        self.assertLessEqual(maximo, ex.BLOQUES_EN_PARALELO)

    def test_no_pierde_ni_repite_y_mantiene_el_orden(self):
        for n in (1, 2, 3, 17):
            salida, llamadas, _, _ = correr(n)
            self.assertEqual([s["Nombre de la sociedad"] for s in salida], [f"S{i:02d}" for i in range(n)])
            self.assertEqual(len(llamadas), (n + 1) // 2)

    def test_si_falla_la_primera_no_se_gastan_las_demas(self):
        salida, llamadas, _, _ = correr(17, falla_en=1)
        self.assertIsInstance(salida, ex.ErrorLlamadaClaude)
        self.assertEqual(len(llamadas), 1)

    def test_si_falla_otra_el_boletin_no_queda_como_procesado(self):
        salida, _, _, _ = correr(17, falla_en=4)
        self.assertIsInstance(salida, ex.ErrorLlamadaClaude)


if __name__ == "__main__":
    unittest.main()
