"""
Días libres del equipo — Royalspace. LISTA ÚNICA: para agregar un feriado, solo se toca este archivo.

En un día libre (hora de Venezuela):
  - no hay reporte de asistencia y el día no penaliza en el resumen mensual;
  - no sale ningún aviso automático a Discord (profit, alertas, resúmenes, costos, bot, facturación);
  - los procesos que guardan datos (foto de la oficina, facturas en borrador, hojas) siguen corriendo.
La oficina de agentes tiene su copia en Alacranz/royalspace-agentes (servicios/*/dias_libres.py).
"""
from __future__ import annotations

import os
from datetime import date, datetime

import pytz

VET = pytz.timezone("America/Caracas")

DIAS_LIBRES = {
    date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 28),                      # Thanksgiving
    date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 27),  # Navidad
    date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3),        # Año nuevo
}


def es_dia_libre(d: date | None = None) -> bool:
    return (d or datetime.now(VET).date()) in DIAS_LIBRES


def avisos_en_pausa() -> bool:
    """True si hoy no se manda nada a Discord. Una corrida pedida a mano (FORCE_RUN o AVISAR_SIEMPRE) sí avisa."""
    if any(os.environ.get(k, "").lower() == "true" for k in ("FORCE_RUN", "AVISAR_SIEMPRE")):
        return False
    return es_dia_libre()


def primer_dia_habil_del_mes(d: date) -> bool:
    """True si d no es libre y todos los días anteriores del mes sí lo fueron (normalmente, el día 1)."""
    return not es_dia_libre(d) and all(es_dia_libre(d.replace(day=n)) for n in range(1, d.day))
