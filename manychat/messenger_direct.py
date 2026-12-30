"""
Messenger directo con Meta (sin ManyChat).

Meta llama a /messenger/webhook con cada mensaje de las páginas conectadas a la app.
Usa el MISMO cerebro que /chat (responder() de main.py), así que las reglas del bot no cambian.

Modo por página (variable MESSENGER_MODE, JSON {page_id: modo}; por defecto "observar"):
  observar  → solo registra que llegó el mensaje (sin texto). No responde. Sirve para probar,
              sin tocar ManyChat, si Meta entrega mensajes de pacientes que no son admins.
  responder → contesta con la IA. Usar SOLO cuando ManyChat ya no esté respondiendo en esa página
              (si no, la persona recibe dos respuestas).

Reglas para no arriesgar la página (política de Messenger):
  - Solo responde a mensajes de la persona (messaging_type RESPONSE, dentro de las 24 h). No envía nada
    por su cuenta todavía (los recordatorios vendrán aparte y solo dentro de las 24 h).
  - Una sola respuesta por mensaje: ignora reenvíos de Meta (dedupe por mid), ecos y lecturas.
  - Responde a 200 de inmediato y procesa en segundo plano (Meta exige respuesta rápida; los bots
    automáticos deben contestar en < 30 s).
  - Si la persona pide que no le escriban (opt-out), esa conversación queda en pausa.
  - Verifica la firma X-Hub-Signature-256 con el App Secret: nadie más puede inyectar mensajes.
  - MESSENGER_AVISO (opcional): texto que se manda una vez al inicio de cada conversación
    (p. ej. aviso de atención automatizada donde la ley lo exija, como California).

Variables (Railway, servicio royalspace-automations):
  META_APP_SECRET         App Secret de la app de Meta
  MESSENGER_VERIFY_TOKEN  texto cualquiera que también se pone en el panel de Meta
  MESSENGER_PAGE_TOKENS   JSON {"<page_id>": "<page access token>"}
  MESSENGER_MODE          JSON {"<page_id>": "observar" | "responder"}
  MESSENGER_AVISO         opcional
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import threading
import time

import requests
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

try:
    from manychat import plumbing  # nicho plomería por página (MESSENGER_NICHO)
except ImportError:
    import plumbing
from fastapi.responses import PlainTextResponse

router = APIRouter()
GRAPH = f"https://graph.facebook.com/{os.environ.get('META_API_VERSION') or 'v25.0'}"
_cfg: dict = {}


def _abierto(page_id: str = "") -> bool:
    """¿Está abierto el horario del nicho de esta página? (plomería tiene su propio horario)"""
    nicho = plumbing.nicho_de_pagina(page_id) if page_id else "dental"
    try:
        return _cfg["abierto"](nicho=nicho)
    except TypeError:
        return _cfg["abierto"]()


def _algo_abierto() -> bool:
    return _abierto("") or any(_abierto(p) for p in PAGINAS if _es_plumbing(p))


def configurar(responder, chat_request, get_conn, detectar_idioma=None, abierto=None, proxima_apertura=None,
               aviso_feriado=None, es_baja=None, sin_respuesta=None, moderar=None, recordatorio_zip=None, pedir_zip=None) -> None:
    _cfg.update(pedir_zip=pedir_zip, moderar=moderar, recordatorio_zip=recordatorio_zip, responder=responder, chat_request=chat_request, get_conn=get_conn,
                sin_respuesta=sin_respuesta or (lambda texto: False),
                detectar_idioma=detectar_idioma, abierto=abierto or (lambda: True),
                proxima_apertura=proxima_apertura or (lambda lang="es": "mañana"),
                aviso_feriado=aviso_feriado or (lambda lang="es": ""), es_baja=es_baja or (lambda texto: False))
    threading.Thread(target=_revisar_tokens, daemon=True).start()
    with get_conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS fb_eventos (
            mid TEXT PRIMARY KEY, page_id TEXT, psid_hash TEXT, ts INTEGER,
            es_admin_test INTEGER DEFAULT 0, accion TEXT)""")
        _purgar(c)
        c.execute("""CREATE TABLE IF NOT EXISTS fb_estado (
            page_id TEXT, psid TEXT, pausado INTEGER DEFAULT 0, avisado INTEGER DEFAULT 0,
            PRIMARY KEY (page_id, psid))""")
        for col in ("ult_usuario INTEGER DEFAULT 0", "recordatorios INTEGER DEFAULT 0", "idioma TEXT DEFAULT 'es'", "otra_app INTEGER DEFAULT 0", "tarjeta INTEGER DEFAULT 0",
                    "avisar INTEGER DEFAULT 0", "reintento INTEGER DEFAULT 0", "reintento_env INTEGER DEFAULT 0"):
            try:
                c.execute(f"ALTER TABLE fb_estado ADD COLUMN {col}")
            except Exception:
                pass  # ya existe
        # Una vez (2026-12-09): el esquema viejo tenía 3 recordatorios; quien ya los recibió todos queda como
        # terminado en el esquema nuevo de 9 (para no mandarle otro "del día siguiente").
        c.execute("CREATE TABLE IF NOT EXISTS fb_sistema (clave TEXT PRIMARY KEY, valor TEXT, ts INTEGER)")
        # Una vez (2026-12-11): al activar message_echoes, los mensajes automáticos de Meta marcaron ~200 chats como
        # "de otra app" y el bot dejó de contestarles. Se liberan todos (ManyChat no está en uso).
        if not c.execute("SELECT 1 FROM fb_sistema WHERE clave='liberar_otra_app_v1'").fetchone():
            c.execute("UPDATE fb_estado SET otra_app = 0 WHERE otra_app > 0")
            c.execute("INSERT INTO fb_sistema VALUES ('liberar_otra_app_v1', '2026-12-11', ?)", (int(time.time()),))
        if not c.execute("SELECT 1 FROM fb_sistema WHERE clave='recordatorios_v2'").fetchone():
            c.execute("UPDATE fb_estado SET recordatorios = ? WHERE recordatorios >= 3", (N_RECORDATORIOS,))
            c.execute("INSERT INTO fb_sistema VALUES ('recordatorios_v2', '2026-12-09', ?)", (int(time.time()),))
        # Una vez (2026-12-29): de 3 a 4 pasos en dental. Quien ya terminó (o los cortó) sigue sin recibir más, y a quien
        # solo le faltaba el del día siguiente le queda solo ese.
        if not c.execute("SELECT 1 FROM fb_sistema WHERE clave='recordatorios_v3'").fetchone():
            c.execute("UPDATE fb_estado SET recordatorios = ? WHERE recordatorios >= 3", (N_RECORDATORIOS,))
            for pid, in c.execute("SELECT DISTINCT page_id FROM fb_estado").fetchall():
                if not _es_plumbing(pid):
                    c.execute("UPDATE fb_estado SET recordatorios = 3 WHERE recordatorios = 2 AND page_id = ?", (pid,))
            c.execute("INSERT INTO fb_sistema VALUES ('recordatorios_v3', '2026-12-29', ?)", (int(time.time()),))
    threading.Thread(target=_bucle_recordatorios, daemon=True).start()
    threading.Thread(target=_bucle_humano, daemon=True).start()
    threading.Thread(target=_bucle_oficina, daemon=True).start()
    threading.Thread(target=_inventario_y_limpieza, daemon=True).start()
    threading.Thread(target=_crear_etiquetas_base, daemon=True).start()
    threading.Thread(target=_bucle_unificar_etiquetas, daemon=True).start()
    threading.Thread(target=_rehacer_idiomas, daemon=True).start()
    threading.Thread(target=_rescate_zip, daemon=True).start()


_ultima_purga = [0.0]
_BORRAR = re.compile(r"\b(delete my data|borrar? mis datos|elimin(a|ar) mis datos)\b", re.I)


def _purgar(c) -> None:
    """Política de privacidad: el historial se guarda máximo 90 días."""
    for sql, args in (("DELETE FROM messages WHERE created_at < datetime('now', '-90 days')", ()),
                      ("DELETE FROM fb_eventos WHERE ts < ?", (int(time.time()) - 90 * 86400,)),
                      ("DELETE FROM fb_humano WHERE ts < ?", (int(time.time()) - 7 * 86400,)),
                      ("DELETE FROM fb_avisos_feriado WHERE ts < ?", (int(time.time()) - 7 * 86400,))):
        try:
            c.execute(sql, args)
        except Exception:
            pass  # tabla todavía no creada (primer arranque)
    _ultima_purga[0] = time.time()


def _tokens() -> dict:
    """Tokens de página: los obtenidos con META_USER_TOKEN (guardados en la base) mandan sobre la variable."""
    t = dict(_json_env("MESSENGER_PAGE_TOKENS"))
    try:
        with _cfg["get_conn"]() as c:
            t.update({str(p): tok for p, tok in c.execute("SELECT page_id, token FROM fb_tokens").fetchall()})
    except Exception:
        pass
    return t


def _token(page_id: str) -> str | None:
    return _tokens().get(page_id)


def _tokens_desde_usuario() -> None:
    """META_USER_TOKEN (de Graph API Explorer) → token de usuario de larga duración → tokens de página que no
    vencen, con todos los permisos que tenga el usuario. Se guardan en la base (volumen), nunca en el log."""
    ut = (os.environ.get("META_USER_TOKEN") or "").strip()
    if not ut:
        return
    app_id = os.environ.get("META_APP_ID") or "1147303537768031"
    try:
        r = requests.get(f"{GRAPH}/oauth/access_token", timeout=15, params={
            "grant_type": "fb_exchange_token", "client_id": app_id,
            "client_secret": os.environ.get("META_APP_SECRET", ""), "fb_exchange_token": ut})
        largo = (r.json() or {}).get("access_token") or ut
        r = requests.get(f"{GRAPH}/me/accounts", timeout=15,
                         params={"access_token": largo, "fields": "id,name,access_token", "limit": 100})
        d = r.json() or {}
        if r.status_code != 200:
            print(f"[messenger] META_USER_TOKEN no sirvió: {str(d.get('error', {}).get('message', ''))[:150]}", flush=True)
            _estado_sistema("meta_user_token", "vencido o inválido")
            return
        _estado_sistema("meta_user_token", "ok")
        nuestras = set(_json_env("MESSENGER_PAGE_PHONES")) | set(_json_env("MESSENGER_PAGE_TOKENS"))
        n = 0
        with _cfg["get_conn"]() as c:
            c.execute("CREATE TABLE IF NOT EXISTS fb_tokens (page_id TEXT PRIMARY KEY, token TEXT, ts INTEGER)")
            for p in d.get("data", []):
                if str(p.get("id")) in nuestras and p.get("access_token"):
                    c.execute("INSERT OR REPLACE INTO fb_tokens (page_id, token, ts) VALUES (?,?,?)",
                              (str(p["id"]), p["access_token"], int(time.time())))
                    n += 1
        print(f"[messenger] tokens de página renovados desde META_USER_TOKEN: {n} de {len(nuestras)}", flush=True)
    except Exception as e:
        print(f"[messenger] error al renovar tokens: {type(e).__name__}", flush=True)


# ── Limpieza de etiquetas de la bandeja (inventario y borrado SOLO con lista aprobada por Edwar) ──
ETIQUETAS_DENTAL = {"Sugerir zip", "Pide humano", "Fuera de horario", "Medicaid", "Fuera de USA", "Urgencia / dolor",
                    "Alto valor", "Español", "Inglés", "No conecta"}
ETIQUETAS_NUESTRAS = ETIQUETAS_DENTAL | plumbing.ETIQUETAS


def _es_plumbing(page_id: str) -> bool:
    return plumbing.nicho_de_pagina(page_id) == plumbing.NICHO_PLUMBING


def _etiquetas_base(page_id: str) -> set:
    return plumbing.ETIQUETAS if _es_plumbing(page_id) else ETIQUETAS_DENTAL


_lista_incompleta: dict = {}  # page_id -> True si la última lectura de etiquetas falló a medias


def _etiquetas_de(page_id: str) -> list[dict]:
    token, out, url = _token(page_id), [], f"{GRAPH}/me/custom_labels"
    params = {"access_token": token, "fields": "page_label_name", "limit": 100}
    _lista_incompleta[page_id] = not token
    while url and token:
        try:
            r = requests.get(url, params=params, timeout=15)
            d = r.json() or {}
        except Exception as e:
            print(f"[messenger] etiquetas {page_id}: {type(e).__name__}", flush=True)
            _lista_incompleta[page_id] = True
            break
        if r.status_code != 200:
            print(f"[messenger] etiquetas {page_id}: error {str(d.get('error', {}).get('message', ''))[:150]}", flush=True)
            _lista_incompleta[page_id] = True
            break
        out += d.get("data", [])
        url, params = (d.get("paging") or {}).get("next"), None
    return out


def _crear_etiquetas_base() -> None:
    """Deja creadas nuestras etiquetas en las 9 páginas para que aparezcan en el filtro de Business Suite."""
    time.sleep(40)
    for pid, nombre in PAGINAS.items():
        token = _token(pid)
        if not token:
            continue
        try:
            todas = _etiquetas_de(pid)
            if _lista_incompleta.get(pid):
                print(f"[messenger] etiquetas base {nombre}: lista incompleta, no se crea nada", flush=True)
                continue
            existentes = {}
            for e in sorted(todas, key=lambda e: int(e["id"]), reverse=True):
                existentes[e.get("page_label_name")] = e["id"]  # queda la más antigua (id menor)
            from collections import Counter
            copias = Counter(e.get("page_label_name") for e in todas)
            with _cfg["get_conn"]() as c:
                c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetas_dup (page_id TEXT, nombre TEXT, copias INTEGER, "
                          "ts INTEGER, PRIMARY KEY (page_id, nombre))")
                c.execute("DELETE FROM fb_etiquetas_dup WHERE page_id=?", (pid,))
                for et in _etiquetas_base(pid):
                    if copias.get(et, 0) > 1:
                        c.execute("INSERT INTO fb_etiquetas_dup VALUES (?,?,?,?)", (pid, et, copias[et], int(time.time())))
            creadas, fallas = 0, []
            for et in sorted(_etiquetas_base(pid)):
                eid = existentes.get(et)
                if not eid:
                    r = requests.post(f"{GRAPH}/me/custom_labels", params={"access_token": token}, timeout=20,
                                      json={"page_label_name": et})
                    eid = (r.json() or {}).get("id")
                    if eid:
                        creadas += 1
                    else:
                        fallas.append(f"{et}: {r.text[:100]}")
                        continue
                with _cfg["get_conn"]() as c:
                    c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetas (page_id TEXT, nombre TEXT, id TEXT, "
                              "PRIMARY KEY (page_id, nombre))")
                    c.execute("INSERT OR REPLACE INTO fb_etiquetas VALUES (?,?,?)", (pid, et, str(eid)))
            print(f"[messenger] etiquetas base {nombre}: {len(_etiquetas_base(pid)) - len(fallas)} listas "
                  f"({creadas} nuevas){' · fallas: ' + ' | '.join(fallas) if fallas else ''}", flush=True)
        except Exception as e:
            print(f"[messenger] etiquetas base {nombre}: {type(e).__name__}", flush=True)


def _unificar_etiquetas(pid: str, nombre_pag: str) -> None:
    """Etiquetas con el mismo nombre (de anuncios ad_id.* o nuestras): pasa los chats de las copias a la más
    antigua (id menor) para que en Business Suite cada nombre muestre a todos sus contactos juntos.
    No borra etiquetas: solo mueve chats. Las copias que queden vacías se listan en el log."""
    from collections import defaultdict
    ets = _etiquetas_de(pid)
    if _lista_incompleta.get(pid) or not ets:
        return
    grupos = defaultdict(list)
    for e in ets:
        grupos[e.get("page_label_name", "")].append(str(e["id"]))
    dups = {n: sorted(ids, key=int) for n, ids in grupos.items() if len(ids) > 1}
    if not dups:
        print(f"[messenger] UNIFICAR {nombre_pag}: sin etiquetas repetidas", flush=True)
        return
    destino = {d: ids[0] for ids in dups.values() for d in ids[1:]}  # copia -> la más antigua
    nombre_de = {d: n for n, ids in dups.items() for d in ids}
    with _cfg["get_conn"]() as c:  # el bot siempre etiqueta con la más antigua de aquí en adelante
        c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetas (page_id TEXT, nombre TEXT, id TEXT, PRIMARY KEY (page_id, nombre))")
        for copia, buena in destino.items():
            c.execute("UPDATE fb_etiquetas SET id=? WHERE page_id=? AND id=?", (buena, pid, copia))
    token = _token(pid)
    desde = int(time.time()) - 60 * 86400
    with _cfg["get_conn"]() as c:
        psids = [r[0] for r in c.execute("SELECT DISTINCT psid FROM fb_estado WHERE page_id=? AND ult_usuario > ?",
                                         (pid, desde)).fetchall()]
    movidos = errores = 0
    for psid in psids:
        try:
            r = requests.get(f"{GRAPH}/{psid}/custom_labels", timeout=10,
                             params={"fields": "page_label_name", "limit": 100, "access_token": token})
            if r.status_code != 200:
                errores += 1
                if errores == 1:
                    print(f"[messenger] UNIFICAR {nombre_pag}: Meta respondió {r.status_code} {r.text[:200]}", flush=True)
                if errores >= 5 and movidos == 0 and errores == len(psids[:errores]):
                    print(f"[messenger] UNIFICAR {nombre_pag}: se detiene (todas las consultas fallan)", flush=True)
                    break
                continue
            suyas = {str(e["id"]) for e in (r.json() or {}).get("data", [])}
        except Exception:
            errores += 1
            continue
        for copia in suyas & set(destino):
            buena = destino[copia]
            ok = buena in suyas or requests.post(f"{GRAPH}/{buena}/label", params={"access_token": token},
                                                 timeout=15, json={"user": psid}).status_code == 200
            if ok:
                q = requests.delete(f"{GRAPH}/{copia}/label", params={"access_token": token, "user": psid}, timeout=15)
                if q.status_code == 200:
                    movidos += 1
                    suyas.add(buena)
                    continue
            errores += 1
            if errores <= 3:
                print(f"[messenger] UNIFICAR {nombre_pag}: no se pudo mover '{nombre_de[copia]}'", flush=True)
        time.sleep(0.3)
    resumen = " · ".join(f"{n}×{len(ids)}" for n, ids in sorted(dups.items(), key=lambda x: -len(x[1]))[:20])
    print(f"[messenger] UNIFICAR {nombre_pag}: {len(dups)} nombres repetidos ({resumen}) · chats revisados "
          f"{len(psids)} · movidos {movidos} · errores {errores}", flush=True)
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetas_dup (page_id TEXT, nombre TEXT, copias INTEGER, "
                  "ts INTEGER, PRIMARY KEY (page_id, nombre))")
        c.execute("DELETE FROM fb_etiquetas_dup WHERE page_id=?", (pid,))
        for n, ids in dups.items():
            c.execute("INSERT INTO fb_etiquetas_dup VALUES (?,?,?,?)", (pid, n, len(ids), int(time.time())))


