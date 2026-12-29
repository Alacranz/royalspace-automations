"""Qué hacer cuando la persona dice que nadie contesta o que no hay clínicas en su zona (solo dental).

Consulta el portal de cobertura (repo royalspace-coverage) y decide:
  - su ZIP tiene cobertura  -> que vuelva a llamar ahora;
  - no tiene, pero hay cerca -> se le sugiere esa ciudad con su ZIP y la distancia;
  - nada disponible, no se pudo verificar o ya falló dos veces -> la IA se calla y el chat queda para un humano.
COBERTURA_BOT: "on" responde a los pacientes · "observar" solo lo registra en los logs · otro valor: apagado.
"""
import hashlib
import hmac
import os
import re
import time

import requests

RADIO = 25                 # millas
ESPERA = 110               # segundos máximos esperando la verificación
VIGENCIA = 24 * 3600


def modo() -> str:
    m = (os.environ.get("COBERTURA_BOT") or "").strip().lower()
    return m if m in ("on", "observar") and os.environ.get("COBERTURA_KEY") else ""


def _llave() -> str:
    return hmac.new(os.environ["COBERTURA_KEY"].encode(), b"bot-cobertura", hashlib.sha256).hexdigest()


def consultar(zip_: str, radio: int = RADIO, espera: int = ESPERA) -> dict | None:
    """Respuesta del portal cuando termina de verificar. None = no se pudo consultar."""
    url = (os.environ.get("COBERTURA_URL") or "https://coverage.royalspaceinc.com").rstrip("/")
    fin, r = time.time() + espera, None
    while True:
        try:
            resp = requests.get(f"{url}/api/bot/zip/{zip_}", params={"radius": radio}, timeout=20,
                                headers={"Authorization": f"Bearer {_llave()}"}, allow_redirects=False)
            if resp.status_code != 200:
                print(f"[cobertura] el portal respondió {resp.status_code}", flush=True)
                return None
            r = resp.json()
        except Exception as e:
            print(f"[cobertura] portal no disponible: {type(e).__name__}", flush=True)
            return None
        listo = not r["checking"] and (r["status"] == "available" or r["near"] or not r["nearChecking"])
        if listo or time.time() > fin:
            return r if listo else None
        time.sleep(4)


