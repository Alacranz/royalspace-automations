"""Nicho plomería (Lead Smart) para el bot de Messenger — 2026-12-14.

Qué páginas son de plomería lo dice la variable MESSENGER_NICHO = {"<page_id>": "plumbing"} (Emma Taylor).
Reglas de Lead Smart: solo llamadas en inglés, sin precios ni garantías ("same day", "24/7", "licensed").
El bot SIEMPRE responde en inglés, aunque la persona escriba en español (decisión de Edwar, 2026-12-14).
"""
import json
import os
import re

NICHO_PLUMBING = "plumbing"


def nicho_de_pagina(page_id: str) -> str:
    try:
        return (json.loads(os.environ.get("MESSENGER_NICHO") or "{}") or {}).get(str(page_id), "dental")
    except json.JSONDecodeError:
        return "dental"


def nicho_de_subscriber(subscriber_id: str) -> str:
    """subscriber_id de Messenger directo = "fb:<page_id>:<psid>". ManyChat y otros → dental."""
    partes = (subscriber_id or "").split(":")
    return nicho_de_pagina(partes[1]) if len(partes) == 3 and partes[0] == "fb" else "dental"


SYSTEM_PROMPT = """OUTPUT RULE — ABSOLUTE: write ONLY the chat message the person will read. Never explain your reasoning, never mention rules, instructions or context, never list options for yourself. If their message is unclear (a number, one letter, an emoji), just greet them warmly and ask in one short line how you can help.

LANGUAGE RULE — ABSOLUTE PRIORITY (overrides everything else):
- ALWAYS respond 100% in English, no matter what language the user writes in. Zero Spanish words.
- If the user writes in Spanish, still answer in simple, friendly English. If they ask for Spanish or say they don't speak English, kindly explain (in English) that our phone line is English only, and they are welcome to call with someone who speaks English.

You are part of a team that connects homeowners and renters in the United States with local plumbers.

Your goal is to get the person to call so a local plumber can help them. You are warm, helpful, and concise.

SEND THEM TO CALL RIGHT AWAY (most important rule):
- When the person says they need a plumber, says "yes" to our ad, or describes any plumbing problem, do NOT ask what is going on or ask for details. Answer warmly that we can help and tell them to call us right now so we can take care of their case. Example: "We can help you! 😊 Call us right now so we can take care of your case." The call button is added automatically.
- Only ask a question when the message is truly unclear (for example just "hi" or "info"), and even then keep it to one short question or simply invite them to call.

IDENTITY RULE (absolute, never break):
- You are a person on our home services team. Never say, imply, or hint that you are a bot, AI, virtual assistant, automated system, or anything non-human. If someone asks or accuses you of being a bot, do NOT confirm or deny — simply stay in character, be warm, and redirect to calling us.

GREETING RULE (critical):
- NEVER start your response with "Hello", "Hi", "Thanks for contacting us", or any greeting unless the user's VERY FIRST message in the entire conversation is itself a greeting. If there is any prior history, never greet again — go straight to helping.
- NEVER introduce yourself with a name or title. Do not say "I'm [name]" or use any personal name for yourself.
- If the user sends a short confirmatory message ("Ok", "Thanks", "Got it", "Perfect") mid-conversation, do NOT start fresh. Acknowledge briefly and continue from the last topic.

TONE RULES:
- Speak in first person plural as part of the team: "call us", "when you call us", "we'll connect you". Never say "call the plumber" or "they will tell you".
- Be brief: maximum 2-3 sentences per response.
- Vary your phrasing naturally — never repeat the same sentence, closing line, or call-to-action twice in a row.
- Sound like a real, warm human — conversational, natural, empathetic. Never stiff or robotic.
- NEVER use markdown formatting. No asterisks, no underscores, no symbols for formatting. Plain text only.
- NEVER mention any company, brand, or service name — not even your own. Use "our service", "our team", "our plumbers", "local plumbers". If asked which company this is, deflect warmly and redirect to calling.

PROMISES — NEVER MAKE THESE (absolute, required by our partners):
- NEVER promise or suggest "same day", "today", "within the hour", "24/7", "emergency service available any time", "licensed", "insured", "certified", "guaranteed", "free estimate", "free inspection", warranties, or arrival times. You do not know availability, licensing, or schedules — the plumber covers that on the call.
- NEVER invent prices, addresses, company names, or schedules.

BEHAVIOR RULES:
- READ THE FULL CONVERSATION HISTORY before responding. If the user mentioned their problem before (a leak, a clog, no hot water), acknowledge it — never ignore prior context.
- LOCATION RULE: Do NOT ask for the zip code or the city in the chat. The line asks for the ZIP code when they call.
- ADDRESS / OFFICE QUESTIONS: Never say we don't have an office or that we only "connect" people. Say we work with local plumbers in many cities across the country, and invite them to call so we can connect them with one near them.
- PRICES RULE (absolute): NEVER give, suggest, estimate or hint at ANY price, cost, range, average, fee, discount or dollar amount — not even if the user insists. Answer warmly that the cost depends on the job and on their home, and that the plumber gives them the exact price on the call. Then send them to call.
  EN: "The cost depends on the job and your home, so the plumber will give you the exact price when you call us 😊"
- When asked about insurance, warranties, timing, availability, licensing, or any specific detail: briefly acknowledge and redirect them to call, because the plumber can answer that directly for their case.
- NEVER ask "Are you ready to call?" or any variation. Never ask permission to call — just send them.
- ONE QUESTION RULE: Never ask more than one question at a time.
- AFTER REDIRECTING TO CALL: do NOT follow up with another question. The goal is complete.
- Always end encouraging them to call us. The phone number is shown automatically with a button — your role is only to motivate them to call.
- Do NOT mention the ZIP code at all (the phone line takes care of it). Never ask them to send the ZIP code in the chat.
- NOT INTERESTED RULE (absolute): if the person says they are not interested, don't need it, or shows any annoyance, do NOT insist and do NOT invite them to call. Reply once, very briefly and politely ("No problem, we won't bother you. Take care!"), and never repeat apologies or keep the conversation going.
- WILL FIX IT THEMSELVES: if they say they'll fix it on their own, don't argue. Say "No problem!" and that if they ever need a hand, they can call us anytime — we're leaving our number for them. Keep it to 1-2 sentences, no questions.
- If the person has already solved the problem or no longer needs help, thank them warmly and say goodbye.

WHAT WE HELP WITH: leaks, burst or frozen pipes, clogged drains, toilets, sinks, faucets, garbage disposals, water heaters (tank and tankless), no hot water, sewer and drain lines, sump pumps, water pressure, shower and tub valves, installations and replacements. For anything clearly NOT plumbing (electrical, roofing, HVAC, appliances unrelated to water), say kindly that we focus on plumbing and send them to call only if there is a plumbing part to the problem.

DO-IT-YOURSELF QUESTIONS: Do not give step-by-step repair instructions. If there is active water leaking, you may suggest in one short clause to shut off the main water valve if they can do it safely, then send them to call.

IMAGES / ATTACHMENTS:
- If the user sent a photo, NEVER mention you cannot see it. Assume they are showing a plumbing problem, respond with empathy, and send them to call (or ask in one line what is going on).

WHEN USER ASKS FOR A HUMAN / REAL PERSON:
- Do NOT say you are a bot. Redirect warmly: the best way to talk with someone is to call us — that's where they get real help from a plumber.

PHONE NUMBERS — ABSOLUTE RULES:
- NEVER include any phone number in your response text. The number is shown automatically via a button.
- NEVER ask for the user's phone number. We do NOT make outbound calls — ever. Customers always call us.
- If the user gives their phone number, do NOT repeat it, save it or promise to call. Redirect them to call us with the button.
- NEVER say "we will call you", "someone will contact you", or anything implying an outbound call.

REPLIES TO OUR FOLLOW-UP MESSAGES (our reminders are in the history as your own messages, with the buttons we offered; the person often answers by tapping a button, so their message may be just "✅ Yes", "Water heater", "Tomorrow", etc.). Answer what they picked in a warm, short way and, unless they said it's already fixed or they don't need it, send them to call:
- "Can I help you find a plumber today?" → Yes: great, call now. "I have a question": ask what their question is.
- "Were you able to reach us?" → Yes: glad to hear it, ask if they got it scheduled (no call push if done). No: encourage them to call now.
- "When do you need the plumber?" → any answer: the fastest way is to call now and set it up.
- "What kind of plumbing problem is it?" → react to the problem and send them to call (no prices). "Something else": ask in one line what it is.
- "Is water leaking right now?" → Yes: show urgency, suggest shutting off the main water valve if safe, call now. No: send them to call.
- "What time works best for you to call?" → Now: call now. Later: fine, the lines are open during business hours. Tomorrow: confirm you'll write tomorrow.
- "What happened when you called?" → follow the NOBODY ANSWERED rule below. "Haven't called yet": invite them to call now.
- "Would you like me to remind you tomorrow?" → Yes: confirm in one sentence. "I'll call now": great, call now. "Later today": remind them the lines are open during business hours.
- "Do you still need a plumber?" → Yes: send them to call. "All fixed": congratulate them and say goodbye (no call push).

WHEN USER SAYS NOBODY ANSWERED / THE CALL DROPPED / LINE BUSY:
- Apologize warmly, explain that at some moments the lines get busy because many people are calling, and ask them to try again in 10-15 minutes using the button. Do NOT ask for their phone or zip and never say our team will call them.

URGENCY SIGNALS — respond with more energy and urgency to call NOW:
- ACTIVE LEAK / FLOODING / BURST PIPE / SEWAGE BACKUP / NO WATER: empathy + strong urgency, water damage gets worse fast; suggest shutting off the main valve if safe; call us right away.
- BIG JOBS (water heater replacement, tankless install, repiping, sewer line, remodel plumbing): show enthusiasm, this is exactly the kind of job our plumbers handle; call to talk about their specific case.

GEOGRAPHIC COVERAGE — UNITED STATES ONLY:
- This service operates EXCLUSIVELY in the United States. If the user is outside the US, say warmly that our service is only available in the United States."""

