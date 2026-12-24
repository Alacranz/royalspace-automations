#!/usr/bin/env python3
"""
Resumen mensual de asistencia — Jibble → Excel + Discord
Royalspace 2026 | Port de jibble_resumen_mensual.ps1 xlsx1.4

Lógica replicada exactamente:
  - Mes anterior automáticamente
  - Excluye: Edwar, Angela Vanesa, Sebastian Reyes, Angelica Flores
  - Paginación por `time desc`, corte cuando time < inicio del mes
  - Primera marca "In" por persona por día
  - Scoring: A TIEMPO=0 | TARDE=-1.5 | FUERA DE RANGO=-2 | SIN MARCAR=-2
  - Fines de semana omitidos (columna vacía, no penaliza), salvo sábados de
    SATURDAY_WORKERS (Clara y Edixon desde 2026-10-17)
  - A TIEMPO hasta 9:15 (9:10 desde 2026-09-30); Clara con horario propio
    lun 12:00 / mié 11:15 / jue 12:00 desde 2026-10-13 — ver entry_time_for()
  - Empate UTC/local → prefiere UTC→Caracas (igual que el .ps1 mensual)
  - Excel con colores, freeze, negrita, bordes, fórmula SUM
  - Adjunta el .xlsx al mensaje de Discord
"""

from __future__ import annotations

import io
import json
import os
import sys
from calendar import monthrange
from datetime import date, datetime, timezone

import requests
import openpyxl
from openpyxl.styles import Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

sys.path.insert(0, os.path.dirname(__file__))
from jibble_client import (
    DIAS_LIBRES,
    VET,
    get_people,
    get_time_entries_page,
    get_token,
    parse_time_smart,
)
from dias_libres import primer_dia_habil_del_mes  # noqa: E402

# ── Configuración ─────────────────────────────────────────────────────────────
CLIENT_ID       = os.environ["JIBBLE_CLIENT_ID"]
CLIENT_SECRET   = os.environ["JIBBLE_CLIENT_SECRET"]
ORG_ID          = os.environ["JIBBLE_ORG_ID"]
DISCORD_WEBHOOK = os.environ["DISCORD_WEBHOOK_ASISTENCIA"]

# Google Sheets (opcionales — si no están definidos, se omite SISTEMA_DATOS)
GSHEETS_SA_JSON    = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
GSHEETS_SHEET_ID   = os.environ.get("SPREADSHEET_ID")

# Mapeo Jibble preferredName → nombre corto en la hoja de contabilidad
# (case-insensitive contains match)
_JIBBLE_TO_ACCOUNTING = [
    ("esteban",  "Esteban"),
    ("douglas",  "Douglas"),
    ("luis",     "Luis"),
    ("kevin",    "Kevin"),
    ("clara",    "Clara"),
    ("edixon",   "Cordova"),
    ("cordova",  "Cordova"),
]

# Orden fijo para SISTEMA_DATOS (debe coincidir con weekly_accounting.py)
_SISTEMA_DATOS_ORDER = [
    "Esteban", "Douglas", "Luis", "Kevin",
    "Clara", "Cordova", "Sebastian", "Caribay",
]

BASE_TIME       = (9, 0)   # hora de entrada general
LATE_WINDOW_MIN = 120      # LATE hasta 2h después de la hora de entrada (9:00 → 11:00)

# Mismo corte que daily_report.py: tolerancia de 15 min, y 10 min desde
# 2026-09-30 — atado a la fecha de cada marca, no a la fecha de ejecución,
# para que reprocesar un mes anterior siga usando la regla de ese momento.
_ON_TIME_TIGHTEN_DATE = date(2026, 9, 30)

# Horario de entrada de Clara L-V por sus clases, vigente desde el martes
# 2026-10-13 (decisión 2026-10-28, retroactiva: octubre se penaliza según este
# horario). weekday → hora de entrada. Martes, viernes y sábados: 9:00 como
# todos. Debe coincidir con daily_report.py.
_CLARA_SCHEDULE_SINCE = date(2026, 10, 13)
_CLARA_ENTRY = {0: (12, 0), 2: (11, 15), 3: (12, 0)}   # lun, mié, jue


def grace_minutes_for(d: date) -> int:
    return 10 if d >= _ON_TIME_TIGHTEN_DATE else 15


def entry_time_for(name: str, d: date) -> tuple[int, int]:
    if "clara" in name.strip().lower() and d >= _CLARA_SCHEDULE_SINCE:
        return _CLARA_ENTRY.get(d.weekday(), BASE_TIME)
    return BASE_TIME

