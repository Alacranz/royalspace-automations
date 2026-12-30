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
_enviar_real, _boton_real, _preguntar_real = md._enviar, md._boton_llamar, md._preguntar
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

# ── Recordatorio de las 3 h que pide el ZIP (2026-12-29) ──
print("\n════ Recordatorio que pide el ZIP")
main._client.messages.create = _ia
md.time.sleep = lambda *a: None
md._otra_app_reciente = lambda *a: False
md._algo_abierto = lambda: True
md._preguntar = lambda p, u, t, o: env.append(("pregunta", t)) or True
main.resolve_zip = lambda z: {"75231": "Dallas, TX", "77001": "Houston, TX"}.get(z, "")
assert [r[0] for r in md._RECORDATORIOS["es"]] == [r[0] for r in md._RECORDATORIOS["en"]] == [30, 90, 180, 1320] and md.N_RECORDATORIOS == 4
def chat(u, minutos, n, idioma="es", pag=PAG):
    with main.get_conn() as c:
        c.execute("DELETE FROM fb_estado")
        c.execute("INSERT INTO fb_estado (page_id, psid, ult_usuario, recordatorios, idioma) VALUES (?,?,?,?,?)",
                  (pag, u, int(time.time()) - minutos * 60 - 5, n, idioma))
    env.clear(); md._enviar_recordatorios(); return list(env)
e = chat("r1", 31, 0); assert [k for k, _ in e] == ["boton", "pregunta"] and "Recuerda agendar" in e[0][1], e
assert chat("r1", 60, 1) == [] and chat("r1", 170, 2) == []
e = chat("r1", 91, 1); assert [k for k, _ in e] == ["boton", "pregunta"] and "ubicarte" not in e[0][1], e   # el texto rota por ciclo
def pide(u, idioma="es"):
    e = chat(u, 181, 2, idioma); assert e == [("boton", cobertura.TXT_REC["pedir"][idioma])], e
def contesta(u, t):
    env.clear(); md._contestar(PAG, u, t, u + t, forzar=True)
    print(f"   Persona: {t}"); [print(f"   Bot:     {x[1]!r}") for x in env if x[0] != "etiqueta"]
    assert ("etiqueta", "No conecta") not in env and ("etiqueta", "Sugerir zip") not in env
    return [x[1] for x in env if x[0] != "etiqueta"]
PORTAL.update({"33125": NO("33125", ("33010", "Hialeah", "FL", 6))})
pide("r1"); r = contesta("r1", "75231"); assert r[0] == "Estamos disponibles en Dallas, TX 😊 Llama ahora y marca 75231." and "75231" in r[1]
assert fila("r1")[2] == 0
assert chat("r1", 181, 2) == [] and fila("r1")[2] == 3                       # ya lo dio: no se le manda nada extra
e = chat("r1", 22 * 60 + 1, 3); assert len(e) == 2 and fila("r1")[2] == 4      # y el de 22 h sale igual
e = chat("r1", 181, 1); assert len(e) == 2 and e[0][1] and "ubicarte" not in e[0][1] and fila("r1")[2] == 3
pide("r2"); r = contesta("r2", "33125"); assert "Hialeah, FL, a unas 6 millas" in r[0] and "33010" in r[0] and "33010" in r[1] and "33125" not in r[0]
assert fila("r2")[2] == 3 and fila("r2")[1] > time.time()
pide("r3"); r = contesta("r3", "59474"); assert r[0] == "¡Gracias! 😊 Llama ahora y marca 59474. Allí te ayudaremos."
pide("r4", "en"); r = contesta("r4", "33125"); print()
pide("r5"); r = contesta("r5", "Houston, TX"); assert "77002" in r[0]
pide("r6"); assert chat("r6", 181, 2) == []    # no se pide dos veces el mismo día
pide("r7"); assert di(f"fb:{PAG}:r7", "¿aceptan pagos?")[0] == "IA"
pide("r8"); assert di(f"fb:{PAG}:r8", "llame y nadie contesta")[0] == "pedir"
pide("r9"); assert di(f"fb:{PAG}:r9", "ya tengo cita")[0] == "IA"
os.environ["COBERTURA_BOT"] = ""; assert chat("r10", 181, 2) == []; os.environ["COBERTURA_BOT"] = "on"
if md._es_plumbing("179423218588823"):
    assert "plumb" in chat("p1", 31, 0, "en", "179423218588823")[0][1]

