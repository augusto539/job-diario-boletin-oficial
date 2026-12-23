"""
Rubro estimado de una sociedad a partir de su nombre y su objeto social.

El objeto solo no alcanza: cerca de un tercio de las constituciones usa un
texto de plantilla que enumera todas las actividades posibles. Por eso el
clasificador primero decide si el objeto es amplio y, en ese caso, se guía por
el nombre; si tampoco dice nada, responde «sin_determinar» en vez de adivinar.

Los rubros con confianza «baja» coinciden con ARCA menos de la mitad de las
veces: no hay que mostrarlos ni filtrar por ellos (ver publicable()).

Cuando la sociedad tiene actividad declarada en ARCA, manda esa (rubros_de_clae).
"""

import json

# Medido el 22/12/2026 contra la actividad de ARCA de 400 sociedades: coincide en
# el 77 % de los rubros publicables (Haiku 5.5, 76 %) y da rubro publicable a 201
# (Haiku, 169). Cuesta unos USD 3 cada 1.000 (la mitad en lote); Haiku, USD 0,25.
MODELO = "claude-opus-5-6"
ESFUERZO = "low"
MAX_TOKENS = 2000  # incluye el razonamiento del modelo, no solo la respuesta

SIN_DETERMINAR = "sin_determinar"

# clave -> (etiqueta visible, qué entra)
RUBROS: dict[str, tuple[str, str]] = {
    "agro": ("Agro y ganadería", "cultivos, fincas, ganadería, forestal, servicios e insumos agrícolas. La uva y el vino van en vitivinicultura."),
    "vitivinicultura": ("Vitivinicultura", "viñedos, bodegas, elaboración y venta de vino, mosto o uva para vinificar."),
    "alimentos": ("Elaboración de alimentos y bebidas", "fabricar o procesar: panificados, conservas, frigoríficos, aceite, cerveza, agua."),
    "gastronomia": ("Gastronomía", "restaurantes, bares, cafés, rotiserías, catering, comida para llevar."),
    "comercio": ("Comercio y distribución", "venta de productos por menor o por mayor: tiendas, supermercados, kioscos, ferreterías, distribuidoras, importación y exportación. Las farmacias van en salud."),
    "automotor": ("Vehículos, repuestos y talleres", "concesionarias, compraventa de autos y motos, repuestos, neumáticos, talleres, lavaderos."),
    "construccion": ("Construcción", "obras civiles, viviendas, viales, instalaciones, materiales a medida para obra, movimiento de suelo."),
    "inmobiliario": ("Inmobiliario y desarrollos", "loteos, desarrollos, alquiler y administración de inmuebles, corretaje, fideicomisos inmobiliarios."),
    "transporte": ("Transporte y logística", "cargas, pasajeros, mudanzas, depósitos, mensajería, comercio exterior como servicio."),
    "turismo": ("Turismo y hotelería", "agencias de viaje, hoteles, cabañas, alquiler temporario, excursiones, alquiler de autos."),
    "salud": ("Salud", "consultorios, clínicas, laboratorios, farmacias, cuidado domiciliario, equipamiento médico, veterinarias."),
    "bienestar": ("Estética, deporte y bienestar", "peluquerías, spas, estética, gimnasios, clubes y actividad deportiva."),
    "educacion": ("Educación", "colegios, jardines, institutos, cursos y capacitación."),
    "tecnologia": ("Tecnología", "software, sistemas, telecomunicaciones, datos, soporte informático, electrónica."),
    "profesionales": ("Servicios profesionales", "estudios contables y jurídicos, consultoría, arquitectura e ingeniería como servicio, recursos humanos, gestión."),
    "marketing": ("Marketing y comunicación", "publicidad, diseño, medios, producción audiovisual, imprenta."),
    "industria": ("Industria", "fabricación que no sea de alimentos: metalúrgica, muebles, plásticos, químicos, textiles, maquinaria."),
    "energia_mineria": ("Energía y minería", "petróleo, gas, minería, energías renovables y sus servicios; estaciones de servicio."),
    "finanzas": ("Finanzas, inversión y seguros", "inversoras, holdings, préstamos, mutuales, productores de seguros, fideicomisos financieros."),
    "seguridad_limpieza": ("Seguridad y limpieza", "vigilancia, monitoreo, limpieza de edificios, control de plagas, jardinería, residuos."),
    "entretenimiento": ("Entretenimiento y eventos", "eventos, espectáculos, salones, juegos, arte y cultura."),
    "otros": ("Otros", "la actividad se entiende pero no entra en ningún rubro de arriba: reparaciones del hogar, alquiler de maquinaria, entidades civiles."),
    SIN_DETERMINAR: ("Sin rubro determinable", "ni el objeto ni el nombre permiten saberlo."),
}