def _sondear_api_etiquetas() -> None:
    """Diagnóstico (2026-12-18): qué forma de leer las etiquetas de un chat acepta Meta hoy."""
    for pid in list(PAGINAS)[:2]:
        tok = _token(pid)
        if not tok:
            continue
        with _cfg["get_conn"]() as c:  # un chat que sabemos que tiene una etiqueta nuestra
            f = c.execute("SELECT psid FROM fb_etiquetado WHERE page_id=? ORDER BY ts DESC LIMIT 1", (pid,)).fetchone()
        if not f:
            continue
        psid = f[0]
        ets = _etiquetas_de(pid)
        una = str(ets[0]["id"]) if ets else ""
        pruebas = {
            "psid?fields=custom_labels": (f"{GRAPH}/{psid}", {"fields": "custom_labels{page_label_name}"}),
            "conversations fields=labels": (f"{GRAPH}/{pid}/conversations",
                                            {"platform": "messenger", "user_id": psid, "fields": "labels"}),
            "conversations fields=labels{name}": (f"{GRAPH}/{pid}/conversations",
                                            {"platform": "messenger", "user_id": psid, "fields": "id,labels{id,name,page_label_name}"}),
            "conversations fields=tags": (f"{GRAPH}/{pid}/conversations",
                                            {"platform": "messenger", "user_id": psid, "fields": "id,tags"}),
            "label?fields=users": (f"{GRAPH}/{una}", {"fields": "page_label_name,users"}),
            "label/users": (f"{GRAPH}/{una}/users", {}),
        }
        for nombre, (url, params) in pruebas.items():
            try:
                r = requests.get(url, params={**params, "access_token": tok}, timeout=10)
                print(f"[messenger] SONDEO etiquetas …{pid[-4:]} {nombre}: {r.status_code} {r.text[:160]}", flush=True)
            except Exception as e:
                print(f"[messenger] SONDEO etiquetas {nombre}: {type(e).__name__}", flush=True)


def _bucle_unificar_etiquetas() -> None:
    time.sleep(240)  # después de crear las etiquetas base
    try:
        _sondear_api_etiquetas()
    except Exception as e:
        print(f"[messenger] SONDEO etiquetas: {type(e).__name__}", flush=True)
    while True:
        for pid, nombre in PAGINAS.items():
            if not _token(pid):
                continue
            try:
                _unificar_etiquetas(pid, nombre)
            except Exception as e:
                print(f"[messenger] UNIFICAR {nombre}: {type(e).__name__}", flush=True)
        time.sleep(6 * 3600)


def _inventario_y_limpieza() -> None:
    """MESSENGER_INVENTARIO_ETIQUETAS=1 → anota en el log cuántas etiquetas hay por página.
    MESSENGER_BORRAR_ETIQUETAS=["Nombre", ...] → borra todas las que se llamen así.
    MESSENGER_DEDUP_ETIQUETAS=["Nombre", ...] → deja 1 (la más antigua) y borra las copias.
    MESSENGER_LIMPIEZA_PAGINAS=["page_id", ...] → limita la limpieza a esas páginas. Nunca toca las nuestras."""
    borrar = set(json.loads(os.environ.get("MESSENGER_BORRAR_ETIQUETAS") or "[]")) - ETIQUETAS_NUESTRAS
    dedup = set(json.loads(os.environ.get("MESSENGER_DEDUP_ETIQUETAS") or "[]")) - ETIQUETAS_NUESTRAS
    solo = set(json.loads(os.environ.get("MESSENGER_LIMPIEZA_PAGINAS") or "[]"))
    if not (os.environ.get("MESSENGER_INVENTARIO_ETIQUETAS") or borrar or dedup):
        return
    time.sleep(20)
    from collections import Counter
    for pid, nombre in PAGINAS.items():
        ets = _etiquetas_de(pid)
        if (borrar or dedup) and (not solo or pid in solo):
            vistos, a_borrar = set(), []
            for e in sorted(ets, key=lambda e: int(e["id"])):
                n = e.get("page_label_name", "")
                if n in borrar or (n in dedup and n in vistos):
                    a_borrar.append(e)
                vistos.add(n)
            ok = fallo = 0
            for e in a_borrar:
                r = requests.delete(f"{GRAPH}/{e['id']}", params={"access_token": _token(pid)}, timeout=15)
                if r.status_code == 200:
                    ok += 1
                else:
                    fallo += 1
                    if fallo <= 2:
                        print(f"[messenger] no se pudo borrar '{e.get('page_label_name')}': {r.text[:150]}", flush=True)
            print(f"[messenger] LIMPIEZA {nombre}: borradas {ok}, fallaron {fallo}", flush=True)
            ets = _etiquetas_de(pid)
        cuenta = Counter(e.get("page_label_name", "?") for e in ets)
        sin_ad = [(k, v) for k, v in cuenta.most_common() if not k.startswith("ad_id.")]
        print(f"[messenger] INVENTARIO {nombre}: {len(ets)} etiquetas ({sum(v for k, v in cuenta.items() if k.startswith('ad_id.'))} de anuncios) · " +
              " · ".join(f"{k}×{v}" for k, v in sin_ad), flush=True)


_RESCATE = {
    "es": "¡Gracias por tu paciencia! 😊 Ya revisamos y te podemos ayudar: llámanos ahora y te conectamos con un "
          "dentista disponible cerca de ti. Al llamar marca tu código postal de 5 dígitos.",
    "en": "Thanks for your patience! 😊 We checked and we can help you: call us now and we'll connect you with an "
          "available dentist near you. When you call, have your 5-digit zip code ready and type it when asked.",
}


def _rescate_zip() -> None:
    """Una sola vez (2-dic-2026): entre el 1 y el 2 de diciembre la IA pasó a 'Sugerir zip' chats que solo dieron su
    ZIP después de preguntar la dirección (no porque no les contestaran). A los que ningún MB respondió y siguen
    dentro de las 24 h de Meta se les manda a llamar y la IA vuelve a atenderlos."""
    marca = "2026-12-02"
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_sistema (clave TEXT PRIMARY KEY, valor TEXT, ts INTEGER)")
        f = c.execute("SELECT valor FROM fb_sistema WHERE clave='rescate_zip'").fetchone()
        if f and f[0] == marca:
            return
        c.execute("INSERT OR REPLACE INTO fb_sistema VALUES ('rescate_zip', ?, ?)", (marca, int(time.time())))
    time.sleep(90)
    desde, ahora = 1796144880, time.time()  # 1-dic-2026 17:08 UTC: salió la regla de la dirección
    with _cfg["get_conn"]() as c:
        filas = c.execute("""SELECT e.page_id, e.psid, e.ts, s.pausado, s.otra_app, s.ult_usuario, s.idioma
                             FROM fb_etiquetado e JOIN fb_estado s ON s.page_id = e.page_id AND s.psid = e.psid
                             WHERE e.nombre = ? AND e.ts >= ?""", (ETIQUETA_MANUAL, desde)).fetchall()
    cuenta = {"enviados": 0, "atendido_por_mb": 0, "fuera_24h": 0, "falla_real": 0, "baja": 0, "error": 0}
    for pid, psid, ts, pausado, otra, ult, idioma in filas:
        quien = hashlib.sha256(psid.encode()).hexdigest()[:8]
        if otra and otra >= ts:
            cuenta["atendido_por_mb"] += 1
            continue
        if pausado == 1:
            cuenta["baja"] += 1
            continue
        if not ult or ahora - ult > 23 * 3600:
            cuenta["fuera_24h"] += 1
            continue
        with _cfg["get_conn"]() as c:
            textos = [t for (t,) in c.execute("SELECT content FROM messages WHERE subscriber_id=? AND role='user'",
                                              (f"fb:{pid}:{psid}",))]
        if any(_cfg["sin_respuesta"](t or "") for t in textos):
            cuenta["falla_real"] += 1  # de verdad dijo que no le contestaron: eso lo resuelve un MB
            continue
        rescate = _txt(pid, "RESCATE", psid)
        idioma = idioma if idioma in rescate else "es"
        if not _enviar(pid, psid, rescate[idioma]):
            cuenta["error"] += 1
            continue
        with _cfg["get_conn"]() as c:
            c.execute("UPDATE fb_estado SET pausado=0, recordatorios=0 WHERE page_id=? AND psid=?", (pid, psid))
            c.execute("DELETE FROM fb_etiquetado WHERE page_id=? AND psid=? AND nombre=?", (pid, psid, ETIQUETA_MANUAL))
        _mandar_tarjeta(pid, psid, idioma)
        cuenta["enviados"] += 1
        print(f"[messenger] rescate ZIP · chat {quien} · mandado a llamar", flush=True)
        time.sleep(2)
    print(f"[messenger] rescate ZIP terminado · revisados {len(filas)} · {cuenta}", flush=True)


def _rehacer_idiomas() -> None:
    """Una sola vez por valor de MESSENGER_REHACER_IDIOMAS (p. ej. "2026-11-25"): en cada página borra TODAS las
    etiquetas de idioma (Español/Espanol/Inglés/Ingles, con o sin acento y sus copias), crea una "Español" y una
    "Inglés" nuevas y se las vuelve a poner a cada contacto según el idioma que el bot tiene guardado.
    Los contactos que el bot no conoce (anteriores a la migración desde ManyChat) quedan sin etiqueta de idioma."""
    marca = (os.environ.get("MESSENGER_REHACER_IDIOMAS") or "").strip()
    if not marca:
        return
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_sistema (clave TEXT PRIMARY KEY, valor TEXT, ts INTEGER)")
        f = c.execute("SELECT valor FROM fb_sistema WHERE clave='rehacer_idiomas'").fetchone()
    if f and f[0] == marca:
        return  # ya se hizo con esta marca
    time.sleep(150)  # después de _crear_etiquetas_base
    import unicodedata

    def plano(t: str) -> str:
        return "".join(ch for ch in unicodedata.normalize("NFKD", t or "") if not unicodedata.combining(ch)).strip().lower()

    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetas (page_id TEXT, nombre TEXT, id TEXT, PRIMARY KEY (page_id, nombre))")
        c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetado (page_id TEXT, psid TEXT, nombre TEXT, ts INTEGER, "
                  "PRIMARY KEY (page_id, psid, nombre))")
    errores = 0
    for pid, nombre in PAGINAS.items():
        if not _token(pid):
            continue
        try:
            viejas = [e for e in _etiquetas_de(pid) if plano(e.get("page_label_name")) in ("espanol", "ingles")]
            borradas = 0
            for e in viejas:
                r = requests.delete(f"{GRAPH}/{e['id']}", params={"access_token": _token(pid)}, timeout=15)
                borradas += r.status_code == 200
            with _cfg["get_conn"]() as c:
                for tabla in ("fb_etiquetas", "fb_etiquetado"):
                    try:
                        c.execute(f"DELETE FROM {tabla} WHERE page_id=? AND nombre IN ('Español','Inglés')", (pid,))
                    except Exception:
                        pass
                try:
                    c.execute("DELETE FROM fb_etiquetas_pendientes WHERE page_id=? AND nombre IN ('Español','Inglés')", (pid,))
                except Exception:
                    pass
                contactos: dict = {}
                for psid, idioma in c.execute("SELECT psid, idioma FROM fb_estado WHERE page_id=?", (pid,)):
                    if idioma in ETIQUETAS_IDIOMA:
                        contactos[psid] = idioma
                for sid, idioma in c.execute("SELECT subscriber_id, language FROM subscriber_language "
                                             "WHERE subscriber_id LIKE ?", (f"fb:{pid}:%",)):
                    if idioma in ETIQUETAS_IDIOMA:
                        contactos[sid.split(":", 2)[2]] = idioma  # el idioma guardado por la IA manda
            for et in ETIQUETAS_IDIOMA.values():
                eid = _id_etiqueta(pid, et)
                if eid:
                    with _cfg["get_conn"]() as c:
                        c.execute("INSERT OR REPLACE INTO fb_etiquetas VALUES (?,?,?)", (pid, et, str(eid)))
            ok = no = seguidos = 0
            for psid, idioma in contactos.items():
                if _etiquetar_una_vez(pid, psid, ETIQUETAS_IDIOMA[idioma]):
                    ok += 1
                    seguidos = 0
                else:
                    no += 1
                    seguidos += 1
                    if seguidos >= 5 and _sesion_caida(pid):
                        print(f"[messenger] IDIOMAS: Meta rechazó el token en {nombre} — detengo todo", flush=True)
                        _estado_sistema("rehacer_idiomas_detenido", nombre)
                        return
                time.sleep(1)
            print(f"[messenger] IDIOMAS REHECHOS {nombre}: borradas {borradas} de {len(viejas)} viejas · "
                  f"{ok} contactos etiquetados · {no} no aceptaron", flush=True)
        except Exception as e:
            errores += 1
            print(f"[messenger] IDIOMAS REHECHOS {nombre}: error {type(e).__name__}: {str(e)[:120]}", flush=True)
    if not errores:
        _estado_sistema("rehacer_idiomas", marca)


def _sesion_caida(pid: str) -> bool:
    """True si Meta invalidó el token de la página (error 190): no tiene sentido seguir."""
    try:
        r = requests.get(f"{GRAPH}/me", params={"access_token": _token(pid), "fields": "id"}, timeout=15)
        return r.status_code != 200 and (r.json() or {}).get("error", {}).get("code") == 190
    except Exception:
        return False


def _estado_sistema(clave: str, valor: str) -> None:
    """Último estado conocido de algo del sistema (tokens, suscripciones) para la revisión periódica."""
    try:
        with _cfg["get_conn"]() as c:
            c.execute("CREATE TABLE IF NOT EXISTS fb_sistema (clave TEXT PRIMARY KEY, valor TEXT, ts INTEGER)")
            c.execute("INSERT OR REPLACE INTO fb_sistema VALUES (?,?,?)", (clave, valor, int(time.time())))
    except Exception:
        pass


def _chequear_token(pid: str, tok: str) -> str:
    """'OK' o la descripción del problema (sin mostrar el token)."""
    app_id = os.environ.get("META_APP_ID") or "1147303537768031"
    app_tok = f"{app_id}|{os.environ.get('META_APP_SECRET', '')}"
    necesarios = {"pages_messaging", "pages_manage_metadata", "pages_read_engagement", "pages_manage_engagement"}
    try:
        r = requests.get(f"{GRAPH}/debug_token", params={"input_token": tok, "access_token": app_tok}, timeout=10)
        d = (r.json() or {}).get("data") or {}
        if not d.get("is_valid"):
            err = (d.get("error") or r.json().get("error") or {})
            return f"inválido: {str(err.get('message', ''))[:90]}"
        faltan = sorted(necesarios - set(d.get("scopes") or []))
        if faltan:
            return f"le faltan permisos: {', '.join(faltan)}"
        vence = int(d.get("expires_at") or 0)
        if vence and vence - time.time() < 7 * 86400:
            return f"vence en {max(0, int((vence - time.time()) / 86400))} días"
        return "OK"
    except Exception as e:
        return f"no se pudo verificar ({type(e).__name__})"


def _revisar_tokens() -> None:
    """Al arrancar: confirma en el log que cada token de página funciona (sin mostrar los tokens)."""
    _tokens_desde_usuario()
    tokens = _tokens()
    if not tokens:
        print("[messenger] sin tokens de página (MESSENGER_PAGE_TOKENS vacío o JSON inválido)", flush=True)
        return
    app_id = os.environ.get("META_APP_ID") or "1147303537768031"  # Royalspace Messenger (no es secreto)
    app_tok = f"{app_id}|{os.environ.get('META_APP_SECRET', '')}"
    necesarios = {"pages_messaging", "pages_manage_metadata", "pages_read_engagement", "pages_manage_engagement"}
    for pid, tok in tokens.items():
        try:
            r = requests.get(f"{GRAPH}/debug_token",
                             params={"input_token": tok, "access_token": app_tok}, timeout=10)
            d = (r.json() or {}).get("data") or {}
            if not d.get("is_valid"):
                err = (d.get("error") or r.json().get("error") or {})
                print(f"[messenger] token FALLA {pid}: inválido · {str(err.get('message', ''))[:90]}", flush=True)
                _estado_sistema(f"token:{pid}", "inválido")
                continue
            scopes = set(d.get("scopes") or [])
            faltan = sorted(necesarios - scopes)
            pagina_ok = str(d.get("profile_id") or pid) == pid
            app_ok = str(d.get("app_id")) == app_id
            estado = "OK" if not faltan and pagina_ok and app_ok else "INCOMPLETO"
            _estado_sistema(f"token:{pid}", "OK" if estado == "OK" else f"incompleto (faltan {','.join(faltan) or '-'})")
            print(f"[messenger] token {estado} {pid} · tipo {d.get('type')} · app_ok={app_ok} · "
                  f"pagina_ok={pagina_ok} · vence={d.get('expires_at') or 0} · "
                  f"faltan={','.join(faltan) or '-'} · permisos={','.join(sorted(scopes))}", flush=True)
            if "pages_manage_metadata" in scopes:
                # Asegura que la página mande a la app mensajes, ecos y comentarios (feed).
                r2 = requests.post(f"{GRAPH}/{pid}/subscribed_apps", params={"access_token": tok}, timeout=10,
                                   data={"subscribed_fields": "messages,messaging_postbacks,messaging_handovers,"
                                                              "message_echoes,messaging_policy_enforcement,feed"})
                print(f"[messenger] suscripción de la página {pid}: "
                      f"{'ok' if r2.status_code == 200 else r2.text[:150]}", flush=True)
        except Exception as e:
            print(f"[messenger] token FALLA {pid}: {type(e).__name__}", flush=True)
    print(f"[messenger] {len(tokens)} páginas en el JSON; modos: {_json_env('MESSENGER_MODE') or 'todas en observar'}", flush=True)


def _json_env(nombre: str) -> dict:
    try:
        return json.loads(os.environ.get(nombre) or "{}")
    except json.JSONDecodeError:
        return {}


def _modo(page_id: str) -> str:
    return _json_env("MESSENGER_MODE").get(page_id, "observar")


def _firma_ok(cuerpo: bytes, firma: str) -> bool:
    secreto = os.environ.get("META_APP_SECRET", "")
    if not secreto or not firma.startswith("sha256="):
        return False
    esperado = hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, firma[7:])


@router.get("/messenger/webhook")
async def verificar(request: Request):
    q = request.query_params
    token = os.environ.get("MESSENGER_VERIFY_TOKEN", "")
    if token and q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == token:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="forbidden")


@router.post("/messenger/webhook")
async def recibir(request: Request, tareas: BackgroundTasks):
    cuerpo = await request.body()
    if not _firma_ok(cuerpo, request.headers.get("X-Hub-Signature-256", "")):
        raise HTTPException(status_code=401, detail="bad signature")
    data = json.loads(cuerpo or b"{}")
    if data.get("object") != "page":
        return {"ok": True}
    for entry in data.get("entry", []):
        page_id = str(entry.get("id"))
        for cambio in entry.get("changes", []):
            if cambio.get("field") == "feed":
                v = cambio.get("value") or {}
                if v.get("item") == "comment" and v.get("verb") == "add":
                    tareas.add_task(_comentario, page_id, v)
        eventos = [(ev, "messaging") for ev in entry.get("messaging", [])] + \
                  [(ev, "standby") for ev in entry.get("standby", [])]
        for ev, canal in eventos:
            msg = ev.get("message") or {}
            pb = ev.get("postback") or {}
            if pb.get("title") and not msg:
                # Botón de opción tocado (postback): Messenger lo muestra como mensaje de la persona; lo tratamos igual.
                msg = {"text": pb["title"], "mid": pb.get("mid") or f"pb:{page_id}:{ev.get('timestamp')}"}
                if str(pb.get("payload", "")).startswith("RS_OPC_"):
                    _metrica(page_id, "botones_tocados")
                    print(f"[messenger] BOTÓN tocado en página {page_id}: «{pb['title'][:20]}»", flush=True)
            if msg.get("is_echo"):
                _eco(page_id, ev, msg)
                continue
            if not msg:
                continue  # lecturas, entregas
            mid = msg.get("mid") or f"{page_id}:{ev.get('timestamp')}"
            psid = str((ev.get("sender") or {}).get("id", ""))
            texto = (msg.get("text") or "").strip()
            if not texto and msg.get("attachments"):
                adj = msg["attachments"][0] or {}
                # El "Me gusta" de Messenger llega como sticker: es un 👍, no una foto.
                texto = "👍" if (adj.get("payload") or {}).get("sticker_id") or msg.get("sticker_id") \
                    else "[imagen o archivo adjunto]"
            if not psid or not _registrar(mid, page_id, psid):
                continue  # reenvío de Meta: ya lo procesamos
            if _es_plumbing(page_id):
                # Plomería o HVAC: el anuncio del que vino (título) y, si es clara, lo que escribe la persona.
                ref = ev.get("referral") or msg.get("referral") or pb.get("referral") or {}
                ctx = ref.get("ads_context_data") or {}
                if ref:
                    _marcar_servicio(page_id, psid, " ".join(str(x) for x in (
                        ctx.get("ad_title"), ref.get("ref"), ref.get("ad_id")) if x), "anuncio")
                _marcar_servicio(page_id, psid, texto, "mensaje")
            print(f"[messenger] evento {canal} página {page_id} · de {hashlib.sha256(psid.encode()).hexdigest()[:8]} · "
                  f"modo {_modo(page_id)}", flush=True)
            # standby = otra app (ManyChat) controla la conversación: solo observamos, nunca respondemos
            if canal == "messaging" and _modo(page_id) == "responder":
                tareas.add_task(_contestar, page_id, psid, texto, mid)
    return {"ok": True}

