import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import clasificar_rubros as cr


def mensaje(stop="end_turn", **cambios):
    r = {"objeto_amplio": False, "pista": "objeto", "rubro": "construccion", "rubro_secundario": "ninguno",
         "confianza": "alta", "resumen": "Obras civiles", **cambios}
    return NS(stop_reason=stop, content=[NS(type="thinking"), NS(type="text", text=json.dumps(r))])


class LeerRespuesta(unittest.TestCase):
    def test_ninguno_y_repetido_quedan_en_none(self):
        self.assertIsNone(cr.leer_respuesta(mensaje())["rubro_secundario"])
        self.assertIsNone(cr.leer_respuesta(mensaje(rubro_secundario="construccion"))["rubro_secundario"])
        self.assertEqual(cr.leer_respuesta(mensaje(rubro_secundario="transporte"))["rubro_secundario"], "transporte")

    def test_sin_determinar_no_lleva_resumen_ni_secundario(self):
        r = cr.leer_respuesta(mensaje(rubro="sin_determinar", rubro_secundario="agro"))
        self.assertEqual((r["resumen"], r["pista"], r["rubro_secundario"]), ("", "ninguna", None))
        self.assertFalse(cr.publicable(r))

    def test_confianza_baja_no_se_publica(self):
        self.assertFalse(cr.publicable(cr.leer_respuesta(mensaje(confianza="baja"))))
        self.assertTrue(cr.publicable(cr.leer_respuesta(mensaje(confianza="media"))))

    def test_cortada_rechazada_o_desconocida_falla(self):
        for m in (mensaje(stop="max_tokens"), mensaje(stop="refusal"), mensaje(rubro="astrologia")):
            with self.assertRaises(ValueError):
                cr.leer_respuesta(m)


class RubrosDeClae(unittest.TestCase):
    def test_gana_el_prefijo_mas_largo(self):
        self.assertEqual(cr.rubros_de_clae(["012110"]), ["vitivinicultura"])  # vid para vinificar
        self.assertEqual(cr.rubros_de_clae(["012121"]), ["agro"])  # uva de mesa
        self.assertEqual(cr.rubros_de_clae(["477310"]), ["salud"])  # farmacia
        self.assertEqual(cr.rubros_de_clae(["12110"]), ["vitivinicultura"])  # sin el cero inicial

    def test_orden_y_sin_repetir(self):
        self.assertEqual(cr.rubros_de_clae(["561011", "477311", "562010", "471110"]), ["gastronomia", "salud", "comercio"])

    def test_todos_los_codigos_tienen_rubro_valido(self):
        import csv
        ruta = Path(__file__).resolve().parent.parent / "data" / "Nomenclador CLAE.csv"
        with open(ruta, encoding="utf-8") as f:
            # 000xxx son situaciones de personas (jubilado, estudiante), no actividades.
            sin = [r["codigo"] for r in csv.DictReader(f)
                   if r["tipo"] == "actividad" and not r["codigo"].startswith("000") and not cr.rubros_de_clae([r["codigo"]])]
        self.assertEqual(sin, [])
        self.assertLessEqual(set(cr._PREFIJOS.values()), set(cr.RUBROS))


if __name__ == "__main__":
    unittest.main()
