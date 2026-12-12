# Boletines gigantes desde el 27/08/2026: por qué se rompió el job y qué se hizo

Incidente abierto el 11/09/2026. Documenta el problema, el diagnóstico con
mediciones, el fix aplicado y lo que queda pendiente.

## El síntoma

El job diario venía fallando **todos los días desde el 26/08/2026**, sin cargar
un solo boletín. Entre el 26/08 y el 09/09 moría siempre por `timeout` (aun con
`TimeoutStartSec` ya en 1800s); desde el 10/09 ni siquiera llegaba a intentarlo,
porque el backlog acumulado disparó el guardrail de `BOLETIN_MAX_PENDIENTES=10`:

```
RuntimeError: 12 boletines pendientes supera el máximo esperado (10) — probable
desincronización de ids_boletines.json en vez de una racha real de boletines
nuevos. Se aborta ANTES de gastar en extracción (Claude).
```

Ese mensaje es correcto pero despista: **no** había desincronización de
`ids_boletines.json`. Era un backlog real, causado por 2 semanas de corridas que
nunca completaban. Última corrida OK: **25/08/2026**.

Reiniciar la VM no cambió nada, y tiene sentido: no era degradación acumulada
del host (eso sí lo arregla un reboot), sino que **cada corrida, desde cero, ya
era demasiado trabajo**.

## La causa raíz (dos capas)

### 1. Cambio externo en la fuente

Desde el 27/08/2026 el Boletín Oficial de Mendoza publica la **edición completa**
en un solo PDF (decretos, resoluciones, sumarios administrativos), no solo la
sección que a este pipeline le interesa. Medido sobre 7 fechas distintas
(27/08 al 11/09): **137 a 236 páginas por edición**, contra 1-5 páginas
históricas. La tapa ahora declara "Normas: 39".

`Descargar boletines.py` no cambió ni tiene la culpa: siempre bajó la edición
completa desde `verpdf/{id}`. Lo que cambió es qué devuelve esa URL.

### 2. El parseo nunca escaló, y recién ahora se nota

`extraer_bloques_seccion()` abría **un solo** `pdfplumber.open()` sobre todo el
documento y recorría TODAS las páginas acumulando texto, para recién después
buscar dónde empieza `CONTRATOS SOCIALES`.

pdfplumber cachea, por cada `Page` que se toca, los objetos de bajo nivel del
content-stream (chars, lines, rects, curves). Con un único `open()` vivo esa
caché **no se libera nunca**: el RSS crece de forma lineal, ~5-7 MB por página.

Con 1-5 páginas era invisible. Con 196:

| | Memoria | Resultado |
|---|---|---|
| Antes (1-5 pág) | ~300 MB | OK en ~3-9 min |
| Ahora (196 pág) | >1 GB | supera `--memory=800m` → swap-thrashing en una VM de 956Mi → **>30 min** → `TimeoutStartSec` |

Lo desproporcionado del cuadro: de esas 196 páginas, **la sección útil son 47 KB
de 751 KB (6%), 13 bloques, apenas 7 llamadas a Claude**. El cuello de botella
era 100% el parseo; la API nunca tuvo nada que ver. La sección `CONTRATOS
SOCIALES` ocupa las páginas 2 a 97: la mitad del documento se parseaba al pedo.

## El fix aplicado (Fase 1)

`dependencias_externas/extraer_sociedades.py`: se extrajo la lectura del PDF a
una función nueva, **`leer_texto_pdf()`**, que reabre el documento cada
`PAGINAS_POR_VENTANA` (20) páginas, con `flush_cache()` por página y
`gc.collect()` por ventana. `extraer_bloques_seccion()` ahora solo la llama.

Medido sobre el boletín del 27/08 (196 páginas), con los límites reales de
producción (`--memory=800m --memory-swap=1600m --cpus=0.5`):

| | Tiempo | RSS pico |
|---|---|---|
| Antes (una pasada) | >30 min (OOM antes de la pág. 120) | sin techo |
| **Ahora (ventanas)** | **72,8 s** | **212 MB** |

Se probaron ventanas de 20/40/60 páginas: 20 resultó la mejor en tiempo *y* en
memoria (agrandarla no acelera y gasta más).

