"""Создание HTTP-сессии aiogram с обходом блокировок Telegram.

Варианты (в порядке приоритета):
1. PROXY_URL задан -> трафик идёт через SOCKS5/SOCKS4/HTTP прокси
   (приватные, внешние публичные или платные резидентные).
2. PROXY_URL пуст, TELEGRAM_IP_FALLBACK=true -> api.telegram.org резолвится
   напрямую в IP из TELEGRAM_IPS (обход DNS-блокировок). TLS остаётся штатным:
   SNI и проверка сертификата идут по имени api.telegram.org — подменяется
   только этап DNS-резолва.
"""

from __future__ import annotations

import socket

import aiohttp
from aiogram.client.session.aiohttp import AiohttpSession
from loguru import logger

TELEGRAM_HOST = "api.telegram.org"


class _TelegramIPResolver(aiohttp.abc.AbstractResolver):
    """Резолвер: api.telegram.org -> пул реальных IP, остальное — как обычно."""

    def __init__(self, ips: list[str]) -> None:
        self._ips = [ip for ip in ips if ip]
        # DefaultResolver требует работающий event loop — создаём лениво.
        self._inner: aiohttp.abc.AbstractResolver | None = None

    async def resolve(
        self, hostname: str, port: int = 0, family: int = socket.AF_UNSPEC
    ) -> list[dict[str, object]]:
        if self._inner is None:
            self._inner = aiohttp.resolver.DefaultResolver()
        if hostname.lower() == TELEGRAM_HOST and self._ips:
            hosts: list[dict[str, object]] = []
            for ip in self._ips:
                try:
                    hosts.extend(
                        await self._inner.resolve(ip, port=port, family=family)
                    )
                except OSError:
                    continue
            if hosts:
                return hosts
        return await self._inner.resolve(hostname, port=port, family=family)

    async def close(self) -> None:
        if self._inner is not None:
            await self._inner.close()


def build_session(proxy_url: str, *, ip_fallback: bool, telegram_ips: list[str]):
    """Собирает session для Bot(..., session=...) либо None (стандартная)."""
    if proxy_url:
        from aiohttp_socks import ProxyConnector

        connector = ProxyConnector.from_url(proxy_url)
        logger.info(f"Сессия через прокси: {proxy_url}")
        return AiohttpSession(proxy_connector=connector)

    if ip_fallback and telegram_ips:
        logger.info(
            f"Прямое подключение к api.telegram.org по IP "
            f"(обход DNS-блокировки): {', '.join(telegram_ips)}"
        )
        resolver = _TelegramIPResolver(list(telegram_ips))
        session = AiohttpSession()
        # Внутренний атрибут aiogram 3.x: коннектор создаётся как
        # self._connector_type(**self._connector_init). Подменяем тип на
        # фабрику TCPConnector с нашим резолвером.
        session._connector_type = lambda **kwargs: aiohttp.TCPConnector(
            resolver=resolver, **kwargs
        )
        return session

    return None