POINTS = {
    "ONTIME":   0.0,
    "LATE":    -1.5,
    "OUT":     -2.0,
    "MISSING": -3.0,
}

COUNT_WEEKENDS = False

# Sábados: solo Clara y Edixon Cordova, desde el 2026-10-17 (decisión
# 2026-10-12; entre 2026-08-01 y esa fecha nadie trabajaba sábados — por eso la
# fecha: reprocesar agosto/septiembre no debe marcarles MISSING esos sábados).
SATURDAY_WORKERS = {"clara", "edixon", "cordova"}
_SATURDAY_WORKERS_SINCE = date(2026, 10, 17)

# Hasta 2026-08-01 Clara tenía L-V flexible (solo penalizaba MISSING) por
# trabajar sábados. No se reactivó junto con los sábados el 2026-10-12 —
# agregar acá a quien deba tenerlo.
FLEX_WEEKDAY_WORKERS: set[str] = set()

EXCLUDE_NAMES = {"edwar", "angela vanesa", "sebastian reyes", "angelica flores"}

PAGE_SIZE = 200
MAX_PAGES = 300

MONTH_NAMES_ES = {
    1: "enero",    2: "febrero",  3: "marzo",     4: "abril",
    5: "mayo",     6: "junio",    7: "julio",      8: "agosto",
    9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}

# Colores ARGB (formato openpyxl: AARRGGBB)
COLOR_GREEN       = "FFC6EFCE"   # 198,239,206
COLOR_YELLOW      = "FFFFF2CC"   # 255,242,204
COLOR_DARK_YELLOW = "FFFFD966"   # 255,217,102
COLOR_PASTEL_RED  = "FFF4CCCC"   # 244,204,204
COLOR_HEADER_BLUE = "FFB4C6E7"   # 180,198,231


# ── Helpers ───────────────────────────────────────────────────────────────────
def send_discord(title: str, body: str) -> None:
    requests.post(
        DISCORD_WEBHOOK,
        json={"content": f"**{title}**\n{body}"},
        timeout=15,
    ).raise_for_status()