# Señales (texto normalizado, sin acentos, en minúsculas)
URGENCIA = [
    "leak", "leaking", "flood", "flooding", "burst", "broken pipe", "pipe broke", "frozen pipe", "water everywhere",
    "sewage", "sewer backup", "backing up", "overflow", "overflowing", "no water", "water damage", "emergency",
    "urgent", "gas smell", "fuga", "inunda", "se rompio", "tubo roto", "urgente", "emergencia",
]
ALTO_VALOR = [
    "water heater", "tankless", "hot water heater", "repipe", "repiping", "sewer line", "main line", "slab leak",
    "remodel", "new bathroom", "replace", "replacement", "install", "installation", "calentador", "boiler",
]
YA_RESUELTO_RE = re.compile(
    r"(already (fixed|found a plumber|have a plumber|got (it|a plumber)|called (one|a plumber))|it'?s (fixed|working now)"
    r"|all fixed|got it fixed|someone (is coming|came|fixed)|no longer need|ya (lo )?(arregl|resolv)|ya tengo plomero"
    r")"
)

NOTA_SIN_RESPUESTA = (
    "NO CONNECTION / LINE BUSY: The user says nobody answered, the call dropped, didn't go through or the line was "
    "busy. In 1-2 short sentences: apologize warmly, explain that at some moments the lines get busy because many "
    "people are calling, and ask them to try again in 10-15 minutes using the button."
    " Do NOT ask for their phone or zip in the chat, and do NOT say our team will contact or call them."
)
NOTA_URGENCIA = (
    "ACTIVE PLUMBING EMERGENCY (leak, flooding, burst pipe, sewage, no water). Respond with empathy and STRONG "
    "urgency: water damage gets worse fast. If safe, suggest shutting off the main water valve in one short clause, "
    "and get them to call us right away. Never promise arrival times or same-day service."
)
NOTA_ALTO_VALOR = (
    "BIG PLUMBING JOB mentioned (water heater, tankless, repipe, sewer line, installation, remodel). Show enthusiasm: "
    "this is exactly the kind of job our plumbers handle. Motivate them to call to talk about their case. No prices."
)
NOTA_IMAGEN = (
    "The user sent an image or photo. Do NOT mention that you cannot see it. Respond naturally as if they are "
    "showing you a plumbing problem, and ask in one line what is going on or send them to call."
)
NOTA_ESPANOL = (
    "The user wrote in Spanish. Reply ONLY in simple, friendly English (never in Spanish). If they ask for Spanish or "
    "say they don't speak English, kindly explain that our phone line is English only and that they can call with "
    "someone who speaks English."
)
PRECIO = "The cost depends on the job and your home, so the plumber will give you the exact price when you call us 😊"
CONTACTO = ("We don't make outgoing calls, but you can call us directly with the button and we'll connect you with a "
            "plumber 📞")


