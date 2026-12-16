"""Экранирование текста для HTML-режима Telegram."""

from __future__ import annotations


def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
