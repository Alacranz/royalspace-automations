"""Pruebas de los filtros del bot. Correr: python manychat/test_filtros.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from filtros import tiene_contacto_saliente, tiene_precio, REEMPLAZO_CONTACTO, REEMPLAZO_PRECIO  # noqa: E402

PRECIO_BLOQUEAR = [
    "- Limpieza: $80-150",
    "una extracción entre $150 y $300",
    "Implante: 1,500 dólares aprox.",
    "It usually costs 200 dollars",
    "around $1,500 to $3,000",
    "USD 150 la consulta",
]
PRECIO_PERMITIR = [
    "Puedes llamar desde 10 a. m.",
    "Puedes llamar desde las 10 a. m. hasta las 6 p. m.",
    "You can call from 10 a.m. to 6 p.m.",
    "Marca tu código postal 33101",
    "Al llamar marca tu código postal de 5 dígitos.",
    "Tenemos clínicas en más de 20 estados",
    "Los precios dependen de cada clínica, cuando nos llames te damos el precio exacto",
    "Llámanos entre 9 y 5",
]
CONTACTO_BLOQUEAR = [
    "¿cuál es tu número de teléfono para que nuestro equipo te contacte directamente?",
    "Déjame tu número y te llamamos",
    "Pásame tu celular",
    "Voy a asegurarme de que nuestro equipo te contacte directamente",
    "Nuestro equipo está revisando tu caso y te contactaremos pronto",
    "No te preocupes, te llamaremos mañana",
    "What's your phone number?",
    "Send me your number and we'll call you",
    "Our team will contact you shortly",
    "We can call you back later",
    "Someone will reach you today",
]
CONTACTO_PERMITIR = [
    "No podemos llamarte, pero tú puedes llamarnos con el botón",
    "No podemos llamarte por WhatsApp ni a ese número — nosotros solo recibimos llamadas",
    "Nosotros no te llamamos; tú debes iniciar la llamada",
    "Nunca te llamamos nosotros, llámanos tú con el botón",
    "We can't call you, but you can call us with the button",
    "We don't call patients — please call us directly",
    "Unfortunately we're not able to call you, please use the button",
    "Llámanos desde tu teléfono con el botón",
    "Call us from your phone using the button",
    "Intenta llamar de nuevo y marca tu código postal",
    "¿En qué ciudad estás?",
    REEMPLAZO_CONTACTO["es"],
    REEMPLAZO_CONTACTO["en"],
    REEMPLAZO_PRECIO["es"],
    REEMPLAZO_PRECIO["en"],
]

fallos = []
from filtros import quitar_presiona_1  # noqa: E402
for antes, despues in [
    ("¡Claro! Llama ahora. Si al llamar escuchas un mensaje en inglés, presiona 1 para continuar. Ten a mano tu código postal.",
     "¡Claro! Llama ahora. Ten a mano tu código postal."),
    ("Llámanos, presiona 1 para español y marca tu código postal.", "Llámanos y marca tu código postal."),
    ("Presiona 1 para español y luego marca tu código postal.", "Marca tu código postal."),
    ("Llama ahora. Presiona 1 para continuar y marca 33125.", "Llama ahora. Marca 33125."),
    ("Llama y presiona 1 para español.", "Llama."),
    ("Llámanos ahora 😊 Si al llamar escuchas un mensaje en inglés, presiona 1 para continuar.", "Llámanos ahora 😊"),
    ("Si te preguntan por Medicaid, responde 'No' o presiona 2.", "Si te preguntan por Medicaid, responde 'No' o presiona 2."),
    ("Llama ahora y marca 10001.", "Llama ahora y marca 10001."),
]:
    if quitar_presiona_1(antes) != despues:
        fallos.append(f"presiona 1: {antes!r} -> {quitar_presiona_1(antes)!r}")
for t in PRECIO_BLOQUEAR:
    if not tiene_precio(t):
        fallos.append(f"precio NO bloqueado: {t}")
for t in PRECIO_PERMITIR:
    if tiene_precio(t):
        fallos.append(f"precio falso positivo: {t}")
for t in CONTACTO_BLOQUEAR:
    if not tiene_contacto_saliente(t):
        fallos.append(f"contacto NO bloqueado: {t}")
for t in CONTACTO_PERMITIR:
    if tiene_contacto_saliente(t):
        fallos.append(f"contacto falso positivo: {t}")

total = len(PRECIO_BLOQUEAR) + len(PRECIO_PERMITIR) + len(CONTACTO_BLOQUEAR) + len(CONTACTO_PERMITIR)
print("\n".join(fallos) or f"OK — {total} casos")
sys.exit(1 if fallos else 0)