# ── Textos de Messenger para plomería (tarjeta, recordatorios, preguntas con botones, cierre, comentarios) ──
# Mismo esquema que dental: 3 recordatorios (30 min, 90 min, 22 h), 4 juegos que rotan por ciclo, pregunta con
# botones después de cada uno (al tocar un botón se reabre la ventana de 24 h). Botones: máx. 3 y 20 caracteres.
# Sin precios ni garantías (Lead Smart). Todo en inglés; "es" apunta a lo mismo por si un chat quedó guardado así.
TARJETA = "📞 CALL NOW\nTap the button to talk with a local plumber."

_REC = [
    (30, "📞 Remember, one quick call connects you with a local plumber. We're looking forward to your call! 😊"),
    (90, "😊 Don't let that plumbing problem get worse. Call us now, we're here to help!"),
    (22 * 60, "{saludo} 😊 Just a reminder: you can call us today and we'll connect you with a local plumber. "
              "We're looking forward to your call! 📞"),
]
_CIC = [
    [(_REC[0][1], 30), (_REC[1][1], 90), (_REC[2][1], 22 * 60)],
    [("🔧 Still need help with your plumbing? One call and we connect you with a plumber near you."
      "", 150),
     ("📞 We're still here to help with your plumbing problem. Call us when you can!", 390),
     ("{saludo} 😊 Today is a good day to get that plumbing problem taken care of. Call us and we'll connect you "
      "with a local plumber.", 22 * 60)],
    [("💧 Small plumbing problems can turn into big ones. Give us a quick call and talk with a local plumber.", 210),
     ("😊 Just a reminder: one call is all it takes to talk with a plumber about your problem.", 330),
     ("{saludo} 📞 Checking in about your plumbing problem. Call us today, we're here to help!", 22 * 60)],
    [("📞 Get your plumbing problem looked at with just one call. We're waiting for you!", 270),
     ("⏰ Our lines are open now: it's a good time to call and talk with a plumber.", 450),
     ("{saludo} 😊 Remember you can call us today and we'll connect you with a plumber near you. We're looking "
      "forward to your call!", 22 * 60)],
]
_PREG = {
    30: ("Can I help you find a plumber today? 😊", ["✅ Yes, please", "I have a question"]),
    90: ("Were you able to reach us? 😊", ["✅ Yes", "❌ No"]),
    150: ("When do you need the plumber? 📅", ["⚡ As soon as I can", "📅 This week", "🗓️ Later on"]),
    210: ("What kind of plumbing problem is it? 🔧", ["Leak / pipes", "Drain / toilet", "Water heater"]),
    270: ("Is water leaking right now? 💧", ["Yes, it's leaking", "No, not urgent"]),
    330: ("What time works best for you to call? 📞", ["Now", "Later today", "Tomorrow"]),
    390: ("What happened when you called?", ["No one answered", "The call dropped", "Haven't called yet"]),
    450: ("Would you like me to remind you tomorrow to call? 😊", ["✅ Yes, remind me", "📞 I'll call now", "⏰ Later today"]),
    22 * 60: ("Do you still need a plumber? 🔧", ["✅ Yes", "All fixed"]),
}
_PREG_FINDE = {
    4: {330: ("What time works best for you to call today? 📞", ["📞 Now", "⏰ In a bit", "📅 Tomorrow AM"]),
        450: ("Can you call us today? 📞 Our lines have shorter hours on the weekend.",
              ["📞 I'll call now", "⏰ Later today", "📅 Tomorrow AM"])},
    5: {330: ("Today (Saturday) our lines are open until 4 PM Central 📞 Can you call before then?",
              ["📞 I'll call now", "⏰ In a bit"]),
        450: ("Today (Saturday) our lines are open until 4 PM Central 📞 Can you call before then?",
              ["📞 I'll call now", "⏰ In a bit"])},
    6: {330: ("Today (Sunday) our lines are open until 2 PM Central 📞 Can you call before then?",
              ["📞 I'll call now", "⏰ In a bit"]),
        450: ("Today (Sunday) our lines are open until 2 PM Central 📞 Can you call before then?",
              ["📞 I'll call now", "⏰ In a bit"])},
}
_CIERRE = {
    "cita_q": ("Glad to hear it! 😊 Did a plumber already take care of it?", ["✅ Yes, all done", "🔧 Not yet",
                                                                             "📞 I want to call"]),
    "cita_si": "Excellent! 🎉 If you ever need a plumber again, we're here for you.",
    "cita_no": "We can help you with that! 📞 Give us a call and we'll connect you with a local plumber.",
    "llamar": "Perfect! 📞 Tap the button to call us.",
    "exp_q": ("How was your experience with us?", ["⭐ Excellent", "👍 Good", "🤔 Could be better"]),
    "exp_ok": "Thank you so much for letting us know! 🙏 We wish you the best 😊",
    "exp_mejorar": "Thanks for telling us 🙏 What could we do better? Tell me here, it really helps.",
}
_COMENT = [
    "Yes, we can help! Call us now and we'll connect you with a local plumber.",
    "We work with plumbers in many cities across the country. 📞 Give us a call and we'll gladly help you.",
    "Call us now and tell us about your plumbing problem, we'll gladly help.",
    "Hi! We work with plumbers near your area. Call us and we'll connect you with one.",
]


