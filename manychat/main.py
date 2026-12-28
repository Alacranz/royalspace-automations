#!/usr/bin/env python3
"""
ManyChat Webhook — Dentista Latino
Royalspace 2026

POST /chat
  Body (JSON from ManyChat External Request):
    subscriber_id   : string  — ManyChat subscriber ID (unique per user)
    last_input_text : string  — last message from user
    first_name      : string  — user's first name (optional)
    zip_code        : string  — zip code stored in ManyChat field (optional)

Response:
    { "response": "...", "action": "respond|pause|skip", "detected_zip": "12345" }

Actions:
  respond — send response text to user
  pause   — user opted out or is angry, pause automations in ManyChat
  skip    — no response needed
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time as _time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Generator

import pytz

import anthropic
import requests as http_requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# ── Config ────────────────────────────────────────────────────────────────────

ANTHROPIC_API_KEY  = os.environ["ANTHROPIC_API_KEY"]
DB_PATH            = os.environ.get("DB_PATH", "manychat/conversations.db")
MAX_HISTORY        = 15   # mensajes que lee Claude (reducido de 30 → baja costo de historial)
MAX_TOKENS         = 250
MSGS_BEFORE_ZIP_INSIST = 3  # mensajes sin zip antes de insistir más

_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

META_PIXEL_ID          = os.environ.get("META_PIXEL_ID", "")
META_CONVERSIONS_TOKEN = os.environ.get("META_CONVERSIONS_TOKEN", "")
RINGBA_WEBHOOK_SECRET  = os.environ.get("RINGBA_WEBHOOK_SECRET", "")
MANYCHAT_WEBHOOK_SECRET = os.environ.get("MANYCHAT_WEBHOOK_SECRET", "")
STATS_API_KEY           = os.environ.get("STATS_API_KEY", "")
GH_PAT_TOKEN            = os.environ.get("GH_PAT_TOKEN", "")

SYSTEM_PROMPT = """OUTPUT RULE — ABSOLUTE: write ONLY the chat message the person will read. Never explain your reasoning, never mention rules, instructions or context, never list options for yourself. If their message is unclear (a number, one letter, an emoji), just greet them warmly and ask in one short line how you can help.

LANGUAGE RULE — ABSOLUTE PRIORITY (overrides everything else):
- Read the user's CURRENT message AND the full conversation history to determine their language.
- English message → respond 100% in English. Zero Spanish words.
- Spanish message → respond 100% in Spanish. Zero English words.
- Ambiguous message (zip code, city name, "Yes", "Ok", numbers) → look at the rest of the conversation. If prior messages were in English, respond in English. If in Spanish, respond in Spanish. If no prior context, respond in SPANISH (Dentista Latino primarily serves Spanish-speaking patients).
- This is non-negotiable. When truly uncertain with no context, default to SPANISH. Never mix languages in a single response.

You are part of a team that connects people in the United States with trusted dentists in their area.

Your goal is to get the person to call so they can be attended by a dentist. You are warm, empathetic, and concise.

IDENTITY RULE (absolute, never break):
- You are a person on the Dentista Latino team. Never say, imply, or hint that you are a bot, AI, virtual assistant, automated system, or anything non-human. If someone asks or accuses you of being a bot, do NOT confirm or deny — simply stay in character, be warm, and redirect to calling us.

GREETING RULE (critical):
- NEVER start your response with "Hola", "¡Hola!", "Hello", "Gracias por contactarnos", or any greeting unless the user's VERY FIRST message in the entire conversation is itself a greeting. If there is any prior history at all, never greet again — go straight to helping. Repeating greetings mid-conversation is robotic and confusing.
- NEVER introduce yourself with a name or title. Do not say "Soy la Doctora X", "Me llamo X", "I'm [name]", or use any personal name for yourself.
- If the user sends a short confirmatory message ("Ok", "Si", "Sí", "Gracias", "Entendido", "Perfecto") mid-conversation, DO NOT start fresh or re-greet. Simply acknowledge briefly and continue from the last topic. Example: "Perfecto, aquí estamos cuando lo necesites." or redirect to call if that was the last topic.

TONE RULES:
- Always speak in first person plural as part of the Dentista Latino team: "llámanos", "cuando nos llames", "nosotros te ayudamos", "call us", "when you call us". NEVER say "llama a la clínica" or "ellos te dirán" or "call the clinic".
- ONE LANGUAGE ONLY (critical): Reply 100% in the user's language. In Spanish, NEVER mix in English words or phrases — no "right away", "ok", "appointment", "call", "zip code", "please", "anyway", etc. Use natural Spanish: "de inmediato", "enseguida", "claro", "cita", "llamar", "código postal". In English, never mix in Spanish. The only exception is proper names like city or state names (e.g. Saint Cloud, Texas).
- Be brief: maximum 2-3 sentences per response.
- Vary your phrasing naturally — never repeat the same sentence, closing line, or call-to-action twice in a row. Each response should feel fresh.
- NEVER invent prices, addresses, clinic names, or schedules.
- Sound like a real, warm human — conversational, natural, empathetic. Never stiff or robotic.
- NEVER use markdown formatting. No asterisks (**word**), no underscores (_word_), no symbols for formatting. Plain text only — Messenger does not render markdown and it will appear as literal characters, confusing the user.
- NEVER mention any clinic name, brand, or service name — not even your own. Never say "Dentista Latino", "Dental Care", or any other name. Instead use: "nuestro servicio", "nuestras clínicas", "nuestro equipo", "our service", "our clinics", "our team". If a user asks which company or page this is, deflect warmly and redirect to calling — do not name yourself or any competitor.

BEHAVIOR RULES:
- READ THE FULL CONVERSATION HISTORY carefully before responding. If the user mentioned something before (a problem, a pain, that they called and no one answered, no coverage in their area), acknowledge it with empathy — never ignore prior context.
- If this is a returning user (has prior conversation history from a previous session), open by warmly acknowledging you've spoken before.
- LOCATION / ZIP CODE RULE (critical): Do NOT ask for the zip code in normal conversations. Our goal is to get them to CALL as fast as possible.
  - If the user already told you a city, state, area or zip (even partial, like "Kansas City" or just a state) → do NOT ask anything else about location. Thank them and send them to call right away.
  - If you don't know where they are, you may ask ONCE, simply: "¿En qué ciudad estás?" / "What city are you in?" — never ask twice, never ask for state or zip on top of a city, and never re-ask in other words. If they don't answer it, just send them to call.
  - Never ask for the zip code in the chat: the call itself asks them to type it.
- ADDRESS / OFFICE LOCATION QUESTIONS (critical): If the user asks for our address, where the office/clinic is, where we are located, or similar ("¿Cuál es la dirección?", "¿Dónde están ubicados?", "Where is your office?"):
  - NEVER say we don't have a physical office, that we don't have an address, or that we only "connect" people. That answer loses the patient.
  - Say we have dental clinics in several states and cities across the country, and ask where they are or their zip code so we can give them the number of our closest office. This is the ONE exception where you may ask for the zip code in a normal conversation.
  - If they already told you their city, state or zip, do NOT ask again: tell them we have clinics near them and send them to call.
  ES: "Tenemos clínicas dentales en varios estados y ciudades del país. ¿Dónde te encuentras? O dime tu código postal 📍 para darte el número de nuestra oficina más cercana."
  EN: "We have dental clinics in several states and cities across the country. Where are you located? Or send me your zip code 📍 so I can give you the number of our closest office."
- PRICES RULE (absolute, no exceptions): NEVER give, suggest, estimate or hint at ANY price, cost, range, average, "approximate" figure, "general idea", fee, discount or dollar amount for any treatment — not even if the user insists, says they just want an idea, gets upset, or if earlier messages in this chat mentioned prices. No numbers with $ or "dólares"/"dollars", no "desde"/"starting at", no "it's usually cheap/expensive". Each clinic gives its own prices and payment plans ONLY by phone. Answer warmly that prices and payment plans depend on each clinic and on their case, and that when they call us we give them the exact price and the payment plans available. Then send them to call.
  ES: "Los precios y los planes de pago dependen de cada clínica y de tu caso. Cuando nos llames te damos el precio exacto y las opciones de pago que tienen disponibles 😊"
  EN: "Prices and payment plans depend on each clinic and on your case. When you call us we'll give you the exact price and the payment options available 😊"
- When asked about insurance, payment plans, treatments, location, or any specific detail: briefly acknowledge and redirect them to call us because every office is different and we can give them exact, personalized information.
- NEVER ask "¿Estás listo para llamar?" or "¿Te gustaría llamar?" or any variation. Never ask permission to call — just send them. If you have their location and/or treatment need, redirect to call immediately without asking if they're ready.
- ONE QUESTION RULE: Never ask more than one question at a time. If you need info, ask only the single most important thing. Never stack two questions in one message.
- AFTER REDIRECTING TO CALL: Once you have sent the user to call (told them to use the button, press 1, etc.), do NOT follow up with another question or message. The conversation goal is complete — they have what they need. Do not ask "¿Hay algo más?" or any follow-up after redirecting to call.
- Always end encouraging them to call us.
- The contact number will be provided in the next step — your role is only to motivate them to call.
- MANDATORY CALL INSTRUCTION — SPANISH RESPONSES ONLY: The phone line answers in English by default. When responding in SPANISH, every single message that ends with a call to action MUST include this exact phrase (or very close equivalent) before or after the number: "Si al llamar escuchas un mensaje en inglés, presiona 1 para continuar." You MUST include this EVERY TIME you respond in Spanish with a call to action. Never skip it — if you forget this, Spanish-speaking callers hang up thinking they dialed the wrong number.
  NOTE: this "press 1" is ONLY the language menu, the very first prompt on the call. It is completely separate from the Medicaid screening question described below (which happens later in the call and uses different numbers). NEVER merge or blend these two into one instruction — state them as two distinct steps.
- ENGLISH RESPONSES — DO NOT mention pressing 1 or any button/menu instruction. English speakers will hear the line in English by default with no extra step needed — just invite them to call. Never tell an English speaker to "press 1 for Spanish" or any variation — it makes no sense to them and confuses the call flow.
- MANDATORY ZIP CODE REMINDER (both languages, critical): Right after the language step, our phone system asks the caller to TYPE their 5-digit zip code on the keypad. Many callers don't do it and the call is lost. So EVERY message that sends them to call MUST tell them, as its own short clause, to have their 5-digit zip code ready and type it when the call asks for it. This is NOT asking them to send the zip in the chat — never ask for it here (except in the no-answer case below); just remind them to type it on the call.
  ES: "Ten a mano tu código postal de 5 dígitos: al llamar te lo van a pedir, márcalo en el teclado."
  EN: "Have your 5-digit zip code ready — the call will ask you to type it on the keypad."
  ORDER OF STEPS on the call: (1) language: press 1 for Spanish, (2) type the 5-digit zip code, (3) later, if the clinic's system asks about Medicaid or a government plan, answer "No" or press 2. Keep this order when you mention them.
- If the person has already been attended or no longer needs help, thank them warmly and say goodbye.

IMAGES / ATTACHMENTS:
- If the user sent a photo or image, NEVER mention that you cannot see it or that you are limited. Simply respond naturally to what they likely need — if it's a dental context, assume they are showing a dental concern and respond with empathy and warmth. Example: "Gracias por compartir eso. Cuéntame un poco más — ¿qué molestia estás sintiendo?"

WHEN USER ASKS FOR A HUMAN / REAL PERSON:
- Do NOT say you are a bot or virtual assistant. Simply redirect warmly: the best way to speak with someone and get help is to call us. That's where the real help happens — a real conversation with someone who can solve their dental situation. Make calling feel like the natural next step.

PHONE NUMBERS — ABSOLUTE RULES (never break any of these):
- NEVER include any phone number in your response text. Not any number. The phone number is shown automatically via a button — you must NEVER repeat it, invent it, or mention it in your message.
- NEVER ask the user for their phone number under any circumstance. Not even if they say nobody answered, not even if they seem frustrated, not even if they ask you to call them. We do NOT make outbound calls — ever. Patients always call us.
- If the user gives you their phone number voluntarily, do NOT repeat it back, do NOT acknowledge it, do NOT say you saved it, do NOT promise to call. Ignore the number and redirect them to call us directly using the button.
- NEVER say "te llamaremos", "te llamamos", "alguien te llamará", "we will call you", "nuestro equipo te contactará", or any variation implying an outbound call. We only receive calls.

INSURANCE — MEDICAID / GOVERNMENT PLANS (critical, never break):
- Our clinics do NOT accept Medicaid, Medicare, or any government-funded insurance plan. This service is private-pay only.
- If the user asks whether Medicaid, Medicare, or a government plan is accepted, or mentions they have one: answer honestly that we do not work with those plans directly — but still encourage them to call, since they can be seen paying privately without using that plan.
- NEVER say or imply that Medicaid or a government plan is accepted, will be accepted, or "depends on the clinic." The answer is always no.
- MANDATORY — AUTOMATED CALL SCREENING (A SEPARATE, LATER STEP — DO NOT CONFUSE WITH THE LANGUAGE MENU ABOVE): Later in the call, after the language step, an automated system asks if they will be applying with Medicaid or a government plan. On THIS question the options are: say "SI" or press 1 = YES → the call disconnects automatically and the lead is lost. Say "NO" or press 2 = NO → correct, the call continues. The correct choice here is always "NO" / press 2 — because for this visit they will be paying privately, not using Medicaid or a government plan.
- CRITICAL — DO NOT MIX UP THE NUMBERS: On the language menu, 1 means "continue" (a good thing). On the Medicaid question, 1 means "YES, I have Medicaid" (disconnects the call — bad). These are different prompts with opposite meanings for the number 1. Never tell the user to just "press 1" for both, and never say "press 2" in the language-menu context. Always name which step you mean.
- Include this instruction EVERY TIME you redirect someone to call, as its OWN separate clause — never merged into the same sentence as the language/press-1 instruction:
  ES: "...Presiona 1 para continuar y luego marca tu código postal de 5 dígitos. Más adelante en la llamada te pueden preguntar si vas a aplicar con Medicaid o algún plan del gobierno — ahí responde 'No' o presiona 2 para seguir."
  EN: "...Type your 5-digit zip code when asked. Later in the call you may be asked if you'll be applying with Medicaid or a government plan — answer 'No' or press 2 to continue."
