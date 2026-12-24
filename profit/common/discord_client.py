"""
Discord webhook sender — Royalspace 2026
"""
import os
import sys

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from dias_libres import avisos_en_pausa  # noqa: E402

MAX_LENGTH = 1900


def send(webhook: str, message: str) -> None:
    """Envía un mensaje a un webhook de Discord. Trunca si supera 1900 caracteres."""
    if not webhook or not webhook.strip():
        raise ValueError("Webhook de Discord vacío")
    if avisos_en_pausa():
        print("[Discord] Día libre: aviso no enviado.")
        return
    if len(message) > MAX_LENGTH:
        message = message[:MAX_LENGTH] + "\n..."
    try:
        resp = requests.post(webhook, json={"content": message}, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as e:
        raise RuntimeError("Discord webhook request failed") from e