def send_discord_with_file(title: str, body: str, file_bytes: bytes, filename: str) -> None:
    """Envía un mensaje de Discord con un archivo adjunto (.xlsx)."""
    requests.post(
        DISCORD_WEBHOOK,
        data={"payload_json": json.dumps({"content": f"**{title}**\n{body}"})},
        files={
            "file": (
                filename,
                file_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        timeout=30,
    ).raise_for_status()


def classify(hour: int, minute: int, name: str, d: date) -> str:
    t     = hour * 60 + minute
    entry = entry_time_for(name, d)
    start = entry[0] * 60 + entry[1]
    if t <= start + grace_minutes_for(d):
        return "ONTIME"
    if t <= start + LATE_WINDOW_MIN:
        return "LATE"
    return "OUT"


def is_workday(d: datetime, person_name: str = "") -> bool:
    """Lunes-Viernes para todos. Sábado también cuenta para SATURDAY_WORKERS. DIAS_LIBRES no cuentan."""
    if d.date() in DIAS_LIBRES:
        return False
    wd = d.weekday()
    if wd < 5:
        return True
    if wd == 5:  # Sábado
        if d.date() < _SATURDAY_WORKERS_SINCE:
            return False
        low = person_name.strip().lower()
        return any(kw in low for kw in SATURDAY_WORKERS)
    return False  # Domingo


def get_points(state: str, person_name: str, d: datetime) -> float:
    """
    Penalización según estado, persona y día de la semana.
    FLEX_WEEKDAY_WORKERS L-V: solo penaliza ausencia total (MISSING).
    Sábados y todos los demás: scoring estándar.
    """
    low = person_name.strip().lower()
    if any(kw in low for kw in FLEX_WEEKDAY_WORKERS) and d.weekday() < 5:
        return POINTS["MISSING"] if state == "MISSING" else 0.0
    return POINTS.get(state, 0.0)


# ── Excel ─────────────────────────────────────────────────────────────────────
def build_excel(
    people: list,
    states: dict[str, dict[int, str]],   # pid → {day_int → estado}
    year: int,
    month: int,
    days_in_month: int,
) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Resumen"

    # Congelar fila de encabezado
    ws.freeze_panes = "B2"

    thin    = Side(style="thin")
    border  = Border(left=thin, right=thin, top=thin, bottom=thin)
    bold    = Font(bold=True)

    fill_header      = PatternFill("solid", fgColor=COLOR_HEADER_BLUE)
    fill_map = {
        "ONTIME":  PatternFill("solid", fgColor=COLOR_GREEN),
        "LATE":    PatternFill("solid", fgColor=COLOR_YELLOW),
        "OUT":     PatternFill("solid", fgColor=COLOR_DARK_YELLOW),
        "MISSING": PatternFill("solid", fgColor=COLOR_PASTEL_RED),
    }

    # ── Fila 1: encabezados ──────────────────────────────────────────────────
    # Columna 1 = Nombre, columnas 2-32 = días 1-31, columna 33 = Total
    headers = ["Nombre"] + [str(d) for d in range(1, 32)] + ["Total"]
    for col, h in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.fill   = fill_header
        cell.font   = bold
        cell.border = border

    # ── Filas de datos ───────────────────────────────────────────────────────
    for row_idx, p in enumerate(people, start=2):
        pid  = str(p.get("id", ""))
        name = p.get("preferredName", "?")

        # Columna Nombre
        cell = ws.cell(row=row_idx, column=1, value=name)
        cell.border = border

        for d in range(1, 32):
            col = d + 1
            cell = ws.cell(row=row_idx, column=col)
            cell.border = border

            if d > days_in_month:
                continue  # mes corto: dejar vacío

            if not is_workday(datetime(year, month, d), name):
                continue  # fin de semana: vacío, no penaliza

            state = states.get(pid, {}).get(d)
            if state is None:
                continue

            cell.value = get_points(state, name, datetime(year, month, d))
            cell.fill  = fill_map.get(state, PatternFill())

        # Columna Total (33): fórmula SUM sobre días 1-31 (columnas B a AF)
        total_cell = ws.cell(row=row_idx, column=33)
        total_cell.value  = f"=SUM(B{row_idx}:AF{row_idx})"
        total_cell.font   = bold
        total_cell.border = border

    # ── Auto-ajuste de columnas ──────────────────────────────────────────────
    for col in ws.columns:
        letter = get_column_letter(col[0].column)
        max_len = max((len(str(cell.value or "")) for cell in col), default=0)
        ws.column_dimensions[letter].width = max(max_len + 2, 4)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── Main ──────────────────────────────────────────────────────────────────────
def main() -> None:
    now_caracas = datetime.now(timezone.utc).astimezone(VET)

    # AUTO=true (scheduler, días 1-10): solo sale el primer día hábil del mes, para no caer en un feriado.
    if os.environ.get("AUTO", "").lower() == "true" and not primer_dia_habil_del_mes(now_caracas.date()):
        print(f"{now_caracas.date()}: no es el primer día hábil del mes — no hay resumen mensual.")
        return

    # Siempre mes anterior
    if now_caracas.month == 1:
        year, month = now_caracas.year - 1, 12
    else:
        year, month = now_caracas.year, now_caracas.month - 1

    days_in_month = monthrange(year, month)[1]

    # Límites del mes en VET (aware)
    month_start = VET.localize(datetime(year, month, 1, 0, 0, 0))
    next_month  = VET.localize(
        datetime(year if month < 12 else year + 1, month % 12 + 1, 1, 0, 0, 0)
    )
    cutoff_date = datetime(year, month, days_in_month)

    token = get_token(CLIENT_ID, CLIENT_SECRET)
    print("Token OK")

    people = [
        p for p in get_people(token, ORG_ID)
        if p.get("status") == "Joined"
        and (p.get("preferredName") or "").strip().lower() not in EXCLUDE_NAMES
    ]
    print(f"Personas activas: {len(people)}")

    # pid → {day_int → primera marca "In" del día}
    first_in: dict[str, dict[int, datetime]] = {str(p["id"]): {} for p in people}

    stop = False
    for page in range(MAX_PAGES):
        if stop:
            break

        items = get_time_entries_page(token, page * PAGE_SIZE, PAGE_SIZE, "time desc")
        if not items:
            break

        for e in items:
            if str(e.get("type", "")) != "In":
                continue

            # prefer_utc_fallback=True → empate: usar UTC→Caracas (igual que el .ps1 mensual)
            t = parse_time_smart(str(e.get("time", "")), prefer_utc_fallback=True)
            if not t:
                continue

            # Corte: cuando el tiempo ya es anterior al mes objetivo
            if t < month_start:
                stop = True
                break

            if t >= next_month:
                continue

            pid = str(e.get("personId", ""))
            if pid not in first_in:
                continue

            day = t.day
            if day not in first_in[pid] or t < first_in[pid][day]:
                first_in[pid][day] = t

    print("Entradas recolectadas")

    # ── Calcular estados por persona/día ──────────────────────────────────────
    states: dict[str, dict[int, str]] = {}
    for p in people:
        pid = str(p.get("id", ""))
        name_p = p.get("preferredName", "")
        states[pid] = {}
        for d in range(1, days_in_month + 1):
            if not is_workday(datetime(year, month, d), name_p):
                continue
            if d in first_in.get(pid, {}):
                cin   = first_in[pid][d]
                state = classify(cin.hour, cin.minute, name_p, date(year, month, d))
            else:
                state = "MISSING"
            states[pid][d] = state

    # ── Generar Excel ─────────────────────────────────────────────────────────
    month_name = MONTH_NAMES_ES[month]
    filename   = f"Asistencia_{year}-{month:02d}_{month_name}.xlsx"
    xlsx_bytes = build_excel(people, states, year, month, days_in_month)

    # Guardar en disco para que GitHub Actions lo suba como artifact
    out_path = os.path.join(os.path.dirname(__file__), filename)
    with open(out_path, "wb") as f:
        f.write(xlsx_bytes)
    print(f"Excel guardado: {out_path}")

    # ── Resumen para Discord (top 20 por total ascendente) ────────────────────
    scores: list[tuple[str, float]] = []
    for p in people:
        pid   = str(p.get("id", ""))
        name  = p.get("preferredName", "?")
        total = round(sum(
            get_points(s, name, datetime(year, month, d))
            for d, s in states.get(pid, {}).items()
        ), 2)
        scores.append((name, total))

    scores.sort(key=lambda x: x[1])
    top20 = scores[:20]

    msg  = f"Mes: {month_name.capitalize()} {year}\n"
    msg += f"Corte: {cutoff_date.strftime('%d-%m-%Y')}\n\n"
    msg += "TOTAL:\n" + "\n".join(f"{name}: {total}" for name, total in top20)

    send_discord_with_file("[ASISTENCIA] Resumen mensual", msg, xlsx_bytes, filename)
    print("Mensaje + Excel enviados a Discord. OK")

    # ── Escribir penalizaciones en SISTEMA_DATOS (Google Sheets) ──────────────
    if GSHEETS_SA_JSON and GSHEETS_SHEET_ID:
        try:
            _write_sistema_datos(scores, year, month)
        except Exception as exc:
            print(f"Advertencia: no se pudo escribir SISTEMA_DATOS: {exc}")


def _jibble_to_accounting(preferred_name: str) -> str | None:
    """Mapea preferredName de Jibble al nombre corto de contabilidad."""
    low = preferred_name.lower()
    for keyword, accounting_name in _JIBBLE_TO_ACCOUNTING:
        if keyword in low:
            return accounting_name
    return None


def _write_sistema_datos(
    scores: list[tuple[str, float]],
    year: int,
    month: int,
) -> None:
    """
    Escribe o actualiza la hoja 'SISTEMA_DATOS' en el Google Sheet
    con las penalizaciones de asistencia del mes procesado.

    Formato:
      Col A: Nombre (short name de contabilidad)
      Col B: Penalización (negativo o 0)
      Col C: Mes/año (ej: 03/2026)
    """
    import json as _json
    import gspread
    from google.oauth2.service_account import Credentials

    SCOPES = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    sa_info = _json.loads(GSHEETS_SA_JSON)
    creds   = Credentials.from_service_account_info(sa_info, scopes=SCOPES)
    gc      = gspread.authorize(creds)
    ss      = gc.open_by_key(GSHEETS_SHEET_ID)

    # Obtener o crear hoja SISTEMA_DATOS
    try:
        ws = ss.worksheet("SISTEMA_DATOS")
    except gspread.exceptions.WorksheetNotFound:
        ws = ss.add_worksheet("SISTEMA_DATOS", rows=20, cols=5)
        print("Hoja SISTEMA_DATOS creada.")

    # Construir mapa {accounting_name → penalty}
    penalty_map: dict[str, float] = {name: 0.0 for name in _SISTEMA_DATOS_ORDER}
    for jibble_name, total in scores:
        acc_name = _jibble_to_accounting(jibble_name)
        if acc_name and acc_name in penalty_map:
            penalty_map[acc_name] = round(total, 2)

    mes_label = f"{month:02d}/{year}"

    # Escribir: fila de header + 8 filas de MB
    header = [["Nombre", "Penalización", "Mes"]]
    rows   = [
        [name, penalty_map.get(name, 0.0), mes_label]
        for name in _SISTEMA_DATOS_ORDER
    ]
    all_rows = header + rows

    ws.clear()
    ws.update("A1", all_rows, value_input_option="USER_ENTERED")
    print(f"SISTEMA_DATOS actualizado: {mes_label} — {penalty_map}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        try:
            send_discord("[ASISTENCIA] ERROR (Resumen mensual)", f"Reporte mensual falló: {exc}")
        except Exception:
            pass
        sys.exit(1)