# Plomería sigue con 3 pasos y «mañana» le deja el de 22 h
md._es_plumbing_real, md._es_plumbing = md._es_plumbing, lambda p: p == "PL"
assert md._solo_el_ultimo("PL") == 2 and md._solo_el_ultimo(PAG) == 3
assert chat("p1", 181, 2, "en", "PL") == [] and len(chat("p1", 22 * 60 + 1, 2, "en", "PL")) == 2 and chat("p1", 22 * 60 + 1, 3, "en", "PL") == []
# Paso de 3 a 4 al desplegar: nadie que ya terminó recibe otro
with main.get_conn() as c:
    c.execute("DELETE FROM fb_estado"); c.execute("DELETE FROM fb_sistema WHERE clave='recordatorios_v3'")
    for p, u, k in ((PAG, "a", 0), (PAG, "b", 1), (PAG, "c", 2), (PAG, "d", 3), ("PL", "e", 2), ("PL", "f", 3)):
        c.execute("INSERT INTO fb_estado (page_id, psid, recordatorios) VALUES (?,?,?)", (p, u, k))
hilo, md.threading.Thread = md.threading.Thread, lambda **k: type("H", (), {"start": lambda s: None})()
for _ in range(2): md.configurar(**{k: v for k, v in md._cfg.items() if k in md.configurar.__code__.co_varnames[:md.configurar.__code__.co_argcount]})
md.threading.Thread = hilo
with main.get_conn() as c:
    assert [r[0] for r in c.execute("SELECT recordatorios FROM fb_estado ORDER BY psid")] == [0, 1, 3, 4, 2, 4]
md._es_plumbing = md._es_plumbing_real

# ── Pausa cuando una persona atiende el chat (solo Dental Care Professionals) ──
print("\n════ Persona atendiendo")
LUIS, BAND = "231985673330880", 263902037430900
assert md.PAGINAS_PAUSA_HUMANO == {LUIS}
import hashlib as _h
real_env, real_bot = _enviar_real, _boton_real
posts = []
class _R:
    status_code, text = 200, ""
    def json(self): return {}
md.requests.post = lambda url, **k: posts.append(k.get("json") or {}) or _R()
md._enviar, md._boton_llamar, md._preguntar = real_env, real_bot, _preguntar_real
md._token = lambda p: "t"; md._telefono = lambda *a, **k: "+18440000000"
salidas = lambda: [p for p in posts if "message" in p]
class _Ya:  # las tareas en segundo plano corren en el momento: la prueba no depende de la velocidad
    def __init__(self, target=None, args=(), daemon=None, **k): self.f = lambda: target(*args)
    def start(self): self.f()
md.threading.Thread = _Ya
def entra(u, t, hace=0, pag=LUIS):
    with main.get_conn() as c:
        c.execute("INSERT OR REPLACE INTO fb_eventos (mid,page_id,psid_hash,ts,accion) VALUES (?,?,?,?,'x')",
                  (f"{u}{t}{time.time()}", pag, _h.sha256(u.encode()).hexdigest()[:16], int(time.time()) - hace))
def eco(u, t, app=BAND, pag=LUIS, sigue=False):
    if not sigue: md._ecos_recientes.clear()
    md._eco(pag, {"recipient": {"id": u}}, {"text": t, "app_id": app, "is_echo": True})
def hist(u, pag=LUIS): return [(m["role"], m["content"]) for m in main.get_history(f"fb:{pag}:{u}")]
def pasa(u, minutos):
    with main.get_conn() as c: c.execute("UPDATE fb_humano SET ts=ts-? WHERE psid=?", (minutos * 60, u))
ia("Claro, llámanos ahora.")
# saludo automático del anuncio, y respuesta automática pegada al primer mensaje: el bot sigue normal
eco("h1", "¡Hola! ¿En qué ayudamos?"); assert not md._humano_activo(LUIS, "h1")
entra("h1", "info", 2); eco("h1", "Gracias por escribir"); assert not md._humano_activo(LUIS, "h1")
md._contestar(LUIS, "h1", "info", "x1", forzar=True); assert salidas()
def atras(u, seg):
    with main.get_conn() as c: c.execute("UPDATE fb_eventos SET ts=ts-? WHERE psid_hash=?", (seg, _h.sha256(u.encode()).hexdigest()[:16]))
