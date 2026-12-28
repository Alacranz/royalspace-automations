"""
Invoice Generator — Royalspace Billing

Runs on day 1 of each month (via GitHub Actions).
For each active auto_invoice_buyer in config:
  1. Queries Ringba for the previous month's revenue
  2. Creates a Zoho Books invoice
  3. Sends the invoice via Zoho email
  4. Logs to Google Sheets "PAGOS 2026"

Sends a Discord summary to DISCORD_WEBHOOK_BILLING.

Required env vars:
  RINGBA_API_TOKEN, RINGBA_ACCOUNT_ID
  ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET, ZOHO_REFRESH_TOKEN
  GOOGLE_SERVICE_ACCOUNT_JSON, BILLING_SPREADSHEET_ID
  DISCORD_WEBHOOK_BILLING
"""
from __future__ import annotations

import calendar
import json
import os
import sys
from datetime import datetime, date, timedelta

import requests

import pytz

# ── Path setup ────────────────────────────────────────────────────────────────
_DIR  = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_DIR)
sys.path.insert(0, _ROOT)                              # for billing.* imports
sys.path.insert(0, os.path.join(_ROOT, "profit"))      # for common.* imports

from common.discord_client import send as discord_send  # noqa: E402
from billing.zoho_client import (                        # noqa: E402
    get_access_token, get_contact_id, get_contact_emails, create_invoice, send_invoice, list_invoices
)
from billing.ringba_buyer import get_buyer_revenue, get_month_utc_range, get_half_month_utc_range, find_buyer_data  # noqa: E402
from billing.payment_tracker import (                                # noqa: E402
    log_invoice, refresh_statuses,
    get_pending_state, set_pending_state, clear_pending_state,
)
from billing.zoho_crm import get_crm_token, upsert_contact, log_invoice_deal  # noqa: E402
from common.callgrid_client import (                                 # noqa: E402
    get_buyer_revenue as get_callgrid_buyer_revenue, merge_buyer_maps
)

EST = pytz.timezone("America/New_York")

MONTHS_EN = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}

MONTHS_ES = {
    1: "Enero", 2: "Febrero", 3: "Marzo", 4: "Abril",
    5: "Mayo", 6: "Junio", 7: "Julio", 8: "Agosto",
    9: "Septiembre", 10: "Octubre", 11: "Noviembre", 12: "Diciembre",
}


def prev_month(today: date) -> tuple[int, int]:
    """Returns (year, month) for the month before today."""
    if today.month == 1:
        return today.year - 1, 12
    return today.year, today.month - 1