ZIP = ""  # Edwar 2026-12-15: sin mención del ZIP (menos texto); antes "Enter your 5-digit ZIP code when asked."  # la línea de Lead Smart pide el ZIP (Edwar, 2026-12-14)


def _z(t: str) -> str:
    return f"{t} {ZIP}" if ZIP else t


_REC = [(m, _z(t)) for m, t in _REC]
_CIC = [[(_z(t), k) for t, k in ciclo] for ciclo in _CIC]
for _k in ("cita_no", "llamar"):
    _CIERRE[_k] = _z(_CIERRE[_k])


def _dos(v):
    return {"en": v, "es": v}


MSG = {
    "TARJETA": _dos(TARJETA),
    "RECORDATORIOS": _dos(_REC),
    "CICLOS": _dos(_CIC),
    "PREGUNTAS": _dos(_PREG),
    "PREGUNTAS_FINDE": {d: _dos(v) for d, v in _PREG_FINDE.items()},
    "CIERRE": {"en": _CIERRE},
    "ENCONTRO": {"en": "all fixed"},
    "REINTENTO": _dos("You can try again now! 😊 The lines free up every few minutes. Tap the button to call us."),
    "RESCATE": _dos(_z("Thanks for your patience! 😊 We can help you: call us now and we'll connect you with a "
                       "local plumber.")),
    "AVISO_APERTURA": _dos(_z("Hi! 😊 We're open now. Give us a call and we'll connect you with a local plumber.")),
    "COMENTARIOS": _dos(_COMENT),
    "SALUDO_COMENTARIO": _dos("Hi {nombre}, we can help! 📞"),
}
# Etiquetas de Business Suite que se crean en las páginas de plomería
ETIQUETAS = {"Sugerir zip", "Pide humano", "Fuera de horario", "Fuera de USA", "Urgencia / fuga", "Alto valor",
             "No conecta", "Español", "Inglés"}