# el propio bot no cuenta como persona
atras("h1", 60); eco("h1", "Claro", app=int(md.NUESTRA_APP)); assert not md._humano_activo(LUIS, "h1")
# escribe Luis: silencio total en ese chat, y solo en ese
eco("h1", "Hola, soy Luis"); assert md._humano_activo(LUIS, "h1") and not md._humano_activo(LUIS, "h2")
posts.clear(); md._contestar(LUIS, "h1", "cuanto cuesta", "x2", forzar=True); md._mandar_tarjeta(LUIS, "h1", "es"); assert not salidas()
with main.get_conn() as c: c.execute("UPDATE fb_estado SET ult_usuario=ult_usuario-2000 WHERE psid='h1'")
md._enviar_recordatorios(); assert not salidas()                                   # ni recordatorios
md._contestar(LUIS, "h2", "hola info", "x3", forzar=True); assert salidas() and all(p["recipient"]["id"] == "h2" for p in salidas())
# desde el celular puede llegar sin app_id: también cuenta
entra("h3", "hola", 60); eco("h3", "dime", app=None); assert md._humano_activo(LUIS, "h3")
# Luis contesta: lo anotado pasa al historial y no lo repite la IA al terminar la pausa
eco("h1", "Depende de la clínica"); assert hist("h1")[-3:] == [("assistant", "Hola, soy Luis"), ("user", "cuanto cuesta"), ("assistant", "Depende de la clínica")], hist("h1")
pasa("h1", 31); posts.clear(); md._retomar_tras_humano(); assert not salidas()
# el paciente queda esperando y Luis no vuelve: a los 30 min contesta la IA
eco("h1", "ya te digo"); md._contestar(LUIS, "h1", "sigues ahi", "x4", forzar=True); pasa("h1", 29); posts.clear(); md._retomar_tras_humano(); assert not salidas()
pasa("h1", 2); md._retomar_tras_humano(); assert salidas() and hist("h1")[-2] == ("user", "sigues ahi"), hist("h1")
posts.clear(); md._retomar_tras_humano(); assert not salidas()                       # una sola vez
# Luis contesta mientras la IA está pensando: la de la IA no sale
entra("h4", "hola", 60)
def lenta(**k): eco("h4", "Te ayudo yo"); return R("Llámanos ya mismo por favor.")
main._client.messages.create = lenta; posts.clear(); md._contestar(LUIS, "h4", "quiero implantes", "x5", forzar=True)
assert not salidas() and "Llámanos ya mismo por favor." not in str(hist("h4")); ia("Claro, llámanos ahora.")
# «no me escriban más» durante la pausa se respeta
eco("h3", "ok"); md._contestar(LUIS, "h3", "stop", "x6", forzar=True); pasa("h3", 31); posts.clear(); md._retomar_tras_humano(); assert not salidas()
# charla rápida: estando Luis en el chat, contestar 1 s después del paciente también cuenta como suyo
entra("h4", "y eso duele?", 1); pasa("h4", 20); eco("h4", "no"); pasa("h4", 20); assert md._humano_activo(LUIS, "h4")
# envío masivo: a chats viejos, o a muchos a la vez, no cuenta como alguien atendiendo; Luis sigue teniendo el suyo
entra("v1", "hola", 90000); eco("v1", "¡Feliz año!"); assert not md._humano_activo(LUIS, "v1")
entra("v2", "hola", 20 * 3600); eco("v2", "Recuerda llamarnos"); assert not md._humano_activo(LUIS, "v2")   # recordatorio a mano
posts.clear(); md._contestar(LUIS, "v2", "si, a que numero?", "x9", forzar=True); assert salidas()              # y si contesta, sigue la IA
entra("v3", "hola", 2 * 3600); eco("v3", "Hola, dime"); assert md._humano_activo(LUIS, "v3")
eco("h4", "sigo aquí"); atras("h4", 3600)
with main.get_conn() as c: c.execute("UPDATE fb_humano SET inicio=inicio-600 WHERE psid='h4'")
for k in range(6):
    entra(f"m{k}", "hola", 600); eco(f"m{k}", "Promo", sigue=True)
    if k == 0: md._contestar(LUIS, "m0", "me interesa", "x8", forzar=True)
assert not any(md._humano_activo(LUIS, f"m{k}") for k in range(6)) and md._humano_activo(LUIS, "h4")
posts.clear(); md._retomar_tras_humano(); assert {p["recipient"]["id"] for p in salidas()} == {"m0"}      # le contesta la IA ya
for k in range(3): entra(f"n{k}", "hola", 600); eco(f"n{k}", "Hola", sigue=k > 0)
assert all(md._humano_activo(LUIS, f"n{k}") for k in range(3))                       # tres chats seguidos a mano sí cuentan
# en las demás páginas nada cambia
entra("h9", "hola", 60, PAG); eco("h9", "Hola soy Angela", pag=PAG); assert not md._humano_activo(PAG, "h9")
posts.clear(); md._contestar(PAG, "h9", "hola", "x7", forzar=True); assert salidas()

# ── Escribe otra cosa mientras la IA piensa («Mañana» → «Ahorita si puede») ──
print("\n════ Dos mensajes seguidos")
def n_metrica(k, pag=PAG):
    with main.get_conn() as c:
        f = c.execute("SELECT SUM(n) FROM fb_metricas WHERE page_id=? AND clave=?", (pag, k)).fetchone()
    return f[0] or 0
