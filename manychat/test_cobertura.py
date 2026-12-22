"""Flujo «no me contestan» con el portal de cobertura. Correr: python manychat/test_cobertura.py  (no envía nada)"""
import os
import sys
import tempfile
import time

os.environ.update(DB_PATH=tempfile.mkdtemp() + "/t.db", ANTHROPIC_API_KEY="x", COBERTURA_BOT="on", COBERTURA_KEY="k" * 40,
                  MESSENGER_ESPERA_SEG="0", MANYCHAT_WEBHOOK_SECRET="x")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from manychat import cobertura, main, messenger_direct as md  # noqa: E402

main.init_db()
main.is_business_hours = lambda *a, **k: True
main.aviso_feriado = lambda *a, **k: ""
PORTAL: dict = {}
LLAMADAS: list = []


def portal(z, radio=25, espera=0):
    LLAMADAS.append(z)
    return PORTAL.get(z)


cobertura.decidir.__defaults__ = (portal, False)
cobertura.recordatorio.__defaults__ = (portal,)
cobertura.verificar_zip.__defaults__ = (portal,)
main.resolve_city_state_zip = lambda c, s: {"Houston": "77001"}.get(c, "")


class IA(Exception):
    pass


def _ia(**k):
    raise IA(str(k["system"][-1]["text"]))


main._client.messages.create = _ia
SI = lambda z: {"zip": z, "status": "available", "checking": False, "verified": True, "nearChecking": 0, "near": []}
NO = lambda z, *near: {**SI(z), "status": "unavailable", "near": [
    {"zip": a, "city": b, "state": c, "status": "available", "distance": d} for a, b, c, d in near]}
PAG = "100806385416210"


def di(sub, texto):
    """(qué hizo, texto). IA = contestó la IA normal."""
    try:
        r = main.responder(main.ChatRequest(subscriber_id=sub, last_input_text=texto))
    except main.HTTPException as e:
        assert "IA" in e.detail, e.detail
        main.save_message(sub, "user", texto)
        return "IA", ""
    return r.get("cobertura"), r


def charla(nombre, sub, *pasos):
    print(f"\n── {nombre}")
    for texto, espera in pasos:
        que, r = di(sub, texto)
        print(f"   Persona: {texto}\n   Bot:     {(r['response'] if r else '(contesta la IA como siempre)') or '(silencio + etiqueta «Sugerir zip»)'}")
        assert que == espera, (nombre, texto, que, espera)
    return r


n = 0
def s(pag=PAG):
    global n
    n += 1
    return f"fb:{pag}:{n}"


PORTAL.update({"90605": NO("90605", ("90621", "Buena Park", "CA", 5), ("92831", "Fullerton", "CA", 9)), "90621": SI("90621"),
               "75231": SI("75231"), "59474": NO("59474"), "77001": NO("77001", ("77002", "Houston", "TX", 1)),
               "60638": NO("60638", ("60000", "Lejos", "IL", 40)), "90033": {**NO("90033"), "status": "mixed"}})
a = s()
r = charla("Sin cobertura, hay cerca", a, ("Llamé y no me contestan", "pedir"), ("90605", "sugerir"))
assert "90621" in r["response"] and "Buena Park" in r["response"] and "5 millas" in r["response"] and "90621" in r["tarjeta"]
assert not r.get("no_conecta") and r["zip_sugerido"] == "90621"
assert "90621" in cobertura.nota(main.get_conn, a) and "90621" in cobertura.recordatorio(main.get_conn, a, "es")
PORTAL["90621"] = NO("90621"); assert cobertura.recordatorio(main.get_conn, a, "es") == ""; PORTAL["90621"] = SI("90621")
r = charla("…y vuelve a fallar", a, ("ya llame y nadie contesta", "humano"))
assert r["response"] == "" and r["action"] == "pause" and md._pausa(r) > 1000        # 24 h, no para siempre
charla("Su ZIP sí tiene cobertura", s(), ("se me corta la llamada, vivo en 75231", "reintentar"))
charla("Inglés", s(), ("Nobody answered when I called, my zip is 90605", "sugerir"))
charla("Nada cerca", s(), ("no hay clinicas en mi area 59474", "humano"))
charla("Lo cercano pasa de 25 millas", s(), ("no contestan 60638", "humano"))
charla("Último intento rechazado (dudoso)", s(), ("no contestan 90033", "humano"))
charla("Portal caído", s(), ("no contestan 10001", "humano"))
charla("No sabe el ZIP, da su ciudad", s(), ("no me contestan", "pedir"), ("Houston, TX", "sugerir"))
charla("Pregunta otra cosa", s(), ("no me contestan", "pedir"), ("¿Aceptan pagos?", "IA"))
charla("Insiste sin dar ZIP", s(), ("no me contestan", "pedir"), ("es que nadie contesta", "humano"))
charla("ZIP ya dado antes", s(), ("Hola quiero una limpieza, estoy en 90605", "IA"), ("no contestaron", "humano"))
charla("Insiste dos veces seguidas", s(), ("ok", "IA"), ("nadie contesta", "pedir"), ("nadie me contesta", "humano"))
charla("Conversación normal", s(), ("Hola, info por favor", "IA"), ("90605", "IA"))
charla("Ya resolvió", s(), ("no me contestaban pero ya tengo cita", "IA"))
charla("Dental Smile Clinic, igual que las demás", s("198222373382362"), ("no contestan 59474", "humano"))
LLAMADAS.clear(); charla("Plomería no cambia", s("179423218588823") , ("nobody answered 90605", "IA")) if md._es_plumbing("179423218588823") else None
charla("ManyChat no cambia", "12345", ("no contestan 90605", "IA")); assert not LLAMADAS