_lock = threading.Lock()
_pendientes: dict = {}
_ultimo_mid: dict = {}
NUESTRA_APP = os.environ.get("META_APP_ID") or "1147303537768031"


# Solo ManyChat puede quedarse con un chat. Los ecos de cualquier otra app (p. ej. los mensajes automáticos de Meta,
# app 263902037430900: saludo/FAQ/seguimiento de la plantilla del anuncio) se ignoran: nuestra app tiene prioridad.
APP_MANYCHAT = "532160876956612"


# ── Pausa mientras una persona del equipo atiende el chat (2026-12-29, prueba en una sola página) ──────────────────
# Cuando el dueño de la página escribe en un chat, el bot no manda nada en ESE chat hasta que pasen HUMANO_MIN minutos
# sin que la persona del equipo escriba (cada mensaje suyo reinicia la cuenta). Lo que escriba el paciente mientras
# tanto queda anotado: si nadie se lo contestó al terminar la pausa, lo contesta la IA.
PAGINAS_PAUSA_HUMANO = {"231985673330880"}  # Dental Care Professionals (Luis)
HUMANO_MIN = 30
# Los automáticos de Meta (saludo del anuncio, preguntas frecuentes) llegan con el MISMO app_id que lo escrito a mano en
# la bandeja. Se distinguen por el momento: salen antes del primer mensaje del paciente o pegados a uno suyo. Si la
# persona del equipo ya está en el chat, todo lo que mande cuenta como suyo.
AUTOMATICO_SEG = 5
AUTOMATICO_SEG_INICIO = 12  # en el primer mensaje del chat (saludo del anuncio) se da más margen
# Envíos masivos desde la bandeja (29-dic-2026: ~34 chats en 20 s, casi todos con días sin escribir): no es alguien
# atendiendo. Luis los manda a mano, uno por uno, como recordatorio (Edwar, 29-dic-2026): no cuentan. Solo cuenta como
# atender si el paciente escribió hace menos de ATENDIENDO_SEG, y no las ráfagas a varios chats a la vez.
ATENDIENDO_SEG = 3 * 3600
MASIVO_CHATS, MASIVO_SEG = 4, 15
_ecos_recientes: list = []  # (ts, page_id, psid) de lo último que pareció escrito a mano


def _es_masivo(page_id: str, psid: str, ahora: float) -> bool:
    """True si la página le está escribiendo a varios chats casi al mismo tiempo. Libera los que ya se habían marcado."""
    with _lock:
        _ecos_recientes[:] = [e for e in _ecos_recientes if ahora - e[0] <= MASIVO_SEG] + [(ahora, page_id, psid)]
        chats = {e[2] for e in _ecos_recientes if e[1] == page_id}
    if len(chats) < MASIVO_CHATS:
        return False
    with _cfg["get_conn"]() as c:
        _tabla_humano(c)
        for p in chats:  # solo los marcados por esta ráfaga; lo que haya escrito el paciente lo retoma la IA enseguida
            c.execute("UPDATE fb_humano SET ts=0 WHERE page_id=? AND psid=? AND inicio >= ?",
                      (page_id, p, int(ahora) - MASIVO_SEG - 1))
    return True


def _sid(page_id: str, psid: str) -> str:
    return f"fb:{page_id}:{psid}"


