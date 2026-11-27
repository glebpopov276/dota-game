# language: Python, file: shared/protocol.py
"""Сетевой протокол: JSON-сообщения, разделённые переводом строки.

Формат одного сообщения:  {"t": "<тип>", "p": {<полезная нагрузка>}}\n
Типы: welcome, state, input, shoot, reset, match_end, ping, pong.
"""
import json


def encode(msg_type: str, payload: dict) -> bytes:
    return (json.dumps({"t": msg_type, "p": payload}) + "\n").encode("utf-8")


def decode(raw: bytes) -> dict:
    return json.loads(raw.decode("utf-8").strip())


def decode_safe(raw: bytes):
    """Как decode, но вместо исключения вернёт None.

   TCP — поток байтов: в буфер может лечь обрезок сообщения или мусор от
    постороннего клиента. Бросать исключение нельзя — оно убьёт поток приёма,
    и игра просто замерла бы без всякого сообщения.
    """
    try:
        msg = decode(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(msg, dict) or "t" not in msg:
        return None
    if not isinstance(msg.get("p", {}), dict):
        return None
    return msg
