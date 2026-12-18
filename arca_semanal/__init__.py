"""
arca_semanal — job semanal de los padrones públicos de ARCA y del Registro
Nacional de Sociedades.

Una vez por semana (domingo 06:00 de Mendoza, ver deploy/job-semanal-arca.timer)
compara cada padrón con la corrida anterior y guarda en el esquema privado
"arca" de Postgres (migración 057 del repo WEB) dos cosas:
  - la foto actual (arca.padron_pj, arca.rn_sociedades, arca.rn_actividades)
  - un diario de cambios con ventana de fechas (arca.cambios)

Opcionalmente (ARCA_ACTUALIZAR_CSV_JOB_DIARIO=1) reemplaza de forma atómica
los CSV que usa el job diario para enriquecer sociedades nuevas.

REGLA DE ORO: este paquete NO importa pandas, ni nada del job diario que lo
importe (post_procesar_excel, preparar_padron, limpiar_padron,
transformaciones). Lee los archivos en flujo, línea por línea: ~20 MB de RAM
en vez de ~400 MB / ~1 GB (medido, ver PLAN_job_semanal_ARCA.md §3.1). Con
956 MB de RAM en la VM, esto es lo que evita que se caiga la página.

Uso:  python -m arca_semanal --help
"""
