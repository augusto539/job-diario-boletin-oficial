"""
Tests de `detectar_departamento`: las calles que se llaman igual que un
departamento no pueden decidir el departamento. Direcciones inventadas con la
misma forma que las reales.

    python -m unittest discover tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dependencias_externas"))

from post_procesar_excel import detectar_departamento  # noqa: E402


class DetectarDepartamento(unittest.TestCase):
    def verificar(self, casos):
        for domicilio, esperado in casos:
            with self.subTest(domicilio):
                self.assertEqual(detectar_departamento(domicilio), esperado)

    def test_calle_homonima_con_ciudad_o_departamento_al_lado(self):
        self.verificar([
            ("Calle Las Heras 1 Capital, Mendoza", "Capital"),
            ("San Martín 2 piso 3 dpto 4 Ciudad, Mendoza", "Capital"),
            ("Avenida San Martín N° 2 Piso 9 Oficina 1 Ciudad Mendoza", "Capital"),
            ("calle Rivadavia N° 3 – Departamento 33 – Ciudad - Mendoza", "Capital"),
            ("Carril Godoy Cruz 4 de Guaymallén, Mendoza", "Guaymallén"),
            ("calle Las Heras 5 San Rafael, Mendoza", "San Rafael"),
            ("Godoy Cruz 6 de San Martin, Mendoza", "San Martín"),
            ("Lavalle Nº 7, Gral. Alvear, Mendoza", "General Alvear"),
            ("San Martín 8, L. de Cuyo, Mza.", "Luján de Cuyo"),
            ("calle San Martin 9, Chacras de Coria, Provincia de Mendoza", "Luján de Cuyo"),
        ])

    def test_calle_homonima_despues_de_una_coma(self):
        self.verificar([
            ("Edificio Uno, calle Godoy Cruz N° 1, Oficina 1, Departamento Capital, Mendoza", "Capital"),
            ("Ruta Provincial 15, esquina Guaymallén, s/n, Perdriel, Luján de Cuyo", "Luján de Cuyo"),
        ])

    def test_sin_otra_pista_no_se_inventa(self):
        self.verificar([
            ("San Martín 1, 3° piso, Mendoza", ""),
            ("Av. Las Heras 2, Provincia de Mendoza", ""),
            ("Calle Cacique Guaymallén 3", ""),
            ("", ""),
            (None, ""),
        ])

    def test_el_departamento_se_sigue_reconociendo(self):
        self.verificar([
            ("San Martín 1, San Martín, Mendoza", "San Martín"),
            ("Avenida Rivadavia 2, Rivadavia, Mendoza", "Rivadavia"),
            ("Los Álamos 3, Las Heras 5539, Mendoza", "Las Heras"),
            ("Los Álamos 3 - LAS HERAS (5539) - Mendoza", "Las Heras"),
            ("Belgrano 4 Godoy Cruz Mendoza", "Godoy Cruz"),
            ("calle Mercedes Tomasa de San Martin Nº 5, Departamento de Maipù, Mendoza", "Maipú"),
            ("Ruta Nacional 40 Luján de Cuyo (5507), Mendoza", "Luján de Cuyo"),
        ])

    def test_codigo_postal_de_la_ciudad(self):
        self.verificar([
            ("Belgrano 1, Mendoza, Código Postal 5500", "Capital"),
            ("Belgrano 1, 2da Sección, 5500, Mendoza", "Capital"),
            ("Belgrano 5500, Mendoza", ""),
            ("Belgrano 1, Godoy Cruz, CP 5500", "Godoy Cruz"),
        ])


if __name__ == "__main__":
    unittest.main()
