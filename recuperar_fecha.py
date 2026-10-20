"""
Recuperación de una fecha pasada (p. ej. un día en que el bot se colgó).

Uso:  python recuperar_fecha.py 2026-10-14

Descarga el reporte de esa fecha, filtra por sede y ejecuta los módulos 2
(MirSpiro) y 3 (Sunu) solo para esos pacientes. Genera
data/reporte_<fecha>_<sede>.txt y data/resultados_final_<fecha>.json.
No envía correo ni toca resultados_final.json del día.
"""

import json
import sys
from datetime import date
from pathlib import Path

import config
import main
from modules import watchdog
from modules.excel import leer_excel, filtrar_por_sede
from modules.logger import setup_logger
from modules.nube import init_browser, login, descargar_reporte


def descargar_pacientes(logger, fecha: date) -> list[dict]:
    driver = init_browser()
    try:
        login(driver)
        ruta_excel = descargar_reporte(driver, fecha)
    finally:
        driver.quit()
    if not ruta_excel:
        logger.error("No se descargó el reporte de %s", fecha)
        return []
    return filtrar_por_sede(leer_excel(ruta_excel), config.SEDE_LOCAL)


def run(fecha: date) -> None:
    logger = setup_logger()
    watchdog.iniciar(logger)
    logger.info("=== RECUPERACIÓN de %s (sede %s) ===", fecha, config.SEDE_LOCAL)

    pacientes = descargar_pacientes(logger, fecha)
    logger.info("%d pacientes a recuperar", len(pacientes))

    res_mirspiro = main.modulo_2(logger, pacientes)
    res_sunu = main.modulo_3(logger, fecha)

    out = Path(config.DATA_DIR) / f"resultados_final_{fecha.isoformat()}.json"
    out.write_text(
        json.dumps(
            {"mirspiro": res_mirspiro, "sunu": res_sunu,
             "fecha_objetivo": fecha.isoformat(), "sede": config.SEDE_LOCAL},
            indent=2, ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    main._generar_reporte_local(
        logger, config.SEDE_LOCAL, fecha.isoformat(), res_mirspiro, res_sunu
    )
    logger.info("=== RECUPERACIÓN FIN ===")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Uso: python recuperar_fecha.py AAAA-MM-DD")
    run(date.fromisoformat(sys.argv[1]))
