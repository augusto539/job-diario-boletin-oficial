"""
normalizacion.py
Normalización de denominaciones societarias para matching por nombre.

Usado por ARCA/Padron/preparar_padron.py, ARCA/Pandas/limpiar_padron.py y
post_procesar_excel.py — una sola implementación para que los tres lados
normalicen exactamente igual (antes estaba duplicada y podía desincronizarse).
"""

import re
import unicodedata


def normalizar_nombre(s: str) -> str:
    """
    Normaliza una denominación para matching:
      - Mayúsculas, sin tildes/acentos
      - S.A.S. / S.A. / S.R.L. / S.A.U. → SAS / SA / SRL / SAU
      - Sin puntuación, espacios colapsados
    """
    s = str(s).upper().strip()
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = s.replace(".", " ")
    s = re.sub(r"\bS\s+A\s+S\b", "SAS", s)
    s = re.sub(r"\bS\s+A\s+U\b", "SAU", s)
    s = re.sub(r"\bS\s+A\b",     "SA",  s)
    s = re.sub(r"\bS\s+R\s+L\b", "SRL", s)
    s = re.sub(r"\bS\s+C\b",     "SC",  s)
    s = re.sub(r"[^A-Z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# Formas societarias que pueden cerrar un nombre YA normalizado, escritas cortas
# o largas, con las variantes que aparecen en los edictos.
_FORMAS = [
    ("SAS", r"SAS|SASU|SAS UNIPERSONAL|SAS U|S A S U|S AS|SA S"
            r"|SOCIEDAD ANONIMA SIMPLE"
            r"|SOCIEDAD (?:ANONIMA )?SIMPLIFICADA(?: UNIPERSONAL)?"
            r"|SOCIEDAD SIMPLIFICADA POR ACCIONES"
            r"|SOCIEDAD (?:POR |DE )?ACCION(?:ES)? SIMPLIFICADAS?(?: UNIPERSONAL)?"
            r"|(?:SOCIEDAD )?(?:ANONIMA )?POR (?:ACCIONES|ACIONES) (?:SIMPLIFICADAS?|SIMPLIFCADA)(?: UNIPERSONAL)?"),
    ("SA",  r"SA|SAU|SA UNIPERSONAL|SOCIEDAD ANONIMA(?: UNIPERSONAL)?"),
    ("SRL", r"SRL|SR L|S RL|S DE R L|S R LTDA"
            r"|SOCIEDAD (?:DE )?(?:RESPONSABILIDAD|RESPOSABILIDAD) (?:LIMITADA|LTDA)"
            r"|SOCIEDAD DE RESP (?:LIMITADA|LTDA)"),
    ("SCA", r"SCA|S C A|SOCIEDAD EN COMANDITA POR ACCIONES"),
    ("SAPEM", r"SAPEM|S A P E M"),
    ("SC",  r"SOCIEDAD COLECTIVA"),
]
_RE_FORMAS = [(forma, re.compile(rf"(?:^|\s)(?:{patron})$")) for forma, patron in _FORMAS]


def separar_forma_societaria(nombre: str) -> tuple[str, str | None]:
    """
    Parte una denominación en (clave de nombre, forma societaria), para reconocer
    la misma sociedad escrita de dos maneras:

        «Perla M.A.C. S.A.»            → ('PERLAMAC', 'SA')
        «Perla Mac Sociedad Anónima»   → ('PERLAMAC', 'SA')

    La clave ignora puntuación, espacios y la «Y» entre palabras («Al&In» =
    «Alin»). La forma es None si el nombre no la dice. La clave sola NO alcanza
    para identificar una sociedad: hay «X S.A.» y «X S.A.S.» que son distintas.
    No reemplaza a normalizar_nombre, que sigue siendo lo que se guarda en
    `nombre_normalizado` y lo que se cruza contra ARCA.
    """
    base, forma = normalizar_nombre(nombre), None
    hubo_cambio = True
    while hubo_cambio:  # «X Sociedad por Acciones Simplificada S.A.S.»
        hubo_cambio = False
        base = re.sub(r"\s+EN FORMACION$", "", base)
        for forma_i, patron in _RE_FORMAS:
            resto = patron.sub("", base).strip()
            if resto and resto != base:
                base, forma, hubo_cambio = resto, forma or forma_i, True
                break
    palabras = base.split()
    ultima = len(palabras) - 1
    return "".join(p for i, p in enumerate(palabras) if p != "Y" or i in (0, ultima)), forma