# tocar «Mañana» no congela el bot: la métrica se guarda y no espera los 30 s de la base ocupada
real_resp, md._cfg["responder"] = md._cfg["responder"], lambda req: {"action": "respond", "response": "Perfecto, mañana te escribo.", "language": "es", "solo_manana": True}
antes, t0 = n_metrica("solo_manana"), time.time()
posts.clear(); md._contestar(PAG, "q1", "Mañana", "y1", forzar=True)
assert time.time() - t0 < 10, time.time() - t0
assert n_metrica("solo_manana") == antes + 1 and salidas()
md._cfg["responder"] = real_resp
# llega otro mensaje mientras piensa: la primera respuesta no sale ni queda en el historial; la segunda sí
def lenta2(**k):
    md._ultimo_mid[(PAG, "q2")] = "y3"; return R("Perfecto, mañana te escribo para recordarte.")
main._client.messages.create = lenta2; posts.clear(); md._contestar(PAG, "q2", "Mañana mejor, gracias", "y2", forzar=True)
assert not salidas() and "mañana te escribo" not in str(hist("q2", PAG)) and "Mañana mejor" in str(hist("q2", PAG)), hist("q2", PAG)
md._ultimo_mid.clear(); ia("Claro, llámanos ahora."); md._contestar(PAG, "q2", "quiero llamar ahorita si puede", "y3", forzar=True)
assert salidas() and "llámanos ahora" in str(salidas())

# ── Recordatorios a tiempo: una fila por página, y se mira el estado al momento de mandar ──
print("\n════ Recordatorios por página")
OTRA = "483631408161200"
md._abierto = lambda *a: True
def filas(*f):
    with main.get_conn() as c:
        for t in ("fb_estado", "fb_humano", "fb_cola", "fb_cola_coment"): c.execute(f"DELETE FROM {t}")
        for pg, u, m, n in f:
            c.execute("INSERT INTO fb_estado (page_id, psid, ult_usuario, recordatorios, idioma) VALUES (?,?,?,?,'es')",
                      (pg, u, int(time.time()) - m * 60, n))
    posts.clear()
quienes = lambda: {p["recipient"]["id"] for p in salidas()}
filas((PAG, "q1", 35, 0), (OTRA, "q2", 35, 0))
md._enviar_recordatorios(PAG); assert quienes() == {"q1"}
posts.clear(); md._enviar_recordatorios(PAG); assert not salidas()
md._enviar_recordatorios(OTRA); assert quienes() == {"q2"}
# mientras sale el de q3, q4 escribe: a q4 no le llega el recordatorio y su cuenta queda en 0
filas((PAG, "q3", 35, 0), (PAG, "q4", 35, 0))
def escribe(s):
    if s == 8:
        with main.get_conn() as c: c.execute("UPDATE fb_estado SET ult_usuario=? WHERE psid='q4'", (int(time.time()),))
md.time.sleep = escribe; md._enviar_recordatorios(PAG); assert quienes() == {"q3"}
# q5 escribe justo mientras le sale el suyo: no se pisa su cuenta
filas((PAG, "q5", 35, 0))
def escribe5(s):
    if s == 2:
        with main.get_conn() as c: c.execute("UPDATE fb_estado SET ult_usuario=?, recordatorios=0 WHERE psid='q5'", (int(time.time()),))
md.time.sleep = escribe5; md._enviar_recordatorios(PAG); md.time.sleep = lambda *a: None
with main.get_conn() as c: assert c.execute("SELECT recordatorios FROM fb_estado WHERE psid='q5'").fetchone()[0] == 0
# cola de la noche: si el bot se cae a mitad, los que faltan siguen en la cola
filas()
with main.get_conn() as c:
    for u in ("k1", "k2", "k3"): c.execute("INSERT INTO fb_cola VALUES (?,?,?,?)", (PAG, u, "hola", int(time.time()) - 60))
    c.execute("INSERT INTO fb_cola VALUES (?,?,?,?)", (OTRA, "k4", "hola", int(time.time()) - 60))
real, vistos = md._contestar, []
def cae(p, u, *a, **k):
    vistos.append(u)
    if len(vistos) == 2: raise SystemExit
md._contestar = cae
try: md._atender_cola(PAG)
except SystemExit: pass
md._contestar = lambda p, u, *a, **k: vistos.append(u)
md._atender_cola(PAG); assert sorted(vistos) == ["k1", "k2", "k3"], vistos
md._atender_cola(OTRA); assert vistos[-1] == "k4"; md._contestar = real

# «Presiona 1» no queda en ningún texto fijo
import json as _j, pathlib as _p, re as _re
from manychat import filtros as _f
todo = _j.dumps([md._RECORDATORIOS, md._CICLOS, md._CIERRE, md._REINTENTO, md._RESCATE, md._AVISO_APERTURA, md.TARJETA_ES,
                 md.TARJETA_SUAVE_ZIP, cobertura.TXT, cobertura.TXT_REC, _f.REEMPLAZO_CONTACTO], ensure_ascii=False)
assert not _re.search(r"presiona 1|press 1", todo, _re.I)
print("\nTODO OK")