SISTEMA = """Clasificás sociedades recién constituidas en Mendoza, Argentina, según a qué se van a dedicar. Un proveedor va a usar el rubro para decidir si la contacta: un rubro equivocado le hace perder tiempo, y uno faltante hace que no la vea. Usá «sin_determinar» solo cuando de verdad no hay ninguna pista.

Recibís el nombre, el tipo societario y el objeto social (a veces resumido o cortado).

Rubros:
""" + "\n".join(f"- {k}: {desc}" for k, (_, desc) in RUBROS.items()) + """

Cómo decidir:
1. objeto_amplio: true solo si el objeto enumera sectores sin relación entre sí (agropecuarias, comunicaciones, industrias, inmobiliarias, financieras, petroleras, salud, transporte...) sin que ninguno se destaque, o si es genérico («actividades comerciales y de servicios en general»). Ese texto es una plantilla de estatuto y no dice a qué se dedica la empresa. No es amplio si desarrolla una o dos actividades concretas, aunque después agregue otras de relleno (importación y exportación, inmobiliaria, fiduciaria, mandatos): vale la concreta, que suele ser la primera o la más detallada.
2. Si el objeto no es amplio, siempre hay rubro: sale del objeto, y el nombre ayuda a desempatar.
3. Si el objeto es amplio o no consta, buscá en el nombre una palabra, en castellano, inglés u otro idioma, que nombre un producto, un oficio o un sector (minería, energy, reparto, market, nogales, maderas, inversiones, viajes). Si la hay, clasificá por ella con confianza media, o baja si admite varias lecturas; que el objeto no la confirme no importa. Si el nombre tiene solo apellidos, siglas, palabras inventadas, lugares o términos vacíos (Grupo, Global, Servicios, Soluciones), va sin_determinar. Nunca elijas una actividad de la lista de la plantilla.
4. Elaborar un producto y venderlo son rubros distintos: si hace las dos cosas, elegí la que el texto pone primero. Si solo se conoce el producto por el nombre, elegí lo más habitual para una empresa chica.

Campos:
- pista: de dónde salió el rubro. «objeto», «nombre», «ambos» si coinciden, o «ninguna» si es sin_determinar.
- rubro_secundario: otro rubro que el objeto desarrolle con detalle propio, no de relleno. Lo habitual es «ninguno».
- confianza: alta si lo dice en forma expresa; media si hay que interpretar; baja si es una suposición razonable.
- resumen: a qué se dedica, en una frase de hasta 90 caracteres, sin nombrar a la empresa, sin agregar datos que no estén y sin comentar el objeto ni tu decisión. Ejemplo: «Movimiento de suelos y obras civiles». Si salió solo del nombre, empezá con «Por el nombre,» y seguí con pocas palabras: «Por el nombre, alojamiento turístico». Si es sin_determinar, dejalo vacío."""