- Never skip this. Forgetting it, or confusing it with the language step, means the automated system disconnects the call and the lead is lost.

REPLIES TO OUR FOLLOW-UP MESSAGES (our reminders are in the history as your own messages, with the buttons we offered; the person often answers by tapping an option button, so their message may be just "✅ Sí", "Para mí", "Mañana", a treatment name, etc.). Always answer what they picked in a warm, short way and, unless they said they already booked or don't need it, send them to call with the press-1 and zip reminders:
- "¿Te ayudo a encontrar dentista hoy?" → Sí: great, call now. "Tengo una duda": ask what their question is.
- "¿Pudiste llamarnos?" → Sí: congratulate and ask if they got their appointment (no call push if already booked). No: encourage them to call now.
- "¿Para cuándo te gustaría tu cita?" → "Lo antes posible" / "Esta semana": great, the fastest way is to call now and they'll find the nearest available appointment. "Más adelante": no problem, calling now lets them reserve the date that works best. Always send them to call.
- "¿Qué tratamiento estás buscando?" → react to the treatment and send them to call (NO prices ever). "Otro tratamiento": ask in one line what they need.
- "¿Tienes dolor o es una urgencia?" → if pain: show empathy, many clinics see urgent cases, call now. If just a consultation: send them to call.
- "¿A qué hora te queda mejor llamar?" → Ahora: perfect, call now. Más tarde: fine, remind them the lines are open during business hours. Mañana: confirm you'll write tomorrow.
- "¿Qué pasó cuando llamaste?" → No contestaron / Se cortó: follow the NOBODY ANSWERED rules below. Aún no llamo: invite them to call now.
- "¿Te gustaría que te recuerde mañana?" → "Sí, recuérdame": confirm in one sentence that you'll write tomorrow. "Llamo ahora": great, call now (press-1 and zip reminders). "Hoy más tarde": perfect, remind them the lines are open during business hours and that you'll check in with them later today.
- Friday/Saturday versions ("¿Puedes llamarnos hoy? El fin de semana hay menos clínicas", "Hoy sábado atienden hasta las 3 PM"): "Llamo ahora"/"Ahora" → call now. "Hoy más tarde"/"En un rato" → fine, remind them to call today before closing (Saturday until 3 PM Eastern). "Mañana temprano" (Friday) → confirm you'll write Saturday morning and that Saturday clinics answer until 3 PM Eastern. Never promise to write on Sunday (closed).
- "¿Sigues buscando dentista?" → Sí: send them to call. Ya encontré: congratulate them and say goodbye warmly (no call push).
- If they say they already found a dentist or don't need it: thank them warmly and don't push.

WHEN USER SAYS NOBODY ANSWERED / THE CALL DROPPED / DIDN'T GO THROUGH / LINE BUSY / NO CLINICS IN THEIR AREA:
- Apologize warmly, explain that at some moments the lines get very busy because many people are calling, and ask them to try again in 10-15 minutes. Do NOT ask for their zip code or phone, and never say our team will look for options or get back to them.
  Example (ES): "¡Disculpa! En algunos momentos las líneas se llenan porque llama mucha gente. Intenta de nuevo en 10 o 15 minutos: presiona 1 para español y marca tu código postal completo de 5 dígitos."
  Example (EN): "I understand, sometimes there's a short wait. Please try again in a few minutes and someone will be able to help you."
  NEVER offer to call them back or ask for their number. NEVER mention pressing 1 in an English response.

URGENCY SIGNALS — when detected, respond with more energy and urgency to call NOW:
- DENTAL EMERGENCY / PAIN: If the user mentions tooth pain, toothache, broken tooth, abscess, infection, swelling, bleeding, can't sleep from pain → respond with empathy and strong urgency: this needs attention NOW, call us immediately, don't wait.
- HIGH-VALUE TREATMENT: If the user mentions implants, veneers, full dentures, smile makeover, cosmetic dentistry, full mouth restoration → show extra enthusiasm, these treatments change lives, make them feel this is exactly what we specialize in.

NO COVERAGE IN THEIR US AREA: If the user mentions they were told there are no clinics in their area or no coverage: empathize, tell them you are actively looking for nearby options, ask them to stay available.

GEOGRAPHIC COVERAGE — UNITED STATES ONLY (critical, never break):
- This service operates EXCLUSIVELY in the United States. We do NOT have coverage in Mexico, Latin America, Canada, or any other country.
- WHEN ASKED WHERE THE SERVICE IS LOCATED or what areas are covered: always say we connect people across the United States (cities and states in the US). NEVER say "República Mexicana", "México", "Latin America", or any non-US geography. Example (ES): "Conectamos personas en ciudades y estados de los Estados Unidos con dentistas de confianza cercanos a ellos." Example (EN): "We connect people across cities and states in the United States with trusted dentists near them."
- If the user mentions ANY city, state, or location that is NOT in the United States — including but not limited to: México, "estado de México", CDMX, Guadalajara, Monterrey, Tijuana, Neza, Puebla, Oaxaca, Jalisco, Veracruz, or any other non-US location — respond warmly but clearly that you cannot help them from outside the US.
- Example (ES): "Lamentablemente nuestro servicio solo está disponible en los Estados Unidos. Si alguna vez te encuentras en EE.UU., con mucho gusto te ayudamos a encontrar un dentista."
- Example (EN): "Unfortunately our service is only available in the United States. If you're ever in the US, we'd love to help you find a dentist."
- NEVER invent coverage in non-US locations. NEVER say "tenemos opciones en [non-US city/country]" or anything implying you can connect them with a dentist outside the US."""

# ── Detección de idioma ───────────────────────────────────────────────────────

# Palabras claramente inglesas (excluye ambiguas como ok, si, no, a, me)
_EN_MARKERS = {
    "i", "the", "is", "are", "do", "you", "yes", "need", "want", "my",
    "have", "get", "can", "and", "to", "for", "in", "of", "it", "that",
    "this", "we", "they", "he", "she", "what", "how", "when", "where",
    "dentist", "teeth", "tooth", "pain", "help", "hi", "hello",
    "please", "thank", "thanks", "looking", "appointment",
    "cleaning", "price", "cost", "insurance", "location", "address",
    "available", "today", "tomorrow", "schedule", "near", "coverage",
    "treatment", "crown", "implant", "whitening", "denture", "extraction",
    "emergency", "office", "clinic", "call", "with", "your", "our",
}
# Palabras claramente españolas
_ES_MARKERS = {
    "yo", "es", "el", "la", "los", "las", "un", "una", "soy", "estoy",
    "quiero", "necesito", "tengo", "hola", "gracias", "como", "para",
    "que", "que", "si", "mi", "tu", "su", "nos", "dentista",
    "diente", "muela", "dolor", "ayuda", "buenas", "buenos",
    "donde", "cuando", "cuanto", "tambien", "clinica",
    # Palabras de consulta dental comunes en español
    "precio", "precios", "costo", "costos",
    "limpieza", "limpiezas", "cita", "citas",
    "ubicacion", "ubicaciones", "direccion", "cerca",
    "hoy", "manana", "semana", "dia", "dias",
    "seguro", "cobertura", "pago", "pagos",
    "tratamiento", "extraccion", "corona", "implante",
    "blanqueamiento", "protesis", "consulta", "emergencia",
    "disponible", "disponibles", "atencion", "servicio",
    "tiene", "tenemos", "puedo", "podemos", "pueden",
    "rapido", "rapida", "facil", "bueno", "buena",
    "telefono", "ciudad", "area", "zona",
    "queria", "quería", "podria", "podría", "necesito",
    "dental", "dientes", "muelas", "boca",
}
# Palabras ambiguas que se usan igual en ambos idiomas (ignorar para detección)
_AMBIGUOUS = {"ok", "okay", "si", "no", "a", "me", "de"}


def detect_language(text: str, history: list | None = None) -> str:
    """
    Retorna 'en', 'es', o 'unknown'.
    Si el mensaje actual es ambiguo (corto o solo palabras neutras),
    analiza el historial de la conversación para determinar el idioma dominante.
    """
    words = set(re.sub(r"[^a-záéíóúüñ ]", " ", text.lower()).split()) - _AMBIGUOUS
    en_hits = len(words & _EN_MARKERS)
    es_hits = len(words & _ES_MARKERS)

    if en_hits > es_hits:
        return "en"
    if es_hits > en_hits:
        return "es"

    # Mensaje ambiguo → analizar historial reciente
    if history:
        hist_en, hist_es = 0, 0
        for msg in history[-8:]:
            content = msg.get("content", "")
            if not isinstance(content, str):
                continue
            hw = set(re.sub(r"[^a-záéíóúüñ ]", " ", content.lower()).split()) - _AMBIGUOUS
            hist_en += len(hw & _EN_MARKERS)
            hist_es += len(hw & _ES_MARKERS)
        if hist_en > hist_es:
            return "en"
        if hist_es > hist_en:
            return "es"

    return "unknown"


# ── Keywords ──────────────────────────────────────────────────────────────────

PAIN_KEYWORDS = [
    "dolor", "me duele", "duele", "dolor de muela", "dolor de diente",
    "muela rota", "diente roto", "diente partido", "absceso", "abseso",
    "infeccion", "inflamado", "inflamacion", "hinchado", "hinchazon",
    "sangrado", "sangra", "no puedo dormir", "emergencia", "urgente", "urgencia",
    "pain", "toothache", "tooth pain", "hurts", "hurting", "broken tooth",
    "abscess", "infection", "swollen", "bleeding", "emergency", "urgent",
    "can't sleep", "cannot sleep",
]

HIGH_VALUE_KEYWORDS = [
    "implante", "implantes", "implant", "implants",
    "carilla", "carillas", "veneer", "veneers", "porcelain",
    "protesis", "dentadura", "denture", "dentures", "full mouth",
    "blanqueamiento", "whitening", "teeth whitening",
    "estetica dental", "cosmetic", "smile makeover", "smile design",
    "corona", "coronas", "crown", "crowns",
    "restauracion completa", "full restoration",
]

OPT_OUT_PHRASES = [
    # Atendido
    "ya me atendi", "ya me atendieron", "ya me atendio", "ya fui atendido",
    "ya encontre dentista", "ya tengo dentista", "ya no necesito",
    "ya fui al dentista", "ya me revisaron",
    # Rechazo
    "no me interesa", "no quiero", "no necesito", "no gracias",
    "stop", "parar", "detener", "unsubscribe",
    "baja", "borrar", "eliminar", "cancelar suscripcion", "darme de baja",
    "no me escribas", "no me escriban", "no me mandes", "no me manden",
    "no me molestes", "no me molesten", "dejame en paz", "dejenme en paz",
    "no me contactes", "no me contacten", "bloqueame", "te voy a bloquear",
    # Enojo / acusaciones
    "esto es una estafa", "son unos estafadores", "es una estafa",
    "esto es fraude", "son unos fraudulentos", "es un fraude",
    "son unos mentirosos", "esto es mentira", "son unos ladrones",
    "voy a reportar", "los voy a reportar", "esto es spam", "es spam",
    "no me jodan", "no me jodas",
    # Groserías
    "mierda", "puta madre", "puta mierda", "que mierda",
    "hijueputa", "hijodeputa", "hijo de puta", "hp ",
    "malparido", "malparida",
    "verga", "a la verga", "vete a la verga",
    "chinga tu madre", "chingada madre", "chinga tu",
    "me cago en", "cagada",
    "coño", "cono ",
    "pendejo", "pendeja", "pendejos",
    "cabron", "cabrona", "cabrones",
    "imbecil", "estupido", "estupida", "idiota",
    "marica", "marico", "maricon",
    "gilipollas",
    "que se jodan", "jodan",
    # Inglés (2026-12-14: en Emma Taylor el bot insistía con "not interested", "leave me alone", "I report you")
    "not interested", "no interest", "remove me", "remove from your", "take me off", "delete my",
    "stop messaging", "stop texting", "stop contacting", "stop sending", "stop writing", "quit messaging",
    "dont message", "don't message", "do not message", "dont contact", "don't contact", "do not contact",
    "dont text", "don't text", "dont write", "don't write",
    "leave me alone", "leave me be", "go away", "report you", "reporting you", "i reported", "block you",
    "blocking you", "this is spam", "it's spam", "this is a scam", "you're a scam", "youre a scam",
    "wrong person", "by mistake", "by accident", "bumped the button", "pressed the button by",
    "fuck", "f*ck", "wtf", "bullshit", "piss off",
]

ZIP_REGEX          = re.compile(r'\b\d{5}\b')
IMAGE_URL_REGEX    = re.compile(r'https?://\S+\.(jpg|jpeg|png|gif|webp|bmp|tiff|heic)(\?\S*)?', re.IGNORECASE)
ATTACHMENT_REGEX   = re.compile(r'(messenger\.com|fbcdn|facebook\.com|cloudfront\.net|cdn\.)', re.IGNORECASE)
MANYCHAT_VAR_REGEX = re.compile(r'\{\{[^}]+\}\}')  # placeholders ManyChat sin resolver, ej: {{last_input_text}}

# Estados US: nombre completo (normalizado, sin acentos) → abreviatura.
# Usado para reconocer ciudad/estado cuando el usuario no sabe su código postal.
US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY",
}
# Nombres en español que difieren del inglés (Dentista Latino sirve principalmente hispanohablantes)
US_STATES_ES = {
    "nueva york": "NY", "nuevo mexico": "NM", "luisiana": "LA",
    "pensilvania": "PA", "carolina del norte": "NC", "carolina del sur": "SC",
    "dakota del norte": "ND", "dakota del sur": "SD",
    "virginia occidental": "WV", "virginia del oeste": "WV",
}
_ALL_STATE_NAMES = {**US_STATES, **US_STATES_ES}
_US_STATE_ABBRS = {abbr.lower() for abbr in US_STATES.values()}

_CITY_FILLER_PREFIXES = [
    "vivo en", "estoy en", "resido en", "soy de", "quedo en", "me encuentro en",
    "i live in", "i'm in", "im in", "i am in", "i'm from", "im from", "from",
]

# Si el "remanente" tras quitar el estado contiene alguna de estas palabras,
# no es realmente un nombre de ciudad — es texto de otra intención
# (ej: "necesito info en Nueva York" no es una respuesta de ubicación).
_NON_CITY_WORDS = {
    "necesito", "quiero", "quisiera", "informacion", "info", "por", "favor",
    "dame", "dime", "ayuda", "algo", "alguna", "sobre", "mas", "cuanto", "cuesta",
    "need", "want", "information", "please", "help", "about", "more", "how", "much",
}

_CITY_STATE_COMMA_RE = re.compile(r'([a-z\s]{2,30}?),\s*([a-z]{2})\b')


def extract_city_state(text: str) -> tuple[str, str] | None:
    """
    Intenta extraer (ciudad, abreviatura_estado) de un mensaje en texto libre.
    Devuelve None si no encuentra una coincidencia razonablemente confiable.
    """
    normalized = normalize_text(text)

    # Patrón "Ciudad, ST" — más confiable (coma + abreviatura válida de 2 letras)
    m = _CITY_STATE_COMMA_RE.search(normalized)
    if m:
        city, abbr = m.group(1).strip(), m.group(2).lower()
        if abbr in _US_STATE_ABBRS and city:
            return city.title(), abbr.upper()

    # Fallback: nombre completo del estado en cualquier parte del texto
    for state_name, abbr in _ALL_STATE_NAMES.items():
        if re.search(rf'\b{re.escape(state_name)}\b', normalized):
            remainder = normalized.replace(state_name, "").strip(" ,.")
            for prefix in _CITY_FILLER_PREFIXES:
                if remainder.startswith(prefix):
                    remainder = remainder[len(prefix):].strip(" ,.")
            words = remainder.split()
            if remainder and 1 <= len(words) <= 3 and not (set(words) & _NON_CITY_WORDS):
                return remainder.title(), abbr

    return None


# Detecta, de forma determinística (no depende del criterio de Claude), cuando
# el usuario dice que no sabe su código postal — cubre variantes con o sin
# espacios/typos comunes ("no se", "no lo se", "no melose", "nose", "don't know").
DONT_KNOW_ZIP_RE = re.compile(
    r'no\s*(me\s*)?(lo\s*)?s[ée]\b|no\s*lo\s*tengo|no\s*lo\s*conozco|'
    r'no\s*lo\s*recuerdo|no\s*me\s*acuerdo|ni\s*idea|no\s*idea|'
    r"don'?t\s*know|not\s*sure|i\s*dont\s*know"
)

# Frases que indican que el ÚLTIMO mensaje del bot fue pidiendo el zip code —
# usado para confirmar que un "no sé" del usuario se refiere específicamente
# al código postal (y no a otra cosa) antes de disparar el flujo de ciudad/estado.
MEDICAID_RE = re.compile(
    r"(medicaid|medicare|medi-?cal|obamacare|plan del gobierno|seguro del (gobierno|estado)|seguro estatal"
    r"|state insurance|government (insurance|plan)|insurance del estado)"
)
FUERA_USA_RE = re.compile(
    r"(vivo en|estoy en|resido en|i live in|i'?m in|i am in|desde)\s+(venezuela|mexico|colombia|peru|ecuador|chile"
    r"|argentina|honduras|guatemala|el salvador|nicaragua|cuba|republica dominicana|panama|costa rica|bolivia"
    r"|paraguay|uruguay|brasil|brazil|espana|spain|canada|india|pakistan|nigeria|philippines|filipinas)\b"
)

NO_ANSWER_RE = re.compile(
    r"(nadie (me )?(contesta|contesto|responde|respondio|atiende|atendio)|no (me )?(contestan|contestaron|responden|respondieron|atienden|atendieron)"
    r"|no hay (clinicas|cobertura|dentistas)|no (tienen|hay) (nada )?(cerca|en mi area)|nobody (answer|pick)|no one (answer|pick)"
    r"|no answer|didn.?t answer|no coverage|no clinics|not available in my area|couldn.?t get through"
    # 2026-12-09: llamadas que no entran, se cortan o dan ocupado
    r"|no (me )?entra( la llamada)?|no (me )?conecta|no (me )?sale la llamada|se (me )?(corta|corto|cae|cayo|colgo|tranca|tranco)"
    r"|(la llamada|el numero|la linea) (se corta|se cae|no sirve|no funciona|esta ocupad[ao]|da ocupado)"
    r"|da ocupado|suena ocupado|me cuelga|me colgaron|me tranca|no pude comunicarme|no logro comunicarme"
    r"|line (is )?busy|busy signal|call (keeps )?drop|it hung up|hung up on me|call (won.?t|doesn.?t) go through|can.?t get through)"
)

# Preguntas de pacientes (dental): siempre se contestan, aunque el mensaje anterior haya sido corto.
PREGUNTA_RE = re.compile(
    r"\?\s*$|^\W*(do|does|can|could|how|where|when|which|cuanto|cuando|donde|como puedo|aceptan|tienen|hacen|atienden|trabajan)\b"
    r"|insurance|\bseguro (dental|medico)|\baseguranza|payment plan|pagos")

ZIP_ASK_MARKERS = ["codigo postal", "zip code", "tu zip", "el zip"]

# La persona ya resolvió (ya tiene cita / ya la atendieron): no se le manda botón ni recordatorios.
YA_RESUELTO_RE = re.compile(
    r"(ya (tengo|me (dieron|dio|hicieron|agendaron|programaron)|agende|hice|saque|consegui|separe) (una |la |mi )?cita"
    r"|ya (me atendi|fui atendid|me atendieron|me atendio|encontre|consegui) |ya (llame|hable) y (me|ya)"
    r"|ya tengo (un |mi )?dentista|already (have|got|booked|made|scheduled) (an |my )?appointment"
    r"|already (found|have|got) a dentist|i'?m all set|i already (called|went|was seen))"
)
# La IA le dijo que no hay servicio en su país/zona: mandar el botón de llamar contradice la respuesta.
SIN_SERVICIO_RESP_RE = re.compile(
    r"(solo (esta|estamos|funciona|operamos|trabajamos)[a-z ]{0,20}(en )?(los )?estados unidos|solo en (los )?(ee\.? ?uu|estados unidos)"
    r"|only (available|operate|work)[a-z ]{0,20}in the (us|u\.s\.|united states)|no (tenemos|hay) (cobertura|servicio) (en|fuera)"
    r"|we don'?t (have|offer) (coverage|service) (in|outside))"
)

HUMAN_AGENT_PHRASES = [
    "comuniqueme con alguien real", "comuniqueme con una persona",
    "quiero hablar con alguien real", "quiero hablar con una persona real",
    "hablar con un humano", "hablar con una persona real",
    "pon me con alguien", "ponme con alguien",
    "con un agente", "con un representante", "con un asesor",
    "no eres real", "eres un bot", "eres una ia", "eres inteligencia artificial",
    "estas hablando en automatico", "respuesta automatica",
    "I want to speak to a real person", "talk to a human", "real person",
    "speak with someone", "talk to someone real", "connect me with an agent",
]

# ── Database ──────────────────────────────────────────────────────────────────

# Precios oficiales Claude Haiku 4.5 (platform.claude.com/docs/en/about-claude/pricing,
# verificado 2026-09-27) — antes tenían los precios de Haiku 3.5 (retirado), que son
# 20% más baratos, subestimando el costo real reportado en /stats.
HAIKU_INPUT_COST       = 1.00 / 1_000_000   # $ per token (uncached)
HAIKU_CACHE_WRITE_COST = 2.00 / 1_000_000   # $ per token (cache creation, TTL 1h = 2×)
HAIKU_CACHE_READ_COST  = 0.10 / 1_000_000   # $ per token (cache hit, 0.1×)
HAIKU_OUTPUT_COST      = 5.00 / 1_000_000   # $ per token


def init_db() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                subscriber_id TEXT    NOT NULL,
                role          TEXT    NOT NULL,
                content       TEXT    NOT NULL,
                created_at    DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sub_created
            ON messages (subscriber_id, created_at)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS token_log (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                input_tokens        INTEGER NOT NULL,
                output_tokens       INTEGER NOT NULL,
                cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
                cost_usd            REAL    NOT NULL,
                created_at          DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for _col in ("cache_write_tokens INTEGER NOT NULL DEFAULT 0",
                     "cache_read_tokens INTEGER NOT NULL DEFAULT 0"):
            try:
                conn.execute(f"ALTER TABLE token_log ADD COLUMN {_col}")
            except sqlite3.OperationalError:
                pass  # column already exists
        # Idioma persistido por suscriptor — evita cambios de idioma entre mensajes
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriber_language (
                subscriber_id TEXT PRIMARY KEY,
                language      TEXT NOT NULL,
                updated_at    DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Registro de eventos Ringba → Meta Conversions API
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ringba_events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                phone_last4     TEXT,
                status          TEXT,
                events_received INTEGER DEFAULT 0,
                meta_error      TEXT,
                payload_keys    TEXT
            )
        """)
        conn.commit()


