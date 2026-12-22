"""
Tests de la lógica de `reproceso_historico.py --complementar`: qué filas de la
re-extracción de un boletín ya están cargadas y cuáles faltan
(`_filtrar_ya_cargadas`). Sin base de datos: un cursor falso devuelve los actos
ya cargados y `resolver_sociedad` se reemplaza por un diccionario.

El camino completo contra Postgres (dry-run que no deja nada, commit real,
idempotencia, boletines saltados) se probó a mano contra una copia de la base;
ver el docstring de reproceso_historico.py para el comportamiento esperado.

    python -m unittest discover tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import reproceso_historico as rh  # noqa: E402


class CursorFalso:
    """Devuelve [(sociedad_id, cantidad_de_actos)] para la consulta de actos del boletín."""
    def __init__(self, actos_por_sociedad: dict):
        self._filas = list(actos_por_sociedad.items())

    def execute(self, sql, params=None):
        assert "FROM actos" in sql and "GROUP BY sociedad_id" in sql

    def fetchall(self):
        return self._filas


def fila(nombre: str, cuit: str = ""):
    """Fila mínima de la re-extracción (un dict alcanza: el código solo usa .get)."""
    return {"Nombre de la sociedad": nombre, "Nombre normalizado": nombre.upper().replace(" ", ""),
            "CUIT empresa": cuit, "Tipo de acto": "Constitucion"}


def filtrar(actos_cargados: dict, filas: list, sociedades_existentes: dict):
    """Corre _filtrar_ya_cargadas con `sociedades_existentes` = {nombre_normalizado: sociedad_id}."""
    def resolver(cur, cuit, nombre_normalizado, cache, tipo=None):
        return sociedades_existentes.get(nombre_normalizado)
    with mock.patch.object(rh, "resolver_sociedad", resolver):
        return rh._filtrar_ya_cargadas(CursorFalso(actos_cargados), bid=1, filas=filas, sociedad_cache={})


def nombres(filas):
    return [f["Nombre de la sociedad"] for f in filas]


class FiltrarYaCargadasTest(unittest.TestCase):

    def test_omite_lo_ya_cargado_y_deja_lo_que_falta(self):
        # El boletín tiene A y B cargadas; la re-extracción trae A, B, C y D.
        filas = [fila("Alfa"), fila("Beta"), fila("Gamma"), fila("Delta")]
        nuevas, omitidas, sin_explicar = filtrar({10: 1, 20: 1}, filas, {"ALFA": 10, "BETA": 20})
        self.assertEqual(nombres(nuevas), ["Gamma", "Delta"])
        self.assertEqual((omitidas, sin_explicar), (2, 0))

    def test_conserva_el_orden_original_del_archivo(self):
        filas = [fila("Gamma"), fila("Alfa"), fila("Delta"), fila("Beta")]
        nuevas, _, _ = filtrar({10: 1, 20: 1}, filas, {"ALFA": 10, "BETA": 20})
        self.assertEqual(nombres(nuevas), ["Gamma", "Delta"])

    def test_edicto_publicado_dos_veces_cada_acto_cargado_explica_una_fila(self):
        # Dos filas de la misma sociedad y un solo acto cargado: falta una.
        filas = [fila("Alfa"), fila("Alfa")]
        nuevas, omitidas, sin_explicar = filtrar({10: 1}, filas, {"ALFA": 10})
        self.assertEqual((len(nuevas), omitidas, sin_explicar), (1, 1, 0))

    def test_con_todos_los_actos_cargados_no_agrega_nada(self):
        filas = [fila("Alfa"), fila("Alfa"), fila("Beta")]
        nuevas, omitidas, sin_explicar = filtrar({10: 2, 20: 1}, filas, {"ALFA": 10, "BETA": 20})
        self.assertEqual((nuevas, omitidas, sin_explicar), ([], 3, 0))

    def test_sociedad_que_no_existe_en_la_base_es_nueva(self):
        nuevas, omitidas, sin_explicar = filtrar({}, [fila("Alfa")], {})
        self.assertEqual((nombres(nuevas), omitidas, sin_explicar), (["Alfa"], 0, 0))

    def test_acto_cargado_que_ninguna_fila_reconoce_queda_sin_explicar(self):
        # Hay 2 actos cargados de la sociedad 10, pero el archivo trae una sola fila de Alfa
        # y ninguna de la sociedad 99 (p. ej. cambió su nombre normalizado): no se debe agregar.
        filas = [fila("Alfa"), fila("Gamma")]
        nuevas, omitidas, sin_explicar = filtrar({10: 2, 99: 1}, filas, {"ALFA": 10})
        self.assertEqual(omitidas, 1)
        self.assertEqual(sin_explicar, 2)  # 1 acto de Alfa sin fila + 1 acto de la sociedad 99

    def test_boletin_sin_actos_cargados_toma_todas_las_filas(self):
        # Caso "huérfano" (boletín registrado con 0 actos): todo es nuevo.
        filas = [fila("Alfa"), fila("Beta")]
        nuevas, omitidas, sin_explicar = filtrar({}, filas, {"ALFA": 10, "BETA": 20})
        self.assertEqual((len(nuevas), omitidas, sin_explicar), (2, 0, 0))


class LeerTablaTest(unittest.TestCase):
    def test_lee_csv_y_excel(self):
        import tempfile
        import pandas as pd
        df = pd.DataFrame({"ID del boletín": ["1"], "Nombre de la sociedad": ["Alfa"]})
        with tempfile.TemporaryDirectory() as d:
            csv, xlsx = Path(d) / "a.csv", Path(d) / "a.xlsx"
            df.to_csv(csv, index=False)
            df.to_excel(xlsx, index=False)
            self.assertEqual(list(rh._leer_tabla(csv)["Nombre de la sociedad"]), ["Alfa"])
            self.assertEqual(list(rh._leer_tabla(xlsx)["Nombre de la sociedad"]), ["Alfa"])


if __name__ == "__main__":
    unittest.main()