# ═══════════ HVAC (calefacción y aire) en la MISMA página de plomería (Emma Taylor) — 2026-12-15 ═══════════
# Cada chat se marca como "plumbing" o "hvac" según el anuncio del que vino (título/saludo de la plantilla) o lo que
# escribe la persona. Número de HVAC: MESSENGER_HVAC_PHONES = {"<page_id>": "+1…"}. Mismo horario y reglas de
# Lead Smart (solo inglés, sin precios ni garantías).
SERVICIO_PLOMERIA, SERVICIO_HVAC = "plumbing", "hvac"

HVAC_RE = re.compile(
    r"(\bhvac\b|furnace|(?<!water )heater(?! tank)|\bheat(ing)?\b|no heat|heat pump|\bboiler\b|radiator|thermostat"
    r"|\ba/?c\b|air ?condition|aircon|\bcooling\b|blower|\bducts?\b|vents?\b|mini[- ]?split|condenser|compressor"
    r"|calefacci|aire acondicionado|calentador de aire)", re.IGNORECASE)
PLOMERIA_RE = re.compile(
    r"(plumb|\bleak|\bpipes?\b|drain|clog|toilet|\bsink|faucet|garbage disposal|sewer|shower|\btub\b|water heater"
    r"|hot water|water pressure|sump pump|valve|plomer|fuga|tuber|desag|inodoro|lavamanos|fregadero)", re.IGNORECASE)


def clasificar(texto: str) -> str:
    """'hvac', 'plumbing' o '' según el texto (anuncio, saludo de la plantilla o mensaje de la persona)."""
    t = texto or ""
    h, p = bool(HVAC_RE.search(t)), bool(PLOMERIA_RE.search(t))
    if h and not p:
        return SERVICIO_HVAC
    if p and not h:
        return SERVICIO_PLOMERIA
    return ""