def load_config() -> dict:
    path = os.path.join(_DIR, "config.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def month_key(year: int, month: int) -> str:
    """Returns 'YYYY-MM' string for a given year/month."""
    return f"{year:04d}-{month:02d}"


def label_range_es(from_ym: str, to_ym: str) -> str:
    """Returns Spanish label for a month range. E.g. 'Enero–Marzo 2026' or 'Marzo 2026'."""
    fy, fm = int(from_ym[:4]), int(from_ym[5:])
    ty, tm = int(to_ym[:4]), int(to_ym[5:])
    if from_ym == to_ym:
        return f"{MONTHS_ES[fm]} {fy}"
    if fy == ty:
        return f"{MONTHS_ES[fm]}–{MONTHS_ES[tm]} {fy}"
    return f"{MONTHS_ES[fm]} {fy} – {MONTHS_ES[tm]} {ty}"


def label_range_en(from_ym: str, to_ym: str) -> str:
    """Returns English label for a month range."""
    fy, fm = int(from_ym[:4]), int(from_ym[5:])
    ty, tm = int(to_ym[:4]), int(to_ym[5:])
    if from_ym == to_ym:
        return f"{MONTHS_EN[fm]} {fy}"
    if fy == ty:
        return f"{MONTHS_EN[fm]}–{MONTHS_EN[tm]} {fy}"
    return f"{MONTHS_EN[fm]} {fy} – {MONTHS_EN[tm]} {ty}"


def buyer_threshold(buyer: dict, default: float) -> float:
    """Mínimo para facturar: el del buyer si lo tiene (0 = sin mínimo), si no el general."""
    return buyer.get("invoice_threshold_usd", default)


def existing_invoice(token: str, org_id: str, contact_id: str, reference: str) -> str:
    """N° de la factura que ya tiene esa referencia (período), o "". Evita duplicar si se corre dos veces."""
    for inv in list_invoices(token, org_id, contact_id=contact_id):
        if inv.get("reference_number") == reference and inv.get("status") != "void":
            return inv.get("invoice_number", "")
    return ""


def month_already_processed(state: dict, current_ym: str) -> bool:
    """
    True si este mes ya se facturó o ya se sumó al acumulado del buyer.
    Sin esto, una segunda corrida del mismo mes sumaba doble (ClickDealer y MarketCall, jun-oct 2026).
    """
    return current_ym in (state.get("to_month"), state.get("last_invoice_month"))


def completed_weeks(today: date, since: date, lookback: int = 4) -> list[tuple[date, date]]:
    """Semanas lunes-domingo ya cerradas, de la más vieja a la más nueva, desde `since`."""
    monday = today - timedelta(days=today.weekday())
    weeks = [(monday - timedelta(days=7 * n), monday - timedelta(days=7 * n - 6)) for n in range(lookback, 0, -1)]
    return [w for w in weeks if w[0] >= since]


def _process_semi_monthly_buyer(
    *,
    buyer: dict,
    year: int,
    month: int,
    tz_name: str,
    today: date,
    invoice_date: str,
    threshold: float,
    ringba_token: str,
    ringba_acct: str,
    callgrid_key: str,
    callgrid_org: str,
    zoho_token: str,
    org_id: str,
    dry_run: bool,
    gsheets_creds: str,
    spreadsheet_id: str,
    crm_token,
    results: list[dict],
) -> None:
    """Genera dos facturas Zoho para un buyer semi-mensual: días 1-15 y 16-fin."""
    display       = buyer["discord_name"]
    ringba_sub_id = buyer["ringba_buyer_sub_id"]
    zoho_name     = buyer["zoho_contact_name"]
    item_name     = buyer.get("zoho_item_name", "Dental")
    do_send       = buyer.get("send_invoice", False)
    due_days      = buyer.get("due_days", 15)

    last_day = calendar.monthrange(year, month)[1]
    due_date_str = (today + timedelta(days=due_days)).strftime("%Y-%m-%d")

    try:
        contact_id     = get_contact_id(zoho_token, org_id, zoho_name)
        contact_emails = get_contact_emails(zoho_token, org_id, contact_id)
        print(f"  [Zoho] Contact ID: {contact_id} | Emails: {len(contact_emails)} address(es)")
    except Exception as e:
        print(f"  [ERROR] Zoho contact: {e}")
        for tag in [f"1-15", f"16-{last_day}"]:
            results.append({"buyer": f"{display} ({tag})", "status": f"ERROR: {e}", "revenue": 0.0, "invoice": ""})
        return

    halves = [
        (1,  1,        15,       f"{MONTHS_EN[month]} 1-15 {year}",           f"{MONTHS_ES[month]} 1-15 {year}"),
        (2,  16,       last_day, f"{MONTHS_EN[month]} 16-{last_day} {year}",  f"{MONTHS_ES[month]} 16-{last_day} {year}"),
    ]

    for half_num, d_start, d_end, label_en, label_es in halves:
        tag = f"{d_start}-{d_end}"
        print(f"\n  [{display}] Período {half_num}/2: {label_en}")

        h_start, h_end = get_half_month_utc_range(year, month, half_num, tz_name)
        half_map   = get_buyer_revenue(ringba_token, ringba_acct, h_start, h_end, verbose=True)

        if callgrid_key and callgrid_org:
            try:
                callgrid_half = get_callgrid_buyer_revenue(
                    callgrid_key, callgrid_org, date(year, month, d_start), date(year, month, d_end)
                )
                half_map = merge_buyer_maps(half_map, callgrid_half)
            except Exception as e:
                print(f"  [CallGrid] Error (usando solo Ringba): {e}")

        buyer_data = find_buyer_data(half_map, ringba_sub_id)
        revenue    = buyer_data["revenue"] if buyer_data else 0.0
        print(f"  Revenue: ${revenue:,.2f}")

        if revenue <= 0:
            print(f"  [Skip] Revenue $0 — no invoice")
            results.append({"buyer": f"{display} ({tag})", "status": "REVENUE $0", "revenue": 0.0, "invoice": ""})
            continue

        if threshold > 0 and revenue < threshold:
            print(f"  [Skip] ${revenue:,.2f} below threshold ${threshold:,.0f}")
            results.append({"buyer": f"{display} ({tag})", "status": f"BAJO UMBRAL ${revenue:,.2f}", "revenue": revenue, "invoice": ""})
            continue

        try:
            prev = existing_invoice(zoho_token, org_id, contact_id, f"Royalspace — {label_en}")
            if prev:
                print(f"  [Skip] {label_en} ya está facturado en {prev}")
                results.append({"buyer": f"{display} ({tag})", "status": "YA FACTURADO", "revenue": revenue, "invoice": prev})
                continue

            invoice = create_invoice(
                token=zoho_token,
                org_id=org_id,
                contact_id=contact_id,
                invoice_date=invoice_date,
                due_date=due_date_str,
                line_items=[{
                    "name":        item_name,
                    "description": f"Dental calls — {label_en}",
                    "quantity":    1,
                    "rate":        round(revenue, 2),
                }],
                reference_number=f"Royalspace — {label_en}",
            )
            inv_number = invoice.get("invoice_number", "INV-??????")
            inv_id     = invoice.get("invoice_id", "")
            print(f"  [Zoho] Invoice created: {inv_number}")

            if dry_run:
                print(f"  [DRY RUN] Skipping email send for {inv_number}")
            elif not do_send:
                print(f"  [Info] send_invoice=false — draft only")
            else:
                send_invoice(zoho_token, org_id, inv_id, contact_emails)
                print(f"  [Zoho] Sent to {len(contact_emails)} recipient(s)")

            log_invoice(
                spreadsheet_id=spreadsheet_id,
                creds_json=gsheets_creds,
                buyer_name=display,
                billed_month=label_es,
                revenue=revenue,
                invoice_number=inv_number,
                invoice_date=invoice_date,
                due_date=due_date_str,
            )

            if crm_token:
                try:
                    acct_id = upsert_contact(crm_token, display, buyer.get("category", ""))
                    log_invoice_deal(
                        token=crm_token,
                        account_id=acct_id,
                        invoice_number=inv_number,
                        buyer_name=display,
                        billed_month=label_es,
                        revenue=revenue,
                        due_date=due_date_str,
                    )
                except Exception as e:
                    print(f"  [CRM] Error: {e}")

            results.append({"buyer": f"{display} ({tag})", "status": "OK", "revenue": revenue, "invoice": inv_number})

        except requests.HTTPError as e:
            msg = f"HTTP {e.response.status_code}"
            print(f"  [ERROR] {msg}")
            results.append({"buyer": f"{display} ({tag})", "status": f"ERROR: {msg}", "revenue": revenue, "invoice": ""})
        except Exception as e:
            print(f"  [ERROR] {e}")
            results.append({"buyer": f"{display} ({tag})", "status": f"ERROR: {e}", "revenue": revenue, "invoice": ""})


def run() -> None:
    config    = load_config()
    org_id    = config["zoho_org_id"]
    tz_name   = config.get("timezone", "America/New_York")
    threshold = config.get("invoice_threshold_usd", 0)
    weekly    = os.environ.get("BILLING_MODE", "monthly") == "weekly"
    buyers    = [b for b in config["auto_invoice_buyers"]
                 if b.get("active", True) and (b.get("billing_frequency") == "weekly") == weekly]

    # ── Secrets ───────────────────────────────────────────────────────────────
    ringba_token    = os.environ["RINGBA_API_TOKEN"]
    ringba_acct     = os.environ["RINGBA_ACCOUNT_ID"]
    callgrid_key    = os.environ.get("CALLGRID_API_KEY", "")
    callgrid_org    = os.environ.get("CALLGRID_ORG_ID", "")
    zoho_client_id  = os.environ["ZOHO_CLIENT_ID"]
    zoho_secret     = os.environ["ZOHO_CLIENT_SECRET"]
    zoho_refresh    = os.environ["ZOHO_REFRESH_TOKEN"]
    gsheets_creds   = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
    spreadsheet_id  = os.environ["BILLING_SPREADSHEET_ID"]
    discord_webhook = os.environ["DISCORD_WEBHOOK_BILLING"]
    dry_run         = os.environ.get("DRY_RUN", "false").lower() == "true"

    if dry_run:
        print("  *** DRY RUN — facturas se crean en Zoho pero NO se envian ***")

    if weekly:
        run_weekly(
            buyers=buyers, org_id=org_id, dry_run=dry_run,
            ringba_token=ringba_token, ringba_acct=ringba_acct,
            callgrid_key=callgrid_key, callgrid_org=callgrid_org,
            zoho_creds=(zoho_client_id, zoho_secret, zoho_refresh),
            gsheets_creds=gsheets_creds, spreadsheet_id=spreadsheet_id,
            discord_webhook=discord_webhook, today=datetime.now(EST).date(),
        )
        return

    # ── Previous month ─────────────────────────────────────────────────────────
    today        = datetime.now(pytz.timezone(tz_name)).date()
    year, month  = prev_month(today)
    current_ym   = month_key(year, month)   # "2026-03"
    invoice_date = today.strftime("%Y-%m-%d")

    print(f"\n[Invoice Generator] Processing month: {current_ym}")

    start_utc, end_utc = get_month_utc_range(year, month, tz_name)
    print(f"  Ringba range: {start_utc.strftime('%Y-%m-%d')} → {end_utc.strftime('%Y-%m-%d')} UTC")

    # ── Fetch Ringba data for previous month ───────────────────────────────────
    print("\n[Ringba] Fetching buyer revenue...")
    buyer_map = get_buyer_revenue(ringba_token, ringba_acct, start_utc, end_utc, verbose=True)

    if callgrid_key and callgrid_org:
        try:
            print("[CallGrid] Fetching buyer revenue...")
            last_day = calendar.monthrange(year, month)[1]
            callgrid_map = get_callgrid_buyer_revenue(
                callgrid_key, callgrid_org, date(year, month, 1), date(year, month, last_day)
            )
            buyer_map = merge_buyer_maps(buyer_map, callgrid_map)
        except Exception as e:
            print(f"  [CallGrid] Error (usando solo Ringba): {e}")

    # ── Zoho access token ──────────────────────────────────────────────────────
    print("\n[Zoho] Getting access token...")
    zoho_token = get_access_token(zoho_client_id, zoho_secret, zoho_refresh)
    print("  [Zoho] Token OK")

    # ── Zoho CRM token ─────────────────────────────────────────────────────────
    crm_token = None
    if os.environ.get("ZOHO_REFRESH_TOKEN_CRM"):
        try:
            crm_token = get_crm_token()
            print("  [CRM] Token OK")
        except Exception as e:
            print(f"  [CRM] Token error (skipping CRM sync): {e}")

    # ── Process each buyer ─────────────────────────────────────────────────────
    results = []

    for buyer in buyers:
        ringba_sub_id = buyer["ringba_buyer_sub_id"]
        zoho_name     = buyer["zoho_contact_name"]
        item_name     = buyer.get("zoho_item_name", "Dental")
        display       = buyer["discord_name"]
        do_send       = buyer.get("send_invoice", False)
        due_days      = buyer.get("due_days", config.get("invoice_due_days", 15))
        frequency     = buyer.get("billing_frequency", 1)  # 1=monthly, 2=bimonthly

        print(f"\n[{display}] Processing (freq={frequency}, due={due_days}d)...")

        # ── Semi-monthly buyers: 2 facturas por mes (1-15 y 16-fin) ───────────
        if frequency == "semi_monthly":
            _process_semi_monthly_buyer(
                buyer=buyer, year=year, month=month, tz_name=tz_name,
                today=today, invoice_date=invoice_date, threshold=buyer_threshold(buyer, threshold),
                ringba_token=ringba_token, ringba_acct=ringba_acct,
                callgrid_key=callgrid_key, callgrid_org=callgrid_org,
                zoho_token=zoho_token, org_id=org_id, dry_run=dry_run,
                gsheets_creds=gsheets_creds, spreadsheet_id=spreadsheet_id,
                crm_token=crm_token, results=results,
            )
            continue

        # ── Load pending state from Google Sheets ──────────────────────────────
        state = get_pending_state(spreadsheet_id, gsheets_creds, display)
        pending_revenue    = state["pending_revenue"]
        pending_from       = state["from_month"]    # "" or "YYYY-MM"
        months_accumulated = state["months_accumulated"]
        min_invoice        = buyer_threshold(buyer, threshold)

        if month_already_processed(state, current_ym):
            print(f"  [Skip] {current_ym} ya fue procesado para {display} — no se suma ni se factura otra vez")
            results.append({"buyer": display, "status": "YA PROCESADO", "revenue": pending_revenue, "invoice": ""})
            continue

        # ── Get current month Ringba revenue ───────────────────────────────────
        buyer_data = find_buyer_data(buyer_map, ringba_sub_id)
        if buyer_data:
            current_revenue = buyer_data["revenue"]
            calls           = buyer_data["calls"]
            conversions     = buyer_data["conversions"]
        else:
            current_revenue = 0.0
            calls = conversions = 0
            print(f"  [Warning] No Ringba data for sub_id='{ringba_sub_id}'")

        # ── Accumulate ─────────────────────────────────────────────────────────
        total_revenue       = pending_revenue + current_revenue
        new_from            = pending_from if pending_from else current_ym
        new_months          = months_accumulated + 1

        print(f"  Pending: ${pending_revenue:,.2f} | Current: ${current_revenue:,.2f} | Total: ${total_revenue:,.2f}")
        print(f"  Range: {new_from} → {current_ym} ({new_months} month(s))")

        # ── Check if it's time to invoice ──────────────────────────────────────
        # Bimensual: only attempt invoice when months_accumulated+1 is multiple of frequency
        frequency_met = (new_months % frequency == 0)
        threshold_met = (min_invoice <= 0 or total_revenue >= min_invoice)

        if not frequency_met:
            print(f"  [Skip] Frequency not met ({new_months}/{frequency} months) — accumulating")
            set_pending_state(
                spreadsheet_id, gsheets_creds, display,
                total_revenue, new_from, current_ym, new_months,
                state["last_invoice_month"],
            )
            results.append({"buyer": display, "status": f"ACUMULANDO ({new_months}/{frequency} meses)", "revenue": total_revenue, "invoice": ""})
            continue

        if total_revenue <= 0:
            print(f"  [Skip] Total revenue is $0 — nothing to invoice")
            results.append({"buyer": display, "status": "REVENUE $0", "revenue": 0.0, "invoice": ""})
            continue

        if not threshold_met:
            print(f"  [Skip] Total ${total_revenue:,.2f} below threshold ${min_invoice:,.2f} — accumulating")
            set_pending_state(
                spreadsheet_id, gsheets_creds, display,
                total_revenue, new_from, current_ym, new_months,
                state["last_invoice_month"],
            )
            results.append({"buyer": display, "status": f"ACUMULANDO ${total_revenue:,.2f} / ${min_invoice:,.0f}", "revenue": total_revenue, "invoice": ""})
            continue

        # ── Build invoice labels ───────────────────────────────────────────────
        period_label_es = label_range_es(new_from, current_ym)
        period_label_en = label_range_en(new_from, current_ym)
        due_dt          = today + timedelta(days=due_days)
        due_date_str    = due_dt.strftime("%Y-%m-%d")

        print(f"  Invoicing: ${total_revenue:,.2f} | Period: {period_label_en} | Due: {due_date_str}")

        try:
            contact_id     = get_contact_id(zoho_token, org_id, zoho_name)
            contact_emails = get_contact_emails(zoho_token, org_id, contact_id)
            print(f"  [Zoho] Contact ID: {contact_id} | Emails: {len(contact_emails)} address(es)")

            reference = f"Royalspace — {period_label_en}"
            prev = existing_invoice(zoho_token, org_id, contact_id, reference)
            if prev:
                print(f"  [Skip] {period_label_en} ya está facturado en {prev}")
                results.append({"buyer": display, "status": "YA FACTURADO", "revenue": total_revenue, "invoice": prev})
                continue

            line_items = [{
                "name":        item_name,
                "description": f"{buyer.get('service_label', 'Dental calls')} — {period_label_en}",
                "quantity":    1,
                "rate":        round(total_revenue, 2),
            }]

            invoice = create_invoice(
                token=zoho_token,
                org_id=org_id,
                contact_id=contact_id,
                invoice_date=invoice_date,
                due_date=due_date_str,
                line_items=line_items,
                reference_number=reference,
            )
            invoice_number = invoice.get("invoice_number", "INV-??????")
            invoice_id     = invoice.get("invoice_id", "")
            print(f"  [Zoho] Invoice created: {invoice_number}")

            if dry_run:
                print(f"  [DRY RUN] Skipping email send for {invoice_number}")
            elif not do_send:
                print(f"  [Info] send_invoice=false — invoice created as draft, not emailed")
            else:
                send_invoice(zoho_token, org_id, invoice_id, contact_emails)
                print(f"  [Zoho] Invoice sent to {len(contact_emails)} recipient(s)")

            log_invoice(
                spreadsheet_id=spreadsheet_id,
                creds_json=gsheets_creds,
                buyer_name=display,
                billed_month=period_label_es,
                revenue=total_revenue,
                invoice_number=invoice_number,
                invoice_date=invoice_date,
                due_date=due_date_str,
            )

            # ── CRM: upsert contact + create deal ─────────────────────────────
            if crm_token:
                try:
                    category   = buyer.get("category", "")
                    account_id = upsert_contact(crm_token, display, category)
                    log_invoice_deal(
                        token=crm_token,
                        account_id=account_id,
                        invoice_number=invoice_number,
                        buyer_name=display,
                        billed_month=period_label_es,
                        revenue=total_revenue,
                        due_date=due_date_str,
                    )
                except Exception as e:
                    print(f"  [CRM] Error logging deal: {e}")

            # Reset pending state — next cycle starts fresh
            clear_pending_state(spreadsheet_id, gsheets_creds, display, current_ym)

            results.append({
                "buyer":   display,
                "status":  "OK",
                "revenue": total_revenue,
                "invoice": invoice_number,
            })

        except requests.HTTPError as e:
            msg = f"HTTP {e.response.status_code}"
            print(f"  [ERROR] {msg}")
            results.append({"buyer": display, "status": f"ERROR: {msg}", "revenue": total_revenue, "invoice": ""})
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            print(f"  [ERROR] {msg}")
            results.append({"buyer": display, "status": f"ERROR: {msg}", "revenue": total_revenue, "invoice": ""})

    # ── Refresh invoice statuses in Sheet (PENDIENTE → VENCIDO if overdue) ────
    print("\n[Sheets] Refreshing invoice statuses...")
    try:
        refresh_statuses(spreadsheet_id, gsheets_creds)
    except Exception as e:
        print(f"  [Sheets] refresh_statuses failed: {e}")

    # ── Discord summary ────────────────────────────────────────────────────────
    _send_discord_summary(discord_webhook, current_ym, invoice_date, results)

    print("\n[Invoice Generator] Done.")


def run_weekly(
    *,
    buyers: list[dict],
    org_id: str,
    dry_run: bool,
    ringba_token: str,
    ringba_acct: str,
    callgrid_key: str,
    callgrid_org: str,
    zoho_creds: tuple[str, str, str],
    gsheets_creds: str,
    spreadsheet_id: str,
    discord_webhook: str,
    today: date,
) -> None:
    """
    Facturas en borrador de los buyers que pagan por semana (lunes-domingo, hora del Este).
    Revisa las últimas 4 semanas cerradas y crea solo las que falten, por si un lunes no corrió.
    Si CallGrid falla no factura: con Ringba solo, el monto saldría incompleto.
    """
    if not buyers:
        print("[Weekly] Ningún buyer semanal activo")
        return
    print("\n[Zoho] Getting access token...")
    zoho_token = get_access_token(*zoho_creds)
    results: list[dict] = []
    maps: dict[tuple[date, date], dict] = {}

    def week_map(start: date, end: date) -> dict:
        if (start, end) not in maps:
            start_utc = EST.localize(datetime(start.year, start.month, start.day)).astimezone(pytz.utc)
            end_utc = EST.localize(datetime(end.year, end.month, end.day, 23, 59, 59)).astimezone(pytz.utc)
            ringba = get_buyer_revenue(ringba_token, ringba_acct, start_utc, end_utc)
            maps[(start, end)] = merge_buyer_maps(
                ringba, get_callgrid_buyer_revenue(callgrid_key, callgrid_org, start, end))
        return maps[(start, end)]

    for buyer in buyers:
        display = buyer["discord_name"]
        contact_id = ""
        for start, end in completed_weeks(today, date.fromisoformat(buyer["weekly_since"])):
            label = f"{start:%d/%m}-{end:%d/%m/%Y}"
            name = f"{display} {label[:11]}"
            label_en = f"{MONTHS_EN[start.month]} {start.day} to {MONTHS_EN[end.month]} {end.day} {end.year}"
            reference = f"Royalspace — {label_en}"
            revenue = 0.0
            try:
                contact_id = contact_id or get_contact_id(zoho_token, org_id, buyer["zoho_contact_name"])
                prev = existing_invoice(zoho_token, org_id, contact_id, reference)
                if prev:
                    print(f"  [Skip] {display} {label} ya está facturado en {prev}")
                    continue
                data = find_buyer_data(week_map(start, end), buyer["ringba_buyer_sub_id"])
                revenue = round(data["revenue"], 2) if data else 0.0
                print(f"  [{display}] {label}: ${revenue:,.2f}")
                if revenue <= 0:
                    continue
                if revenue < buyer_threshold(buyer, 0):
                    results.append({"buyer": name, "status": "BAJO UMBRAL", "revenue": revenue, "invoice": ""})
                    continue
                due = max(end + timedelta(days=buyer.get("due_days", 14)), today)
                invoice = create_invoice(
                    token=zoho_token, org_id=org_id, contact_id=contact_id,
                    invoice_date=today.isoformat(), due_date=due.isoformat(),
                    line_items=[{
                        "name": buyer.get("zoho_item_name", "Dental"),
                        "description": f"{buyer.get('service_label', 'Dental calls')} — {label_en}",
                        "quantity": 1, "rate": revenue,
                    }],
                    reference_number=reference,
                )
                number = invoice.get("invoice_number", "INV-??????")
                if buyer.get("send_invoice", False) and not dry_run:
                    send_invoice(zoho_token, org_id, invoice["invoice_id"], get_contact_emails(zoho_token, org_id, contact_id))
                log_invoice(
                    spreadsheet_id=spreadsheet_id, creds_json=gsheets_creds, buyer_name=display,
                    billed_month=f"Semana {label}", revenue=revenue, invoice_number=number,
                    invoice_date=today.isoformat(), due_date=due.isoformat(),
                )
                results.append({"buyer": name, "status": "OK", "revenue": revenue, "invoice": number})
            except Exception as e:
                print(f"  [ERROR] {display} {label}: {e}")
                results.append({"buyer": name, "status": f"ERROR: {type(e).__name__}", "revenue": revenue, "invoice": ""})

    if results:
        _send_discord_summary(discord_webhook, month_key(today.year, today.month), today.isoformat(), results)
    if any(r["status"].startswith("ERROR") for r in results):
        raise SystemExit("[Weekly] Hubo errores; revisar antes de la próxima corrida")
    print("\n[Weekly] Done.")


def _send_discord_summary(
    webhook: str,
    current_ym: str,
    invoice_date: str,
    results: list[dict],
) -> None:
    def fmt_date(d: str) -> str:
        return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m/%Y")

    fy, fm = int(current_ym[:4]), int(current_ym[5:])
    period_label = f"{MONTHS_ES[fm]} {fy}"

    lines = [
        f"FACTURACION — {period_label}",
        f"Fecha ejecucion: {fmt_date(invoice_date)}",
        "",
        f"{'Buyer':<22} {'Total':>10}  {'Factura':<14} {'Estado'}",
        "-" * 65,
    ]
    for r in results:
        rev = f"${r['revenue']:>9,.2f}" if r["revenue"] else f"{'—':>10}"
        inv = r["invoice"] or "—"
        lines.append(f"{r['buyer']:<22} {rev}  {inv:<14} {r['status']}")

    msg = "```\n" + "\n".join(lines) + "\n```"
    discord_send(webhook, msg)
    print("\n[Discord] Summary sent")


if __name__ == "__main__":
    run()