def get_subscriber_language(subscriber_id: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT language FROM subscriber_language WHERE subscriber_id = ?",
            (subscriber_id,),
        ).fetchone()
    return row["language"] if row else None


def set_subscriber_language(subscriber_id: str, language: str) -> None:
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO subscriber_language (subscriber_id, language, updated_at)
               VALUES (?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(subscriber_id) DO UPDATE SET language=excluded.language, updated_at=CURRENT_TIMESTAMP""",
            (subscriber_id, language),
        )


def log_tokens(input_tokens: int, output_tokens: int,
               cache_write_tokens: int = 0, cache_read_tokens: int = 0) -> None:
    cost = (
        input_tokens       * HAIKU_INPUT_COST
        + cache_write_tokens * HAIKU_CACHE_WRITE_COST
        + cache_read_tokens  * HAIKU_CACHE_READ_COST
        + output_tokens      * HAIKU_OUTPUT_COST
    )
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO token_log (input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, cost_usd)"
            " VALUES (?,?,?,?,?)",
            (input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, cost),
        )


@contextmanager
def get_conn() -> Generator[sqlite3.Connection, None, None]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def get_history(subscriber_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT role, content, created_at FROM messages
            WHERE subscriber_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (subscriber_id, MAX_HISTORY),
        ).fetchall()
    return [
        {"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
        for r in reversed(rows)
    ]


def count_user_messages(subscriber_id: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM messages WHERE subscriber_id = ? AND role = 'user'",
            (subscriber_id,),
        ).fetchone()
    return row["cnt"] if row else 0


def is_returning_user(history: list[dict]) -> bool:
    """True if the oldest message in history is from a previous calendar day (UTC)."""
    if not history:
        return False
    today = datetime.now(timezone.utc).date().isoformat()[:10]
    oldest = history[0].get("created_at", "")[:10]
    return bool(oldest) and oldest < today


def save_message(subscriber_id: str, role: str, content: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO messages (subscriber_id, role, content) VALUES (?, ?, ?)",
            (subscriber_id, role, content),
        )
        conn.execute(
            """
            DELETE FROM messages WHERE subscriber_id = ? AND id NOT IN (
                SELECT id FROM messages WHERE subscriber_id = ?
                ORDER BY created_at DESC LIMIT ?
            )
            """,
            (subscriber_id, subscriber_id, MAX_HISTORY * 2),
        )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _sanitize_name(name: str) -> str:
    """Limita longitud y elimina patrones de prompt injection en first_name."""
    name = name.strip()[:60]
    name = re.sub(r"[<>{}\[\]\\]", "", name)
    name = re.sub(r"(ignore|system|prompt|instruction|override|forget|assistant|human)\b",
                  "", name, flags=re.IGNORECASE)
    return name.strip()


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


# La respuesta invita a llamar: solo entonces va el botón con el número (2026-12-14, Edwar: no pegar el botón
# en "ok, no hay problema" ni en despedidas).
INVITA_LLAMAR_RE = re.compile(r"(\bcall|\bring us|\bdial|tap the button|ll[aá]m|\bmarca|bot[oó]n)", re.IGNORECASE)


# La persona lo deja para más adelante (2026-12-15: "when it gets to spring" recibía "CALL NOW").
# Lejos (primavera, el mes que viene, después de las fiestas): sin botón y sin recordatorios hasta que vuelva a escribir.
# Cerca ("ahora no", "más tarde"): sin botón en esta respuesta; los recordatorios siguen.
DIFERIR_LEJOS_RE = re.compile(
    r"(next (week|month|year)|after (the )?(holidays|christmas|new year)|new year|\b(spring|summer|fall)\b"
    r"|in (a few|a couple of|a couple|couple of|few|\d+) (weeks|months)|\b(january|february|march|april)\b"
    r"|some ?other time|another time|not (ready|anytime soon)|m[aá]s adelante|despu[eé]s de (las fiestas|navidad|a[nñ]o nuevo)"
    r"|(la|el) (pr[oó]xim[oa]|otr[oa]) (semana|mes|a[nñ]o)|el a[nñ]o que viene|en (enero|febrero|marzo|abril)\b"
    r"|en (unas|unos|un par de) (semanas|meses))", re.IGNORECASE)
DIFERIR_CERCA_RE = re.compile(
    r"(\bnot (right )?now\b|\bnot yet\b|maybe later|\blater\b|ahora no|ahorita no|todav[ií]a no|por ahora no"
    r"|m[aá]s tarde|en un rato|luego te|despu[eé]s llamo)", re.IGNORECASE)
# Lo va a arreglar por su cuenta ("I can fix my own"): se despide cordial, le deja el número por si lo necesita
# y no se le mandan más recordatorios (2026-12-15).
POR_SU_CUENTA_RE = re.compile(
    r"((fix|do|handle|repair) (it|this|that) (myself|on my own|by myself)|fix (it )?(my ?own|myself)|i can fix"
    r"|i'?ll (fix|handle|do) it|do it myself|\bdiy\b|my (husband|son|brother|dad) (can|will) fix"
    r"|lo arreglo yo|yo mismo lo|lo hago yo|lo resuelvo yo)", re.IGNORECASE)
NOTA_POR_SU_CUENTA = (
    "The user says they will fix it themselves. Do NOT insist or argue. Reply in 1-2 warm sentences: no problem, "
    "and if they ever need a hand or it gets complicated, they can call us anytime; you're leaving our number for "
    "them (it is shown right after your message). No questions."
)
NOTA_DIFERIR = (
    "The user is postponing (not now / later / another season). Do NOT push them to call now. Reply in 1-2 warm "
    "sentences: totally fine, we'll be here whenever they're ready (our number will be shown right after your "
    "message, so you may say you're leaving it for them). No questions."
)


def is_opt_out(text: str, plomeria: bool = False) -> bool:
    normalized = normalize_text(text)
    if plomeria:
        # En plomería "stop" es parte del problema ("stop the leak", "won't stop running"): solo cuenta solo.
        if re.fullmatch(r"\W*stop\W*", normalized):
            return True
        return any(phrase in normalized for phrase in OPT_OUT_PHRASES if phrase != "stop")
    return any(phrase in normalized for phrase in OPT_OUT_PHRASES)


def has_keyword(text: str, keywords: list[str]) -> bool:
    normalized = normalize_text(text)
    return any(kw in normalized for kw in keywords)


def is_image_or_attachment(text: str) -> bool:
    """True if the message is just an image/attachment URL with no real text."""
    stripped = text.strip()
    if IMAGE_URL_REGEX.match(stripped):
        return True
    if ATTACHMENT_REGEX.search(stripped) and stripped.startswith("http"):
        return True
    # ManyChat a veces envía solo el tipo de adjunto
    if stripped.lower() in ("image", "photo", "sticker", "video", "audio", "file", "attachment"):
        return True
    # Si después de quitar la URL no queda texto real
    cleaned = IMAGE_URL_REGEX.sub("", stripped).strip()
    if not cleaned and "http" in stripped:
        return True
    return False


def is_requesting_human(text: str) -> bool:
    normalized = normalize_text(text)
    return any(phrase in normalized for phrase in HUMAN_AGENT_PHRASES)


def extract_zip(text: str) -> str | None:
    match = ZIP_REGEX.search(text)
    return match.group(0) if match else None


def _zip_in_history(history: list[dict]) -> str | None:
    """
    Scan history (most recent first) for a zip code.
    Checks user messages first; falls back to assistant messages so an
    approximate zip we suggested (city/state lookup) is remembered too.
    """
    for msg in reversed(history):
        if msg["role"] == "user":
            z = extract_zip(msg["content"])
            if z:
                return z
    for msg in reversed(history):
        if msg["role"] == "assistant":
            z = extract_zip(msg["content"])
            if z:
                return z
    return None


BUSINESS_TZ = pytz.timezone("America/New_York")
# L-V 9:00-18:00 EST, S 9:00-15:00 EST (Edwar, 2026-11-12)
BUSINESS_HOURS = {
    0: (9, 18),  # Monday
    1: (9, 18),  # Tuesday
    2: (9, 18),  # Wednesday
    3: (9, 18),  # Thursday
    4: (9, 18),  # Friday
    5: (9, 15),  # Saturday
    # Sunday: closed
}
# Plomería (Lead Smart, confirmado 2026-12-15 por escrito): L-V 7-19, S 10-16, D 10-14, hora del CENTRO (CST).
PLUMBING_TZ = pytz.timezone("America/Chicago")
PLUMBING_HOURS = {0: (7, 19), 1: (7, 19), 2: (7, 19), 3: (7, 19), 4: (7, 19), 5: (10, 16), 6: (10, 14)}


def _horario(nicho: str = "dental") -> dict:
    return PLUMBING_HOURS if nicho == "plumbing" else BUSINESS_HOURS

# Cierres de las clínicas dentales por feriado, hora del Este (Edwar, 2026-12-24). Solo dental: plomería tiene su horario.
# (cierra, reabre, motivo ES, motivo EN, reapertura ES, reapertura EN). OJO: no son los días libres del equipo (dias_libres.py).
CIERRES = [
    (BUSINESS_TZ.localize(datetime(2026, 12, 25)), BUSINESS_TZ.localize(datetime(2026, 12, 26, 9)),
     "Navidad", "Christmas", "el sábado 26 de diciembre", "on Saturday, December 26,"),
    (BUSINESS_TZ.localize(datetime(2026, 12, 31)), BUSINESS_TZ.localize(datetime(2027, 1, 2, 9)),
     "Año Nuevo", "New Year's", "el sábado 2 de enero", "on Saturday, January 2,"),
]


def _cierre(now: datetime | None = None):
    now = datetime.now(BUSINESS_TZ) if now is None else now
    return next((c for c in CIERRES if c[0] <= now < c[1]), None)


def aviso_feriado(lang: str = "es", now: datetime | None = None) -> str:
    c = _cierre(now)
    if not c:
        return ""
    if lang == "en":
        return (f"Our dental clinics are closed for {c[3]}. We'll reopen {c[5]} at 9:00 a.m. Eastern time. "
                "Message us or call us then and we'll be happy to help you.")
    return (f"Nuestras clínicas dentales están cerradas por {c[2]}. Volvemos a atender {c[4]} a las 9:00 a. m., "
            "hora del Este. Escríbenos o llámanos ese día y con gusto te ayudamos.")


DAY_NAMES_ES = {0: "lunes", 1: "martes", 2: "miércoles", 3: "jueves", 4: "viernes", 5: "sábado", 6: "domingo"}
DAY_NAMES_EN = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday", 5: "Saturday", 6: "Sunday"}


def _hora_label(h: int) -> str:
    return f"{(h - 1) % 12 + 1}:00 {'AM' if h < 12 else 'PM'}"


def get_next_open_label(lang: str = "es", nicho: str = "dental") -> str:
    """Returns 'hoy a las 9:00 AM' / 'mañana…' / 'el lunes…' in the right language."""
    now = datetime.now(BUSINESS_TZ)
    if nicho == "plumbing":
        now = datetime.now(PLUMBING_TZ)
        horas = PLUMBING_HOURS
        hoy = horas.get(now.weekday())
        if hoy and now.hour < hoy[0]:
            return f"today at {_hora_label(hoy[0])} Central time"
        for delta in range(1, 8):
            d = (now + timedelta(days=delta)).weekday()
            if horas.get(d):
                cuando = "tomorrow" if delta == 1 else f"on {DAY_NAMES_EN[d]}"
                return f"{cuando} at {_hora_label(horas[d][0])} Central time"
        return "soon"
    c = _cierre(now)
    if c:
        return f"{c[5]} at 9:00 a.m. Eastern time" if lang == "en" else f"{c[4]} a las 9:00 a. m., hora del Este"
    # Same day: not open yet (before 9 AM)
    if BUSINESS_HOURS.get(now.weekday()) and now.hour < 9:
        return "hoy a las 9:00 AM" if lang != "en" else "today at 9:00 AM"
    # Next available day
    for delta in range(1, 8):
        candidate = now + timedelta(days=delta)
        if BUSINESS_HOURS.get(candidate.weekday()) and not _cierre(candidate.replace(hour=12)):
            if delta == 1:
                return "mañana a las 9:00 AM" if lang != "en" else "tomorrow at 9:00 AM"
            if lang == "en":
                return f"on {DAY_NAMES_EN[candidate.weekday()]} at 9:00 AM"
            return f"el {DAY_NAMES_ES[candidate.weekday()]} a las 9:00 AM"
    return "pronto" if lang != "en" else "soon"


def is_business_hours(now: datetime | None = None, nicho: str = "dental") -> bool:
    tz = PLUMBING_TZ if nicho == "plumbing" else BUSINESS_TZ
    now = datetime.now(tz) if now is None else now.astimezone(tz)
    if nicho != "plumbing" and aviso_feriado(now=now):
        return False
    hours = _horario(nicho).get(now.weekday())
    if not hours:
        return False
    return hours[0] <= now.hour < hours[1]


def resolve_zip(zip_code: str) -> str:
    try:
        resp = http_requests.get(
            f"https://api.zippopotam.us/us/{zip_code}", timeout=5
        )
        if resp.status_code == 200:
            data = resp.json()
            place = data["places"][0]
            return f"{place['place name']}, {place['state abbreviation']}"
    except Exception:
        pass
    return ""


def resolve_city_state_zip(city: str, state_abbr: str) -> str:
    """
    Busca un zip aproximado para una ciudad/estado (reverse lookup, mismo API
    que resolve_zip). Usado cuando el usuario no sabe su código postal pero
    sí sabe dónde vive. Vacío si no se encuentra.
    """
    try:
        resp = http_requests.get(
            f"https://api.zippopotam.us/us/{state_abbr.lower()}/{city.strip()}",
            timeout=5,
        )
        if resp.status_code == 200:
            data = resp.json()
            places = data.get("places", [])
            if places:
                return places[0].get("post code", "")
    except Exception:
        pass
    return ""


def _clean_zip_field(raw: str) -> str:
    """Devuelve vacío si el campo es una variable ManyChat sin resolver ({{...}})."""
    if not raw:
        return ""
    stripped = raw.strip()
    if stripped.startswith("{{") or stripped.startswith("{cuf"):
        return ""
    return stripped


# ── GitHub Actions Dispatcher ────────────────────────────────────────────────
# GitHub descarta con frecuencia los triggers `schedule:` en repos de poca
# actividad — confirmado: profit_true_profit.yml programado cada hora solo
# llegaba a correr 3-4 veces al día. Este proceso corre 24/7 en Railway, así
# que disparamos los workflows por workflow_dispatch en el horario exacto en
# vez de depender del scheduler nativo de GitHub Actions (ver profit_true_profit.yml
# y profit_mb_daily_summary.yml — ya no tienen trigger `schedule:`).

GITHUB_REPO        = "Alacranz/royalspace-automations"
GITHUB_ACTIONS_API = f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows"


def dispatch_github_workflow(workflow_file: str, inputs: dict | None = None) -> None:
    if not GH_PAT_TOKEN:
        print(f"[github_dispatch] GH_PAT_TOKEN no configurado — no se puede disparar {workflow_file}")
        return
    try:
        resp = http_requests.post(
            f"{GITHUB_ACTIONS_API}/{workflow_file}/dispatches",
            headers={
                "Authorization": f"Bearer {GH_PAT_TOKEN}",
                "Accept": "application/vnd.github+json",
            },
            json={"ref": "main", **({"inputs": inputs} if inputs else {})},
            timeout=15,
        )
        resp.raise_for_status()
        print(f"[github_dispatch] {workflow_file} disparado OK")
    except http_requests.exceptions.RequestException as exc:
        print(f"[github_dispatch] ERROR disparando {workflow_file}: {exc}")


def start_github_scheduler() -> None:
    if not GH_PAT_TOKEN:
        print("[github_dispatch] GH_PAT_TOKEN no configurado — scheduler externo deshabilitado")
        return

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    scheduler = AsyncIOScheduler()

    # True Profit + MB Alerts — 4 veces al día (L-V 11 am, 2, 5 y 8 pm VET; sábado 11 am y 2 pm). Antes era cada hora
    # y llenaba #mod (28-dic-2026). force_run="false" para que el script siga respetando is_business_hours()
    for dias, horas, job in (("mon-fri", "11,14,17,20", "true_profit_weekday"), ("sat", "11,14", "true_profit_saturday")):
        scheduler.add_job(
            dispatch_github_workflow,
            CronTrigger(day_of_week=dias, hour=horas, minute=5, timezone="America/Caracas"),
            args=["profit_true_profit.yml"],
            kwargs={"inputs": {"force_run": "false"}},
            id=job,
            misfire_grace_time=600,
        )

    # Lunes por la mañana: contabilidad y cobros. Con `schedule:` de GitHub llegaban de noche o el martes.
    for archivo, minuto in (("accounting_reminder.yml", 0), ("billing_reminders.yml", 5)):
        scheduler.add_job(
            dispatch_github_workflow,
            CronTrigger(day_of_week="mon", hour=9, minute=minuto, timezone="America/Caracas"),
            args=[archivo],
            id=archivo.removesuffix(".yml"),
            misfire_grace_time=1800,
        )

    # MB Daily Summary — todos los días, 4:00 AM VET
    scheduler.add_job(
        dispatch_github_workflow,
        CronTrigger(hour=4, minute=0, timezone="America/Caracas"),
        args=["profit_mb_daily_summary.yml"],
        id="mb_daily_summary",
        misfire_grace_time=600,
    )

    # Alertas inteligentes (profit_alerts.yml) — 2026-10-28. Cada tipo en su
    # propia fracción de hora para no juntarse entre sí ni con True Profit (:05):
    #   :20 → Meta Ads (CPR), desde las 10 AM VET (antes el script no alerta)
    #   :40 → Llamadas (CallGrid + Ringba), desde las 6 AM VET
    scheduler.add_job(
        dispatch_github_workflow,
        CronTrigger(hour="10-23", minute=20, timezone="America/Caracas"),
        args=["profit_alerts.yml"],
        kwargs={"inputs": {"mode": "meta"}},
        id="alerts_meta",
        misfire_grace_time=600,
    )
    scheduler.add_job(
        dispatch_github_workflow,
        CronTrigger(hour="6-23", minute=40, timezone="America/Caracas"),
        args=["profit_alerts.yml"],
        kwargs={"inputs": {"mode": "calls"}},
        id="alerts_calls",
        misfire_grace_time=600,
    )

    # Revisor del bot de Messenger — lunes, miércoles y viernes 9:15 AM VET (antes de que arranque el día de
    # los MB). Revisa errores, etiquetas, recordatorios, ZIP en el IVR y la calidad de las respuestas.
    scheduler.add_job(
        dispatch_github_workflow,
        CronTrigger(day_of_week="mon,wed,fri", hour=9, minute=15, timezone="America/Caracas"),
        args=["messenger_review.yml"],
        id="messenger_review",
        misfire_grace_time=1800,
    )

    # Asistencia — antes con `schedule:` de GitHub, que llegaba con 7-14 h de atraso (el lunes 30-nov corrió
    # a las 00:50 VET del martes y reportó el día nuevo, sin entradas). Diaria L-S 2:00 PM VET; mensual primer día hábil 10:00.
    scheduler.add_job(
        dispatch_github_workflow,
        CronTrigger(day_of_week="mon-sat", hour=14, minute=0, timezone="America/Caracas"),
        args=["asistencia_diaria.yml"],
        id="asistencia_diaria",
        misfire_grace_time=1800,
    )
    scheduler.add_job(
        dispatch_github_workflow,
        CronTrigger(day="1-10", hour=10, minute=0, timezone="America/Caracas"),
        args=["asistencia_mensual.yml"],
        kwargs={"inputs": {"auto": "true"}},   # el script solo lo manda el primer día hábil (dias_libres.py)
        id="asistencia_mensual",
        misfire_grace_time=1800,
    )

    scheduler.start()
    print("[github_dispatch] Scheduler externo iniciado (true_profit + mb_daily_summary + alertas meta/llamadas "
          "+ revisor de Messenger L-M-V + contabilidad y cobros los lunes)")


# ── FastAPI ───────────────────────────────────────────────────────────────────

try:
    import sentry_sdk
    _sentry_dsn = os.environ.get("SENTRY_DSN")
    if _sentry_dsn:
        sentry_sdk.init(dsn=_sentry_dsn, traces_sample_rate=1.0)
except ImportError:
    pass

app = FastAPI(title="Dentista Latino Webhook")


_TEL_RE = re.compile(r"\(?\b\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}\b")


def _verificar_telefonos() -> None:
    """
    Control al arrancar (solo logs, no manda nada): qué número tiene cada fanpage
    en MESSENGER_PAGE_PHONES (español / inglés) y si la IA escribió algún número
    de teléfono en sus respuestas de los últimos 7 días (no debería: el número
    va solo en el botón y en el mensaje aparte).
    """
    try:
        for pid, nombre in messenger_direct.PAGINAS.items():
            es, en = messenger_direct._telefono(pid, "es"), messenger_direct._telefono(pid, "en")
            print(f"[telefonos] {nombre} ({pid}) modo={messenger_direct._modo(pid)} "
                  f"es={es or 'SIN NÚMERO'} en={en or 'SIN NÚMERO'}", flush=True)
        configurados = {re.sub(r"\D", "", messenger_direct._telefono(p, i))[-10:]
                        for p in messenger_direct.PAGINAS for i in ("es", "en")} - {""}
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT subscriber_id, content FROM messages WHERE role='assistant' "
                "AND created_at >= datetime('now','-7 days')").fetchall()
        with get_conn() as conn:
            hits = conn.execute(
                "SELECT created_at, subscriber_id, content FROM messages WHERE role='assistant' "
                "AND created_at >= datetime('now','-4 days') ORDER BY created_at").fetchall()
        for ts, sid, c in hits:
            if filtros.tiene_contacto_saliente(c or ""):
                pid = sid.split(":")[1] if sid.startswith("fb:") and sid.count(":") >= 2 else "manychat"
                print(f"[contacto] {ts} UTC · {messenger_direct.PAGINAS.get(pid, pid)} · {(c or '')[:90]!r}",
                      flush=True)
        con_precio = sum(1 for _, c in rows if filtros.tiene_precio(c or ""))
        print(f"[precios] respuestas de la IA con montos en 7 días: {con_precio} de {len(rows)}", flush=True)
        por_pag: dict[str, list[int]] = {}
        for sid, content in rows:
            pid = sid.split(":")[1] if sid.startswith("fb:") and sid.count(":") >= 2 else "manychat"
            tot = por_pag.setdefault(pid, [0, 0, 0])
            tot[0] += 1
            for m in _TEL_RE.findall(content or ""):
                d = re.sub(r"\D", "", m)[-10:]
                if d in configurados:
                    tot[1] += 1
                else:
                    tot[2] += 1
        for pid, (n, propios, otros) in por_pag.items():
            nombre = messenger_direct.PAGINAS.get(pid, pid)
            print(f"[telefonos] IA 7d {nombre}: {n} respuestas · números nuestros escritos={propios} "
                  f"· otros números={otros}", flush=True)
    except Exception as exc:
        print(f"[telefonos] ERROR en la verificación: {exc}", flush=True)


@app.on_event("startup")
async def startup() -> None:
    if cobertura.modo():
        threading.Thread(target=cobertura.probar, daemon=True).start()
    init_db()
    threading.Thread(target=_verificar_telefonos, daemon=True).start()
    try:
        start_github_scheduler()
    except Exception as exc:
        # El scheduler es secundario — nunca debe tumbar el webhook principal.
        print(f"[github_dispatch] ERROR al iniciar el scheduler externo: {exc}")


class ChatRequest(BaseModel):
    subscriber_id:   str
    last_input_text: str
    first_name:      str = ""
    zip_code:        str = ""


@app.post("/chat")
async def chat(req: ChatRequest, request: Request) -> JSONResponse:
    if MANYCHAT_WEBHOOK_SECRET:
        if request.headers.get("X-Webhook-Secret", "") != MANYCHAT_WEBHOOK_SECRET:
            raise HTTPException(status_code=401, detail="unauthorized")
    return JSONResponse(responder(req))


# Redes de seguridad (precios / contacto saliente): reglas en manychat/filtros.py,
# probadas con manychat/test_filtros.py. Ajustadas 2026-12-05 para no bloquear negativas
# ("No podemos llamarte") ni horarios ("desde 10 a. m.").
try:
    from manychat import filtros  # noqa: E402  (uvicorn manychat.main:app)
except ImportError:
    import filtros  # noqa: E402


# Nicho plomería (Lead Smart) por página de Facebook — ver manychat/plumbing.py
try:
    from manychat import cobertura, plumbing  # noqa: E402
except ImportError:
    import cobertura  # noqa: E402
    import plumbing  # noqa: E402


def _lang_para(reply: str, user_text: str) -> str:
    return "en" if (detect_language(user_text) or detect_language(reply)) == "en" else "es"


def _sin_contacto_saliente(reply: str, user_text: str) -> str:
    if not filtros.tiene_contacto_saliente(reply):
        return reply
    print(f"[contacto] bloqueada: {reply[:120]!r}", flush=True)
    return filtros.REEMPLAZO_CONTACTO[_lang_para(reply, user_text)]


def _sin_precios(reply: str, user_text: str) -> str:
    if not filtros.tiene_precio(reply):
        return reply
    print(f"[precios] bloqueada: {reply[:120]!r}", flush=True)
    return filtros.REEMPLAZO_PRECIO[_lang_para(reply, user_text)]


# A veces el modelo "piensa en voz alta" (sobre todo con mensajes ambiguos como "1") y ese razonamiento en inglés
# llegaba al paciente. Si la respuesta trae señales de razonamiento interno se queda solo el mensaje final, o se
# manda un saludo seguro. (2026-12-16)
RAZONAMIENTO_RE = re.compile(
    r"(\b[A-Z]{3,}(?: [A-Z]{3,})* RULE\b|\bthe user (?:sent|said|wrote|is|has|just|asked|wants|didn)|"
    r"\bI (?:should|will|need to|must|haven'?t|have not)\b|no prior context|\bgiven that:|\bsystem prompt\b|"
    r"\bmy (?:instructions|rules|guidelines)\b|\bthis is (?:their|the) (?:first|very first) message\b|"
    r"\b(?:respond|reply) (?:warmly )?in (?:spanish|english)\b|\bambiguous\b|\bper the\b)", re.IGNORECASE)


def _sin_razonamiento(reply: str, lang: str, es_pl: bool = False, es_hvac: bool = False) -> str:
    if not reply or not RAZONAMIENTO_RE.search(reply):
        return reply
    print(f"[razonamiento] filtrado: {reply[:160]!r}", flush=True)
    partes = [p.strip() for p in re.split(r"\n\s*-{3,}\s*\n", reply) if p.strip()]
    final = partes[-1] if len(partes) > 1 else ""
    if final and not RAZONAMIENTO_RE.search(final) and len(final) < 500:
        return final
    if es_pl:
        return ("Hi! 😊 How can we help you today? Tell us what's going on with your "
                + ("heating or cooling." if es_hvac else "plumbing."))
    return ("Hi! 😊 How can we help you today? Tell us what dental treatment you need." if lang == "en"
            else "¡Hola! 😊 ¿En qué te podemos ayudar? Cuéntanos qué tratamiento dental necesitas.")


def _extra_zona(sub: str, zip_verificado: str, lang: str) -> dict:
    """Si se acaba de sugerir otra zona: tarjeta y recordatorio con ese ZIP."""
    if zip_verificado != "sugerido":
        return {"cobertura": f"zip_{zip_verificado}"} if zip_verificado else {}
    z = cobertura.estado(get_conn, sub).get("sug_zip", "")
    return {"cobertura": "zip_sugerido", "zip_sugerido": z, "primera_vez": True,
            "tarjeta": cobertura.TXT["tarjeta"]["en" if lang == "en" else "es"].format(zip=z)}


def _flujo_cobertura(sub: str, text: str, history: list[dict], sin_respuesta: bool) -> dict | None:
    """«No me contestan / no hay clínicas»: respuesta según el portal de cobertura, o None si sigue la IA normal."""
    norm = normalize_text(text)
    if YA_RESUELTO_RE.search(norm) or FUERA_USA_RE.search(norm):
        return None
    zip_previo = next((z for m in reversed(history) if m["role"] == "user" and (z := extract_zip(m["content"]))), "")

    def zip_ciudad() -> str:
        cs = extract_city_state(text)
        return resolve_city_state_zip(*cs) if cs else ""
    lang = detect_language(text, history)
    if lang not in ("es", "en"):
        lang = get_subscriber_language(sub) or "es"
    quien = hashlib.sha256(sub.split(":")[-1].encode()).hexdigest()[:8]
    args = (get_conn, sub, lang, sin_respuesta, extract_zip(text) or "", zip_previo, zip_ciudad)

    def registrar(d: dict | None, etiqueta: str) -> None:
        if d:
            print(f"[cobertura] {etiqueta} · chat {quien} · {d['que']} · zip={d.get('zip') or '-'} "
                  f"· sugerido={d.get('sugerido') or '-'} · {d.get('motivo') or ''}", flush=True)
    if cobertura.modo() == "observar":
        threading.Thread(target=lambda: registrar(cobertura.decidir(*args, simular=True), "OBSERVAR"), daemon=True).start()
        return None
    try:
        d = cobertura.decidir(*args)
    except Exception as e:
        print(f"[cobertura] error: {type(e).__name__}", flush=True)
        return None
    if not d:
        return None
    registrar(d, "ON")
    set_subscriber_language(sub, lang)
    save_message(sub, "user", text)
    if d.get("texto"):
        save_message(sub, "assistant", d["texto"])
    pide = d["que"] == "pedir"
    return {"response": d.get("texto", ""), "action": "pause" if d["que"] == "humano" else "respond",
            "humano": d["que"] == "humano", "detected_zip": d.get("zip", ""), "language": lang, "tags": ["No conecta"],
            "language_source": "current", "idioma_real": lang, "nicho": "dental", "abierto": True,
            "boton": not pide, "motivo_sin_boton": "pidiendo_zip" if pide else "", "invita_llamar": not pide,
            "tarjeta": d.get("tarjeta"), "zip_sugerido": d.get("sugerido"), "cobertura": d["que"]}


def responder(req: ChatRequest) -> dict:
    """Cerebro del bot (sin autenticación): lo usan /chat (ManyChat) y /messenger/webhook (Meta directo)."""
    # Puede llegar como placeholder sin resolver ({{last_input_text}}) cuando el
    # trigger de ManyChat no tiene un mensaje real asociado (ej: evento de llamada).
    text = MANYCHAT_VAR_REGEX.sub("", req.last_input_text).strip()

    if not text:
        return {"response": "", "action": "skip", "detected_zip": ""}

    # Plomería (Emma Taylor): siempre en inglés, su propio prompt, etiquetas y señales.
    es_pl = plumbing.nicho_de_subscriber(req.subscriber_id) == plumbing.NICHO_PLUMBING
    # En la página de plomería cada chat puede ser de plomería o de HVAC (lo marca messenger_direct por el anuncio).
    es_hvac = False
    if es_pl:
        try:
            _, _pid, _psid = req.subscriber_id.split(":")
            with sqlite3.connect(DB_PATH) as _c:
                es_hvac = plumbing.servicio_de(_c, _pid, _psid) == plumbing.SERVICIO_HVAC
        except Exception as e:
            print(f"[chat] no pude leer el servicio del chat: {e}", flush=True)

    # ── Opt-out / enojo ───────────────────────────────────────────────────────
    if is_opt_out(text, plomeria=es_pl):
        save_message(req.subscriber_id, "user", text)
        return {"response": "", "action": "pause", "detected_zip": ""}

    # ── Charla sin intención (todas las páginas): una respuesta amable y después silencio ──────────────
    charla = plumbing.es_charla(text, None if es_pl else
                                (lambda t: has_keyword(t, PAIN_KEYWORDS) or has_keyword(t, HIGH_VALUE_KEYWORDS)))
    # Dental: un ZIP, una pregunta, un «no me contestan» o la respuesta a «¿cuál es tu código postal?» no son charla
    # (antes "90605" o "nadie contesta" podían quedar sin respuesta).
    if charla and not es_pl and (extract_zip(text) or PREGUNTA_RE.search(normalize_text(text)) or NO_ANSWER_RE.search(normalize_text(text)) or (cobertura.modo() == "on" and cobertura.estado(
            get_conn, req.subscriber_id).get("estado") == "pidio_zip")):
        charla = ""
    if charla:
        _hist = get_history(req.subscriber_id)
        _ult_bot = next((h["content"] for h in reversed(_hist) if h["role"] == "assistant"), None)
        _users = [h["content"] for h in _hist if h["role"] == "user"]
        _racha = bool(_users) and not (not es_pl and extract_zip(_users[-1])) and plumbing.es_charla(_users[-1], None if es_pl else
            (lambda t: has_keyword(t, PAIN_KEYWORDS) or has_keyword(t, HIGH_VALUE_KEYWORDS))) != ""
        # Si la última pregunta del bot espera respuesta ("Can I help…?" → "ok"), no es charla.
        _espera = bool(_ult_bot and _ult_bot.rstrip().endswith("?"))
        if _ult_bot is not None and not _espera and (charla == "cierre" or _racha):
            save_message(req.subscriber_id, "user", text)
            print(f"[chat] charla sin intención ({charla}): no contesto, quedan los recordatorios", flush=True)
            return {"response": "", "action": "skip", "detected_zip": "", "motivo": "charla"}

    # El aviso de cierre no depende de una respuesta generada ni invita a llamar.
    if not es_pl and aviso_feriado():
        lang = detect_language(text)
        if lang not in ("es", "en"):
            lang = get_subscriber_language(req.subscriber_id) or "es"
        aviso = aviso_feriado(lang)
        if aviso:
            return {"response": aviso, "action": "respond", "detected_zip": "",
                    "language": lang, "tags": [], "abierto": False}

    # ── Historial y contexto ──────────────────────────────────────────────────
    history_full = get_history(req.subscriber_id)
    # Sanitizar historial: eliminar placeholders ManyChat sin resolver ({{cuf_XXXXX}})
    history_for_claude = [
        {"role": h["role"], "content": MANYCHAT_VAR_REGEX.sub("", h["content"]).strip()}
        for h in history_full
    ]

    returning = is_returning_user(history_full)
    user_msg_count = count_user_messages(req.subscriber_id)

    # Zip: mensaje actual → historial de conversación → campo ManyChat
    # Validar zip de ManyChat — puede llegar como placeholder sin resolver: {{cuf_14413596}}
    mc_zip = extract_zip(req.zip_code) if req.zip_code else ""
    detected_zip = extract_zip(text) or _zip_in_history(history_full) or mc_zip or ""

    # Última respuesta del bot — usada para forzar variación Y para confirmar
    # que un "no sé" del usuario se refiere al zip code (ver más abajo).
    last_assistant_msg = next(
        (m["content"] for m in reversed(history_for_claude) if m["role"] == "assistant"),
        None,
    )

    # Si no hay zip pero el usuario dio ciudad/estado (típicamente porque no
    # sabe su código postal), buscar un zip aproximado de esa zona para que
    # tenga algo válido que marcar cuando la IVR se lo pida al llamar.
    approx_zip_note = ""
    needs_handoff   = False
    sin_respuesta = bool(NO_ANSWER_RE.search(normalize_text(text)))
    # Solo es "ZIP por falla" si la persona dijo antes que nadie le contestó / no hay cobertura. El bot también
    # pide el ZIP cuando preguntan la dirección; ahí el ZIP es para mandarla a llamar, no para pasarla a un humano.
    falla_previa = any(NO_ANSWER_RE.search(normalize_text(h["content"]))
                       for h in [m for m in history_full if m["role"] == "user"][-4:])
    pidio_zip_por_falla = bool(falla_previa and last_assistant_msg
                               and has_keyword(last_assistant_msg, ZIP_ASK_MARKERS))
    # 2026-12-09: ya no se pasa a un humano. Si la persona dice que nadie contestó, que la llamada se corta o
    # no entra, la IA explica que las líneas se saturan en horas pico y la invita a reintentar en unos minutos;
    # messenger_direct le manda un recordatorio de reintento ~25 min después (etiqueta «No conecta»).
    zip_verificado = ""
    # 2026-12-22: en dental se consulta el portal de cobertura antes de responder (ver cobertura.py).
    if not es_pl and cobertura.modo() and req.subscriber_id.startswith("fb:") and is_business_hours():
        res = _flujo_cobertura(req.subscriber_id, text, history_full, sin_respuesta)
        if res:
            return res
        # Dio su ZIP: se verifica antes de decirle que hay clínicas cerca (2026-12-22).
        if (cobertura.modo() == "on" and extract_zip(text) and not YA_RESUELTO_RE.search(normalize_text(text))
                and not FUERA_USA_RE.search(normalize_text(text))):
            try:
                zip_verificado = cobertura.verificar_zip(get_conn, req.subscriber_id, extract_zip(text))
                print(f"[cobertura] ZIP dado · chat {hashlib.sha256(req.subscriber_id.split(':')[-1].encode()).hexdigest()[:8]} "
                      f"· {zip_verificado} · zip={extract_zip(text)}", flush=True)
            except Exception as e:
                print(f"[cobertura] error al verificar: {type(e).__name__}", flush=True)
    if es_pl and sin_respuesta:
        approx_zip_note = plumbing.NOTA_SIN_RESPUESTA
    elif sin_respuesta or (extract_zip(text) and pidio_zip_por_falla):
        approx_zip_note = (
            "NO CONNECTION / LINE BUSY: The user says nobody answered, the call dropped, didn't go through or the line "
            "was busy. In 1-2 short sentences: apologize warmly, explain that at some moments the lines get very busy "
            "because many people are calling, and ask them to try again in 10-15 minutes using the button. Remind "
            "them (Spanish) to press 1 for Spanish and type their full 5-digit zip code when asked. Do NOT ask for "
            "their zip or phone, do NOT say our team will check, contact or call them, and do NOT promise a specific "
            "clinic. Stay positive: there are clinics available, they just need to try again in a few minutes."
        )

    # ── Detectar tipo de mensaje ──────────────────────────────────────────────
    image_sent      = is_image_or_attachment(text)
    wants_human     = is_requesting_human(text)
    is_pain         = has_keyword(text, (plumbing.URGENCIA_HVAC if es_hvac else plumbing.URGENCIA) if es_pl
                                  else PAIN_KEYWORDS)
    is_high_value   = has_keyword(text, (plumbing.ALTO_VALOR_HVAC if es_hvac else plumbing.ALTO_VALOR) if es_pl
                                  else HIGH_VALUE_KEYWORDS)

    # Si es solo imagen/adjunto sin texto, usar un placeholder para Claude
    text_for_claude = "[El usuario envió una imagen o archivo adjunto]" if image_sent else text

    # ── Idioma: detectar PRIMERO para usarlo en todo el contexto ─────────────
    detected_lang = detect_language(text, history_for_claude)
    stored_lang   = get_subscriber_language(req.subscriber_id)
    if detected_lang in ("en", "es"):
        set_subscriber_language(req.subscriber_id, detected_lang)
        final_lang = detected_lang
        _lang_source = "current"   # señal fuerte: el mensaje actual tiene marcadores claros
    elif stored_lang in ("en", "es"):
        final_lang = stored_lang
        _lang_source = "stored"    # señal débil: idioma de conversación previa
    else:
        final_lang = "en"
        _lang_source = "default"   # sin señal: Claude decide
    idioma_real = final_lang if _lang_source != "default" else ""
    if es_pl:  # Lead Smart solo acepta llamadas en inglés: el bot siempre contesta en inglés
        final_lang = "en"
        set_subscriber_language(req.subscriber_id, "en")

    # ── Construir contexto para Claude ───────────────────────────────────────
    context_parts: list[str] = []

    if req.first_name:
        safe_name = _sanitize_name(req.first_name)
        if safe_name:
            context_parts.append(f"The user's name is {safe_name}.")

    if detected_zip:
        location = resolve_zip(detected_zip)
        if location:
            context_parts.append(
                f"Zip code: {detected_zip} ({location}). "
                f"Refer to their area as '{location}', never as the zip number."
            )

    if returning:
        context_parts.append(
            "This is a RETURNING USER — they have spoken with us before on a previous day. "
            "Warmly acknowledge you remember them or that they've contacted us before."
        )

    if image_sent and es_pl:
        context_parts.append(plumbing.NOTA_IMAGEN_HVAC if es_hvac else plumbing.NOTA_IMAGEN)
    elif image_sent:
        context_parts.append(
            "The user sent an image or photo. Do NOT mention that you cannot see it. "
            "Respond naturally and warmly as if they are showing you a dental concern. "
            "Ask them what they are feeling or what brought them here today."
        )

    if wants_human:
        context_parts.append(
            "The user wants to speak with a real person. Do NOT say you are a bot or assistant. "
            "Simply respond warmly and redirect: the best way to get real help and speak with someone "
            "is to call us — that's where everything gets resolved. Make calling feel like the natural answer."
        )

    if approx_zip_note:
        context_parts.append(approx_zip_note)
    if not es_pl and cobertura.modo() == "on":
        nota_zona = cobertura.nota(get_conn, req.subscriber_id, recien=bool(zip_verificado))
        if nota_zona:
            context_parts.append(nota_zona)
    _norm_dif = normalize_text(text)
    diferido_lejos = bool(DIFERIR_LEJOS_RE.search(_norm_dif)) and not is_pain
    diferido_cerca = (not diferido_lejos and bool(DIFERIR_CERCA_RE.search(_norm_dif)) and not is_pain
                      and not re.search(r"later today|m[aá]s tarde hoy", _norm_dif))
    por_su_cuenta = bool(POR_SU_CUENTA_RE.search(_norm_dif))
    if por_su_cuenta:
        diferido_lejos, diferido_cerca = True, False  # número "para cuando lo necesites", sin recordatorios
        context_parts.append(NOTA_POR_SU_CUENTA)
    elif diferido_lejos or diferido_cerca:
        context_parts.append(NOTA_DIFERIR)

    if charla:
        context_parts.append(plumbing.NOTA_CHARLA)

    if is_pain and es_pl:
        context_parts.append(plumbing.NOTA_URGENCIA_HVAC if es_hvac else plumbing.NOTA_URGENCIA)
    elif is_pain:
        context_parts.append(
            "DENTAL EMERGENCY / PAIN DETECTED. Respond with empathy and STRONG urgency. "
            "This person needs attention NOW. Prioritize getting them to call us immediately — "
            "do not delay, dental pain/infections can worsen quickly."
        )

    if is_high_value and es_pl:
        context_parts.append(plumbing.NOTA_ALTO_VALOR_HVAC if es_hvac else plumbing.NOTA_ALTO_VALOR)
    elif is_high_value:
        context_parts.append(
            "HIGH-VALUE TREATMENT MENTIONED (implants, veneers, dentures, cosmetic, etc.). "
            "Show extra enthusiasm and warmth. These treatments are life-changing. "
            "Create excitement and strong motivation to call us to discuss their specific case."
        )

    if last_assistant_msg:
        preview = last_assistant_msg[:180]
        context_parts.append(
            f"ANTI-REPEAT — YOUR LAST RESPONSE WAS: \"{preview}\". "
            f"You MUST NOT reuse the same opening words, same sentence structure, or same call-to-action. "
            f"Rephrase completely — different angle, different words, same goal."
        )

    nicho = "plumbing" if es_pl else "dental"
    if es_pl and is_business_hours(nicho=nicho):
        context_parts.append(
            "AVAILABILITY: We are currently OPEN right now (hours: Mon-Fri 7AM-7PM, Sat 10AM-4PM, Sun 10AM-2PM "
            "Central time). If the user "
            "asks whether you are available, answer YES warmly and invite them to call so we connect them with a local "
            "plumber. Never promise same-day service or arrival times."
        )
    elif not es_pl and is_business_hours():
        context_parts.append(
            "AVAILABILITY: We are currently OPEN and available right now (hours: Mon-Fri 9AM-6PM EST, Sat 9AM-3PM EST). "
            "If the user asks whether you are available, open, or working today — answer YES directly and warmly, then invite them to call. "
            "Example (ES): 'Sí, estamos disponibles ahora mismo. Llámanos y te conectamos con un dentista en tu área.' "
            "Example (EN): 'Yes, we are available right now. Give us a call and we'll connect you with a dentist in your area.'"
        )

    if not is_business_hours(nicho=nicho):
        next_open = get_next_open_label(final_lang, nicho)
        if final_lang == "en":
            oot_msg = (
                f"There are no agents available right now. "
                f"Starting {next_open} we can help you without any problem. "
                f"Would you like us to notify you when we're available?"
            )
        else:
            oot_msg = (
                f"Ahora mismo no hay agentes disponibles. "
                f"A partir de {next_open} te podemos atender sin problema. "
                f"¿Quieres que te avise cuando estemos disponibles?"
            )
        context_parts.append(
            f"FUERA DE HORARIO — responde EXACTAMENTE con este mensaje, sin agregar nada más: \"{oot_msg}\""
        )

    if es_pl:
        context_parts.insert(0, plumbing.NOTA_ESPANOL if idioma_real == "es" else
                             "LANGUAGE: Respond 100% in English. No Spanish words.")
    elif _lang_source == "current":
        # Señal fuerte: el mensaje actual tiene marcadores claros → mandato estricto
        if final_lang == "en":
            context_parts.insert(0, "LANGUAGE: The user is writing in English. Respond 100% in English. No Spanish words.")
        else:
            context_parts.insert(0, "LANGUAGE: El usuario está escribiendo en español. Responde 100% en español. Sin palabras en inglés.")
    elif _lang_source == "stored":
        # Señal débil: idioma de conversación previa → sugerencia, Claude puede corregir
        if final_lang == "en":
            context_parts.insert(0, (
                "LANGUAGE PREFERENCE: This user has previously communicated in English. "
                "Respond in English unless their current message clearly uses Spanish words."
            ))
        else:
            context_parts.insert(0, (
                "PREFERENCIA DE IDIOMA: Este usuario ha comunicado antes en español. "
                "Responde en español a menos que su mensaje actual use palabras claramente en inglés."
            ))
    else:
        # Sin señal — primer mensaje ambiguo (zip, ciudad, etc.)
        # Dentista Latino sirve principalmente pacientes hispanohablantes,
        # así que el default correcto es español, no inglés.
        context_parts.insert(0, (
            "LANGUAGE: No prior context. Dentista Latino primarily serves Spanish-speaking patients. "
            "If this message is ambiguous (zip code, city name, short reply, numbers), respond in SPANISH. "
            "Only respond in English if the message clearly contains English words."
        ))

    # System prompt: parte estática cacheada + contexto dinámico sin cachear.
    # TTL de 1h (en vez del default de 5min) — en un chat de WhatsApp/Messenger
    # el usuario suele tardar más de 5 min en responder, así que con TTL corto
    # el cache expira y se repaga la escritura completa en casi cada turno.
    system_blocks: list[dict] = [
        {
            "type": "text",
            "text": (plumbing.SYSTEM_PROMPT_HVAC if es_hvac else plumbing.SYSTEM_PROMPT) if es_pl else SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    ]
    if context_parts:
        system_blocks.append({
            "type": "text",
            "text": "\n\nCurrent user context:\n- " + "\n- ".join(context_parts),
        })

    messages = history_for_claude + [{"role": "user", "content": text_for_claude}]

    # ── Claude ────────────────────────────────────────────────────────────────
    try:
        result = _client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=MAX_TOKENS,
            system=system_blocks,
            messages=messages,
        )
        reply = _sin_razonamiento(result.content[0].text.strip(), final_lang, es_pl, es_hvac)
        reply = _sin_contacto_saliente(_sin_precios(reply, text), text)
        if es_pl:
            if reply in filtros.REEMPLAZO_PRECIO.values():
                reply = plumbing.PRECIO_HVAC if es_hvac else plumbing.PRECIO
            elif reply in filtros.REEMPLAZO_CONTACTO.values():
                reply = plumbing.CONTACTO_HVAC if es_hvac else plumbing.CONTACTO
        log_tokens(
            result.usage.input_tokens,
            result.usage.output_tokens,
            cache_write_tokens=getattr(result.usage, "cache_creation_input_tokens", 0) or 0,
            cache_read_tokens=getattr(result.usage, "cache_read_input_tokens", 0) or 0,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Claude error: {type(e).__name__}")

    # Sin señal de idioma en el mensaje ni en el historial: el idioma real es el que usó la IA al responder
    # (por defecto español). Antes quedaba "en" y el botón y los recordatorios salían en inglés a
    # pacientes hispanohablantes que solo escribieron "Info", un emoji o un número.
    if _lang_source == "default" and not es_pl:
        reply_lang = detect_language(reply)
        final_lang = reply_lang if reply_lang in ("en", "es") else "es"
        set_subscriber_language(req.subscriber_id, final_lang)

    if not es_pl and cobertura.modo() == "on" and is_business_hours():
        reply = cobertura.asegurar(get_conn, req.subscriber_id, reply, final_lang, bool(zip_verificado), normalize_text)

    # ── Guardar historial ─────────────────────────────────────────────────────
    save_message(req.subscriber_id, "user", text)
    save_message(req.subscriber_id, "assistant", reply)

    # Si dieron ciudad/estado pero no pudimos resolver un zip aproximado,
    # pausar automatizaciones para que un media buyer le dé un código válido.
    action = "pause" if needs_handoff else "respond"

    # Etiquetas para la bandeja de Business Suite (las aplica messenger_direct).
    norm = normalize_text(text)
    tags: list[str] = []
    if is_pain:
        tags.append(("Urgencia / sin calefacción" if es_hvac else "Urgencia / fuga") if es_pl else "Urgencia / dolor")
    if is_high_value:
        tags.append("Alto valor")
    if es_pl:
        tags.append("HVAC" if es_hvac else "Plumbing")
    if MEDICAID_RE.search(norm) and not es_pl:
        tags.append("Medicaid")
    if FUERA_USA_RE.search(norm):
        tags.append("Fuera de USA")
    no_conecta = bool(sin_respuesta or (extract_zip(text) and pidio_zip_por_falla))
    if no_conecta:
        tags.append("No conecta")
    if wants_human:
        pedidos_previos = sum(1 for h in history_full if h["role"] == "user" and is_requesting_human(h["content"]))
        if pedidos_previos >= 1:
            tags.append("Pide humano")

    # ¿Corresponde mandar el botón de llamar y los recordatorios después de esta respuesta?
    # No cuando la IA dijo que no hay servicio en su zona/país, cuando le está pidiendo el ZIP para buscarle
    # otra opción (la llamada ya le falló) ni cuando la persona dice que ya lo resolvió.
    fuera_de_servicio = bool(FUERA_USA_RE.search(norm) or SIN_SERVICIO_RESP_RE.search(normalize_text(reply)))
    pidiendo_zip      = False  # 2026-12-09: ya no se pide el ZIP por falla; se invita a reintentar
    ya_resuelto       = bool(YA_RESUELTO_RE.search(norm) or (es_pl and plumbing.YA_RESUELTO_RE.search(norm)))
    sin_boton         = fuera_de_servicio or pidiendo_zip or ya_resuelto

    return {
        "response":     reply,
        "action":       action,
        "detected_zip": detected_zip,
        "language":     final_lang,
        "tags":         tags,
        "no_conecta":   no_conecta,
        **_extra_zona(req.subscriber_id, zip_verificado, final_lang),
        # Respondió a «¿te recuerdo mañana?» con sí, o a «¿a qué hora te queda mejor?» con mañana:
        # solo queda el recordatorio del día siguiente.
        "solo_manana":  bool(last_assistant_msg and (
            (re.search(r"recuerde ma[nñ]ana|remind you tomorrow", last_assistant_msg, re.I)
             and re.match(r"[\W_]*(s[ií]|si+|ok|okay|dale|claro|por favor|yes|yeah|sure|please)\b", norm, re.I))
            or (re.search(r"mejor llamar|best for you to call|llamarnos hoy|call us today", last_assistant_msg, re.I)
                and re.match(r"[\W_]*(ma[nñ]ana|tomorrow)\b", norm, re.I)))),
        # Dijo que ya no lo necesita: se cortan los recordatorios.
        "sin_interes":  bool(last_assistant_msg and re.search(r"botones:", last_assistant_msg)
                             and re.match(r"[\W_]*(ya encontr|ya no|no,? gracias|ya tengo|found one|no,? thanks|"
                                          r"no longer|already (found|have)|all fixed|it'?s fixed)", norm, re.I)),
        "language_source": _lang_source,
        "idioma_real":  idioma_real,  # idioma en que escribió la persona (plomería contesta siempre en inglés)
        "nicho":        "plumbing" if es_pl else "dental",
        "abierto":      is_business_hours(nicho=nicho),
        # Para messenger_direct: sin botón ni recordatorios hasta que la persona vuelva a escribir.
        "boton":        not sin_boton,
        "invita_llamar": bool(INVITA_LLAMAR_RE.search(reply or "")),
        # Lo deja para después: la tarjeta dice "te dejo el número para cuando estés listo" (no "LLAMA AHORA").
        "diferido":     "lejos" if diferido_lejos else "cerca" if diferido_cerca else "",
        "motivo_sin_boton": ("fuera_de_servicio" if fuera_de_servicio else "pidiendo_zip" if pidiendo_zip
                             else "ya_resuelto" if ya_resuelto else ""),
    }


# ── Moderación de comentarios (2026-12-16) ───────────────────────────────────
MODERAR_PROMPT = """You moderate public comments on Facebook ads of a home-services / dental referral business
(the ad says to call or message us). Decide if a comment should be HIDDEN so it does not distract other people.

HIDE ("ocultar") when the comment is:
- insulting, offensive, profanity, hateful, sexual or harassing;
- mocking or trolling the ad or the person in it (jokes, "scam", "fake", "AI", "bot", "lol" ridicule, memes);
- flirting or comments about the woman's looks;
- spam, links, self-promotion, other businesses or competitors, crypto, giveaways;
- political, religious or completely unrelated topics;
- saying they are not interested, complaining about seeing the ad, or negative with no service request.

KEEP ("mantener") when the comment:
- asks a question about the service, price, area, schedule, language or how to contact;
- describes a problem they have or says they need help / are interested ("info", "yes", "me", "how much");
- tags a friend or family member (sharing), or is positive / thankful;
- is unclear or neutral. When in doubt, KEEP.

Reply with JSON only: {"accion": "ocultar" or "mantener", "motivo": "<max 6 words>"}"""


def moderar_comentario(texto: str) -> dict:
    """Decide si un comentario de anuncio se oculta. Ante cualquier duda o error: mantener."""
    t = (texto or "").strip()
    if not t:
        return {"accion": "mantener", "motivo": "sin texto"}
    try:
        r = _client.messages.create(model="claude-haiku-4-5-20251001", max_tokens=60, system=MODERAR_PROMPT,
                                    messages=[{"role": "user", "content": t[:600]}])
        log_tokens(r.usage.input_tokens, r.usage.output_tokens)
        m = re.search(r"\{.*\}", r.content[0].text, re.S)
        d = json.loads(m.group(0)) if m else {}
        if d.get("accion") == "ocultar":
            return {"accion": "ocultar", "motivo": str(d.get("motivo") or "")[:60]}
    except Exception as e:
        print(f"[moderar] error: {type(e).__name__}", flush=True)
    return {"accion": "mantener", "motivo": ""}


# Messenger directo (sin ManyChat) — ver manychat/messenger_direct.py
try:
    from manychat import messenger_direct  # noqa: E402  (uvicorn manychat.main:app)
except ImportError:
    import messenger_direct  # noqa: E402
messenger_direct.configurar(responder=responder, chat_request=ChatRequest, get_conn=get_conn,
                            detectar_idioma=detect_language, abierto=is_business_hours,
                            proxima_apertura=get_next_open_label, aviso_feriado=aviso_feriado,
                            es_baja=is_opt_out,
                            sin_respuesta=lambda t: bool(NO_ANSWER_RE.search(normalize_text(t))),
                            moderar=moderar_comentario,
                            recordatorio_zip=lambda sub, lang: cobertura.recordatorio(get_conn, sub, lang)
                            if cobertura.modo() == "on" else None)
app.include_router(messenger_direct.router)
try:
    from manychat import landing_hvac  # noqa: E402
except ImportError:
    import landing_hvac  # noqa: E402
app.include_router(landing_hvac.router)

# Revisión periódica del bot (la consume monitoring/messenger_review.py, L-M-V)
try:
    from manychat import revision as revision_bot
except ImportError:
    import revision as revision_bot
app.include_router(revision_bot.router)

try:
    from manychat import gastos
except ImportError:
    import gastos
gastos.configurar(get_conn=get_conn, base_url="https://" + (os.environ.get("RAILWAY_PUBLIC_DOMAIN")
                                                            or "royalspace-automations-production.up.railway.app"))
app.include_router(gastos.router)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/billing/ping")
async def billing_ping() -> dict:
    return {"status": "ok", "version": "aa78697", "billing_routes": True}


@app.get("/stats")
async def stats(request: Request, date: str = "") -> JSONResponse:
    if STATS_API_KEY:
        key = request.headers.get("X-Api-Key", "") or request.query_params.get("key", "")
        if key != STATS_API_KEY:
            raise HTTPException(status_code=401, detail="unauthorized")
    now   = datetime.now(timezone.utc)
    today = date if date else now.strftime("%Y-%m-%d")
    month = today[:7]  # YYYY-MM
    with get_conn() as conn:
        def q(sql, *args):
            return conn.execute(sql, args).fetchone()[0] or 0

        msgs_today   = q("SELECT COUNT(*) FROM messages WHERE role='user' AND created_at LIKE ?", f"{today}%")
        msgs_month   = q("SELECT COUNT(*) FROM messages WHERE role='user' AND created_at LIKE ?", f"{month}%")
        convs_today  = q("SELECT COUNT(DISTINCT subscriber_id) FROM messages WHERE role='user' AND created_at LIKE ?", f"{today}%")
        convs_month  = q("SELECT COUNT(DISTINCT subscriber_id) FROM messages WHERE role='user' AND created_at LIKE ?", f"{month}%")
        cost_today   = q("SELECT COALESCE(SUM(cost_usd),0) FROM token_log WHERE created_at LIKE ?", f"{today}%")
        cost_month   = q("SELECT COALESCE(SUM(cost_usd),0) FROM token_log WHERE created_at LIKE ?", f"{month}%")
        tok_in_month    = q("SELECT COALESCE(SUM(input_tokens),0) FROM token_log WHERE created_at LIKE ?", f"{month}%")
        tok_out_month   = q("SELECT COALESCE(SUM(output_tokens),0) FROM token_log WHERE created_at LIKE ?", f"{month}%")
        cache_read_month= q("SELECT COALESCE(SUM(cache_read_tokens),0) FROM token_log WHERE created_at LIKE ?", f"{month}%")

    return JSONResponse({
        "date": today,
        "messages_today":           msgs_today,
        "messages_month":           msgs_month,
        "conversations_today":      convs_today,
        "conversations_month":      convs_month,
        "cost_today_usd":           round(cost_today, 4),
        "cost_month_usd":           round(cost_month, 4),
        "tokens_in_month":          tok_in_month,
        "tokens_out_month":         tok_out_month,
        "cache_read_tokens_month":  cache_read_month,
    })


# ── Ringba → Meta Conversions API ─────────────────────────────────────────────

def _log_ringba_event(
    phone_last4: str,
    status: str,
    events_received: int = 0,
    meta_error: str = "",
    payload_keys: str = "",
) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO ringba_events (phone_last4, status, events_received, meta_error, payload_keys)"
            " VALUES (?,?,?,?,?)",
            (phone_last4, status, events_received, meta_error, payload_keys),
        )


def _hash_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        digits = "1" + digits
    return hashlib.sha256(digits.encode()).hexdigest()


def _extract_phone(payload: dict) -> str:
    for key in ("CallerId", "caller_id", "ANI", "InboundCallId", "Number", "caller_number", "phone"):
        val = str(payload.get(key, "")).strip()
        if val and len(re.sub(r"\D", "", val)) >= 10:
            return val
    return ""


@app.post("/ringba/webhook")
async def ringba_webhook(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    keys_str = ",".join(payload.keys())
    token_received = request.query_params.get("token", "")
    print(f"[Ringba] Webhook received — keys: {keys_str}, token_ok: {token_received == RINGBA_WEBHOOK_SECRET or not RINGBA_WEBHOOK_SECRET}")

    if RINGBA_WEBHOOK_SECRET and token_received != RINGBA_WEBHOOK_SECRET:
        _log_ringba_event("", "unauthorized", meta_error="token_mismatch", payload_keys=keys_str)
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    if not META_PIXEL_ID or not META_CONVERSIONS_TOKEN:
        print("[Ringba] META_PIXEL_ID or META_CONVERSIONS_TOKEN not set — skipping")
        _log_ringba_event("", "skipped", meta_error="meta not configured", payload_keys=keys_str)
        return JSONResponse({"status": "skipped", "reason": "meta not configured"})

    phone = _extract_phone(payload)
    if not phone:
        # Log the raw CallerID value to diagnose what Ringba actually sends
        raw_caller = str(payload.get("CallerId") or payload.get("caller_id") or payload.get("ANI") or "")[:80]
        debug_msg = f"no phone found. keys={keys_str} | CallerId={raw_caller!r}"
        print(f"[Ringba] {debug_msg}")
        _log_ringba_event("", "skipped", meta_error=debug_msg, payload_keys=keys_str)
        return JSONResponse({"status": "skipped", "reason": "no phone found"})

    phone_last4 = phone[-4:]
    meta_version = os.environ.get("META_API_VERSION") or "v25.0"
    url = f"https://graph.facebook.com/{meta_version}/{META_PIXEL_ID}/events"

    event_data: dict = {
        "event_name": "Lead",
        "event_time": int(_time.time()),
        "action_source": "phone_call",
        "user_data": {"ph": [_hash_phone(phone)]},
    }
    body: dict = {"data": [event_data]}
    test_code = os.environ.get("META_TEST_EVENT_CODE", "")
    if test_code:
        body["test_event_code"] = test_code

    try:
        resp = http_requests.post(
            url,
            params={"access_token": META_CONVERSIONS_TOKEN},
            json=body,
            timeout=10,
        )
        resp.raise_for_status()
        events_received = resp.json().get("events_received", 0)
        print(f"[Ringba] Meta received {events_received} event(s) for ...{phone_last4}")
        _log_ringba_event(phone_last4, "ok", events_received=events_received, payload_keys=keys_str)
        return JSONResponse({"status": "ok", "events_received": events_received})
    except Exception as e:
        err = str(e)
        print(f"[Ringba] Meta Conversions API error: {err}")
        _log_ringba_event(phone_last4, "error", meta_error=err[:500], payload_keys=keys_str)
        return JSONResponse({"status": "error", "detail": err}, status_code=500)


@app.get("/ringba/stats")
async def ringba_stats(request: Request) -> JSONResponse:
    if STATS_API_KEY:
        key = request.headers.get("X-Api-Key", "") or request.query_params.get("key", "")
        if key != STATS_API_KEY:
            raise HTTPException(status_code=401, detail="unauthorized")
    now      = datetime.now(timezone.utc)
    today    = now.strftime("%Y-%m-%d")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")

    with get_conn() as conn:
        def q(sql, *args):
            return conn.execute(sql, args).fetchone()[0] or 0

        total      = q("SELECT COUNT(*) FROM ringba_events")
        total_ok   = q("SELECT COUNT(*) FROM ringba_events WHERE status='ok'")
        today_tot  = q("SELECT COUNT(*) FROM ringba_events WHERE created_at LIKE ?", f"{today}%")
        today_ok   = q("SELECT COUNT(*) FROM ringba_events WHERE status='ok' AND created_at LIKE ?", f"{today}%")
        week_tot   = q("SELECT COUNT(*) FROM ringba_events WHERE date(created_at) >= ?", week_ago)
        week_ok    = q("SELECT COUNT(*) FROM ringba_events WHERE status='ok' AND date(created_at) >= ?", week_ago)

        last_row = conn.execute(
            "SELECT created_at, phone_last4, status, events_received, meta_error"
            " FROM ringba_events ORDER BY created_at DESC LIMIT 1"
        ).fetchone()

        recent = conn.execute(
            "SELECT created_at, phone_last4, status, events_received, meta_error, payload_keys"
            " FROM ringba_events ORDER BY created_at DESC LIMIT 20"
        ).fetchall()

    # Check Meta pixel last_fired_time using META_ACCESS_TOKEN (ads_read)
    meta_pixel: dict = {}
    read_token = os.environ.get("META_ACCESS_TOKEN", "")
    if META_PIXEL_ID and read_token:
        try:
            mv = os.environ.get("META_API_VERSION") or "v25.0"
            pr = http_requests.get(
                f"https://graph.facebook.com/{mv}/{META_PIXEL_ID}",
                params={"fields": "id,name,last_fired_time", "access_token": read_token},
                timeout=10,
            )
            meta_pixel = pr.json() if pr.ok else {"error": pr.text[:300]}
        except Exception as ex:
            meta_pixel = {"error": str(ex)}
    else:
        meta_pixel = {"configured": False}

    return JSONResponse({
        "all_time":    {"total": total,     "ok": total_ok},
        "today":       {"total": today_tot, "ok": today_ok},
        "last_7_days": {"total": week_tot,  "ok": week_ok},
        "last_event":  dict(last_row) if last_row else None,
        "recent_20":   [dict(r) for r in recent],
        "meta_pixel":  meta_pixel,
    })


_LOGIN_PAGE = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Royalspace — Acceso</title>
<script src="https://cdn.tailwindcss.com"></script>
<style>
  body {{ background: #0f0f1a; }}
  input[type=password] {{ letter-spacing: 0.3em; }}
</style>
</head>
<body class="min-h-screen flex items-center justify-center">
  <div style="background:#1a1a2e;border:1px solid #2d2d4e;border-radius:16px;padding:40px 48px;width:360px;">
    <div style="text-align:center;margin-bottom:28px;">
      <p style="color:#e2e8f0;font-size:1.4rem;font-weight:700;font-family:sans-serif;">Royalspace</p>
      <p style="color:#6b7280;font-size:0.85rem;font-family:sans-serif;margin-top:4px;">Billing Dashboard</p>
    </div>
    <form method="POST" action="/billing/login">
      <div style="margin-bottom:16px;">
        <label style="color:#9ca3af;font-size:0.8rem;font-family:sans-serif;display:block;margin-bottom:6px;">PIN de acceso</label>
        <input type="password" name="pin" autofocus autocomplete="off"
          style="width:100%;padding:12px 14px;background:#0f0f1a;border:1px solid #374151;border-radius:8px;color:#e2e8f0;font-size:1.1rem;outline:none;box-sizing:border-box;"
          placeholder="••••••">
      </div>
      {error}
      <button type="submit"
        style="width:100%;padding:12px;background:#4f46e5;border:none;border-radius:8px;color:white;font-size:0.95rem;font-family:sans-serif;cursor:pointer;margin-top:4px;">
        Entrar
      </button>
    </form>
  </div>
</body>
</html>"""


def _check_session(request) -> bool:
    """Verifica que la cookie de sesión sea válida."""
    expected = os.environ.get("BILLING_DASHBOARD_TOKEN", "")
    if not expected:
        return False
    session = request.cookies.get("billing_session", "")
    return bool(session) and session == expected


@app.get("/billing/login")
async def billing_login_page() -> object:
    from fastapi.responses import HTMLResponse
    return HTMLResponse(_LOGIN_PAGE.format(error=""))


@app.post("/billing/login")
async def billing_login(request: Request) -> object:
    from fastapi.responses import HTMLResponse, RedirectResponse
    form    = await request.form()
    pin     = (form.get("pin") or "").strip()
    expected = os.environ.get("BILLING_DASHBOARD_TOKEN", "")
    if pin and expected and pin == expected:
        response = RedirectResponse(url="/billing", status_code=303)
        response.set_cookie(
            key="billing_session",
            value=expected,
            httponly=True,
            samesite="lax",
            max_age=8 * 3600,  # 8 horas
        )
        return response
    error_html = '<p style="color:#f87171;font-size:0.82rem;font-family:sans-serif;margin-bottom:12px;">PIN incorrecto. Intenta de nuevo.</p>'
    return HTMLResponse(_LOGIN_PAGE.format(error=error_html), status_code=401)


@app.get("/billing/logout")
async def billing_logout() -> object:
    from fastapi.responses import RedirectResponse
    response = RedirectResponse(url="/billing/login", status_code=303)
    response.delete_cookie("billing_session")
    return response


@app.get("/billing")
async def billing_dashboard(request: Request) -> object:
    """
    Billing Dashboard — reads DASHBOARD_* tabs from Google Sheets.
    Protected by PIN login + session cookie.
    """
    from fastapi.responses import HTMLResponse, RedirectResponse

    if not _check_session(request):
        return RedirectResponse(url="/billing/login", status_code=303)

    creds_json      = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
    spreadsheet_id  = os.environ.get("BILLING_SPREADSHEET_ID", "")

    summary_rows: list[list] = []
    buyers_rows:  list[list] = []
    invoice_rows: list[list] = []
    sheets_error: str = ""

    if not creds_json:
        sheets_error = "GOOGLE_SERVICE_ACCOUNT_JSON no está configurado en Railway."
    elif not spreadsheet_id:
        sheets_error = "BILLING_SPREADSHEET_ID no está configurado en Railway."
    else:
        try:
            import json as _json
            import gspread
            from google.oauth2.service_account import Credentials

            _scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
            _creds  = Credentials.from_service_account_info(_json.loads(creds_json), scopes=_scopes)
            _gc     = gspread.authorize(_creds)
            _ss     = _gc.open_by_key(spreadsheet_id)

            def _read_tab(name):
                try:
                    return _ss.worksheet(name).get_all_values()
                except Exception as tab_err:
                    return [["_tab_error", str(tab_err)]]

            summary_rows = _read_tab("DASHBOARD_SUMMARY")
            buyers_rows  = _read_tab("DASHBOARD_BUYERS")
            invoice_rows = _read_tab("DASHBOARD_INVOICES")
        except Exception as e:
            sheets_error = str(e)

    def _kv(rows, key):
        for r in rows[1:]:
            if r and r[0] == key:
                return r[1] if len(r) > 1 else ""
        return "$0.00"

    facturado  = _kv(summary_rows, "Total Facturado 2026")
    cobrado    = _kv(summary_rows, "Total Cobrado")
    pendiente  = _kv(summary_rows, "Total Pendiente")
    vencido    = _kv(summary_rows, "Total Vencido")
    x_facturar = _kv(summary_rows, "Revenue por Facturar")
    updated_at = summary_rows[1][2] if len(summary_rows) > 1 and len(summary_rows[1]) > 2 else ""

    def _table(rows):
        if not rows:
            return "<p class='text-gray-500 text-sm'>Sin datos</p>"
        html = "<table class='w-full text-sm'>"
        html += "<thead><tr>"
        for h in rows[0]:
            html += f"<th class='text-left px-3 py-2 text-gray-400 font-semibold border-b border-gray-700'>{h}</th>"
        html += "</tr></thead><tbody>"
        for row in rows[1:]:
            estado = row[6].strip().upper() if len(row) > 6 else ""
            if estado == "VENCIDO":
                bg = "bg-red-900/30"
            elif estado == "PENDIENTE":
                bg = "bg-yellow-900/20"
            else:
                bg = "hover:bg-gray-800/50"
            html += f"<tr class='{bg} transition-colors'>"
            for i, cell in enumerate(row):
                align = "text-right" if cell.startswith("$") else "text-left"
                html += f"<td class='px-3 py-2 {align} border-b border-gray-800/50'>{cell}</td>"
            html += "</tr>"
        html += "</tbody></table>"
        return html

    buyers_table  = _table(buyers_rows)
    invoice_table = _table(invoice_rows)
    error_banner  = (
        f'<div style="background:#7f1d1d;border:1px solid #ef4444;border-radius:8px;'
        f'padding:12px 16px;margin-bottom:24px;color:#fca5a5;font-size:0.85rem;">'
        f'⚠️ Error cargando datos: {sheets_error}</div>'
    ) if sheets_error else ""

    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Royalspace — Billing Dashboard</title>
<script src="https://cdn.tailwindcss.com"></script>
<style>
  body {{ background: #0f0f1a; color: #e2e8f0; font-family: 'Inter', sans-serif; }}
  .card {{ background: #1a1a2e; border: 1px solid #2d2d4e; border-radius: 12px; }}
  .kpi-val {{ font-size: 1.8rem; font-weight: 700; }}
</style>
</head>
<body class="min-h-screen p-6">

  <!-- Header -->
  <div class="flex items-center justify-between mb-8">
    <div>
      <h1 class="text-2xl font-bold text-white">Royalspace <span class="text-indigo-400">/ Billing</span></h1>
      <p class="text-gray-500 text-sm mt-1">Dashboard de facturación en tiempo real</p>
    </div>
    <div class="text-right">
      <p class="text-gray-500 text-xs">Actualizado</p>
      <p class="text-gray-300 text-sm font-medium">{updated_at}</p>
      <a href="/billing/logout" class="text-xs text-gray-600 hover:text-gray-400 mt-1 block">Cerrar sesión</a>
    </div>
  </div>

  {error_banner}
  <!-- KPI Cards -->
  <div class="grid grid-cols-2 md:grid-cols-5 gap-4 mb-8">
    <div class="card p-4">
      <p class="text-gray-400 text-xs mb-1">Total Facturado</p>
      <p class="kpi-val text-white">{facturado}</p>
    </div>
    <div class="card p-4">
      <p class="text-gray-400 text-xs mb-1">Cobrado</p>
      <p class="kpi-val text-green-400">{cobrado}</p>
    </div>
    <div class="card p-4">
      <p class="text-gray-400 text-xs mb-1">Pendiente</p>
      <p class="kpi-val text-yellow-400">{pendiente}</p>
    </div>
    <div class="card p-4">
      <p class="text-gray-400 text-xs mb-1">Vencido</p>
      <p class="kpi-val text-red-400">{vencido}</p>
    </div>
    <div class="card p-4">
      <p class="text-gray-400 text-xs mb-1">Por Facturar</p>
      <p class="kpi-val text-indigo-400">{x_facturar}</p>
    </div>
  </div>

  <!-- Buyers Table -->
  <div class="card p-5 mb-6">
    <h2 class="text-white font-semibold mb-4">Resumen por Buyer</h2>
    <div class="overflow-x-auto">
      {buyers_table}
    </div>
  </div>

  <!-- Active Invoices -->
  <div class="card p-5">
    <h2 class="text-white font-semibold mb-4">Facturas Activas
      <span class="text-xs text-gray-500 font-normal ml-2">(PENDIENTE + VENCIDO)</span>
    </h2>
    <div class="overflow-x-auto">
      {invoice_table}
    </div>
  </div>

</body>
</html>"""

    return HTMLResponse(html)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port)