def _tabla(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS bot_cobertura (sub TEXT PRIMARY KEY, estado TEXT, zip TEXT, "
              "sug_zip TEXT, sug_lugar TEXT, ts INTEGER)")


def estado(get_conn, sub: str) -> dict:
    with get_conn() as c:
        _tabla(c)
        f = c.execute("SELECT estado, zip, sug_zip, sug_lugar FROM bot_cobertura WHERE sub=? AND ts>?",
                      (sub, int(time.time()) - VIGENCIA)).fetchone()
    return dict(zip(("estado", "zip", "sug_zip", "sug_lugar"), tuple(f))) if f else {}


def _guardar(get_conn, sub: str, est: str, zip_: str = "", sug: dict | None = None) -> None:
    lugar = f"{sug['city']}, {sug['state']}" if sug else ""
    with get_conn() as c:
        _tabla(c)
        c.execute("INSERT OR REPLACE INTO bot_cobertura VALUES (?,?,?,?,?,?)",
                  (sub, est, zip_, sug["zip"] if sug else "", lugar, int(time.time())))


TXT = {
    "pedir": {"es": "¡Disculpa la molestia! 🙏 ¿Cuál es tu código postal de 5 dígitos? Así reviso qué clínicas están "
                    "atendiendo ahora cerca de ti.",
              "en": "So sorry about that! 🙏 What's your 5-digit zip code? I'll check which clinics are taking calls "
                    "near you right now."},
    "reintentar": {"es": "Ya revisé y ahora mismo sí hay clínicas atendiendo cerca de ti 😊 Llama de nuevo "
                         "y marca el código postal {zip}.",
                   "en": "I just checked and there are clinics taking calls near you right now 😊 Please call again and "
                         "type zip code {zip} when asked."},
    "sugerir": {"es": "Ahora mismo no hay clínicas atendiendo en tu zona, pero sí en {lugar}, a {mi} de ti 😊 Llama "
                      "ahora y marca el código postal {zip}.",
                "en": "No clinics are taking calls in your area right now, but there are in {lugar}, {mi} from you 😊 "
                      "Call now and type zip code {zip} when asked."},
    "disculpa": {"es": "¡Disculpa la molestia! 🙏 ", "en": "So sorry about that! 🙏 "},
    "tarjeta": {"es": "📞 LLAMA AHORA\nMarca el código postal {zip}.",
                "en": "📞 CALL NOW\nType zip code {zip} when asked."},
    "recordar": {"es": "¿Pudiste comunicarte? 😊 Siguen atendiendo en {lugar}. Toca el botón y "
                       "marca el código postal {zip}.",
                 "en": "Were you able to get through? 😊 They're still taking calls in {lugar}. Tap the button and type "
                       "zip code {zip} when asked."},
}


def _millas(n, idioma: str) -> str:
    n = max(1, round(n))
    if idioma == "es":
        return "1 milla" if n == 1 else f"unas {n} millas"
    return "1 mile" if n == 1 else f"about {n} miles"


def decidir(get_conn, sub: str, idioma: str, sin_respuesta: bool, zip_texto: str, zip_previo: str, zip_ciudad,
            consulta=consultar, simular: bool = False) -> dict | None:
    """None = este mensaje no es del flujo. `zip_ciudad` es una función: ZIP aproximado si escribió su ciudad."""
    previo = estado(get_conn, sub)
    est = previo.get("estado")
    zip_ = zip_texto
    if not sin_respuesta:
        if est != "pidio_zip":
            return None
        zip_ = zip_ or zip_ciudad()
        if not zip_:
            return None                       # preguntó otra cosa: contesta la IA normal
    guardar = (lambda *a, **k: None) if simular else (lambda *a, **k: _guardar(get_conn, sub, *a, **k))

    def humano(motivo: str) -> dict:
        guardar("humano", zip_ or previo.get("zip", ""))
        return {"que": "humano", "motivo": motivo, "zip": zip_}

    otro_zip = bool(zip_texto) and zip_texto != previo.get("zip")
    if est in ("reintentar", "sugerido", "humano") and not otro_zip:
        return humano("volvio_a_fallar")
    zip_ = zip_ or zip_previo or zip_ciudad()
    if not zip_:
        if est == "pidio_zip":
            return humano("sin_zip")
        guardar("pidio_zip")
        return {"que": "pedir", "texto": TXT["pedir"][idioma]}
    r = consulta(zip_)
    perdon = "" if est == "pidio_zip" else TXT["disculpa"][idioma]   # ya se disculpó al pedir el ZIP
    if not r:
        return humano("sin_verificar")
    if r["status"] == "available":
        guardar("reintentar", zip_)
        return {"que": "reintentar", "zip": zip_, "texto": perdon + TXT["reintentar"][idioma].format(zip=zip_),
                "tarjeta": TXT["tarjeta"][idioma].format(zip=zip_)}
    cerca = [a for a in r["near"] if a["distance"] <= RADIO and a.get("city")]
    if not cerca:
        return humano("sin_cobertura")
    s = cerca[0]
    guardar("sugerido", zip_, s)
    return {"que": "sugerir", "zip": zip_, "sugerido": s["zip"],
            "texto": perdon + TXT["sugerir"][idioma].format(lugar=f"{s['city']}, {s['state']}", mi=_millas(s["distance"], idioma),
                                                   zip=s["zip"]),
            "tarjeta": TXT["tarjeta"][idioma].format(zip=s["zip"])}


def recordatorio(get_conn, sub: str, idioma: str, consulta=consultar) -> str | None:
    """Texto del recordatorio para quien recibió un ZIP sugerido. "" = ya no hay cobertura ahí; None = no aplica."""
    p = estado(get_conn, sub)
    if p.get("estado") != "sugerido":
        return None
    r = consulta(p["sug_zip"], 0, 45)
    if not r or r["status"] != "available":
        return ""
    return TXT["recordar"]["en" if idioma == "en" else "es"].format(lugar=p["sug_lugar"], zip=p["sug_zip"])


# ── Alguien da su ZIP (sin haber dicho que no le contestan): se verifica antes de decir que hay clínicas ──────────
ESPERA_ZIP = 30


def verificar_zip(get_conn, sub: str, zip_: str, consulta=consultar) -> str:
    """Consulta el ZIP y guarda el resultado. Devuelve 'disponible', 'sugerido' o 'sin_dato'."""
    r = consulta(zip_, RADIO, ESPERA_ZIP)
    cerca = [a for a in (r or {}).get("near", []) if a["distance"] <= RADIO and a.get("city")]
    if r and r["status"] == "available":
        est, sug = "disponible", None
    elif r and cerca:
        est, sug = "sugerido", cerca[0]
    else:  # nada cerca o no se pudo verificar: el portal solo ve a un comprador, otro podría tomar la llamada
        est, sug = "sin_dato", None
    _guardar(get_conn, sub, est, zip_, sug)
    if sug:
        with get_conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS bot_cobertura_millas (sub TEXT PRIMARY KEY, mi REAL)")
            c.execute("INSERT OR REPLACE INTO bot_cobertura_millas VALUES (?,?)", (sub, sug["distance"]))
    return est


def _mi(get_conn, sub: str) -> float:
    try:
        with get_conn() as c:
            return float(c.execute("SELECT mi FROM bot_cobertura_millas WHERE sub=?", (sub,)).fetchone()[0])
    except Exception:
        return 0


SIN_PROMESA = ("COVERAGE NOT CONFIRMED: we could not confirm clinics near this person right now. Do NOT say or imply that there "
               "are clinics or dentists near them, in their area or in their city, and do NOT say there are none. Just invite "
               "them to call and type their zip code: on the call they'll hear what options there are for them.")


def nota(get_conn, sub: str, recien: bool = False) -> str:
    """Contexto para la IA según lo que se verificó del ZIP de esta persona."""
    p = estado(get_conn, sub)
    est = p.get("estado")
    if est == "sugerido" and re.fullmatch(r"\d{5}", p.get("sug_zip") or ""):
        mi = _mi(get_conn, sub)
        dist = f", {_millas(mi, 'en')} away" if mi else ""
        return (f"SUGGESTED AREA: no clinics are taking calls in this person's own area right now, but there are in "
                f"{p['sug_lugar']}{dist}. "
                + ("In 1-2 short sentences tell them exactly that (city and distance) and ask them to call now and type zip "
                   f"code {p['sug_zip']}. Do NOT say there are clinics in their own city. " if recien else "")
                + f"Whenever you invite them to call, tell them to type {p['sug_zip']}, not their own zip code. Never hide "
                f"that the clinic is in {p['sug_lugar']}.")
    if est == "disponible" and recien:
        return ("COVERAGE CONFIRMED: we just checked and clinics are taking calls near this person right now. You can say so. "
                "Invite them to call now and type their zip code.")
    if est == "sin_dato":
        return SIN_PROMESA
    return ""


_PROMETE = re.compile(
    r"(clinic|dentist|consultorio|opcion|option)[^.!?]{0,60}(cerca|cercan|near|clos(e|est) to|local|en (tu|su) (zona|area|ciudad|codigo)"
    r"|in your (area|zip|city|town))|(tenemos|hay|contamos con|we have|we.ve got|there are)[^.!?]{0,40}(clinic|dentist|consultorio|opcion|option)")
_NEUTRA = {"es": "¡Gracias! 😊 Llama ahora y marca {zip}. Allí te ayudaremos.",
           "en": "Thank you! 😊 Call now and type {zip} when asked. We'll help you there."}


def asegurar(get_conn, sub: str, reply: str, idioma: str, recien: bool, normalizar) -> str:
    """Red de seguridad: la IA no promete clínicas sin confirmar y no omite el ZIP ni la ciudad sugerida."""
    p = estado(get_conn, sub)
    idioma = idioma if idioma in ("es", "en") else "es"
    if p.get("estado") == "sugerido" and recien:
        ciudad = p["sug_lugar"].split(",")[0]
        if p["sug_zip"] not in reply or normalizar(ciudad) not in normalizar(reply) or p["zip"] in reply:
            return TXT["sugerir"][idioma].format(lugar=p["sug_lugar"], mi=_millas(_mi(get_conn, sub), idioma), zip=p["sug_zip"])
    if p.get("estado") == "sin_dato":
        frases = re.split(r"(?<=[.!?])\s+", reply)
        limpias = [f for f in frases if not _PROMETE.search(normalizar(f))]
        if len(limpias) != len(frases):
            resto = " ".join(limpias).strip()
            return _NEUTRA[idioma].format(zip=p["zip"]) if recien or len(resto) < 25 else resto
    return reply


# ── Recordatorio que pide el ZIP (2026-12-29, textos de Edwar) ────────────────────────────────────────────────────
PIDIO_REC = "pidio_recordatorio"
TXT_REC = {
    "pedir": {"es": "📍 Por favor, indícame tu código postal para ubicarte la clínica más cercana a tu área.",
              "en": "📍 Please send me your zip code so I can find the closest clinic to you."},
    "disponible": {"es": "Estamos disponibles en {lugar} 😊 Llama ahora y marca {zip}.",
                   "en": "We're available in {lugar} 😊 Call now and type {zip} when asked."},
    "sugerido": {"es": "En tu zona no hay ahora, pero sí en {lugar}, a {mi} 😊 Llama ahora mismo y marca el código "
                       "postal {zip}.",
                 "en": "There's nothing open in your area right now, but there is in {lugar}, {mi} away 😊 Call right "
                       "now and type zip code {zip} when asked."},
    "sin_dato": _NEUTRA,
}


def pedir_en_recordatorio(get_conn, sub: str, idioma: str, ya_dio_zip: bool) -> str | None:
    """Texto que pide el ZIP, o None si no toca: ya lo dio, ya se le pidió en las últimas 24 h o el portal está apagado."""
    if modo() != "on" or ya_dio_zip or estado(get_conn, sub):
        return None
    _guardar(get_conn, sub, PIDIO_REC)
    return TXT_REC["pedir"]["en" if idioma == "en" else "es"]


def responder_recordatorio(get_conn, sub: str, idioma: str, zip_texto: str, zip_ciudad, lugar_de) -> dict | None:
    """Contestó con su ZIP (o su ciudad) al recordatorio. None = escribió otra cosa: contesta la IA normal."""
    if estado(get_conn, sub).get("estado") != PIDIO_REC:
        return None
    zip_ = zip_texto or zip_ciudad()
    if not zip_:
        return None
    est = verificar_zip(get_conn, sub, zip_)
    p = estado(get_conn, sub)
    marcar = p["sug_zip"] if est == "sugerido" else zip_
    lugar = p["sug_lugar"] if est == "sugerido" else lugar_de(zip_) or ("tu zona" if idioma == "es" else "your area")
    return {"que": f"recordatorio_{est}", "zip": zip_, "sugerido": p["sug_zip"] if est == "sugerido" else "",
            "texto": TXT_REC[est][idioma].format(lugar=lugar, mi=_millas(_mi(get_conn, sub), idioma), zip=marcar),
            "tarjeta": TXT["tarjeta"][idioma].format(zip=marcar)}


def probar() -> None:
    """Al arrancar: una consulta real para dejar en los logs si el portal responde."""
    time.sleep(20)
    t = time.time()
    r = consultar("90605")
    print(f"[cobertura] prueba de conexión · modo={modo()} · " + (
        f"OK · 90605 {r['status']} · cerca={[a['zip'] for a in r['near']]} · {time.time() - t:.0f} s" if r else "FALLÓ"), flush=True)
