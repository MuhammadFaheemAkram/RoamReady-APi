"""
DELIVERING ONE PUSH TO EVERY DEVICE OF ONE TRAVELLER (Phase 4, from DevJourney).

    deliver(db, sender, user_id, title, body, data, collapse_key)
        -> Delivery(devices, sent, failed, removed_tokens)

Keeps the token list healthy on the way (rules in app/core/push.py):
  - a DEAD token (app uninstalled, token expired) is removed from its device
    row at once: devices.push_token = NULL. The row stays (the traveller may
    still be logged in there); the app registers its new token on next start;
  - a TEMPORARY failure (FCM busy) is tried ONCE more, a second later. A
    trip update is worth one retry, not a queue of them: the Activity
    screen has it anyway, and the next window's push will mention it.

Does NOT commit: the caller (the job) commits the token cleanup together
with its own bookkeeping.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.push import PushMessage, PushSender
from app.models import Device

logger = logging.getLogger(__name__)

RETRY_DELAY_SECONDS = 1.0


@dataclass
class Delivery:
    devices: int  # devices with a push token
    sent: int  # accepted by FCM
    failed: int  # refused for good (dead token or configuration problem)
    removed_tokens: int  # dead tokens removed from their devices


async def push_tokens(db: AsyncSession, user_id: uuid.UUID) -> list[str]:
    statement = select(Device.push_token).where(Device.user_id == user_id, Device.push_token.is_not(None))
    return list(await db.scalars(statement))


async def deliver(
    db: AsyncSession,
    sender: PushSender,
    user_id: uuid.UUID,
    title: str,
    body: str,
    data: dict[str, str],
    collapse_key: str | None = None,
    channel_id: str = "trips",
) -> Delivery:
    tokens = await push_tokens(db, user_id)
    if not tokens:
        return Delivery(devices=0, sent=0, failed=0, removed_tokens=0)

    def messages_for(some_tokens: list[str]) -> list[PushMessage]:
        messages = []
        for token in some_tokens:
            messages.append(
                PushMessage(
                    token=token, title=title, body=body, data=data, collapse_key=collapse_key, channel_id=channel_id
                )
            )
        return messages

    results = await sender.send(messages_for(tokens))
    retry_tokens = []
    for result in results:
        if result.retry:
            retry_tokens.append(result.token)
    if retry_tokens:
        await asyncio.sleep(RETRY_DELAY_SECONDS)
        retried = await sender.send(messages_for(retry_tokens))
        kept = []
        for result in results:
            if not result.retry:
                kept.append(result)
        results = kept + retried

    sent = 0
    failed = 0
    dead = []
    for result in results:
        if result.ok:
            sent = sent + 1
            continue
        failed = failed + 1
        if result.dead_token:
            dead.append(result.token)
        else:
            logger.warning("Push to ...%s failed: %s", result.token[-6:], result.error)

    if dead:
        await db.execute(update(Device).where(Device.push_token.in_(dead)).values(push_token=None))
        logger.info("Removed %s dead push token(s) of user %s", len(dead), user_id)
    return Delivery(devices=len(tokens), sent=sent, failed=failed, removed_tokens=len(dead))