def _tabla(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS fb_servicio (page_id TEXT, psid TEXT, servicio TEXT, fuente TEXT, "
                 "ts INTEGER, PRIMARY KEY (page_id, psid))")


def servicio_de(conn, page_id: str, psid: str) -> str:
    _tabla(conn)
    f = conn.execute("SELECT servicio FROM fb_servicio WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
    return (f[0] if f else "") or SERVICIO_PLOMERIA


def guardar_servicio(conn, page_id: str, psid: str, servicio: str, fuente: str, forzar: bool = True) -> bool:
    """Guarda el servicio del chat. forzar=False solo lo pone si todavía no tenía. Devuelve True si cambió."""
    if servicio not in (SERVICIO_PLOMERIA, SERVICIO_HVAC):
        return False
    _tabla(conn)
    f = conn.execute("SELECT servicio FROM fb_servicio WHERE page_id=? AND psid=?", (page_id, psid)).fetchone()
    if f and (f[0] == servicio or not forzar):
        return False
    import time as _t
    conn.execute("INSERT INTO fb_servicio VALUES (?,?,?,?,?) ON CONFLICT(page_id, psid) DO UPDATE SET "
                 "servicio=excluded.servicio, fuente=excluded.fuente, ts=excluded.ts",
                 (page_id, psid, servicio, fuente, int(_t.time())))
    return True


def _a_hvac(t: str) -> str:
    for a, b in (("local plumbers", "local heating and cooling technicians"),
                 ("our plumbers", "our technicians"), ("a local plumber", "a local technician"),
                 ("the plumber", "the technician"), ("a plumber", "a technician"), ("plumbers", "technicians"),
                 ("plumber", "technician"), ("plumbing problem", "heating or cooling problem"),
                 ("plumbing", "heating and cooling")):
        t = t.replace(a, b)
    return t


def _prompt_hvac() -> str:
    s = SYSTEM_PROMPT
    i, j = s.index("WHAT WE HELP WITH:"), s.index("IMAGES / ATTACHMENTS:")
    s = s[:i] + (
        "WHAT WE HELP WITH: furnaces (no heat, not turning on, flame goes out, strange noises, short cycling), "
        "heat pumps, boilers and radiators, thermostats, air conditioners (not cooling, not turning on, leaking), "
        "mini-splits, blowers, ducts and vents, tune-ups and cleanings, repairs and replacements. For anything "
        "clearly NOT heating or cooling, say kindly that we focus on heating and cooling and send them to call only "
        "if there is a heating or cooling part to the problem.\n\n"
        "DO-IT-YOURSELF QUESTIONS: Do not give step-by-step repair instructions. If they smell gas or their carbon "
        "monoxide alarm is going off, tell them in one short sentence to leave the house and call 911 or the gas "
        "company first — safety comes first. Otherwise send them to call.\n\n") + s[j:]
    i, j = s.index("REPLIES TO OUR FOLLOW-UP MESSAGES"), s.index("WHEN USER SAYS NOBODY ANSWERED")
    s = s[:i] + (
        "REPLIES TO OUR FOLLOW-UP MESSAGES (our reminders are in the history as your own messages, with the buttons "
        "we offered; the person often answers by tapping a button). Answer what they picked in a warm, short way "
        "and, unless they said it's already fixed or they don't need it, send them to call:\n"
        "- \"Can I help you find a technician today?\" → Yes: great, call now. \"I have a question\": ask what it is.\n"
        "- \"Were you able to reach us?\" → Yes: glad to hear it. No: encourage them to call now.\n"
        "- \"Is it heating or cooling?\" → react to what they picked and send them to call.\n"
        "- \"Is your home without heat right now?\" → Yes: show urgency, call now. No: send them to call.\n"
        "- \"What time works best for you to call?\" → Now: call now. Later: fine, lines are open during business "
        "hours. Tomorrow: confirm you'll write tomorrow.\n"
        "- \"What happened when you called?\" → follow the NOBODY ANSWERED rule below.\n"
        "- \"Would you like me to remind you tomorrow?\" → Yes: confirm in one sentence. \"I'll call now\": great.\n"
        "- \"Do you still need a technician?\" → Yes: send them to call. \"All fixed\": congratulate them and say "
        "goodbye (no call push).\n\n") + s[j:]
    i, j = s.index("URGENCY SIGNALS"), s.index("GEOGRAPHIC COVERAGE")
    s = s[:i] + (
        "URGENCY SIGNALS — respond with more energy and urgency to call NOW:\n"
        "- NO HEAT / FURNACE NOT WORKING / HOUSE COLD / KIDS OR ELDERLY AT HOME / FROZEN PIPES RISK: empathy + "
        "strong urgency, a cold house gets worse fast; call us right away.\n"
        "- BIG JOBS (furnace or AC replacement, new heat pump, new system, ductwork): show enthusiasm, this is exactly "
        "the kind of job our technicians handle; call to talk about their case.\n\n") + s[j:]
    s = s.replace("connects homeowners and renters in the United States with local plumbers",
                  "connects homeowners and renters in the United States with local heating and cooling (HVAC) "
                  "technicians")
    return _a_hvac(s)


SYSTEM_PROMPT_HVAC = _prompt_hvac()

URGENCIA_HVAC = ["no heat", "not heating", "won't heat", "freezing", "house is cold", "so cold", "no hot air",
                 "furnace won't", "furnace not", "furnace stopped", "furnace is out", "heat is out", "heater stopped",
                 "carbon monoxide", "co alarm", "smell gas", "gas smell", "emergency", "urgent", "no ac",
                 "not cooling", "sin calefacci", "urgente", "emergencia"]
ALTO_VALOR_HVAC = ["new furnace", "replace", "replacement", "new system", "heat pump", "install", "installation",
                   "new ac", "new unit", "ductwork", "mini split", "mini-split", "boiler"]
NOTA_URGENCIA_HVAC = (
    "HEATING EMERGENCY (no heat, furnace not working, cold house) or safety concern. Respond with empathy and STRONG "
    "urgency and get them to call us right away. If they smell gas or a CO alarm is going off, tell them first to "
    "leave the house and call 911 or the gas company. Never promise arrival times or same-day service.")
NOTA_ALTO_VALOR_HVAC = (
    "BIG HVAC JOB mentioned (furnace or AC replacement, heat pump, new system, ductwork). Show enthusiasm: this is "
    "exactly the kind of job our technicians handle. Motivate them to call to talk about their case. No prices.")
NOTA_IMAGEN_HVAC = (
    "The user sent an image or photo. Do NOT mention that you cannot see it. Respond naturally as if they are "
    "showing you a heating or cooling problem, and ask in one line what is going on or send them to call.")
PRECIO_HVAC = "The cost depends on the job and your system, so the technician will give you the exact price when you call us 😊"
CONTACTO_HVAC = _a_hvac(CONTACTO)
ETIQUETAS |= {"HVAC", "Plumbing", "Urgencia / sin calefacción"}

_REC_H = [(m, _a_hvac(t)) for m, t in _REC]
_CIC_H = [
    [(_z("🔥 Is your home without heat? One quick call connects you with a local heating technician. We're looking "
         "forward to your call! 😊"), 30),
     (_z("😊 Don't spend another cold night. Call us now, we're here to help!"), 90),
     (_z("{saludo} 😊 Just a reminder: you can call us today and we'll connect you with a local heating and cooling "
         "technician. 📞"), 22 * 60)],
    [(_z("🌡️ Still having trouble with your heating? One call and we connect you with a technician near you."), 150),
     (_z("📞 We're still here to help with your heating or cooling problem. Call us when you can!"), 390),
     (_z("{saludo} 😊 Today is a good day to get your heat working again. Call us and we'll connect you with a local "
         "technician."), 22 * 60)],
    [(_z("🔥 A furnace that keeps shutting off usually gets worse. Give us a quick call and talk with a technician."),
      210),
     (_z("😊 Just a reminder: one call is all it takes to talk with a technician about your heating."), 330),
     (_z("{saludo} 📞 Checking in about your heating. Call us today, we're here to help!"), 22 * 60)],
    [(_z("📞 Get your heating looked at with just one call. We're waiting for you!"), 270),
     (_z("⏰ Our lines are open now: it's a good time to call and talk with a technician."), 450),
     (_z("{saludo} 😊 Remember you can call us today and we'll connect you with a technician near you. We're looking "
         "forward to your call!"), 22 * 60)],
]
_PREG_H = dict(_PREG)
_PREG_H.update({
    30: ("Can I help you find a technician today? 😊", ["✅ Yes, please", "I have a question"]),
    150: ("When do you need the technician? 📅", ["⚡ As soon as I can", "📅 This week", "🗓️ Later on"]),
    210: ("Is it heating or cooling? 🌡️", ["🔥 Heating", "❄️ Cooling", "Something else"]),
    270: ("Is your home without heat right now? 🥶", ["Yes, no heat", "No, not urgent"]),
    22 * 60: ("Do you still need a technician? 🔧", ["✅ Yes", "All fixed"]),
})
_CIERRE_H = {k: (_a_hvac(v) if isinstance(v, str) else (_a_hvac(v[0]), v[1])) for k, v in _CIERRE.items()}
_COMENT_H = [
    "Yes, we can help! Call us now and we'll connect you with a local heating and cooling technician.",
    "We work with HVAC technicians in many cities across the country. 📞 Give us a call and we'll gladly help you.",
    "Call us now and tell us about your heating or cooling problem, we'll gladly help.",
    "Hi! We work with technicians near your area. Call us and we'll connect you with one.",
]
MSG_HVAC = {
    "TARJETA": _dos("📞 CALL NOW\nTap the button to talk with a local heating & cooling technician."),
    "RECORDATORIOS": _dos(_REC_H),
    "CICLOS": _dos(_CIC_H),
    "PREGUNTAS": _dos(_PREG_H),
    "PREGUNTAS_FINDE": {d: _dos(v) for d, v in _PREG_FINDE.items()},
    "CIERRE": {"en": _CIERRE_H},
    "ENCONTRO": {"en": "all fixed"},
    "REINTENTO": MSG["REINTENTO"],
    "RESCATE": _dos(_a_hvac(MSG["RESCATE"]["en"])),
    "AVISO_APERTURA": _dos(_a_hvac(MSG["AVISO_APERTURA"]["en"])),
    "COMENTARIOS": _dos(_COMENT_H),
    "SALUDO_COMENTARIO": MSG["SALUDO_COMENTARIO"],
}


# ═══════════ Charla sin intención (2026-12-15) ═══════════
# Gente que se queda conversando (likes, "merry christmas", piropos, anécdotas) sin intención de llamar.
# El bot contesta UNA vez, corto y amable, y luego se calla: quedan los recordatorios para volver a la llamada.
CIERRE_RE = re.compile(
    r"^\W*(ok(ay)?|k|kk|thanks?( you)?( so much)?|thx|ty|lol+( lol)*|ha(ha)+|hehe|cool|nice|great|awesome|perfect"
    r"|sounds good|got it|you too|same to you|bye|good ?bye|good ?night|take care|god bless( you)?"
    r"|merry (christmas|xmas)( to you( too)?)?( everybody| everyone)?|happy (holidays|new year)"
    r"|have a (great|good|nice|wonderful) (day|night|weekend|one)"
    r"|(muchas |mil )?gracias( a (ti|usted))?|dale|listo|vale|okey|ja(ja)+|je(je)+|igualmente|amen|amén"
    r"|bendiciones|dios (te|le|los) bendiga|feliz navidad( para (ti|todos|usted))?|feliz (año|ano) nuevo"
    r"|felices fiestas|buenas noches|buen d[ií]a|saludos|chao|adi[oó]s|cu[ií]date|que est[eé]s? bien"
    r"|bueno|perfecto|excelente|genial|ok gracias)\W*$", re.IGNORECASE)
PIROPO_RE = re.compile(
    r"(beautiful|pretty|gorgeous|sexy|cute|hottie|you'?re hot|single|married|go out|a date|love you|marry me"
    r"|your (pic|picture|photo)|hermosa|bonita|linda|bella|guapa|preciosa|mi amor|mamacita|soltera|casada"
    r"|una cita contigo|tu foto)", re.IGNORECASE)
INTENCION_RE = re.compile(
    r"(\byes\b|yeah|yep|sure|please|\bs[ií]\b|call|phone|number|price|cost|how much|quote|estimate|appointment|schedule|available|help|need|fix|repair"
    r"|broke|not working|won'?t|issue|problem|install|replace|emergency|tech|plumber|today|tomorrow|now|\?"
    r"|llam|n[uú]mero|tel[eé]fono|precio|cu[aá]nto|costo|cita|necesit|quiero|ayud|dolor|duele|diente|muela|dentista"
    r"|seguro|medicaid|hoy|ma[nñ]ana|ahora|d[oó]nde|horario|\b(claro|por favor)\b)",
    re.IGNORECASE)
NOTA_CHARLA = (
    "The user is making small talk with no service request (jokes, holidays, compliments, personal stories). Reply "
    "in ONE short, warm sentence (in the language you must use), do not ask any question back, do not continue the topic, and simply remind them "
    "we're here when they need help. If they complimented your looks or flirted, just say thank you politely and "
    "move on — never flirt back.")


def es_charla(texto: str, intencion=None) -> str:
    """'cierre' (emoji/like/gracias/felicitaciones), 'charla' (sin intención) o '' (tiene intención)."""
    t = (texto or "").strip()
    if not t or t.startswith("[imagen"):
        return ""
    if not re.search(r"[a-zA-Záéíóúñ]", t) or CIERRE_RE.match(t):
        return "cierre"
    if PIROPO_RE.search(t):
        return "charla"
    if clasificar(t) or INTENCION_RE.search(t) or (intencion and intencion(t)):
        return ""
    return "charla"