def _tabla_humano(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS fb_humano (page_id TEXT, psid TEXT, ts INTEGER, pendiente TEXT DEFAULT '', "
              "inicio INTEGER DEFAULT 0, PRIMARY KEY (page_id, psid))")
    if "inicio" not in {f[1] for f in c.execute("PRAGMA table_info(fb_humano)")}:
        c.execute("ALTER TABLE fb_humano ADD COLUMN inicio INTEGER DEFAULT 0")
        # Los marcados por error con el envío masivo del 29-dic-2026 (14:57–14:59 UTC) quedan libres.
        c.execute("UPDATE fb_humano SET ts=0 WHERE ts BETWEEN 1798556220 AND 1798556370")


def _humano_activo(page_id: str, psid: str) -> bool:
    """¿Alguien del equipo escribió en este chat hace menos de HUMANO_MIN minutos?"""
    if page_id not in PAGINAS_PAUSA_HUMANO:
        return False
    try:
        with _cfg["get_conn"]() as c:
            _tabla_humano(c)
            f = c.execute("SELECT ts FROM fb_humano WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
        return bool(f and time.time() - f[0] < HUMANO_MIN * 60)
    except Exception as e:
        print(f"[messenger] error al mirar si atiende una persona: {type(e).__name__}", flush=True)
        return False


def _eco_humano(page_id: str, psid: str, msg: dict, app: str) -> None:
    """La página mandó un mensaje que no es del bot: si lo escribió una persona, el bot se aparta de ese chat."""
    quien, ahora = hashlib.sha256(psid.encode()).hexdigest(), int(time.time())
    with _cfg["get_conn"]() as c:
        f = c.execute("SELECT MAX(ts), COUNT(*) FROM fb_eventos WHERE page_id=? AND psid_hash=?", (page_id, quien[:16])).fetchone()
    seg = ahora - f[0] if f and f[0] else None
    margen = AUTOMATICO_SEG_INICIO if f and f[1] <= 1 else AUTOMATICO_SEG
    if (seg is None or seg < margen) and not _humano_activo(page_id, psid):
        print(f"[messenger] eco automático en …{page_id[-4:]} · chat {quien[:8]} · app {app or '-'} · "
              f"{'sin mensajes previos' if seg is None else f'{seg} s después'}", flush=True)
        return
    if not _humano_activo(page_id, psid) and seg > ATENDIENDO_SEG or _es_masivo(page_id, psid, time.time()):
        print(f"[messenger] recordatorio manual o masivo en …{page_id[-4:]} · chat {quien[:8]} · {seg} s después: "
              f"el bot sigue normal", flush=True)
        return
    texto = (msg.get("text") or "").strip() or "[imagen o archivo adjunto]"
    with _cfg["get_conn"]() as c:
        _tabla_humano(c)
        f = c.execute("SELECT ts, pendiente, inicio FROM fb_humano WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
        nueva = not (f and ahora - f[0] < HUMANO_MIN * 60)
        # Lo que el paciente había escrito ya lo está atendiendo la persona: al historial, y fuera de las colas del bot.
        c.execute("CREATE TABLE IF NOT EXISTS fb_cola (page_id TEXT, psid TEXT, texto TEXT, ts INTEGER)")
        previos = [t for t, in c.execute("SELECT texto FROM fb_cola WHERE page_id=? AND psid=? ORDER BY ts", (page_id, psid))]
        previos += [f[1]] if f and f[1] else []
        c.execute("DELETE FROM fb_cola WHERE page_id=? AND psid=?", (page_id, psid))
        for t in previos:
            c.execute("INSERT INTO messages (subscriber_id, role, content) VALUES (?, 'user', ?)", (_sid(page_id, psid), t))
        c.execute("INSERT INTO messages (subscriber_id, role, content) VALUES (?, 'assistant', ?)", (_sid(page_id, psid), texto))
        c.execute("INSERT OR REPLACE INTO fb_humano (page_id, psid, ts, pendiente, inicio) VALUES (?,?,?,'',?)",
                  (page_id, psid, ahora, ahora if nueva else f[2]))
        c.execute("UPDATE fb_estado SET reintento=0, avisar=0 WHERE page_id=? AND psid=?", (page_id, psid))
    if nueva:
        _metrica(page_id, "humano_atiende")
    print(f"[messenger] PERSONA ATENDIENDO …{page_id[-4:]} · chat {quien[:8]} · app {app or '-'} · {seg} s después: "
          f"el bot se aparta {HUMANO_MIN} min", flush=True)


def _anotar_para_humano(page_id: str, psid: str, texto: str) -> None:
    """El paciente escribió mientras lo atiende una persona: el bot no contesta, solo lo anota."""
    baja = bool(texto and _cfg.get("es_baja") and _cfg["es_baja"](texto))
    ahora = int(time.time())
    with _cfg["get_conn"]() as c:
        _tabla_humano(c)
        c.execute("UPDATE fb_humano SET pendiente = CASE WHEN pendiente='' THEN ? ELSE pendiente || char(10) || ? END "
                  "WHERE page_id=? AND psid=?", (texto, texto, page_id, psid))
        c.execute("""INSERT INTO fb_estado (page_id, psid, ult_usuario, recordatorios) VALUES (?,?,?,0)
                     ON CONFLICT(page_id, psid) DO UPDATE SET ult_usuario=excluded.ult_usuario, recordatorios=0, reintento=0""",
                  (page_id, psid, ahora))
        if baja:
            c.execute("UPDATE fb_estado SET pausado=1 WHERE page_id=? AND psid=?", (page_id, psid))
    _metrica(page_id, "callado_por_humano")
    print(f"[messenger] {hashlib.sha256(psid.encode()).hexdigest()[:8]}: lo atiende una persona, no respondo", flush=True)


def _retomar_tras_humano() -> None:
    """Terminó la pausa y el último mensaje del paciente quedó sin respuesta: lo contesta la IA."""
    ahora = int(time.time())
    with _cfg["get_conn"]() as c:
        _tabla_humano(c)
        filas = [f for f in c.execute("SELECT page_id, psid, pendiente FROM fb_humano WHERE pendiente != '' AND ts <= ?",
                                      (ahora - HUMANO_MIN * 60,)).fetchall() if _abierto(f[0])]
        for f in filas:
            c.execute("UPDATE fb_humano SET pendiente='' WHERE page_id=? AND psid=?", (f[0], f[1]))
        ult = {(f[0], f[1]): c.execute("SELECT ult_usuario, pausado FROM fb_estado WHERE page_id=? AND psid=?",
                                       (f[0], f[1])).fetchone() for f in filas}
    for page_id, psid, texto in filas:
        e = ult[(page_id, psid)]
        if not e or e[1] or ahora - (e[0] or 0) > 23 * 3600 + 1800:
            continue  # pidió que no le escriban, o ya se cerró la ventana de 24 h de Meta
        print(f"[messenger] {hashlib.sha256(psid.encode()).hexdigest()[:8]}: quedó sin respuesta, retoma la IA", flush=True)
        _metrica(page_id, "retomado_tras_humano")
        _contestar(page_id, psid, texto, f"humano-{ahora}", forzar=True)


def _eco(page_id: str, ev: dict, msg: dict) -> None:
    """Si ManyChat le escribió a esta persona, ese chat sigue siendo suyo: no respondemos encima."""
    app = str(msg.get("app_id") or "")
    destino = str((ev.get("recipient") or {}).get("id", ""))
    if page_id in PAGINAS_PAUSA_HUMANO and destino and app not in (NUESTRA_APP, APP_MANYCHAT):
        try:
            _eco_humano(page_id, destino, msg, app)
        except Exception as e:
            print(f"[messenger] error en eco humano: {type(e).__name__}", flush=True)
        return
    if app != APP_MANYCHAT:
        if app and app != NUESTRA_APP and _es_plumbing(page_id):
            # Saludo automático de la plantilla del anuncio (Meta): dice si el anuncio era de plomería o de HVAC.
            _marcar_servicio(page_id, str((ev.get("recipient") or {}).get("id", "")), msg.get("text") or "",
                             "saludo del anuncio", forzar=False)
        return
    psid = str((ev.get("recipient") or {}).get("id", ""))
    if not psid:
        return
    with _cfg["get_conn"]() as c:
        c.execute("""INSERT INTO fb_estado (page_id, psid, otra_app) VALUES (?,?,?)
                     ON CONFLICT(page_id, psid) DO UPDATE SET otra_app=excluded.otra_app""",
                  (page_id, psid, int(time.time())))
    print(f"[messenger] chat {hashlib.sha256(psid.encode()).hexdigest()[:8]} atendido por otra app ({app})", flush=True)


def _otra_app_reciente(page_id: str, psid: str) -> bool:
    if page_id in PAGINAS_SOLO_IA:
        return False
    with _cfg["get_conn"]() as c:
        f = c.execute("SELECT otra_app FROM fb_estado WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
    return bool(f and f[0] and time.time() - f[0] < 24 * 3600)


def _registrar(mid: str, page_id: str, psid: str) -> bool:
    with _cfg["get_conn"]() as c:
        try:
            c.execute("INSERT INTO fb_eventos (mid, page_id, psid_hash, ts, accion) VALUES (?,?,?,?,?)",
                      (mid, page_id, hashlib.sha256(psid.encode()).hexdigest()[:16], int(time.time()),
                       _modo(page_id)))
            return True
        except Exception:
            return False


# Respuestas de Meta que NO son fallas nuestras: la persona bloqueó/borró el chat o ya no se le puede escribir
# (#551), o el comentario ya tenía respuesta privada (#10900/#10903). Se cuentan aparte y no como errores.
_NO_DISPONIBLE = {551}
_YA_RESPONDIDO = {10900, 10903}
_no_disp: set = set()


def _codigo_meta(r) -> int:
    try:
        return int(r.json().get("error", {}).get("code") or 0)
    except Exception:
        return 0


def _marcar_no_disponible(page_id: str, psid: str) -> None:
    """No se le vuelve a intentar escribir (ni recordatorios ni tarjeta) hasta que la persona escriba otra vez."""
    _no_disp.add((page_id, psid))
    try:
        with _cfg["get_conn"]() as c:
            c.execute("UPDATE fb_estado SET recordatorios = ?, tarjeta = ? WHERE page_id=? AND psid=?",
                      (N_RECORDATORIOS, int(time.time()), page_id, psid))
    except Exception:
        pass
    print(f"[messenger] {hashlib.sha256(psid.encode()).hexdigest()[:8]} ya no está disponible en Messenger (#551): se deja de escribirle", flush=True)


_spam_cache: dict = {}  # page_id -> (psids en la carpeta de spam, ts)


def _leer_carpeta_spam(page_id: str) -> set:
    """PSIDs de los chats que Meta lista en la carpeta de spam de la página (los más recientes, hasta 500).
    Lanza una excepción si Meta no responde bien."""
    psids, url = set(), f"{GRAPH}/{page_id}/conversations"
    params = {"platform": "messenger", "folder": "spam", "fields": "participants", "limit": 100,
              "access_token": _token(page_id)}
    for _ in range(5):
        r = requests.get(url, timeout=10, params=params)
        if r.status_code != 200:
            raise RuntimeError(f"http {r.status_code}")
        d = r.json() or {}
        for conv in d.get("data", []):
            psids |= {str(p.get("id")) for p in (conv.get("participants") or {}).get("data", [])}
        url, params = (d.get("paging") or {}).get("next"), None
        if not url:
            break
    psids.discard(str(page_id))
    return psids


def _spam_creible(page_id: str, psids: set) -> bool:
    """Freno: si más de la mitad de los chats activos de las últimas 24 h salieran en spam, es que Meta está
    devolviendo otra cosa y la lista no se usa."""
    if not psids:
        return True
    with _cfg["get_conn"]() as c:
        activos = {str(f[0]) for f in c.execute("SELECT psid FROM fb_estado WHERE page_id=? AND ult_usuario > ?",
                                                (page_id, int(time.time()) - 86400)).fetchall()}
    en_spam = len(activos & psids)
    if en_spam >= 3 and en_spam * 2 > len(activos):
        print(f"[messenger] carpeta spam …{str(page_id)[-4:]}: {en_spam} de {len(activos)} chats activos, "
              f"no es creíble: se ignora", flush=True)
        return False
    return True


def _en_spam(page_id: str, psid: str) -> bool:
    """True si el chat está en la carpeta de spam de la página (lo movió alguien del equipo o Meta).
    A esos chats no se les manda nada por iniciativa propia (recordatorios, reintentos, aviso de apertura).
    Se lee la carpeta completa cada 15 min y se busca a la persona ahí. NO consultar con user_id: Meta ignora
    folder=spam y devuelve el chat aunque no esté en spam (del 18 al 26-dic-2026 eso frenó casi todos los
    recordatorios). Si la consulta falla, no se bloquea el envío."""
    previo = _spam_cache.get(page_id)
    if not previo or time.time() - previo[1] >= 15 * 60:
        try:
            psids = _leer_carpeta_spam(page_id)
            if not _spam_creible(page_id, psids):
                psids = set()
        except Exception as e:
            print(f"[messenger] no se pudo leer la carpeta spam …{str(page_id)[-4:]} ({type(e).__name__}): "
                  f"se envía igual", flush=True)
            psids = set()
        previo = _spam_cache[page_id] = (psids, time.time())
    return str(psid) in previo[0]


def _saltar_si_spam(page_id: str, psid: str) -> bool:
    """Si el chat está en spam: no se le vuelve a escribir por iniciativa propia hasta que la persona escriba
    otra vez (al escribir, los recordatorios vuelven a 0 y se revisa de nuevo)."""
    if not _en_spam(page_id, psid):
        return False
    try:
        with _cfg["get_conn"]() as c:
            c.execute("UPDATE fb_estado SET recordatorios = ?, reintento = 0, avisar = 0 WHERE page_id=? AND psid=?",
                      (N_RECORDATORIOS, page_id, psid))
    except Exception:
        pass
    _metrica(page_id, "spam_sin_recordatorio")
    print(f"[messenger] {hashlib.sha256(psid.encode()).hexdigest()[:8]} está en spam: sin recordatorios", flush=True)
    return True


def _probar_spam() -> None:
    """Al arrancar: deja en los logs cuántas personas hay en la carpeta de spam de cada página y a cuántos de los
    chats activos de 24 h frenaría (debe ser casi ninguno)."""
    for pid in list(_tokens()):
        try:
            with _cfg["get_conn"]() as c:
                activos = [f[0] for f in c.execute("SELECT psid FROM fb_estado WHERE page_id=? AND ult_usuario > ?",
                                                   (pid, int(time.time()) - 86400)).fetchall()]
            frenados = sum(_en_spam(pid, p) for p in activos)
            print(f"[messenger] prueba carpeta spam …{str(pid)[-4:]}: {len(_spam_cache.get(pid, ((), 0))[0])} personas "
                  f"en spam · frenaría {frenados} de {len(activos)} chats activos", flush=True)
        except Exception as e:
            print(f"[messenger] prueba carpeta spam …{str(pid)[-4:]}: {type(e).__name__}", flush=True)


def _fallo(page_id: str, psid: str) -> str:
    """Nombre de la métrica para un envío que no salió."""
    if _humano_activo(page_id, psid):
        return "frenado_por_humano"
    return "no_disponible" if (page_id, psid) in _no_disp else "errores_envio"


def _enviar(page_id: str, psid: str, texto: str) -> bool:
    if _humano_activo(page_id, psid):
        return False  # una persona del equipo está atendiendo este chat
    token = _token(page_id)
    if not token:
        print(f"[messenger] sin token para la página {page_id}", flush=True)
        return False
    ok = True
    for i in range(0, len(texto), 1900):  # límite de Messenger: 2000 caracteres por mensaje
        r = requests.post(f"{GRAPH}/me/messages", params={"access_token": token}, timeout=15, json={
            "recipient": {"id": psid}, "messaging_type": "RESPONSE", "message": {"text": texto[i:i + 1900]}})
        if r.status_code != 200:
            ok = False
            if _codigo_meta(r) in _NO_DISPONIBLE:
                _marcar_no_disponible(page_id, psid)
            else:
                print(f"[messenger] error al enviar ({r.status_code}): {r.text[:200]}", flush=True)
            break
    return ok


def _partes(texto: str) -> list[str]:
    """Respuestas largas en dos burbujas: el primer párrafo y el resto (instrucciones para llamar)."""
    parrafos = [p.strip() for p in re.split(r"\n\s*\n", texto or "") if p.strip()]
    if len(parrafos) < 2 or len(texto) < 180:
        return [texto]
    return [parrafos[0], "\n\n".join(parrafos[1:])]


def _enviar_en_partes(page_id: str, psid: str, texto: str) -> bool:
    partes = _partes(texto)
    for i, parte in enumerate(partes):
        if i:
            _accion(page_id, psid, "typing_on")
            time.sleep(1.5)
        if not _enviar(page_id, psid, parte):
            return False
    return True


def _accion(page_id: str, psid: str, tipo: str) -> None:
    token = _token(page_id)
    if token:
        try:
            requests.post(f"{GRAPH}/me/messages", params={"access_token": token}, timeout=5,
                          json={"recipient": {"id": psid}, "sender_action": tipo})
        except Exception:
            pass


def _telefono(page_id: str, idioma: str, psid: str = "", servicio: str | None = None) -> str:
    """MESSENGER_PAGE_PHONES = {"<page_id>": "+18447750120"} o {"<page_id>": {"en": "+1…", "es": "+1…"}}.
    Chats de HVAC en la página de plomería: MESSENGER_HVAC_PHONES = {"<page_id>": "+1…"} (sin número: no hay tarjeta)."""
    svc = servicio if servicio is not None else _servicio(page_id, psid)
    if svc == plumbing.SERVICIO_HVAC:
        v = _json_env("MESSENGER_HVAC_PHONES").get(page_id)
    else:
        v = _json_env("MESSENGER_PAGE_PHONES").get(page_id)
    if isinstance(v, dict):
        v = v.get(idioma) or v.get("en") or v.get("es")
    num = re.sub(r"\D", "", str(v or ""))
    if len(num) == 10:
        num = "1" + num
    return f"+{num}" if len(num) == 11 else ""


# Landing de cada fanpage (botón «🌐 dentistlatino.com» en algunos recordatorios). Solo Dentista Latino tiene landing
# en inglés; en las demás los chats en inglés reciben la tarjeta normal. Edwar confirmó los números (2026-12-09). Los botones principales de cada landing usan el
# mismo número de su fanpage (verificado 2026-12-09).
LANDINGS = {
    "617088438163804": {"es": "https://dentistlatino.com/home-spa-cary/"},     # ProCare · Caribay
    "579457641927025": {"es": "https://dentistlatino.com/home-spa-cordova/"},  # Selena Humboldt · Cordova
    "615312844992080": {"es": "https://dentistlatino.com/home-spa-cla/"},      # Olivia Garcia · Clara
    "483631408161200": {"es": "https://dentistlatino.com/home-spa-kevin/"},    # Arlet Allerton · Kevin
    "206710499198387": {"es": "https://dentistlatino.com/home-spa-seb/"},      # Marina Wilson · Sebastian
    "220499631147731": {"es": "https://dentistlatino.com/home-spa-est/"},      # PerfectSmile · Esteban
    "231985673330880": {"es": "https://dentistlatino.com/home-spa-l/"},        # Dental Care Professionals · Luis
    "100806385416210": {"es": "https://dentistlatino.com/home-spa/",            # Dentista Latino · Angela
                        "en": "https://dentistlatino.com/"},
    "198222373382362": {"es": "https://dentistlatino.com/home-spa-dou/"},      # Dental Smile Clinic · You
}
LANDING_EN_MINUTOS = (210, 330, 22 * 60)  # recordatorios que llevan el botón de la landing


def _landing(page_id: str, idioma: str) -> str:
    url = (LANDINGS.get(page_id) or {}).get(idioma, "")
    return f"{url}?utm_source=messenger&utm_medium=bot" if url else ""


def _boton_llamar(page_id: str, psid: str, idioma: str, texto: str = "", web: str = "") -> bool:
    """Tarjeta igual a la de ManyChat: '📞 CALL NOW' + botón con el número de ESA página."""
    if _humano_activo(page_id, psid):
        return False
    # Incluye las tarjetas que quedaron programadas antes de que empezara el cierre.
    if not _es_plumbing(page_id) and _cfg.get("aviso_feriado", lambda: "")():
        return False
    tel = _telefono(page_id, idioma, psid)
    if not tel:
        print(f"[messenger] sin teléfono configurado para la página {page_id}: no envío botón", flush=True)
        return False
    token = _token(page_id)
    titulo = f"({tel[2:5]}) {tel[5:8]}-{tel[8:]}"
    cuerpo = texto or _txt(page_id, "TARJETA", psid).get(idioma) or TARJETA_EN
    try:
        r = requests.post(f"{GRAPH}/me/messages", params={"access_token": token}, timeout=15, json={
            "recipient": {"id": psid}, "messaging_type": "RESPONSE",
            "message": {"attachment": {"type": "template", "payload": {
                "template_type": "button", "text": cuerpo[:640],
                "buttons": [{"type": "phone_number", "title": titulo, "payload": tel}]
                + ([{"type": "web_url", "url": web, "title": "🌐 dentistlatino.com"}] if web else [])}}}})
    except Exception as e:
        print(f"[messenger] error botón: {type(e).__name__}", flush=True)
        _metrica(page_id, "error_boton")
        return False
    if r.status_code != 200:
        if _codigo_meta(r) in _NO_DISPONIBLE:
            _marcar_no_disponible(page_id, psid)
        else:
            print(f"[messenger] error botón ({r.status_code}): {r.text[:200]}", flush=True)
            _metrica(page_id, "error_boton")
    return r.status_code == 200


_seq_ia: dict = {}


def _tarjeta_suave(page_id: str, idioma: str) -> str:
    idioma = "en" if _es_plumbing(page_id) else (idioma if idioma in TARJETA_SUAVE else "es")
    zip_ = plumbing.ZIP if _es_plumbing(page_id) else TARJETA_SUAVE_ZIP[idioma]  # igual para HVAC
    return f"{random.choice(TARJETA_SUAVE[idioma])}\n{zip_}" if zip_ else random.choice(TARJETA_SUAVE[idioma])


def _programar_tarjeta(page_id: str, psid: str, idioma: str, texto: str | None = None) -> None:
    """Tarjeta de llamar: inmediata en la primera respuesta; después, una sola vez cuando la charla
    se calma (MESSENGER_TARJETA_SEG sin que la persona escriba ni la IA responda)."""
    clave = (page_id, psid)
    with _lock:
        _seq_ia[clave] = _seq_ia.get(clave, 0) + 1
        seq = _seq_ia[clave]
    with _cfg["get_conn"]() as c:
        f = c.execute("SELECT tarjeta FROM fb_estado WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
    if not (f and f[0]) or texto:
        _mandar_tarjeta(page_id, psid, idioma, texto)  # la de "cuando estés listo" va de una vez
        return

    def esperar():
        time.sleep(int(os.environ.get("MESSENGER_TARJETA_SEG") or 15))
        with _lock:
            if _seq_ia.get(clave) != seq or _pendientes.get(clave):
                return  # la conversación siguió: la tarjeta saldrá cuando se calme
        _mandar_tarjeta(page_id, psid, idioma)
    threading.Thread(target=esperar, daemon=True).start()


def _mandar_tarjeta(page_id: str, psid: str, idioma: str, texto: str | None = None) -> None:
    if _boton_llamar(page_id, psid, idioma, texto or ""):
        _metrica(page_id, "tarjetas")
        # Respaldo: a veces Meta no muestra el botón hasta recargar. El número en texto siempre se ve y se toca.
        tel = _telefono(page_id, idioma, psid)
        if tel:
            _enviar(page_id, psid, f"📞 ({tel[2:5]}) {tel[5:8]}-{tel[8:]}")
        with _cfg["get_conn"]() as c:
            c.execute("UPDATE fb_estado SET tarjeta=? WHERE page_id=? AND psid=?", (int(time.time()), page_id, psid))


# ── Comentarios en publicaciones y anuncios (reemplaza "Comentarios Auto-Respuesta" de ManyChat) ──
_COMENTARIOS = {
    "es": ["Si estamos disponibles. Puedes llamarnos ahora para ver su caso y con gusto te ayudaremos con tu problema dental.",
           "Si tenemos clinicas en todo el Pais. 📞 No dudes en llamarnos, con gusto te proporcionaremos toda la información y asistencia necesaria.",
           "Tenemos clinicas en todo el area. Puedes llamarnos ahora para ver su caso y con gusto te ayudaremos con tu problema dental.",
           "Hola tenemos clinicas cercanas a tu ubicacion. Llamanos y con gusto te conectaremos con la clinica mas cercana a tu ubicacion."],
    "en": ["Yes, we're available! Call us now so we can review your case and gladly help with your dental problem.",
           "We have clinics all over the country. 📞 Give us a call and we'll gladly provide all the information and help you need.",
           "We have clinics all around your area. Call us now so we can review your case and help with your dental problem.",
           "Hi! We have clinics near your location. Call us and we'll gladly connect you with the closest clinic."],
}

def _modo_comentarios(page_id: str) -> str:
    return _json_env("MESSENGER_COMENTARIOS").get(page_id, "observar")


_post_servicio: dict = {}


def _servicio_publicacion(page_id: str, post_id: str, token: str | None) -> str:
    """'hvac'/'plumbing' según el texto de la publicación o anuncio comentado (se guarda en memoria)."""
    if not post_id or not token:
        return ""
    if post_id not in _post_servicio:
        try:
            r = requests.get(f"{GRAPH}/{post_id}", params={"fields": "message", "access_token": token}, timeout=10)
            _post_servicio[post_id] = plumbing.clasificar((r.json() or {}).get("message") or "") if r.ok else ""
        except Exception:
            _post_servicio[post_id] = ""
    return _post_servicio[post_id]


def _moderar(page_id: str, cid: str, texto: str) -> bool:
    """Oculta comentarios ofensivos, de burla, spam o sin interés (también respuestas a otros comentarios).
    MESSENGER_MODERAR: "ocultar" (por defecto: solo lo ven su autor y sus amigos), "eliminar" o "no".
    Devuelve True si el comentario se quitó de la vista."""
    modo = (os.environ.get("MESSENGER_MODERAR") or "ocultar").strip().lower()
    fn = _cfg.get("moderar")
    if modo not in ("ocultar", "eliminar") or not fn or not texto:
        return False
    d = fn(texto)
    if d.get("accion") != "ocultar":
        return False
    token = _token(page_id)
    if not token:
        return False
    try:
        if modo == "eliminar":
            r = requests.delete(f"{GRAPH}/{cid}", params={"access_token": token}, timeout=15)
        else:
            r = requests.post(f"{GRAPH}/{cid}", params={"access_token": token}, timeout=15, data={"is_hidden": "true"})
    except Exception as e:
        print(f"[messenger] moderación: {type(e).__name__}", flush=True)
        return False
    ok = r.status_code == 200
    _metrica(page_id, f"comentarios_{'eliminados' if modo == 'eliminar' else 'ocultos'}" if ok else "error_moderacion")
    print(f"[messenger] comentario en {page_id} {'eliminado' if modo == 'eliminar' else 'oculto'}"
          f"={ok} ({d.get('motivo')}){'' if ok else ' ' + r.text[:150]}", flush=True)
    return ok


def _comentario(page_id: str, v: dict, forzar: bool = False) -> None:
    cid = str(v.get("comment_id") or "")
    autor = v.get("from") or {}
    if not cid or str(autor.get("id")) == page_id:
        return  # respuestas de la propia página
    if not forzar and not _registrar(f"c:{cid}", page_id, str(autor.get("id") or cid)):
        return  # Meta reenvió el mismo comentario
    if not forzar and _moderar(page_id, cid, (v.get("message") or "").strip()):
        return  # ofensivo, burla o sin interés: se ocultó y no se contesta
    if v.get("parent_id") and v.get("post_id") and v["parent_id"] != v["post_id"]:
        return  # solo se contestan comentarios de primer nivel (igual que ManyChat)
    if not forzar and _modo_comentarios(page_id) == "responder" and not _abierto(page_id):
        with _cfg["get_conn"]() as c:
            c.execute("CREATE TABLE IF NOT EXISTS fb_cola_coment (cid TEXT PRIMARY KEY, page_id TEXT, v TEXT, ts INTEGER)")
            c.execute("INSERT OR IGNORE INTO fb_cola_coment VALUES (?,?,?,?)", (cid, page_id, json.dumps(v), int(time.time())))
        print(f"[messenger] comentario en página {page_id} fuera de horario — en espera hasta abrir", flush=True)
        return
    texto = (v.get("message") or "").strip()
    det = _cfg.get("detectar_idioma")
    idioma = "es"
    try:
        idioma = det(texto) if det and texto else "es"
    except Exception:
        pass
    idioma = idioma if idioma in ("en", "es") else "es"
    if _es_plumbing(page_id):
        idioma = "en"  # Lead Smart: solo inglés
    modo = _modo_comentarios(page_id)
    print(f"[messenger] comentario en página {page_id} ({idioma}) · modo {modo}", flush=True)
    if modo != "responder":
        return
    token = _token(page_id)
    svc = None
    if _es_plumbing(page_id):  # plomería o HVAC: por el comentario y, si no, por el texto de la publicación/anuncio
        svc = plumbing.clasificar(texto) or _servicio_publicacion(page_id, str(v.get("post_id") or ""), token) \
            or plumbing.SERVICIO_PLOMERIA
    tel = _telefono(page_id, idioma, servicio=svc)
    if not token or not tel:
        print(f"[messenger] comentario sin token o teléfono para {page_id}", flush=True)
        return
    visible = f"({tel[2:5]}) {tel[5:8]}-{tel[8:]}"
    import random
    publico = f"{random.choice(_txt(page_id, 'COMENTARIOS', servicio=svc)[idioma])}\n{visible}"
    r1 = requests.post(f"{GRAPH}/{cid}/comments", params={"access_token": token}, timeout=15,
                       data={"message": publico})
    r2 = requests.post(f"{GRAPH}/{cid}/likes", params={"access_token": token}, timeout=15)
    nombre = str(autor.get("name") or "").split(" ")[0]
    saludo = _txt(page_id, "SALUDO_COMENTARIO", servicio=svc)[idioma].replace("{nombre}", nombre).replace("  ", " ")
    r3 = requests.post(f"{GRAPH}/me/messages", params={"access_token": token}, timeout=15, json={
        "recipient": {"comment_id": cid}, "message": {"attachment": {"type": "template", "payload": {
            "template_type": "button", "text": saludo,
            "buttons": [{"type": "phone_number", "title": visible, "payload": tel}]}}}})
    def res(r):
        return "ok" if r.status_code == 200 else f"error {r.status_code}: {r.text[:120]}"
    print(f"[messenger] comentario respondido · público {res(r1)} · like {res(r2)} · privado {res(r3)}", flush=True)
    privado_ok = r3.status_code == 200 or _codigo_meta(r3) in _YA_RESPONDIDO  # ya tenía respuesta privada: no es falla
    _metrica(page_id, "comentarios" if r1.status_code == 200 and privado_ok else "errores_comentario")


# ── Métricas para la oficina 3D y el resumen diario (solo conteos, sin datos de pacientes) ──
PAGINAS = {
    "617088438163804": "ProCare - Dental Center", "579457641927025": "Dra Selena Humboldt",
    "615312844992080": "Dra. Olivia Garcia", "483631408161200": "Dentista Arlet Allerton",
    "198222373382362": "Dental Smile Clinic", "206710499198387": "Dr. Dentista Marina Wilson",
    "220499631147731": "PerfectSmile", "231985673330880": "Dental Care Professionals",
    "100806385416210": "Dentista Latino",
    "179423218588823": "Emma Taylor (Plumbing)",  # Lead Smart · plomería (MESSENGER_NICHO)
}
ETIQUETAS_MANUALES = ("Sugerir zip", "Pide humano", "Fuera de horario")
# Páginas sin nadie del equipo atendiendo: la IA responde todo, nunca pasa el chat a un humano ni se aparta por
# mensajes de otra app. Dental Smile Clinic era de Douglas (salió en dic-2026).
PAGINAS_SOLO_IA = {"198222373382362"}
OFFSET_CCS = 4 * 3600  # Caracas = UTC-4, sin horario de verano


def _dia_ccs(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime((ts or time.time()) - OFFSET_CCS))


def _inicio_dia(dia: str) -> int:
    import calendar
    return calendar.timegm(time.strptime(dia, "%Y-%m-%d")) + OFFSET_CCS


def _metrica(page_id: str, clave: str, n: int = 1) -> None:
    try:
        with _cfg["get_conn"]() as c:
            c.execute("CREATE TABLE IF NOT EXISTS fb_metricas (dia TEXT, page_id TEXT, clave TEXT, n INTEGER, "
                      "PRIMARY KEY (dia, page_id, clave))")
            c.execute("""INSERT INTO fb_metricas VALUES (?,?,?,?)
                         ON CONFLICT(dia, page_id, clave) DO UPDATE SET n = n + excluded.n""",
                      (_dia_ccs(), page_id, clave, n))
    except Exception as e:
        print(f"[messenger] métrica: {type(e).__name__}", flush=True)


def resumen(dia: str | None = None) -> dict:
    """Números del día (hora Caracas) por página: chats, idioma, respuestas, comentarios, etiquetas, errores."""
    dia = dia or _dia_ccs()
    t0, t1 = _inicio_dia(dia), _inicio_dia(dia) + 86400
    pags = {pid: {"nombre": n, "chats": 0, "es": 0, "en": 0, "etiquetas": {}} for pid, n in PAGINAS.items()}
    manuales = []
    with _cfg["get_conn"]() as c:
        for tabla in ("fb_metricas (dia TEXT, page_id TEXT, clave TEXT, n INTEGER, PRIMARY KEY (dia, page_id, clave))",
                      "fb_etiquetado (page_id TEXT, psid TEXT, nombre TEXT, ts INTEGER, PRIMARY KEY (page_id, psid, nombre))"):
            c.execute(f"CREATE TABLE IF NOT EXISTS {tabla}")
        for pid, clave, n in c.execute("SELECT page_id, clave, n FROM fb_metricas WHERE dia=?", (dia,)).fetchall():
            pags.setdefault(pid, {"nombre": pid, "chats": 0, "es": 0, "en": 0, "etiquetas": {}})[clave] = n
        for pid, idioma, n in c.execute("""SELECT page_id, idioma, COUNT(*) FROM fb_estado
                                           WHERE ult_usuario >= ? AND ult_usuario < ? GROUP BY page_id, idioma""",
                                        (t0, t1)).fetchall():
            if pid in pags:
                pags[pid]["chats"] += n
                if idioma in ("es", "en"):
                    pags[pid][idioma] += n
        for pid, nombre, n in c.execute("""SELECT page_id, nombre, COUNT(*) FROM fb_etiquetado
                                           WHERE ts >= ? AND ts < ? GROUP BY page_id, nombre""", (t0, t1)).fetchall():
            if pid in pags:
                pags[pid]["etiquetas"][nombre] = n
        for pid, psid, nombre, ts in c.execute(
                f"""SELECT page_id, psid, nombre, ts FROM fb_etiquetado WHERE ts >= ? AND nombre IN
                    ({",".join("?" * len(ETIQUETAS_MANUALES))}) ORDER BY ts DESC LIMIT 50""",
                (int(time.time()) - 48 * 3600, *ETIQUETAS_MANUALES)).fetchall():
            manuales.append({"page_id": pid, "pagina": PAGINAS.get(pid, pid), "etiqueta": nombre,
                             "chat": hashlib.sha256(psid.encode()).hexdigest()[:8],
                             "hora_caracas": time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts - OFFSET_CCS))})
    claves = ("chats", "es", "en", "respuestas", "tarjetas", "recordatorios", "comentarios",
              "errores_envio", "errores_comentario", "no_disponible", "dejado_a_otra_app",
              "preguntas", "botones_tocados", "reintentos", "sin_interes", "solo_manana", "error_pregunta",
              "error_boton", "ya_encontro", "cita_si", "cita_no", "quiere_llamar", "exp_excelente", "exp_buena",
              "exp_mejorar")
    tot = {k: sum(p.get(k, 0) for p in pags.values()) for k in claves}
    tot["etiquetas"] = {}
    for p in pags.values():
        for k, v in p["etiquetas"].items():
            tot["etiquetas"][k] = tot["etiquetas"].get(k, 0) + v
    return {"dia": dia, "hora_caracas": time.strftime("%H:%M", time.gmtime(time.time() - OFFSET_CCS)),
            "totales": tot, "paginas": pags, "manuales": manuales}


def _enviar_a_oficina() -> None:
    url = (os.environ.get("OFICINA_URL") or "https://oficina-visual-production.up.railway.app") + "/api/ingesta/messenger"
    k = os.environ.get("CALLGRID_API_KEY", "")
    if not k:
        return
    firma = hmac.new(k.encode(), b"oficina-ingesta", hashlib.sha256).hexdigest()
    try:
        r = requests.post(url, json=resumen(), headers={"x-oficina-token": firma}, timeout=15)
        if r.status_code != 200:
            print(f"[messenger] oficina respondió {r.status_code}: {r.text[:120]}", flush=True)
    except Exception as e:
        print(f"[messenger] oficina: {type(e).__name__}", flush=True)


def _bucle_oficina() -> None:
    time.sleep(60)
    while True:
        _enviar_a_oficina()
        time.sleep(int(os.environ.get("OFICINA_CADA_SEG") or 600))


# Texto de la tarjeta de llamar. El sistema de llamadas pide el código postal de 5 dígitos justo después
# del idioma; muchos no lo marcan y la llamada se pierde (≈1 de cada 5 en nov-2026), por eso se recuerda siempre.
TARJETA_ES = ("📞 LLAMA AHORA\nAl llamar marca tu código postal de 5 dígitos.")
TARJETA_EN = "📞 CALL NOW\nHave your 5-digit zip code ready: the call will ask you to type it."
# Cuando la persona lo deja para después: se le deja el número sin el "LLAMA AHORA" (2026-12-15).
TARJETA_SUAVE = {
    "es": ["📞 Te dejo nuestro número para que nos llames cuando estés listo.",
           "📞 Aquí tienes nuestro número para que nos llames cuando puedas.",
           "📞 Guarda nuestro número y llámanos cuando te desocupes."],
    "en": ["📞 Here's our number so you can call us whenever you're ready.",
           "📞 I'll leave you our number so you can call us when it works for you.",
           "📞 Save our number and give us a call whenever you're free."],
}
TARJETA_SUAVE_ZIP = {"es": "Al llamar marca tu código postal de 5 dígitos.",
                     "en": "When you call, have your 5-digit zip code ready."}

_RECORDATORIOS = {
    # (minutos desde el último mensaje de la persona, texto) — siempre dentro de la ventana de 24 h de Meta y
    # solo en horario de compradores (fuera de horario se salta al siguiente que corresponda).
    # 2026-12-09: pasan de 3 a 9 (≈ cada hora el mismo día + uno al día siguiente), cada uno con otro ángulo.
    # Todos llevan detrás una pregunta con botones de respuesta rápida (_PREGUNTAS): al tocar uno se envía como
    # mensaje de la persona, Meta abre otras 24 h y el ciclo de recordatorios vuelve a empezar.
    # Se cortan solos si la persona vuelve a escribir, dice que no quiere mensajes o bloquea la página.
    "es": [(30, "📞 Recuerda agendar tu cita llamando ahora. ¡Quedamos atentos a tu llamada! 😊 "
                "Al llamar marca tu código postal de 5 dígitos."),
           (90, "😊 Aún estás a tiempo de agendar tu cita hoy. Llámanos ahora, ¡quedamos atentos! "
                "Marca tu código postal de 5 dígitos."),
           (150, "La llamada es gratis y en un par de minutos te ponemos en contacto con un dentista de tu zona 🦷 "
                 "Toca el botón y marca tu código postal de 5 dígitos."),
           (210, "Con una llamada te conectamos con un dentista cerca de ti 🦷 Cuando quieras, toca el botón "
                 "y marca tu código postal."),
           (270, "Cada día muchas personas nos llaman para encontrar dentista cerca de su casa 📞 "
                 "Al llamar marca tu código postal de 5 dígitos."),
           (330, "Un consejo: ten a mano tu código postal antes de llamar, así la llamada es más rápida 📍 "
                 "Márcalo completo cuando te lo pidan."),
           (390, "Si no te contestaron antes, ahora puede ser buen momento para intentarlo 😊 "
                 "Toca el botón y marca tu código postal."),
           (450, "Si puedes ahora, toca el botón para llamar 😊 "
                 "Marca tu código postal de 5 dígitos."),
           (22 * 60, "{saludo} 😊 Te recordamos que hoy puedes agendar tu cita llamándonos. ¡Quedamos atentos a "
                     "tu llamada! 📞 Marca tu código postal de 5 dígitos.")],
    "en": [(30, "📞 Remember to book your appointment by calling now. We're looking forward to your call! 😊 "
                "Have your 5-digit zip code ready."),
           (90, "😊 There's still time to book your appointment today. Call us now, we're here for you! "
                "Type your 5-digit zip code when asked."),
           (150, "The call is free and in a couple of minutes we connect you with a dentist in your area 🦷 "
                 "Tap the button and have your 5-digit zip code ready."),
           (210, "One call and we connect you with a dentist near you 🦷 Whenever you're ready, tap the button "
                 "and have your zip code ready."),
           (270, "Every day many people call us to find a dentist near home 📞 "
                 "Have your 5-digit zip code ready."),
           (330, "Quick tip: have your zip code handy before calling so the call goes faster 📍 "
                 "Type it in full when asked."),
           (390, "If nobody answered earlier, now may be a good time to try again 😊 "
                 "Tap the button and type your 5-digit zip code when asked."),
           (450, "If you can now, tap the button to call 😊 Have your 5-digit zip code ready."),
           (22 * 60, "{saludo} 😊 Just a reminder that you can book your appointment today by calling us. "
                     "We're looking forward to your call! 📞 Have your 5-digit zip code ready.")],
}
# Pregunta con botones de respuesta rápida que va DESPUÉS de la tarjeta de llamar (minutos → texto, opciones).
# Al tocar un botón, Messenger lo envía como mensaje de la persona (máx. 20 caracteres por botón).
_PREGUNTAS = {
    "es": {30: ("¿Te ayudo a encontrar dentista hoy? 😊", ["✅ Sí, por favor", "Tengo una duda"]),
           90: ("¿Pudiste llamarnos? 😊", ["✅ Sí", "❌ No"]),
           150: ("¿Para cuándo te gustaría tu cita? 📅", ["⚡ Lo antes posible", "📅 Esta semana", "🗓️ Más adelante"]),
           210: ("¿Qué tratamiento estás buscando? 🦷", ["Implantes", "Dentaduras", "Otro tratamiento"]),
           270: ("¿Tienes dolor o es una urgencia?", ["Sí, tengo dolor", "No, es una consulta"]),
           330: ("¿A qué hora te queda mejor llamar? 📞", ["Ahora", "Más tarde", "Mañana"]),
           390: ("¿Qué pasó cuando llamaste?", ["No contestaron", "Se cortó", "Aún no llamo"]),
           450: ("¿Te gustaría que te recuerde mañana para llamar? 😊", ["✅ Sí, recuérdame", "📞 Llamo ahora", "⏰ Hoy más tarde"]),
           22 * 60: ("¿Sigues buscando dentista? 🦷", ["✅ Sí", "Ya encontré"])},
    "en": {30: ("Can I help you find a dentist today? 😊", ["✅ Yes, please", "I have a question"]),
           90: ("Were you able to reach us? 😊", ["✅ Yes", "❌ No"]),
           150: ("When would you like your appointment? 📅", ["⚡ As soon as I can", "📅 This week", "🗓️ Later on"]),
           210: ("What treatment are you looking for? 🦷", ["Implants", "Dentures", "Other treatment"]),
           270: ("Are you in pain or is it urgent?", ["Yes, I'm in pain", "No, just a checkup"]),
           330: ("What time works best for you to call? 📞", ["Now", "Later today", "Tomorrow"]),
           390: ("What happened when you called?", ["No one answered", "The call dropped", "Haven't called yet"]),
           450: ("Would you like me to remind you tomorrow to call? 😊", ["✅ Yes, remind me", "📞 I'll call now", "⏰ Later today"]),
           22 * 60: ("Are you still looking for a dentist? 🦷", ["✅ Yes", "Found one already"])},
}


# Viernes y sábado: el fin de semana hay menos clínicas (sábado 9–3 PM ET, domingo cerrado), así que no se ofrece
# «mañana»: se empuja a llamar hoy. «Mañana temprano» el viernes deja solo el recordatorio del sábado en la mañana.
_PREGUNTAS_FINDE = {
    4: {"es": {330: ("¿A qué hora te queda mejor llamar hoy? 📞", ["📞 Ahora", "⏰ En un rato", "📅 Mañana temprano"]),
               450: ("¿Puedes llamarnos hoy? 📞 El fin de semana hay menos clínicas disponibles.",
                     ["📞 Llamo ahora", "⏰ Hoy más tarde", "📅 Mañana temprano"])},
        "en": {330: ("What time works best for you to call today? 📞", ["📞 Now", "⏰ In a bit", "📅 Tomorrow AM"]),
               450: ("Can you call us today? 📞 There are fewer clinics available on the weekend.",
                     ["📞 I'll call now", "⏰ Later today", "📅 Tomorrow AM"])}},
    5: {"es": {330: ("Hoy sábado atienden hasta las 3 PM (hora del Este) 📞 ¿Llamas antes?",
                     ["📞 Llamo ahora", "⏰ En un rato"]),
               450: ("Hoy sábado atienden hasta las 3 PM (hora del Este) 📞 ¿Llamas antes?",
                     ["📞 Llamo ahora", "⏰ En un rato"])},
        "en": {330: ("Today (Saturday) clinics answer until 3 PM Eastern 📞 Can you call before then?",
                     ["📞 I'll call now", "⏰ In a bit"]),
               450: ("Today (Saturday) clinics answer until 3 PM Eastern 📞 Can you call before then?",
                     ["📞 I'll call now", "⏰ In a bit"])}},
}


def _saludo(idioma: str) -> str:
    """Buenos días / buenas tardes / buenas noches según la hora del Este (horario de los compradores)."""
    try:
        from zoneinfo import ZoneInfo
        h = __import__("datetime").datetime.now(ZoneInfo("America/New_York")).hour
    except Exception:
        h = 12
    if idioma == "en":
        return "Good morning!" if h < 12 else "Good afternoon!" if h < 18 else "Good evening!"
    return "¡Buenos días!" if h < 12 else "¡Buenas tardes!" if h < 19 else "¡Buenas noches!"


def _pregunta_del_dia(idioma: str, minutos: int, page_id: str = "", psid: str = ""):
    """Pregunta con botones para este recordatorio, ajustada al día (hora del Este)."""
    try:
        from zoneinfo import ZoneInfo
        dia = __import__("datetime").datetime.now(ZoneInfo("America/New_York")).weekday()
    except Exception:
        dia = -1
    return (_txt(page_id, "PREGUNTAS_FINDE", psid).get(dia, {}).get(idioma, {}).get(minutos)
            or _txt(page_id, "PREGUNTAS", psid)[idioma].get(minutos))


def _preguntar(page_id: str, psid: str, texto: str, opciones: list[str]) -> bool:
    """Tarjeta con botones de opción (como el del teléfono, máx. 3). Al tocar uno, Messenger lo muestra como
    mensaje de la persona y nos llega como postback (cuenta como respuesta: reabre las 24 h)."""
    if _humano_activo(page_id, psid):
        return False
    token = _token(page_id)
    if not token:
        return False
    try:
        r = requests.post(f"{GRAPH}/me/messages", params={"access_token": token}, timeout=15, json={
            "recipient": {"id": psid}, "messaging_type": "RESPONSE",
            "message": {"attachment": {"type": "template", "payload": {
                "template_type": "button", "text": texto[:640],
                "buttons": [{"type": "postback", "title": o[:20], "payload": f"RS_OPC_{i}"}
                            for i, o in enumerate(opciones[:3])]}}}})
    except Exception as e:
        print(f"[messenger] error pregunta: {type(e).__name__}", flush=True)
        return False
    if r.status_code != 200:
        print(f"[messenger] error pregunta ({r.status_code}): {r.text[:200]}", flush=True)
        _metrica(page_id, "error_pregunta")
    return r.status_code == 200


# Flujo de cierre para quien toca «Ya encontré»: ¿ya tiene cita? → experiencia (2026-12-09).
_CIERRE = {
    "es": {"cita_q": ("¡Qué bueno! 😊 ¿Ya tienes tu cita programada?",
                      ["✅ Sí, ya tengo cita", "📅 Aún no", "📞 Quiero llamar"]),
           "cita_si": "¡Excelente! 🎉 Que te vaya muy bien en tu cita. Si más adelante necesitas otro tratamiento, "
                      "aquí estamos.",
           "cita_no": "¡Te ayudamos a conseguirla hoy mismo! 📞 Llámanos y marca tu código "
                      "postal de 5 dígitos.",
           "llamar": "¡Perfecto! 📞 Toca el botón para llamar y marca tu código postal de "
                     "5 dígitos.",
           "exp_q": ("¿Cómo fue tu experiencia con nosotros?", ["⭐ Excelente", "👍 Buena", "🤔 Podría mejorar"]),
           "exp_ok": "¡Muchas gracias por contarnos! 🙏 Te deseamos lo mejor con tu sonrisa 😊",
           "exp_mejorar": "Gracias por decírnoslo 🙏 ¿Qué podríamos hacer mejor? Cuéntame aquí, nos ayuda mucho."},
    "en": {"cita_q": ("That's great! 😊 Do you already have your appointment scheduled?",
                      ["✅ Yes, I have one", "📅 Not yet", "📞 I want to call"]),
           "cita_si": "Excellent! 🎉 Good luck with your appointment. If you need another treatment later, we're "
                      "here for you.",
           "cita_no": "We can help you get one today! 📞 Give us a call and type your 5-digit zip code when asked.",
           "llamar": "Perfect! 📞 Tap the button to call and type your 5-digit zip code when asked.",
           "exp_q": ("How was your experience with us?", ["⭐ Excellent", "👍 Good", "🤔 Could be better"]),
           "exp_ok": "Thank you so much for letting us know! 🙏 We wish you the best with your smile 😊",
           "exp_mejorar": "Thanks for telling us 🙏 What could we do better? Tell me here, it really helps."},
}


def _texto_boton(texto: str) -> str:
    return re.sub(r"\s+", " ", (texto or "").strip()).lower()


def _estado_boton(page_id: str, psid: str, idioma: str, recordatorios: int) -> None:
    """La persona tocó un botón: ventana de 24 h reabierta y recordatorios en el paso indicado."""
    with _cfg["get_conn"]() as c:
        c.execute("""INSERT INTO fb_estado (page_id, psid, pausado, avisado, ult_usuario, recordatorios, idioma)
                     VALUES (?,?,0,0,?,?,?)
                     ON CONFLICT(page_id, psid) DO UPDATE SET ult_usuario=excluded.ult_usuario,
                       recordatorios=excluded.recordatorios, idioma=excluded.idioma, reintento=0""",
                  (page_id, psid, int(time.time()), recordatorios, idioma))


def _flujo_cierre(page_id: str, psid: str, texto: str) -> bool:
    """Respuestas fijas a los botones del cierre. Devuelve True si el mensaje era uno de esos botones."""
    t = _texto_boton(texto)
    for idioma, c in _txt(page_id, "CIERRE", psid).items():
        cita, exp = [_texto_boton(o) for o in c["cita_q"][1]], [_texto_boton(o) for o in c["exp_q"][1]]
        encontro = _txt(page_id, "ENCONTRO", psid)[idioma]
        sid = f"fb:{page_id}:{psid}"
        if t not in (encontro, *cita, *exp):
            continue
        with _cfg["get_conn"]() as conn:
            conn.execute("INSERT INTO messages (subscriber_id, role, content) VALUES (?, 'user', ?)", (sid, texto))
        if t == encontro:
            _estado_boton(page_id, psid, idioma, N_RECORDATORIOS)
            if _preguntar(page_id, psid, *c["cita_q"]):
                _historial(page_id, psid, f"{c['cita_q'][0]} (botones: {' / '.join(c['cita_q'][1])})")
            _metrica(page_id, "ya_encontro")
        elif t == cita[0]:  # ya tiene cita
            _estado_boton(page_id, psid, idioma, N_RECORDATORIOS)
            _enviar(page_id, psid, c["cita_si"])
            time.sleep(2)
            _preguntar(page_id, psid, *c["exp_q"])
            _historial(page_id, psid, f"{c['cita_si']}\n\n{c['exp_q'][0]} (botones: {' / '.join(c['exp_q'][1])})")
            _metrica(page_id, "cita_si")
        elif t in (cita[1], cita[2]):  # aún no / quiere llamar: vuelve el seguimiento
            _estado_boton(page_id, psid, idioma, 0)
            txt = c["cita_no"] if t == cita[1] else c["llamar"]
            _boton_llamar(page_id, psid, idioma, txt)
            _historial(page_id, psid, txt)
            _metrica(page_id, "cita_no" if t == cita[1] else "quiere_llamar")
        else:  # experiencia
            _estado_boton(page_id, psid, idioma, N_RECORDATORIOS)
            txt = c["exp_mejorar"] if t == exp[2] else c["exp_ok"]
            _enviar(page_id, psid, txt)
            _historial(page_id, psid, txt)
            _metrica(page_id, ("exp_excelente", "exp_buena", "exp_mejorar")[exp.index(t)])
        print(f"[messenger] CIERRE «{texto[:20]}» → {hashlib.sha256(psid.encode()).hexdigest()[:8]}", flush=True)
        return True
    return False


# Reintento para quien dijo que la llamada no entró / se cortó / nadie contestó (etiqueta «No conecta»).
REINTENTO_MIN = 25
_REINTENTO = {
    "es": "¡Ya puedes intentarlo de nuevo! 😊 Las líneas se liberan cada pocos minutos. Toca el botón "
          "y marca tu código postal completo de 5 dígitos.",
    "en": "You can try again now! 😊 The lines free up every few minutes. Tap the button and type your full "
          "5-digit zip code when asked.",
}
# 2026-12-10: Meta suspendió la cuenta de desarrollador (condición 7.e.i.2) un día después de pasar a 9
# recordatorios. Se vuelve a 3 por persona, con sus botones: los 3 con más toques del 9-10 dic (30 min
# «¿Te ayudo…?», 90 min «¿Pudiste llamarnos?» ≈50 toques, 22 h «¿Sigues buscando?» con el cierre «Ya encontré»).
# Los demás textos quedan arriba por si se quieren reutilizar, pero no se envían.
_MINUTOS_PERMITIDOS = (30, 90, 22 * 60)
_RECORDATORIOS = {k: [r for r in v if r[0] in _MINUTOS_PERMITIDOS] for k, v in _RECORDATORIOS.items()}
N_RECORDATORIOS = len(_RECORDATORIOS["es"])

# 2026-12-10: variantes por ciclo. Cada vez que la persona responde (o toca un botón) se abre una ventana nueva
# de 24 h y empieza otro ciclo de 3 recordatorios; para que no reciba los mismos textos del día anterior, cada
# ciclo usa otro juego de textos y de preguntas con botones (se recorren en orden y vuelven a empezar).
# Cada paso: (texto de la tarjeta, clave de la pregunta en _PREGUNTAS). {saludo} = buenos días/tardes/noches.
_CICLOS = {
    "es": [
        [(_RECORDATORIOS["es"][0][1], 30), (_RECORDATORIOS["es"][1][1], 90), (_RECORDATORIOS["es"][2][1], 22 * 60)],
        [("📅 No olvides agendar tu cita: con una sola llamada te conectamos con un dentista cerca de ti. "
          "¡Te esperamos! Marca tu código postal de 5 dígitos.", 150),
         ("📞 Seguimos aquí para ayudarte a agendar tu cita. Llámanos cuando puedas, ¡quedamos atentos! "
          "Marca tu código postal de 5 dígitos.", 390),
         ("{saludo} 😊 Hoy es un buen día para agendar tu cita. Llámanos y te conectamos con un dentista de tu "
          "zona. Marca tu código postal de 5 dígitos.", 22 * 60)],
        [("🦷 Tu sonrisa no puede esperar: agenda tu cita con una llamada. ¡Quedamos atentos! Marca tu código postal de 5 dígitos.", 210),
         ("😊 Te recordamos que la llamada es gratis y en pocos minutos agendas tu cita. Marca tu código postal de 5 dígitos.", 330),
         ("{saludo} 📞 Pasamos a recordarte tu cita pendiente. Llámanos hoy, ¡estamos para ayudarte! "
          "Marca tu código postal de 5 dígitos.", 22 * 60)],
        [("📞 Agenda hoy tu cita con una sola llamada. ¡Te esperamos! Marca tu código postal de 5 dígitos.", 270),
         ("⏰ Las líneas están abiertas ahora: es un buen momento para agendar tu cita. Marca tu código postal de 5 dígitos.", 450),
         ("{saludo} 😊 Recuerda que puedes agendar tu cita hoy mismo con una llamada. ¡Quedamos atentos! "
          "Marca tu código postal de 5 dígitos.", 22 * 60)],
    ],
    "en": [
        [(_RECORDATORIOS["en"][0][1], 30), (_RECORDATORIOS["en"][1][1], 90), (_RECORDATORIOS["en"][2][1], 22 * 60)],
        [("📅 Don't forget to book your appointment: one call and we connect you with a dentist near you. "
          "We're waiting for you! Have your 5-digit zip code ready.", 150),
         ("📞 We're still here to help you book your appointment. Call us when you can, we're here for you! "
          "Have your 5-digit zip code ready.", 390),
         ("{saludo} 😊 Today is a great day to book your appointment. Call us and we'll connect you with a dentist "
          "in your area. Have your 5-digit zip code ready.", 22 * 60)],
        [("🦷 Your smile can't wait: book your appointment with one call. We're looking forward to it! "
          "Have your 5-digit zip code ready.", 210),
         ("😊 Just a reminder: the call is free and you can book your appointment in a few minutes. "
          "Have your 5-digit zip code ready.", 330),
         ("{saludo} 📞 A quick reminder about your pending appointment. Call us today, we're here to help! "
          "Have your 5-digit zip code ready.", 22 * 60)],
        [("📞 Book your appointment today with just one call. We're waiting for you! Have your 5-digit zip code ready.", 270),
         ("⏰ Our lines are open now: it's a good time to book your appointment. Have your 5-digit zip code ready.", 450),
         ("{saludo} 😊 Remember you can book your appointment today with one call. We're looking forward to it! "
          "Have your 5-digit zip code ready.", 22 * 60)],
    ],
}


# 2026-12-29 (Edwar): además de los 3 de siempre (30 min, 1 h 30 y 22 h), uno a las 3 h que pide el código postal para
# revisar la cobertura (cobertura.pedir_en_recordatorio). Solo dental, y solo a quien no ha dado su ZIP; a los demás no
# se les manda nada en ese paso (siguen con 3). El texto sale de cobertura.TXT_REC.
ZIP_MINUTOS = 180
_RECORDATORIOS = {k: [v[0], v[1], (ZIP_MINUTOS, ""), v[2]] for k, v in _RECORDATORIOS.items()}
_CICLOS = {k: [[c[0], c[1], ("", ZIP_MINUTOS), c[2]] for c in v] for k, v in _CICLOS.items()}
N_RECORDATORIOS = len(_RECORDATORIOS["es"])


def _solo_el_ultimo(page_id: str) -> int:
    """Valor de `recordatorios` que deja pendiente solo el del día siguiente (plomería tiene 3 pasos; dental, 4)."""
    return len(_txt(page_id, "RECORDATORIOS")["en"]) - 1


def _servicio(page_id: str, psid: str = "") -> str:
    """En la página de plomería (Emma Taylor) cada chat es 'plumbing' o 'hvac'. En las demás páginas: ''."""
    if not _es_plumbing(page_id) or not psid:
        return ""
    with _cfg["get_conn"]() as c:
        return plumbing.servicio_de(c, page_id, psid)


def _marcar_servicio(page_id: str, psid: str, texto: str, fuente: str, forzar: bool = True) -> None:
    if not _es_plumbing(page_id) or not psid:
        return
    svc = plumbing.clasificar(texto)
    if not svc:
        return
    with _cfg["get_conn"]() as c:
        cambio = plumbing.guardar_servicio(c, page_id, psid, svc, fuente, forzar)
    if cambio:
        print(f"[messenger] chat {hashlib.sha256(psid.encode()).hexdigest()[:8]} → servicio {svc} (por {fuente})",
              flush=True)
        threading.Thread(target=_etiqueta_servicio, args=(page_id, psid, svc), daemon=True).start()


ETIQUETA_SERVICIO = {plumbing.SERVICIO_PLOMERIA: "Plumbing", plumbing.SERVICIO_HVAC: "HVAC"}


def _etiqueta_servicio(page_id: str, psid: str, svc: str) -> None:
    """Etiqueta HVAC o Plumbing apenas se sabe el servicio, y quita la otra si el chat cambió de servicio."""
    try:
        otra = ETIQUETA_SERVICIO[plumbing.SERVICIO_HVAC if svc == plumbing.SERVICIO_PLOMERIA
                                 else plumbing.SERVICIO_PLOMERIA]
        _quitar_etiqueta(page_id, psid, otra)
        _etiquetar_una_vez(page_id, psid, ETIQUETA_SERVICIO[svc])
    except Exception as e:
        print(f"[messenger] etiqueta de servicio: {type(e).__name__}", flush=True)


def _quitar_etiqueta(page_id: str, psid: str, nombre: str) -> None:
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetado (page_id TEXT, psid TEXT, nombre TEXT, ts INTEGER, "
                  "PRIMARY KEY (page_id, psid, nombre))")
        tenia = c.execute("SELECT 1 FROM fb_etiquetado WHERE page_id=? AND psid=? AND nombre=?",
                          (page_id, psid, nombre)).fetchone()
    if not tenia:
        return
    eid = _id_etiqueta(page_id, nombre, crear=False)
    if eid:
        r = requests.delete(f"{GRAPH}/{eid}/label", params={"access_token": _token(page_id), "user": psid},
                            timeout=20)
        if r.status_code != 200:
            print(f"[messenger] no pude quitar '{nombre}': {r.text[:150]}", flush=True)
            return
    with _cfg["get_conn"]() as c:
        c.execute("DELETE FROM fb_etiquetado WHERE page_id=? AND psid=? AND nombre=?", (page_id, psid, nombre))


def _txt(page_id: str, nombre: str, psid: str = "", servicio: str | None = None) -> dict:
    """Textos del nicho de la página: plomería/HVAC (Emma Taylor, según el chat) o dental (el resto)."""
    if _es_plumbing(page_id):
        svc = servicio if servicio is not None else _servicio(page_id, psid)
        return (plumbing.MSG_HVAC if svc == plumbing.SERVICIO_HVAC else plumbing.MSG)[nombre]
    return {"TARJETA": {"es": TARJETA_ES, "en": TARJETA_EN}, "RECORDATORIOS": _RECORDATORIOS, "CICLOS": _CICLOS,
            "PREGUNTAS": _PREGUNTAS, "PREGUNTAS_FINDE": _PREGUNTAS_FINDE, "CIERRE": _CIERRE,
            "ENCONTRO": {"es": "ya encontré", "en": "found one already"}, "REINTENTO": _REINTENTO,
            "RESCATE": _RESCATE, "AVISO_APERTURA": _AVISO_APERTURA, "COMENTARIOS": _COMENTARIOS,
            "SALUDO_COMENTARIO": {"es": "Hola {nombre}, ¡podemos ayudarte! 📞",
                                  "en": "Hi {nombre}, we can help! 📞"}}[nombre]


def _variante(page_id: str, psid: str, ult: int) -> int:
    """Número de ciclo de esta persona: sube 1 cada vez que llega un recordatorio de una ventana nueva."""
    try:
        with _cfg["get_conn"]() as c:
            c.execute("CREATE TABLE IF NOT EXISTS fb_ciclos (page_id TEXT, psid TEXT, ventana INTEGER, n INTEGER, "
                      "PRIMARY KEY (page_id, psid))")
            f = c.execute("SELECT ventana, n FROM fb_ciclos WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
            n = 0 if not f else (f[1] if f[0] == ult else f[1] + 1)
            c.execute("INSERT OR REPLACE INTO fb_ciclos VALUES (?,?,?,?)", (page_id, psid, ult, n))
        return n % len(_CICLOS["es"])
    except Exception as e:
        print(f"[messenger] error variante: {type(e).__name__}", flush=True)
        return 0


def _prueba_recordatorio() -> None:
    """Prueba manual: MESSENGER_PRUEBA_NOMBRE="Nombre" manda UNA vez la tarjeta + pregunta con botones del
    recordatorio de 1:30 h a quien con ese nombre escribió en la última hora (para ver cómo se ve)."""
    nombre = (os.environ.get("MESSENGER_PRUEBA_NOMBRE") or "").strip().lower()
    if not nombre:
        return
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_sistema (clave TEXT PRIMARY KEY, valor TEXT, ts INTEGER)")
        if c.execute("SELECT 1 FROM fb_sistema WHERE clave=?", (f"prueba:{nombre}",)).fetchone():
            return
        filas = c.execute("SELECT page_id, psid, idioma FROM fb_estado WHERE ult_usuario > ? "
                          "ORDER BY ult_usuario DESC LIMIT 400", (int(time.time()) - 3600,)).fetchall()
    for page_id, psid, idioma in filas:
        try:
            r = requests.get(f"{GRAPH}/{psid}", params={"fields": "name", "access_token": _token(page_id)},
                             timeout=10)
            n = ((r.json() or {}).get("name") or "").lower()
        except Exception:
            continue
        if nombre in n:
            idioma = idioma if idioma in _txt(page_id, "RECORDATORIOS", psid) else "es"
            minutos, texto = next(r for r in _txt(page_id, "RECORDATORIOS", psid)[idioma] if r[0] == 90)
            ok = _boton_llamar(page_id, psid, idioma, texto)
            time.sleep(2)
            ok2 = _preguntar(page_id, psid, *_txt(page_id, "PREGUNTAS", psid)[idioma][minutos])
            print(f"[messenger] PRUEBA recordatorio a {hashlib.sha256(psid.encode()).hexdigest()[:8]} "
                  f"(página {page_id}): tarjeta={ok} botones={ok2}", flush=True)
            with _cfg["get_conn"]() as c:
                c.execute("INSERT OR REPLACE INTO fb_sistema VALUES (?, 'ok', ?)",
                          (f"prueba:{nombre}", int(time.time())))
            return
    print(f"[messenger] PRUEBA: no encontré a nadie con ese nombre en la última hora ({len(filas)} chats)",
          flush=True)


def _bucle_humano() -> None:
    """Aparte de los recordatorios: con cientos pendientes esa vuelta dura más de una hora y el paciente esperaba."""
    while True:
        time.sleep(60)
        try:
            _retomar_tras_humano()
        except Exception as e:
            print(f"[messenger] error al retomar tras humano: {type(e).__name__}", flush=True)


def _bucle_recordatorios() -> None:
    time.sleep(30)
    try:
        _probar_spam()
    except Exception as e:
        print(f"[messenger] error prueba spam: {type(e).__name__}", flush=True)
    try:
        _prueba_recordatorio()
    except Exception as e:
        print(f"[messenger] error prueba: {type(e).__name__}", flush=True)
    # Cada página lleva su propia fila (2026-12-29): con una sola para todas, los de 30 min llegaban hasta 2 h tarde.
    # El ritmo por página no cambia: uno cada ~8 s, sin ráfagas.
    for i, pid in enumerate(sorted(_tokens())):
        threading.Thread(target=_bucle_pagina, args=(pid, i * 7), daemon=True).start()


def _bucle_pagina(page_id: str, espera: int) -> None:
    time.sleep(espera)  # que no arranquen todas a la vez
    while True:
        time.sleep(120)
        try:
            _enviar_recordatorios(page_id)
        except Exception as e:
            print(f"[messenger] error recordatorios …{str(page_id)[-4:]}: {type(e).__name__}", flush=True)


_AVISO_APERTURA = {
    "es": "¡Hola! 😊 Ya estamos disponibles. Llámanos y te conectamos con un dentista en tu área. "
          "Al llamar marca tu código postal de 5 dígitos.",
    "en": "Hi! 😊 We're open now. Give us a call and we'll connect you with a dentist in your area. "
          "Have your 5-digit zip code ready.",
}


def _avisar_apertura(pagina: str | None = None) -> None:
    """Al abrir, escribe a quienes nos contactaron fuera de horario (solo dentro de la ventana de 24 h)."""
    ahora = int(time.time())
    with _cfg["get_conn"]() as c:
        filas = c.execute("""SELECT page_id, psid, idioma FROM fb_estado WHERE avisar = 1 AND pausado = 0
                             AND ult_usuario > ?""", (ahora - 23 * 3600 - 1800,)).fetchall()
        c.execute("UPDATE fb_estado SET avisar = 0 WHERE avisar = 1 AND ult_usuario <= ?", (ahora - 23 * 3600 - 1800,))
    for page_id, psid, idioma in filas:
        if pagina and page_id != pagina:
            continue
        if _modo(page_id) != "responder" or _otra_app_reciente(page_id, psid) or not _abierto(page_id) \
                or _humano_activo(page_id, psid):
            continue
        if _saltar_si_spam(page_id, psid):
            continue
        aviso = _txt(page_id, "AVISO_APERTURA", psid)
        idioma = idioma if idioma in aviso else "es"
        enviado = _boton_llamar(page_id, psid, idioma, aviso[idioma])
        with _cfg["get_conn"]() as c:
            # el aviso de apertura reemplaza al primer recordatorio
            c.execute("UPDATE fb_estado SET avisar = 0, recordatorios = MAX(recordatorios, 1), tarjeta = ? "
                      "WHERE page_id = ? AND psid = ?",
                      (ahora if enviado else 0, page_id, psid))
        _metrica(page_id, "avisos_apertura" if enviado else _fallo(page_id, psid))
        print(f"[messenger] aviso de apertura a {hashlib.sha256(psid.encode()).hexdigest()[:8]} enviado={enviado}", flush=True)


def _atender_cola(pagina: str | None = None) -> None:
    """Al abrir: la IA contesta lo que llegó fuera de horario. Si ya pasaron las 24 h de Meta, el chat
    queda con la etiqueta «Fuera de horario» para que lo atienda un MB (un humano sí puede hasta 7 días)."""
    ahora = int(time.time())
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_cola (page_id TEXT, psid TEXT, texto TEXT, ts INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS fb_cola_coment (cid TEXT PRIMARY KEY, page_id TEXT, v TEXT, ts INTEGER)")
        filas = [f for f in c.execute("SELECT page_id, psid, GROUP_CONCAT(texto, '\n'), MAX(ts) FROM fb_cola "
                                      "GROUP BY page_id, psid").fetchall() if _abierto(f[0]) and pagina in (None, f[0])]
        comentarios = [f for f in c.execute("SELECT cid, page_id, v, ts FROM fb_cola_coment").fetchall()
                       if _abierto(f[1]) and pagina in (None, f[1])]
    # Cada uno sale de la cola al llegarle el turno: si el bot se reinicia a mitad, los demás siguen esperando.
    for page_id, psid, texto, ts in filas:
        with _cfg["get_conn"]() as c:
            if not c.execute("DELETE FROM fb_cola WHERE page_id = ? AND psid = ? AND ts <= ?", (page_id, psid, ts)).rowcount:
                continue  # ya lo atendió una persona
        quien = hashlib.sha256(psid.encode()).hexdigest()[:8]
        if ahora - ts < 23 * 3600 + 1800:
            print(f"[messenger] {quien}: respondiendo lo que llegó fuera de horario", flush=True)
            _contestar(page_id, psid, texto, f"cola-{ts}", forzar=True)
        else:
            _etiquetar_una_vez(page_id, psid, "Fuera de horario")
            _metrica(page_id, "fuera_horario_a_mano")
            print(f"[messenger] {quien}: pasaron más de 24 h — etiqueta «Fuera de horario» para un MB", flush=True)
    for cid, page_id, v, ts in comentarios:
        with _cfg["get_conn"]() as c:
            if not c.execute("DELETE FROM fb_cola_coment WHERE cid = ?", (cid,)).rowcount:
                continue
        if ahora - ts < 6 * 86400:  # Meta permite respuesta privada a un comentario hasta 7 días
            _comentario(page_id, json.loads(v), forzar=True)


def _historial(page_id: str, psid: str, texto: str) -> None:
    """Guarda en el historial de la IA lo que mandó el sistema (recordatorio/reintento): si la persona responde
    "sí" o "no", la IA sabe a qué está respondiendo."""
    try:
        with _cfg["get_conn"]() as c:
            c.execute("INSERT INTO messages (subscriber_id, role, content) VALUES (?, 'assistant', ?)",
                      (f"fb:{page_id}:{psid}", texto))
    except Exception:
        pass


def _historial_usuario(page_id: str, psid: str, texto: str) -> None:
    """El mensaje del paciente que ya contestó una persona: queda en el historial y cuenta como su último mensaje."""
    with _cfg["get_conn"]() as c:
        c.execute("INSERT INTO messages (subscriber_id, role, content) VALUES (?, 'user', ?)", (_sid(page_id, psid), texto))
        c.execute("""INSERT INTO fb_estado (page_id, psid, ult_usuario, recordatorios) VALUES (?,?,?,0)
                     ON CONFLICT(page_id, psid) DO UPDATE SET ult_usuario=excluded.ult_usuario, recordatorios=0""",
                  (page_id, psid, int(time.time())))
        if _cfg["es_baja"](texto):
            c.execute("UPDATE fb_estado SET pausado=1 WHERE page_id=? AND psid=?", (page_id, psid))
    print(f"[messenger] {hashlib.sha256(psid.encode()).hexdigest()[:8]}: una persona contestó primero, no respondo", flush=True)


def _enviar_reintentos(ahora: int, pagina: str | None = None) -> None:
    """A quien dijo que la llamada no entró: ~25 min después, «ya puedes intentarlo de nuevo» con el botón."""
    with _cfg["get_conn"]() as c:
        filas = c.execute("""SELECT page_id, psid, idioma, ult_usuario FROM fb_estado
                             WHERE pausado = 0 AND reintento > 0 AND reintento <= ?""", (ahora,)).fetchall()
    for page_id, psid, idioma, ult in filas:
        if pagina and page_id != pagina:
            continue
        if not _abierto(page_id):
            continue  # su horario aún no abre: se intenta en la próxima vuelta
        dentro = ahora - (ult or 0) < 23 * 3600 + 1800
        enviado = False
        if dentro and _modo(page_id) == "responder" and not _otra_app_reciente(page_id, psid) \
                and not _saltar_si_spam(page_id, psid):
            reintento = _txt(page_id, "REINTENTO", psid)
            idioma = idioma if idioma in reintento else "es"
            sugerido = None if _es_plumbing(page_id) or not _cfg.get("recordatorio_zip") \
                else _cfg["recordatorio_zip"](f"fb:{page_id}:{psid}", idioma)
            texto = reintento[idioma] if sugerido is None else sugerido
            if texto:  # vacío: en la zona sugerida ya no hay cobertura, no se le insiste
                enviado = _boton_llamar(page_id, psid, idioma, texto)
                _metrica(page_id, "reintentos" if enviado else _fallo(page_id, psid))
                if enviado:
                    _historial(page_id, psid, texto)
        with _cfg["get_conn"]() as c:
            c.execute("UPDATE fb_estado SET reintento = 0, reintento_env = ? WHERE page_id = ? AND psid = ?",
                      (ahora if enviado else 0, page_id, psid))
        print(f"[messenger] reintento a {hashlib.sha256(psid.encode()).hexdigest()[:8]} enviado={enviado}", flush=True)


def _sigue_igual(page_id: str, psid: str, n: int, ult: int) -> bool:
    with _cfg["get_conn"]() as c:
        f = c.execute("SELECT recordatorios, ult_usuario, pausado, reintento FROM fb_estado WHERE page_id=? AND psid=?",
                      (page_id, psid)).fetchone()
    return bool(f) and (f[0], f[1], f[2], f[3]) == (n, ult, 0, 0)


def _enviar_recordatorios(pagina: str | None = None) -> None:
    """Una vuelta de avisos, cola de la noche, reintentos y recordatorios. Con `pagina`, solo los de esa página."""
    if not (_abierto(pagina) if pagina else _algo_abierto()):
        return  # fuera de horario no se manda nada (cada página se revisa con el horario de su nicho)
    _avisar_apertura(pagina)  # quienes quedaron marcados con la versión anterior
    _atender_cola(pagina)
    ahora = int(time.time())
    _enviar_reintentos(ahora, pagina)
    with _cfg["get_conn"]() as c:
        filas = c.execute("""SELECT page_id, psid, recordatorios, ult_usuario, idioma FROM fb_estado
                             WHERE pausado = 0 AND ult_usuario > ? AND recordatorios < ?
                               AND reintento = 0 AND reintento_env < ?""",
                          (ahora - 23 * 3600 - 1800, N_RECORDATORIOS, ahora - 50 * 60)).fetchall()
    for page_id, psid, n, ult, idioma in filas:
        if pagina and page_id != pagina:
            continue
        ahora = int(time.time())
        if not _sigue_igual(page_id, psid, n, ult):
            continue  # escribió, se dio de baja o ya le llegó otro mientras esperaba turno: se ve en la próxima vuelta
        if _modo(page_id) != "responder" or _otra_app_reciente(page_id, psid) or not _abierto(page_id) \
                or _humano_activo(page_id, psid):
            continue
        if _saltar_si_spam(page_id, psid):
            continue
        recs, ciclos = _txt(page_id, "RECORDATORIOS", psid), _txt(page_id, "CICLOS", psid)
        idioma = idioma if idioma in recs else "es"
        pasados = ahora - ult
        if pasados > 23 * 3600 + 1800:
            continue  # ya se cerró la ventana de 24 h de Meta
        # El paso más avanzado que ya toca (si un paso se saltó por estar fuera de horario, se manda solo el
        # último que corresponde, nunca dos recordatorios seguidos).
        k = max((i for i, (minutos, _) in enumerate(recs[idioma]) if i >= n and pasados >= minutos * 60),
                default=None)
        if k is None:
            continue  # todavía no toca
        hecho = k + 1
        pide_zip = None
        if recs[idioma][k][0] == ZIP_MINUTOS:
            pide_zip = _cfg["pedir_zip"](f"fb:{page_id}:{psid}", idioma) if _cfg.get("pedir_zip") else None
            if not pide_zip:  # ya dio su ZIP (o ya se le pidió hoy): este paso se salta
                if k > n:
                    k -= 1    # el anterior quedó sin salir: va ese
                else:
                    with _cfg["get_conn"]() as c:
                        c.execute("UPDATE fb_estado SET recordatorios = ? WHERE page_id = ? AND psid = ?",
                                  (hecho, page_id, psid))
                    continue
        minutos = recs[idioma][k][0]
        v = _variante(page_id, psid, ult)
        texto, clave = ciclos[idioma][v % len(ciclos[idioma])][k]
        texto = texto.replace("{saludo}", _saludo(idioma))
        web = _landing(page_id, idioma) if minutos in LANDING_EN_MINUTOS else ""
        if pide_zip:
            texto = pide_zip
        enviado = _boton_llamar(page_id, psid, idioma, texto, web)
        if enviado and pide_zip:
            _metrica(page_id, "recordatorio_pide_zip")
        if enviado and web:
            _metrica(page_id, "landing_enviada")
        _metrica(page_id, "recordatorios" if enviado else _fallo(page_id, psid))
        if enviado:
            if not pide_zip:  # el del ZIP tiene su propia cuenta; 3 sigue siendo el de 22 h
                _metrica(page_id, f"recordatorio_{ {30: 1, 90: 2}.get(minutos, 3) }")
            _metrica(page_id, f"ciclo_{v + 1}")
            # Si se le pidió el ZIP no va otra pregunta detrás: una sola cosa por contestar.
            pregunta = None if pide_zip else _pregunta_del_dia(idioma, clave, page_id, psid)
            if pregunta:
                time.sleep(2)
                if _preguntar(page_id, psid, *pregunta):
                    _metrica(page_id, "preguntas")
                    texto = f"{texto}\n\n{pregunta[0]} (botones: {' / '.join(pregunta[1])})"
            _historial(page_id, psid, texto)
        with _cfg["get_conn"]() as c:
            # Si escribió mientras salía este, su cuenta ya volvió a 0: no se pisa.
            c.execute("UPDATE fb_estado SET recordatorios = ? WHERE page_id = ? AND psid = ? AND ult_usuario = ?",
                      (hecho, page_id, psid, ult))
        print(f"[messenger] recordatorio {k + 1} a {hashlib.sha256(psid.encode()).hexdigest()[:8]} "
              f"({idioma}) enviado={enviado}", flush=True)
        time.sleep(8)  # espaciar envíos: nada de ráfagas


ETIQUETA_MANUAL = os.environ.get("MESSENGER_ETIQUETA_MANUAL") or "Sugerir zip"


def _id_etiqueta(page_id: str, nombre: str, crear: bool = True) -> str | None:
    """Id de la etiqueta. Si hay copias con el mismo nombre se usa SIEMPRE la más antigua (id menor), para que
    todos los chats queden en la misma y el filtro de Business Suite los muestre juntos."""
    copias = sorted((e for e in _etiquetas_de(page_id) if e.get("page_label_name") == nombre),
                    key=lambda e: int(e["id"]))
    if copias:
        return str(copias[0]["id"])
    if not crear or _lista_incompleta.get(page_id):
        # Si la lista de Meta vino incompleta, la etiqueta puede existir igual: crearla haría una copia con el
        # mismo nombre (así nacían los duplicados). Se reintenta más tarde.
        return None
    r = requests.post(f"{GRAPH}/me/custom_labels", params={"access_token": _token(page_id)}, timeout=10,
                      json={"page_label_name": nombre})
    eid = (r.json() or {}).get("id")
    if not eid:
        print(f"[messenger] no pude crear la etiqueta '{nombre}' en {page_id}: {r.text[:200]}", flush=True)
    return str(eid) if eid else None


def _etiquetar(page_id: str, psid: str, nombre: str, reintento: bool = True) -> bool | None:
    """Pone una etiqueta de la bandeja de Meta Business Suite al chat (para filtrarlo y atenderlo a mano).
    True = puesta · False = falló · None = Meta no la acepta para ESE chat todavía (se reintenta luego)."""
    token = _token(page_id)
    if not token:
        return False
    try:
        with _cfg["get_conn"]() as c:
            c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetas (page_id TEXT, nombre TEXT, id TEXT, PRIMARY KEY (page_id, nombre))")
            f = c.execute("SELECT id FROM fb_etiquetas WHERE page_id=? AND nombre=?", (page_id, nombre)).fetchone()
        eid = f[0] if f else _id_etiqueta(page_id, nombre)
        if not eid:
            if _lista_incompleta.get(page_id):
                return None  # Meta no devolvió la lista completa: se reintenta luego, sin crear copias
            _metrica(page_id, "etiqueta_fallo")
            return False
        if not f:
            with _cfg["get_conn"]() as c:
                c.execute("INSERT OR REPLACE INTO fb_etiquetas VALUES (?,?,?)", (page_id, nombre, str(eid)))
        r = requests.post(f"{GRAPH}/{eid}/label", params={"access_token": token}, timeout=20, json={"user": psid})
        if r.status_code == 200:
            return True
        if _codigo_meta(r) == 100:
            # ¿La etiqueta sigue existiendo? Se verifica con la lista de la página (pedir la etiqueta por id
            # directamente no siempre funciona y antes hacía creer que estaba borrada).
            vigente = _id_etiqueta(page_id, nombre, crear=False)
            if vigente == str(eid):
                # La etiqueta está bien: es ese chat el que Meta todavía no deja etiquetar (conversación recién
                # abierta desde un anuncio, persona no disponible…). Se reintenta más tarde.
                return None
            if reintento:
                with _cfg["get_conn"]() as c:
                    c.execute("DELETE FROM fb_etiquetas WHERE page_id=? AND nombre=?", (page_id, nombre))
                return _etiquetar(page_id, psid, nombre, reintento=False)
        print(f"[messenger] no pude etiquetar '{nombre}' en {page_id}: {r.text[:200]}", flush=True)
        _metrica(page_id, "etiqueta_fallo")
        return False
    except Exception as e:
        print(f"[messenger] error etiqueta: {type(e).__name__}", flush=True)
        _metrica(page_id, "etiqueta_fallo")
        return False


_REINTENTOS_ETIQUETA = (120, 900, 3600)  # segundos tras la falla: 2 min, 15 min, 1 h


def _pendiente_etiqueta(page_id: str, psid: str, nombre: str, intento: int = 0) -> None:
    """Guarda la etiqueta que Meta no aceptó y la reintenta sola (y también cuando la persona vuelva a escribir)."""
    with _cfg["get_conn"]() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS fb_etiquetas_pendientes (page_id TEXT, psid TEXT, nombre TEXT,
                     intentos INTEGER, ts INTEGER, PRIMARY KEY (page_id, psid, nombre))""")
        c.execute("INSERT OR REPLACE INTO fb_etiquetas_pendientes VALUES (?,?,?,?,?)",
                  (page_id, psid, nombre, intento, int(time.time())))
    if intento < len(_REINTENTOS_ETIQUETA):
        def luego():
            time.sleep(_REINTENTOS_ETIQUETA[intento])
            _reintentar_etiquetas(page_id, psid, solo=nombre)
        threading.Thread(target=luego, daemon=True).start()


def _reintentar_etiquetas(page_id: str, psid: str, solo: str | None = None) -> None:
    try:
        with _cfg["get_conn"]() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS fb_etiquetas_pendientes (page_id TEXT, psid TEXT, nombre TEXT,
                         intentos INTEGER, ts INTEGER, PRIMARY KEY (page_id, psid, nombre))""")
            filas = c.execute("SELECT nombre, intentos FROM fb_etiquetas_pendientes WHERE page_id=? AND psid=?"
                              + (" AND nombre=?" if solo else ""),
                              (page_id, psid, solo) if solo else (page_id, psid)).fetchall()
        for nombre, intentos in filas:
            with _cfg["get_conn"]() as c:
                c.execute("DELETE FROM fb_etiquetas_pendientes WHERE page_id=? AND psid=? AND nombre=?",
                          (page_id, psid, nombre))
            _etiquetar_una_vez(page_id, psid, nombre, intento=intentos + 1)
    except Exception as e:
        print(f"[messenger] reintento de etiquetas: {type(e).__name__}", flush=True)


def _etiquetar_una_vez(page_id: str, psid: str, nombre: str, intento: int = 0) -> bool:
    quien = hashlib.sha256(psid.encode()).hexdigest()[:8]
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetado (page_id TEXT, psid TEXT, nombre TEXT, ts INTEGER, "
                  "PRIMARY KEY (page_id, psid, nombre))")
        if c.execute("SELECT 1 FROM fb_etiquetado WHERE page_id=? AND psid=? AND nombre=?",
                     (page_id, psid, nombre)).fetchone():
            return True
    ok = _etiquetar(page_id, psid, nombre)
    if ok:
        with _cfg["get_conn"]() as c:
            c.execute("INSERT OR IGNORE INTO fb_etiquetado VALUES (?,?,?,?)", (page_id, psid, nombre, int(time.time())))
        if intento:
            _metrica(page_id, "etiqueta_reintento_ok")
        print(f"[messenger] etiqueta '{nombre}' · página {page_id} · chat {quien}"
              f"{f' (reintento {intento})' if intento else ''}", flush=True)
        return True
    if ok is None:
        if intento <= len(_REINTENTOS_ETIQUETA):
            _pendiente_etiqueta(page_id, psid, nombre, intento)
            print(f"[messenger] chat {quien} de {page_id} aún no acepta '{nombre}': se reintenta luego", flush=True)
        else:
            _metrica(page_id, "etiqueta_fallo")
            print(f"[messenger] chat {quien} de {page_id}: '{nombre}' no se pudo poner tras {intento} reintentos", flush=True)
    return False


ETIQUETAS_IDIOMA = {"es": "Español", "en": "Inglés"}


def _etiqueta_idioma(page_id: str, psid: str, res: dict) -> None:
    """Una sola etiqueta de idioma por chat, y solo cuando el idioma se detectó con seguridad."""
    lang = res.get("idioma_real") or res.get("language")
    if res.get("language_source") == "default" or lang not in ETIQUETAS_IDIOMA:
        # El mensaje del paciente era ambiguo ("ok", un zip, una foto): usamos el idioma en que contestó la IA.
        det = _cfg.get("detectar_idioma")
        try:
            lang = det(res.get("response") or "") if det else None
        except Exception:
            lang = None
    if lang not in ETIQUETAS_IDIOMA:
        return
    with _cfg["get_conn"]() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetado (page_id TEXT, psid TEXT, nombre TEXT, ts INTEGER, "
                  "PRIMARY KEY (page_id, psid, nombre))")
        ya = c.execute("SELECT 1 FROM fb_etiquetado WHERE page_id=? AND psid=? AND nombre IN (?,?)",
                       (page_id, psid, *ETIQUETAS_IDIOMA.values())).fetchone()
    if not ya:
        _etiquetar_una_vez(page_id, psid, ETIQUETAS_IDIOMA[lang])


def _pausa(res: dict) -> int:
    """1 = pidió que no le escriban (para siempre). Timestamp = pasado a un humano (la IA se aparta 24 h)."""
    if res.get("action") != "pause":
        return 0
    return int(time.time()) if res.get("response") or res.get("humano") else 1


def _avisar_feriado(page_id: str, psid: str, texto: str) -> None:
    """Avisa solo al chat que escribió; si falla, otro mensaje entrante puede reintentarlo."""
    quien = hashlib.sha256(psid.encode()).hexdigest()
    detectar = _cfg.get("detectar_idioma")
    idioma = detectar(texto) if detectar else None
    with _cfg["get_conn"]() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS fb_avisos_feriado (
            page_id TEXT, psid_hash TEXT, ts INTEGER, PRIMARY KEY (page_id, psid_hash))""")
        if c.execute("SELECT 1 FROM fb_avisos_feriado WHERE page_id=? AND psid_hash=? AND ts > ?",
                     (page_id, quien, int(time.time()) - 3 * 86400)).fetchone():   # 3 días: Navidad y Año Nuevo avisan por separado
            return
        if idioma not in ("es", "en"):
            fila = c.execute("SELECT idioma FROM fb_estado WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
            idioma = fila[0] if fila and fila[0] in ("es", "en") else "es"
    mensaje = _cfg["aviso_feriado"](idioma)
    if mensaje and _enviar(page_id, psid, mensaje):
        with _cfg["get_conn"]() as c:
            c.execute("INSERT OR REPLACE INTO fb_avisos_feriado VALUES (?,?,?)", (page_id, quien, int(time.time())))
        _metrica(page_id, "respuestas")


def _contestar(page_id: str, psid: str, texto: str, mid: str, forzar: bool = False) -> None:
    _no_disp.discard((page_id, psid))  # volvió a escribir: ya se le puede responder
    if _humano_activo(page_id, psid):
        _anotar_para_humano(page_id, psid, texto)
        return
    # Prueba interna: quien escribe exactamente «PRUEBA BOTONES» recibe todos los recordatorios con botones.
    if re.fullmatch(r"\s*prueba\s*botones\s*", texto or "", re.I):
        lp = "en" if _es_plumbing(page_id) else "es"
        for minutos, txt in _txt(page_id, "RECORDATORIOS", psid)[lp]:
            _boton_llamar(page_id, psid, lp, txt.replace("{saludo}", _saludo(lp)), _landing(page_id, lp))
            time.sleep(1.5)
            if minutos in _txt(page_id, "PREGUNTAS", psid)[lp]:
                _preguntar(page_id, psid, *_txt(page_id, "PREGUNTAS", psid)[lp][minutos])
                time.sleep(1.5)
            break  # solo el primero (los botones solo se ven en el último mensaje)
        print(f"[messenger] PRUEBA BOTONES enviada a {hashlib.sha256(psid.encode()).hexdigest()[:8]}", flush=True)
        return
    with _cfg["get_conn"]() as c:
        fila = c.execute("SELECT pausado, avisado FROM fb_estado WHERE page_id=? AND psid=?",
                         (page_id, psid)).fetchone()
    if not (fila and fila[0]) and _abierto(page_id) and _flujo_cierre(page_id, psid, texto):
        return
    if _BORRAR.search(texto or ""):
        sid = f"fb:{page_id}:{psid}"
        with _cfg["get_conn"]() as c:
            c.execute("DELETE FROM messages WHERE subscriber_id = ?", (sid,))
            c.execute("DELETE FROM subscriber_language WHERE subscriber_id = ?", (sid,))
            c.execute("DELETE FROM fb_estado WHERE page_id = ? AND psid = ?", (page_id, psid))
        es = bool(re.search(r"borr|elimin", texto, re.I))
        _enviar(page_id, psid, "Listo, borramos tu historial de conversación con nosotros." if es
                else "Done — we deleted your conversation history with us.")
        return
    quien = hashlib.sha256(psid.encode()).hexdigest()[:8]
    clave = (page_id, psid)
    if not forzar:
        with _lock:
            _pendientes.setdefault(clave, []).append(texto)
            _ultimo_mid[clave] = mid
        # Damos 15 s: (1) ver si ManyChat contesta este mismo mensaje y (2) juntar mensajes seguidos.
        time.sleep(int(os.environ.get("MESSENGER_ESPERA_SEG") or 15))
        with _lock:
            if _ultimo_mid.get(clave) != mid:
                return  # llegó otro mensaje después: ese responde a todo junto
            texto = "\n".join(t for t in _pendientes.pop(clave, []) if t) or texto
            _ultimo_mid.pop(clave, None)
        if _humano_activo(page_id, psid):  # la persona contestó durante la espera
            _historial_usuario(page_id, psid, texto)
            return
    if _otra_app_reciente(page_id, psid):
        print(f"[messenger] {quien}: este chat lo atiende otra app (ManyChat) — no respondo", flush=True)
        _metrica(page_id, "dejado_a_otra_app")
        return
    if fila and fila[0] and (fila[0] == 1 or time.time() - fila[0] < 24 * 3600):
        print(f"[messenger] {quien}: conversación pausada, no respondo", flush=True)
        return  # pidió que no le escriban
    if not forzar and not _abierto(page_id):
        feriado = not _es_plumbing(page_id) and bool(_cfg.get("aviso_feriado", lambda: "")())
        if feriado and _cfg["es_baja"](texto):
            with _cfg["get_conn"]() as c:
                c.execute("""INSERT INTO fb_estado (page_id, psid, pausado) VALUES (?,?,1)
                             ON CONFLICT(page_id, psid) DO UPDATE SET pausado=1, avisar=0""", (page_id, psid))
            return
        # La cola sigue el flujo normal de reapertura; solo el feriado tiene aviso inmediato.
        with _cfg["get_conn"]() as c:
            c.execute("CREATE TABLE IF NOT EXISTS fb_cola (page_id TEXT, psid TEXT, texto TEXT, ts INTEGER)")
            c.execute("INSERT INTO fb_cola VALUES (?,?,?,?)", (page_id, psid, texto, int(time.time())))
        _metrica(page_id, "en_espera_fuera_horario")
        print(f"[messenger] {quien}: fuera de horario — en espera hasta abrir", flush=True)
        if feriado:
            _avisar_feriado(page_id, psid, texto)
        return
    if time.time() - _ultima_purga[0] > 86400:
        with _cfg["get_conn"]() as c:
            _purgar(c)
    _accion(page_id, psid, "mark_seen")
    _accion(page_id, psid, "typing_on")
    aviso = os.environ.get("MESSENGER_AVISO", "").strip()
    if aviso and not (fila and fila[1]):
        _enviar(page_id, psid, aviso)
    try:
        res = _cfg["responder"](_cfg["chat_request"](subscriber_id=f"fb:{page_id}:{psid}", last_input_text=texto))
    except Exception as e:
        print(f"[messenger] error de la IA: {type(e).__name__}", flush=True)
        _metrica(page_id, "error_ia")
        return
    idioma = res.get("language") if res.get("language") in ("en", "es") else "es"
    if _es_plumbing(page_id):
        idioma = "en"
    with _cfg["get_conn"]() as c:
        c.execute("""INSERT INTO fb_estado (page_id, psid, pausado, avisado, ult_usuario, recordatorios, idioma)
                     VALUES (?,?,?,?,?,0,?)
                     ON CONFLICT(page_id, psid) DO UPDATE SET pausado=excluded.pausado, avisado=excluded.avisado,
                       ult_usuario=excluded.ult_usuario, recordatorios=0, idioma=excluded.idioma, reintento=0""",
                  (page_id, psid, _pausa(res), 1 if aviso else 0,
                   int(time.time()), idioma))
        if res.get("sin_interes"):  # "Ya encontré", "No, gracias": no se le manda nada más
            c.execute("UPDATE fb_estado SET recordatorios=? WHERE page_id=? AND psid=?",
                      (N_RECORDATORIOS, page_id, psid))
        elif res.get("solo_manana"):
            c.execute("UPDATE fb_estado SET recordatorios=? WHERE page_id=? AND psid=?",
                      (_solo_el_ultimo(page_id), page_id, psid))
        if res.get("zip_sugerido"):  # recordatorio con el ZIP sugerido; los generales dirían "tu código postal" (queda solo el del día siguiente)
            c.execute("UPDATE fb_estado SET reintento=?, recordatorios=? WHERE page_id=? AND psid=?",
                      (int(time.time()) + REINTENTO_MIN * 60, _solo_el_ultimo(page_id) if res.get("primera_vez") else N_RECORDATORIOS, page_id, psid))
        if res.get("no_conecta"):
            c.execute("UPDATE fb_estado SET reintento=? WHERE page_id=? AND psid=?",
                      (int(time.time()) + REINTENTO_MIN * 60, page_id, psid))
    # Fuera del «with» de arriba: _metrica abre otra conexión y esperaría 30 s a la que ya está escribiendo, con todo el
    # bot congelado (pasaba cada vez que alguien tocaba «Mañana» o «Ya encontré», 30-dic-2026).
    if res.get("sin_interes") or res.get("solo_manana"):
        _metrica(page_id, "sin_interes" if res.get("sin_interes") else "solo_manana")
    with _lock:
        escribio_mas = clave in _ultimo_mid
    if escribio_mas and res.get("action") == "respond":
        # La persona escribió otra cosa mientras la IA pensaba («Mañana» → «Ahorita si puede»): esta respuesta ya no
        # aplica. No sale; la del mensaje nuevo contesta todo (lo anterior queda en el historial).
        with _cfg["get_conn"]() as c:
            c.execute("DELETE FROM messages WHERE id = (SELECT MAX(id) FROM messages WHERE subscriber_id=? AND role='assistant' "
                      "AND content=?)", (_sid(page_id, psid), res.get("response") or ""))
        _metrica(page_id, "reemplazada_por_mensaje_nuevo")
        print(f"[messenger] {quien}: escribió algo más mientras la IA pensaba, contesto todo junto", flush=True)
        for nombre in res.get("tags") or []:  # las etiquetas de lo que ya dijo sí quedan
            _etiquetar_una_vez(page_id, psid, nombre)
        return
    if _humano_activo(page_id, psid):  # la persona contestó mientras la IA pensaba: su respuesta no sale
        with _cfg["get_conn"]() as c:
            c.execute("DELETE FROM messages WHERE id = (SELECT MAX(id) FROM messages WHERE subscriber_id=? AND role='assistant' "
                      "AND content=?)", (_sid(page_id, psid), res.get("response") or ""))
        _metrica(page_id, "frenado_por_humano")
        print(f"[messenger] {quien}: una persona contestó primero, no mando la respuesta de la IA", flush=True)
        _accion(page_id, psid, "typing_off")
        return
    ok = _enviar_en_partes(page_id, psid, res["response"]) if res.get("response") else None
    if ok is not None:
        _metrica(page_id, "respuestas" if ok else _fallo(page_id, psid))
    for nombre in res.get("tags") or []:
        _etiquetar_una_vez(page_id, psid, nombre)
    _etiqueta_idioma(page_id, psid, res)
    _reintentar_etiquetas(page_id, psid)
    if res.get("cobertura"):
        _metrica(page_id, f"cobertura_{res['cobertura']}")
    if res.get("action") == "pause" and (res.get("response") or res.get("humano")):
        _metrica(page_id, "handoff_zip")
        with _cfg["get_conn"]() as c:  # si ya la tuvo antes y se la quitaron, hay que volver a ponerla
            c.execute("CREATE TABLE IF NOT EXISTS fb_etiquetado (page_id TEXT, psid TEXT, nombre TEXT, ts INTEGER, "
                      "PRIMARY KEY (page_id, psid, nombre))")
            c.execute("DELETE FROM fb_etiquetado WHERE page_id=? AND psid=? AND nombre=?", (page_id, psid, ETIQUETA_MANUAL))
        etiquetado = _etiquetar_una_vez(page_id, psid, ETIQUETA_MANUAL)
        print(f"[messenger] NECESITA HUMANO · página {page_id} · chat {quien} · etiqueta={etiquetado}", flush=True)
    if ok and res.get("action") == "respond" and res.get("boton") is False:
        # La respuesta no invita a llamar (fuera de servicio, pidiendo el ZIP o ya resuelto): ni botón ni
        # recordatorios hasta que la persona vuelva a escribir.
        with _cfg["get_conn"]() as c:
            c.execute("UPDATE fb_estado SET recordatorios=?, avisar=0 WHERE page_id=? AND psid=?",
                      (N_RECORDATORIOS, page_id, psid))
        _metrica(page_id, f"sin_boton_{res.get('motivo_sin_boton') or 'otro'}")
        print(f"[messenger] {quien}: sin botón ni recordatorios ({res.get('motivo_sin_boton')})", flush=True)
    elif ok and res.get("action") == "respond":
        if res.get("abierto", True) and res.get("diferido"):
            # Lo deja para después: se le deja el número con "llámanos cuando estés listo", no "LLAMA AHORA".
            _programar_tarjeta(page_id, psid, idioma, _tarjeta_suave(page_id, idioma))
            _metrica(page_id, f"diferido_{res['diferido']}")
            if res["diferido"] == "lejos":  # primavera, el mes que viene…: sin recordatorios hasta que escriba
                with _cfg["get_conn"]() as c:
                    c.execute("UPDATE fb_estado SET recordatorios=?, avisar=0 WHERE page_id=? AND psid=?",
                              (N_RECORDATORIOS, page_id, psid))
        elif res.get("abierto", True) and res.get("invita_llamar", True):
            _programar_tarjeta(page_id, psid, idioma, res.get("tarjeta"))
        elif res.get("abierto", True):
            # La respuesta no invita a llamar (despedida, "no hay problema", una aclaración): sin botón esta vez.
            _metrica(page_id, "sin_boton_no_invita")
        else:
            # Fuera de horario: sin botón de llamar; le escribimos al abrir (si sigue dentro de las 24 h de Meta)
            # salvo que haya dicho que no quiere el aviso.
            no_quiere = bool(re.search(r"^\s*(no|no gracias|nah|no thanks|no thank you)\b", (texto or "").lower()))
            with _cfg["get_conn"]() as c:
                c.execute("UPDATE fb_estado SET avisar=? WHERE page_id=? AND psid=?", (0 if no_quiere else 1, page_id, psid))
    print(f"[messenger] {quien}: IA acción={res.get('action')} · {len(res.get('response') or '')} chars · "
          f"enviado={ok}", flush=True)
    _accion(page_id, psid, "typing_off")


@router.get("/messenger/status")
async def estado(request: Request):
    clave = os.environ.get("STATS_API_KEY", "")
    if clave and request.headers.get("X-Api-Key", "") != clave:
        raise HTTPException(status_code=401, detail="unauthorized")
    desde = int(time.time()) - 7 * 86400
    with _cfg["get_conn"]() as c:
        filas = c.execute("""SELECT page_id, COUNT(*), COUNT(DISTINCT psid_hash), MAX(ts)
                             FROM fb_eventos WHERE ts >= ? GROUP BY page_id""", (desde,)).fetchall()
    return {"paginas": [{"page_id": f[0], "mensajes_7d": f[1], "personas_7d": f[2],
                         "ultimo": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(f[3])),
                         "modo": _modo(f[0])} for f in filas],
            "hoy": resumen(), "ayer": resumen(_dia_ccs(time.time() - 86400)),
            "configurado": {"app_secret": bool(os.environ.get("META_APP_SECRET")),
                            "verify_token": bool(os.environ.get("MESSENGER_VERIFY_TOKEN")),
                            "paginas_con_token": list(_tokens().keys())}}


# ── Páginas legales públicas (las exige Meta para publicar la app) ──────────────
from fastapi.responses import HTMLResponse  # noqa: E402

_EMPRESA = "Royalspace, LLC"
_DIRECCION = "8206 Louisiana Blvd NE, Albuquerque, NM 87113, USA"
_CORREO = os.environ.get("LEGAL_CONTACT_EMAIL") or "edwarilichreyes@gmail.com"
_FECHA = "November 12, 2026"


def _pagina(titulo: str, cuerpo: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{titulo} — {_EMPRESA}</title>
<style>body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:760px;margin:40px auto;
padding:0 20px;line-height:1.6;color:#222}}h1{{font-size:1.6rem}}h2{{font-size:1.15rem;margin-top:1.8em}}
hr{{margin:2.5em 0;border:0;border-top:1px solid #ddd}}small{{color:#666}}</style></head><body>
<h1>{titulo}</h1><small>{_EMPRESA} · Last updated / Última actualización: {_FECHA}</small>{cuerpo}
<hr><p><small>{_EMPRESA} · {_DIRECCION} · <a href="mailto:{_CORREO}">{_CORREO}</a></small></p></body></html>""")


@router.get("/legal/privacy", response_class=HTMLResponse)
async def privacidad():
    return _pagina("Privacy Policy / Política de privacidad", f"""
<h2>Who we are</h2><p>{_EMPRESA} operates Facebook Pages that help people find a dentist near them. When you message
one of our Pages on Messenger, an automated assistant may answer your questions and invite you to call our phone line,
where you are connected with a dental office in your area.</p>
<h2>What we collect</h2><ul><li>Your messages to our Page and our replies.</li>
<li>Your Page-scoped Messenger ID and the first name Messenger shares with us.</li>
<li>Information you choose to give us, such as your ZIP code, city or the dental treatment you are interested in.</li></ul>
<p>We do not ask for, and you should not send us, medical records, insurance numbers or payment information.</p>
<h2>How we use it</h2><ul><li>To reply to your messages and help you find a dentist in your area.</li>
<li>To keep the context of your conversation so you don't have to repeat yourself.</li>
<li>To measure and improve our service.</li></ul>
<p>Replies may be generated by an automated assistant (artificial intelligence). We do not sell your information and
we do not use it for any purpose other than answering your inquiry.</p>
<h2>Who we share it with</h2><p>Service providers that help us run the service (cloud hosting and an AI provider that
generates replies), only to provide the service. Meta Platforms processes your messages as the operator of Messenger.</p>
<h2>How long we keep it</h2><p>Conversation history is kept for up to 90 days and then deleted, unless you ask us to
delete it sooner.</p>
<h2>Your choices</h2><p>You can stop receiving messages at any time by writing "stop". To request a copy or deletion of
your data, see our <a href="/legal/data-deletion">data deletion instructions</a> or email us at {_CORREO}.</p>
<hr>
<h2>Quiénes somos</h2><p>{_EMPRESA} opera páginas de Facebook que ayudan a las personas a encontrar un dentista cerca.
Cuando escribes a una de nuestras páginas en Messenger, un asistente automatizado puede responder tus preguntas e
invitarte a llamar a nuestra línea, donde te conectamos con una clínica dental de tu zona.</p>
<h2>Qué datos recopilamos</h2><ul><li>Tus mensajes a la página y nuestras respuestas.</li>
<li>Tu identificador de Messenger para esta página y el nombre que Messenger nos comparte.</li>
<li>Lo que tú decidas contarnos, como tu código postal, ciudad o el tratamiento que te interesa.</li></ul>
<p>No pedimos, y no debes enviarnos, historias médicas, números de seguro ni datos de pago.</p>
<h2>Para qué los usamos</h2><p>Para responderte, ayudarte a encontrar un dentista en tu zona, mantener el contexto de
la conversación y mejorar el servicio. Las respuestas pueden ser generadas por un asistente automatizado (inteligencia
artificial). No vendemos tus datos.</p>
<h2>Con quién los compartimos</h2><p>Solo con proveedores que nos ayudan a operar el servicio (alojamiento en la nube
y un proveedor de IA que genera las respuestas). Meta procesa tus mensajes como operador de Messenger.</p>
<h2>Cuánto tiempo los guardamos</h2><p>El historial se guarda hasta 90 días y luego se borra, salvo que pidas
borrarlo antes.</p>
<h2>Tus opciones</h2><p>Escribe "stop" para dejar de recibir mensajes. Para pedir una copia o el borrado de tus datos,
sigue las <a href="/legal/data-deletion">instrucciones de borrado</a> o escríbenos a {_CORREO}.</p>""")


@router.get("/legal/terms", response_class=HTMLResponse)
async def condiciones():
    return _pagina("Terms of Service / Condiciones del servicio", f"""
<h2>The service</h2><p>Our Messenger assistant provides general information and helps you get in touch with dental
offices by phone. It does not provide medical or dental advice, diagnosis or treatment, and it is not an emergency
service. In a medical emergency, call 911.</p>
<h2>No guarantees</h2><p>Availability, prices and appointments are set by each dental office. Replies may be automated
and may contain mistakes; please confirm details directly with the office.</p>
<h2>Acceptable use</h2><p>Do not use the service to send unlawful, abusive or spam content.</p>
<h2>Contact</h2><p>{_EMPRESA}, {_DIRECCION}, {_CORREO}.</p>
<hr>
<h2>El servicio</h2><p>Nuestro asistente de Messenger da información general y te ayuda a comunicarte por teléfono con
clínicas dentales. No ofrece consejo, diagnóstico ni tratamiento médico u odontológico, y no es un servicio de
emergencias. En una emergencia médica, llama al 911.</p>
<h2>Sin garantías</h2><p>La disponibilidad, los precios y las citas los define cada clínica. Las respuestas pueden ser
automatizadas y contener errores; confirma los detalles directamente con la clínica.</p>
<h2>Uso aceptable</h2><p>No uses el servicio para enviar contenido ilegal, abusivo o spam.</p>""")


@router.get("/legal/data-deletion", response_class=HTMLResponse)
async def borrado():
    return _pagina("Data Deletion / Borrado de datos", f"""
<h2>How to delete your data</h2><ol><li>Send a message to the same Page with the words <b>"delete my data"</b>, or</li>
<li>email <a href="mailto:{_CORREO}">{_CORREO}</a> with the name of the Page you messaged and the approximate date.</li></ol>
<p>We delete your conversation history and identifiers within 30 days and confirm by the same channel. You can also
remove the conversation from your own Messenger at any time.</p>
<hr>
<h2>Cómo borrar tus datos</h2><ol><li>Escribe a la misma página <b>"borrar mis datos"</b>, o</li>
<li>escríbenos a <a href="mailto:{_CORREO}">{_CORREO}</a> indicando la página y la fecha aproximada.</li></ol>
<p>Borramos tu historial e identificadores en un máximo de 30 días y te lo confirmamos por el mismo medio.</p>""")
