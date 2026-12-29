"""
Redes de seguridad sobre la respuesta de la IA del bot (2026-12-04, ajustadas 2026-12-05).

Reglas del negocio que la IA tiene en el prompt, pero que a veces rompe:
  1. Nunca dar precios, rangos ni montos (cada clínica los da por teléfono).
  2. Nunca pedir el teléfono del paciente ni prometer que lo llamaremos/contactaremos
     (no hacemos llamadas salientes; siempre llama el paciente).

Ajuste 2026-12-05: la primera versión bloqueaba respuestas correctas:
  - "No podemos llamarte" (negativa) se tomaba como promesa de llamar.
  - "desde 10 a. m." (horario) se tomaba como precio.
Ahora: precios solo con moneda explícita ($, USD, dólares…); contacto ignora las frases
negadas ("no podemos llamarte", "we can't call you") y solo bloquea pedidos de teléfono reales.
Sin dependencias: se prueba con `python manychat/test_filtros.py`.
"""
import re

# ── Precios ───────────────────────────────────────────────────────────────────
# Solo montos con moneda explícita. Horarios ("desde 10 a. m."), ZIPs ("33101"),
# "presiona 1" o "5 dígitos" no son precios.
PRECIO_RE = re.compile(
    r"\$\s?\d"                                                     # $80, $ 1,500
    r"|\b\d[\d.,]*\s?(usd|d[oó]lares|dollars|bucks)\b"             # 150 dólares, 200 USD
    r"|\b(usd|us\$)\s?\d",                                         # USD 150
    re.I)

# ── Contacto saliente ─────────────────────────────────────────────────────────
# Fragmentos negados se quitan antes de buscar: "No podemos llamarte", "nunca te llamamos",
# "we can't call you", "we don't call". La ventana corta en coma/punto para que
# "no te preocupes, te llamaremos" SÍ se bloquee.
_NEGACION_RE = re.compile(
    r"\b(no|nunca|jam[aá]s|not|never|can'?t|cannot|won'?t|don'?t|do not|will not|unable to)\b"
    r"[^.,;:!?\n]{0,45}", re.I)

CONTACTO_RE = re.compile(
    # Pedir el número del paciente
    r"(cu[aá]l es|me (das|pasas|dejas|compartes|env[ií]as|regalas)|d[aá]me|p[aá]same|env[ií]ame|"
    r"comp[aá]rteme|d[eé]jame|ind[ií]came|escr[ií]beme)\s+(tu|su)\s+"
    r"(n[uú]mero|tel[eé]fono|celular|whatsapp|contacto)"
    r"|(what'?s|what is|send( me)?|share|give me|leave( me)?|text me)\s+(us\s+)?your\s+"
    r"(phone|cell|number|contact)"
    # Prometer que lo llamaremos / contactaremos
    r"|\b(te|le|lo|la)\s+(contacte|contactemos|contactaremos|contactar[aá]n?|llamaremos|llamamos|"
    r"llame|llamar[aá]n?|devolvemos la llamada|devolveremos la llamada)\b"
    r"|\b(vamos a|voy a|va a|van a|podemos|puedo|para)\s+(contactarte|llamarte|contactarle|llamarle)\b"
    r"|\b(we|someone|our team|an agent)\s*('ll| will| can| could| are going to)?\s+(call|contact|reach)\s+you\b"
    r"|\bcall you back\b|\bcallback\b",
    re.I)


def tiene_precio(texto: str) -> bool:
    return bool(PRECIO_RE.search(texto or ""))


def tiene_contacto_saliente(texto: str) -> bool:
    sin_negadas = _NEGACION_RE.sub(" ", texto or "")
    return bool(CONTACTO_RE.search(sin_negadas))


# Respuestas de reemplazo: no suponen que la persona ya llamó (sirven también cuando
# preguntó "¿me pueden llamar?").
REEMPLAZO_CONTACTO = {
    "es": ("Nosotros no hacemos llamadas, pero puedes llamarnos tú directamente con el botón 📞 "
           "Al llamar marca tu código postal de 5 dígitos."),
    "en": ("We don't make outgoing calls, but you can call us directly with the button 📞 "
           "When you call, enter your 5-digit zip code when asked."),
}
REEMPLAZO_PRECIO = {
    "es": ("Los precios y los planes de pago dependen de cada clínica y de tu caso. Cuando nos llames te damos "
           "el precio exacto y las opciones de pago que tienen disponibles 😊"),
    "en": ("Prices and payment plans depend on each clinic and on your case. When you call us we'll give "
           "you the exact price and the payment options available 😊"),
}


# ── «Presiona 1» (2026-12-29, Edwar: no hace falta mencionarlo) ──────────────
# La IA puede copiarlo de mensajes viejos del historial. No toca la pregunta de Medicaid («responde No o presiona 2»).
_UNO_FRASE_RE = re.compile(r"[ \t]*\bsi\b[^.!?\n]*\bingl[eé]s\b[^.!?\n]*\b(presiona|presione|oprime|marca|pulsa)\s+(el\s+)?1\b[^.!?\n]*[.!?]*[ \t]*", re.I)
_UNO_Y_RE = re.compile(r"(,\s*)?\b(presiona|presione|oprime|pulsa)\s+(el\s+)?1(\s+para\s+(español|continuar))?"
                       r"(,\s*(y\s+)?(luego\s+)?|\s+y\s+(luego\s+)?)(?=\w)", re.I)
_UNO_SOLO_RE = re.compile(r"(,?\s*\by\s+|,\s*)?\b(presiona|presione|oprime|pulsa)\s+(el\s+)?1\s+para\s+(español|continuar)\b", re.I)


def quitar_presiona_1(texto: str) -> str:
    def unir(m):
        antes = m.string[:m.start()].rstrip()
        return " y " if m.group(1) else " " if antes and m.string[m.start() - 1].isspace() is False else ""
    t = _UNO_FRASE_RE.sub(" ", texto or "")
    t = _UNO_SOLO_RE.sub("", _UNO_Y_RE.sub(unir, t))
    t = re.sub(r"[ \t]+([.,!?])", r"\1", re.sub(r"[ \t]{2,}", " ", t)).strip()
    t = re.sub(r"(^|[.!?:\n]\s*)([a-záéíóúñ])", lambda m: m.group(1) + m.group(2).upper(), t) if t != (texto or "").strip() else t
    return t or (texto or "")
