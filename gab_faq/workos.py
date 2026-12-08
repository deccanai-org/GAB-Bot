"""Async client for the Work OS "Discord doubts" API (contract: the Discord bot integration
doc in the Work OS repo's docs/).

This bot reaches Work OS only through these calls, over HTTPS with a service-account key sent as
`Authorization: Bearer <key>`. The key is never logged or put in an error message. Every call has a
5 second timeout and is retried a bounded number of times on a timeout, a connection error or a 5xx
(never on a 4xx). A failure raises WorkOSError; callers decide what to fall back to.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

import aiohttp

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 5.0
RETRIES = 2  # extra attempts after the first
BACKOFF_SECONDS = 0.5
DOWN_SECONDS = 30.0  # after a failed call, latency-sensitive callers skip Work OS for this long


REASON_RE = re.compile(r"[a-z_]{1,40}")  # error codes such as not_linked, wrong_bot


class WorkOSError(Exception):
    """A Work OS call failed. The message never contains the key or the response body; `reason` is
    the short error code Work OS gave on a 4xx (not_linked, not_eligible, not_registered, wrong_bot...)."""

    def __init__(self, message: str, status: int | None = None, reason: str | None = None):
        super().__init__(message)
        self.status = status
        self.reason = reason


def _reason(data) -> str | None:
    if isinstance(data, dict):
        data = data.get("reason") or _reason(data.get("detail"))
    return data if isinstance(data, str) and REASON_RE.fullmatch(data) else None


class WorkOSClient:
    def __init__(
        self,
        api_base: str,
        api_key: str,
        *,
        session: aiohttp.ClientSession | None = None,
        retries: int = RETRIES,
        backoff: float = BACKOFF_SECONDS,
        clock=time.monotonic,
    ):
        self.api_base = api_base.rstrip("/")
        self._api_key = api_key
        self._session = session
        self._owns_session = session is None
        self.retries = retries
        self.backoff = backoff
        self.clock = clock
        self._down_until = 0.0

    def __repr__(self) -> str:
        return f"WorkOSClient({self.api_base!r})"

    @property
    def down(self) -> bool:
        """True shortly after a call failed: don't make a caller wait on a Work OS that's down."""
        return self.clock() < self._down_until

    async def close(self) -> None:
        if self._session is not None and self._owns_session:
            await self._session.close()
        self._session = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params=None,
        body=None,
        timeout=TIMEOUT_SECONDS,
        retries=None,
    ):
        if self._session is None:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        attempts = 1 + (self.retries if retries is None else retries)
        error = "failed"
        status = None
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(self.backoff * attempt)
            try:
                async with self._session.request(
                    method,
                    self.api_base + path,
                    params=params,
                    json=body,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as response:
                    status = response.status
                    if status >= 500:
                        error = f"HTTP {status}"
                        continue  # retry
                    if status >= 400:
                        self._down_until = 0.0
                        try:
                            reason = _reason(await response.json(content_type=None))
                        except (ValueError, aiohttp.ClientError):
                            reason = None
                        raise WorkOSError(
                            f"{method} {path} -> HTTP {status}"
                            + (f" ({reason})" if reason else ""),
                            status,
                            reason,
                        )
                    self._down_until = 0.0
                    return await response.json(content_type=None) if status != 204 else None
            except asyncio.TimeoutError:
                error = "timed out"
            except aiohttp.ClientError as e:
                error = type(e).__name__
            except ValueError:  # the body wasn't JSON
                raise WorkOSError(f"{method} {path} -> unreadable response", status) from None
        self._down_until = self.clock() + DOWN_SECONDS
        raise WorkOSError(f"{method} {path} {error} after {attempts} attempt(s)", status)

    # --- the routes in the contract ---

    async def channels(self) -> list[dict]:
        return await self._request("GET", "/discord/channels")

    async def create_doubt(self, payload: dict) -> dict:
        return await self._request("POST", "/discord/doubts", body=payload)

    async def post_event(
        self, doubt_id: str, kind: str, actor_discord_id: str, detail: dict | None = None
    ) -> dict | None:
        body = {"kind": kind, "actor_discord_id": str(actor_discord_id)}
        if detail:
            body["detail"] = detail
        return await self._request("POST", f"/discord/doubts/{doubt_id}/events", body=body)

    async def known_channels(self, channels: list[dict], bot_user_id=None) -> None:
        """Replace the list of channels this bot can see (the Work OS channel picker reads it)."""
        body = {"channels": channels}
        if bot_user_id:
            body["bot_user_id"] = str(bot_user_id)
        await self._request("PUT", "/discord/known-channels", body=body)

    async def faq_documents(self, body: dict) -> None:
        """Replace the list of knowledge documents this bot serves (Work OS shows and manages them)."""
        await self._request("PUT", "/discord/faq-documents", body=body)

    async def categories(self) -> dict:
        return await self._request("GET", "/discord/categories")

    async def doubt_context(self, params: dict) -> dict:
        # No retries: it sits in front of every follow-up answer.
        return await self._request("GET", "/discord/doubts/context", params=params, retries=0)

    async def faq_answer(self, body: dict) -> dict:
        return await self._request("POST", "/discord/faq-answers", body=body)

    async def faq_feedback(self, body: dict) -> dict:
        return await self._request("POST", "/discord/faq-answers/feedback", body=body)

    async def classify_doubt(self, doubt_id: str, classification: dict) -> dict:
        return await self._request(
            "POST", f"/discord/doubts/{doubt_id}/classification", body=classification
        )

    async def on_duty(self, channel_id: str, lane: str, timeout: float = TIMEOUT_SECONDS) -> dict:
        # No retries: this one sits on the staff-card path, so a slow Work OS must not stall it.
        return await self._request(
            "GET",
            "/discord/on-duty",
            params={"channel_id": str(channel_id), "lane": lane},
            timeout=timeout,
            retries=0,
        )

    async def outbox(self, after, limit: int = 50) -> dict:
        params = {"limit": limit}
        if after is not None:
            params["after"] = after
        return await self._request("GET", "/discord/outbox", params=params)

    async def clock_link(self, discord_user_id, action: str) -> dict:
        """A one-use link that opens the Work OS clock page: action is "in", "resume" or "out"."""
        return await self._request(
            "POST",
            "/discord/clock-links",
            body={"discord_user_id": str(discord_user_id), "action": action},
        )

    async def clock_pause(self, discord_user_id) -> dict | None:
        # No retries: a repeated pause could be applied twice.
        return await self._request(
            "POST",
            "/discord/clock/pause",
            body={"discord_user_id": str(discord_user_id)},
            retries=0,
        )

    async def ack(self, delivered: list, failed: list[dict]) -> dict | None:
        return await self._request(
            "POST", "/discord/outbox/ack", body={"delivered": delivered, "failed": failed}
        )