# Messenger de punta a punta, con los envíos simulados
env = []
md._enviar = lambda p, u, t: env.append(("texto", t)) or True
md._boton_llamar = lambda p, u, i, t="", w="": env.append(("boton", t)) or True
md._etiquetar = lambda p, u, e, reintento=True: env.append(("etiqueta", e)) or True
md._accion = lambda *a: None
md._abierto = lambda *a: True
md._modo = lambda *a: "responder"
md._saltar_si_spam = lambda *a: False
md._cfg["responder"] = main.responder
def fila(u):
    with main.get_conn() as c:
        return c.execute("SELECT pausado, reintento, recordatorios FROM fb_estado WHERE page_id=? AND psid=?", (PAG, u)).fetchone()
md._contestar(PAG, "u1", "no me contestan 90605", "m1", forzar=True)
assert any("90621" in t for k, t in env if k == "boton") and tuple(fila("u1"))[0] == 0 and fila("u1")[1] > time.time() and fila("u1")[2] == md.N_RECORDATORIOS
env.clear(); md._enviar_reintentos(int(time.time()) + 3600)
assert len(env) == 1 and "Buena Park" in env[0][1] and fila("u1")[1] == 0
env.clear(); md._contestar(PAG, "u1", "sigue sin contestar, nadie contesta", "m2", forzar=True)
assert [e for e in env if e[0] != "etiqueta"] == [] and ("etiqueta", "Sugerir zip") in env and fila("u1")[0] > 1000
env.clear(); md._contestar(PAG, "u1", "hola?", "m3", forzar=True); assert env == []          # la IA no se mete
with main.get_conn() as c:   # 25 h después vuelve a fallar: la etiqueta se pone otra vez
    c.execute("UPDATE fb_estado SET pausado=pausado-90000 WHERE psid='u1'"); c.execute("UPDATE bot_cobertura SET ts=ts-90000")
PORTAL["90605"] = NO("90605"); md._contestar(PAG, "u1", "no contestan", "m4", forzar=True); assert ("etiqueta", "Sugerir zip") in env

# ── Da su ZIP al principio: la IA (simulada) contesta mal a propósito y la red de seguridad la corrige ──
class R:
    def __init__(self, t): self.content = [type("T", (), {"text": t})]; self.usage = type("U", (), {"input_tokens": 1, "output_tokens": 1})
notas = []
def ia(t):
    def f(**k):
        notas.append(k["system"][-1]["text"]); return R(t)
    main._client.messages.create = f
main.resolve_zip = lambda z: "Fort Valley, GA"
PORTAL.update({"31030": NO("31030", ("31088", "Warner Robins", "GA", 13)), "90605": NO("90605", ("90621", "Buena Park", "CA", 5))})
MALA = "Perfect! We have dental clinics near Fort Valley, GA. Give us a call right now — have your 5-digit zip code ready."
def zipmsg(t, resp, esperado):
    ia(resp); u = s(); r = main.responder(main.ChatRequest(subscriber_id=u, last_input_text=t))
    print(f"\n── ZIP dado: {t}\n   IA quiso decir: {resp}\n   Se envía:       {r['response']}"); assert r["cobertura"] == esperado, r; return u, r
print("\n════ Da su ZIP al principio")
u, r = zipmsg("31030 Ft Valley Ga", MALA, "zip_sugerido")
assert "31088" in r["response"] and "Warner Robins" in r["response"] and "31088" in r["tarjeta"] and "13 miles" in notas[-1] and r["action"] == "respond"
BIEN = "Right now there are no clinics open in your area, but there are in Warner Robins, GA, about 13 miles away. Call now and type 31088!"
assert zipmsg("31030 Ft Valley Ga", BIEN, "zip_sugerido")[1]["response"] == BIEN
u, r = zipmsg("My zip is 59474", MALA, "zip_sin_dato"); assert "clinics near" not in r["response"] and "59474" in r["response"]
ia("Yes, most accept insurance. We have clinics near you! Call now and type your zip code when asked.")
r2 = main.responder(main.ChatRequest(subscriber_id=u, last_input_text="do you take insurance")); print("   Luego pregunta por seguro:", r2["response"])
assert "insurance" in r2["response"] and "near you" not in r2["response"] and "COVERAGE NOT CONFIRMED" in notas[-1]
r = zipmsg("mi zip es 75231, necesito una limpieza", "¡Claro! Hay clínicas cerca de ti. Llama ahora.", "zip_disponible")[1]; assert "Hay clínicas cerca" in r["response"]
r = zipmsg("estoy en 10001", "¡Perfecto! Tenemos dentistas en tu zona. Llama.", "zip_sin_dato")[1]; assert "Tenemos" not in r["response"]
main._client.messages.create = _ia; assert di(u, "no me contestan")[0] == "humano"          # sin cobertura y no le contestan: humano
env.clear(); ia(MALA); md._contestar(PAG, "z1", "31030 Ft Valley Ga", "z1", forzar=True)
assert fila("z1")[2] == md.N_RECORDATORIOS - 1 and any(k == "boton" and "31088" in t for k, t in env), env
print("\nTODO OK")