**Garantía de no-regresión:** el texto devuelto es byte a byte idéntico al del
método anterior — verificado comparando SHA-256 sobre el mismo PDF
(`046a97a18d34bd81`, 226.329 chars sobre las primeras 60 páginas, donde el
método viejo todavía no explota). La ventana es solo de E/S: no cambia qué se
extrae ni cómo se une. Por eso la detección de sección, los regex de limpieza y
el corte en bloques quedan intactos.

Se descartó **a propósito** el "early-exit" (cortar el parseo al llegar al fin de
la sección, ~50% de ahorro extra): toca la lógica de detección y arriesga cortar
mal un boletín con estructura distinta. Con 72s no hace falta. Si las ediciones
crecen a ~500 páginas, es la primera optimización a considerar.

## Estado / lo que queda

- [x] **Fase 1** — fix de `leer_texto_pdf()` + medición. Hecho, sin commitear.
- [x] **Fase 2** — validado sobre los **12 PDFs pendientes**, sin gastar en Claude
      (`extraer_bloques_seccion()` no llama a la API). **12/12 OK**, la sección se
      detectó en todos:

      | boletín | pág | parseo | bloques |
      |---|---|---|---|
      | 27/08 | 196 | 69,2 s | 13 |
      | 28/08 | 236 | 78,4 s | 30 |
      | 31/08 | 166 | 50,3 s | 18 |
      | 01/09 | 150 | 55,1 s | 21 |
      | 02/09 | 146 | 52,0 s | 18 |
      | 03/09 | 135 | 44,9 s | 15 |
      | 04/09 | 157 | 51,7 s | 15 |
      | 07/09 | 135 | 46,7 s | 13 |
      | 08/09 | 136 | 46,1 s | 18 |
      | 09/09 | 141 | 48,9 s | 20 |
      | 10/09 | 137 | 42,4 s |  9 |
      | 11/09 | 180 | 55,5 s | 15 |
      | **total** | | **10,7 min** | **205** |

      El RSS se mantuvo en **221 MB y no creció entre PDFs**: no hay acumulación
      residual de un archivo al siguiente (dato clave para el backfill, ver abajo).

- [ ] **Fase 3 — catch-up del backlog.** 12 boletines atrasados (27/08 al 11/09),
      205 bloques ≈ **108 llamadas a Claude ≈ $1,75**. Requiere subir
      `BOLETIN_MAX_PENDIENTES` (hoy 10) a ≥12 para destrabar el guardrail, y subir
      `BOLETIN_BATCH_SIZE` (hoy 1).

      **Ojo con el tamaño del lote:** por boletín son ~53 s de parseo + ~9 llamadas
      a Claude (~135 s) ≈ **3,2 min**, más ~1,5 min de enriquecimiento de padrones
      que se paga **una vez por corrida**, no por boletín. Entonces:

      | `BATCH_SIZE` | duración estimada | ¿entra en `TimeoutStartSec=1800`? |
      |---|---|---|
      | 4 | ~14 min | sí, cómodo |
      | 6 | ~21 min | sí, justo |
      | 12 | ~40 min | **no** |

      Con `BATCH_SIZE=12` habría que subir también `TimeoutStartSec`. Recomendado:
      **`BATCH_SIZE=4`, tres corridas** — margen holgado y, si algo falla, se pierde
      menos trabajo.
- [ ] **Fase 4 — detección temprana.** Hoy un cambio de formato de la fuente tardó
      **2 semanas** en hacerse visible (y recién por el guardrail de pendientes).
      Propuesta: alertar si un boletín supera N páginas, para enterarnos el día 1.

## Nota: backfill de otra sección (2017 → hoy)

Hay pendiente, en paralelo, un backfill de **otra sección** del boletín desde
2017 hasta hoy. `leer_texto_pdf()` se dejó **genérico a propósito** — no sabe
nada de `CONTRATOS SOCIALES` — justamente para que ese backfill la reuse tal
cual. Es especialmente relevante ahí: un backfill recorre miles de PDFs, así que
el techo de memoria constante deja de ser una optimización y pasa a ser la
diferencia entre que termine o muera a mitad de camino.

Para esa extracción alcanza con replicar el patrón de `extraer_bloques_seccion()`:
llamar a `leer_texto_pdf()` y después aplicar la lógica de detección propia de la
sección que corresponda (ver `SECCIONES_SIGUIENTES` para cómo se delimita el fin
de una sección).