_CLAVES = list(RUBROS)
ESQUEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["objeto_amplio", "pista", "rubro", "rubro_secundario", "confianza", "resumen"],
    "properties": {
        "objeto_amplio": {"type": "boolean"},
        "pista": {"type": "string", "enum": ["objeto", "nombre", "ambos", "ninguna"]},
        "rubro": {"type": "string", "enum": _CLAVES},
        "rubro_secundario": {"type": "string", "enum": [k for k in _CLAVES if k != SIN_DETERMINAR] + ["ninguno"]},
        "confianza": {"type": "string", "enum": ["alta", "media", "baja"]},
        "resumen": {"type": "string"},
    },
}


def parametros(sociedad: dict, modelo: str = MODELO, esfuerzo: str = ESFUERZO) -> dict:
    """Parámetros del pedido, iguales para una llamada suelta o un lote."""
    return {
        "model": modelo,
        "max_tokens": MAX_TOKENS,
        "system": [{"type": "text", "text": SISTEMA, "cache_control": {"type": "ephemeral"}}],
        "output_config": {"effort": esfuerzo, "format": {"type": "json_schema", "schema": ESQUEMA}},
        "messages": [{
            "role": "user",
            "content": (
                f"Nombre: {sociedad['nombre']}\n"
                f"Tipo: {sociedad.get('tipo') or 'no consta'}\n"
                f"Objeto social: {sociedad.get('objeto') or 'no consta'}"
            ),
        }],
    }


def leer_respuesta(mensaje) -> dict:
    """Valida la respuesta. Lanza ValueError si vino cortada, rechazada o incoherente."""
    if mensaje.stop_reason != "end_turn":
        raise ValueError(f"respuesta sin terminar: {mensaje.stop_reason}")
    r = json.loads(next(b.text for b in mensaje.content if b.type == "text"))
    if r["rubro"] not in RUBROS:
        raise ValueError(f"rubro desconocido: {r['rubro']}")
    if r["rubro_secundario"] in ("ninguno", r["rubro"]) or r["rubro"] == SIN_DETERMINAR:
        r["rubro_secundario"] = None
    if r["rubro"] == SIN_DETERMINAR:
        r["resumen"], r["pista"] = "", "ninguna"
    return r


def publicable(r: dict) -> bool:
    """Si el rubro se puede mostrar y usar en los filtros."""
    return r["rubro"] != SIN_DETERMINAR and r["confianza"] != "baja"


# Actividad declarada en ARCA -> rubro. Gana el prefijo más largo.
_CLAE = {
    "agro": "01 02 03 4620 4621 4622 4653",
    "vitivinicultura": "01211 110211 110212 463211",
    "alimentos": "10 11",
    "gastronomia": "56",
    "comercio": "46 47",
    "automotor": "45",
    "construccion": "41 42 43",
    "inmobiliario": "68",
    "transporte": "49 50 51 52 53",
    "turismo": "55 79 7711",
    "salud": "86 87 88 75 4773",
    "bienestar": "931 9602 9609",
    "educacion": "85",
    "tecnologia": "61 62 63 95 582",
    "profesionales": "69 70 71 72 74 78",
    "marketing": "73 58 59 60 741 742 18",
    "industria": "12 13 14 15 16 17 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33",
    "energia_mineria": "05 06 07 08 09 35 473",
    "finanzas": "64 65 66",
    "seguridad_limpieza": "80 81 38 37 39",
    "entretenimiento": "90 91 92 93 823",
    "otros": "77 82 94 96 97 99 36 84",
}
_PREFIJOS = {p: r for r, ps in _CLAE.items() for p in ps.split()}


def rubros_de_clae(codigos: list[str]) -> list[str]:
    """Rubros de las actividades declaradas, en el orden recibido y sin repetir."""
    salida: list[str] = []
    for codigo in codigos:
        codigo = str(codigo).zfill(6)
        for largo in range(len(codigo), 1, -1):
            if rubro := _PREFIJOS.get(codigo[:largo]):
                if rubro not in salida:
                    salida.append(rubro)
                break
    return salida
