"""Opt-in health alert detail for the existing Telegram polling application."""

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from telegram import Message
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler

from health_snapshot import ADVISORIES, UNCERTAINTY, read_snapshot, valid_recipient_id

CALLBACK = re.compile(r"health:v1:([0-9a-f]{32}):(analysis|commands|report)")
DENIED = "이 버튼을 사용할 수 없습니다."
UNAVAILABLE = "점검 상세 정보를 불러올 수 없습니다."
NO_ANALYSIS = "LLM 상세 분석을 사용할 수 없습니다."
BUSY = "잠시 후 다시 눌러 주세요."
READ_TIMEOUT = 2
TELEGRAM_TIMEOUT = 5
LABELS = {
    "evidence": "근거",
    "causes": "원인 후보",
    "recommendations": "권장 조치",
    "caveats": "주의사항",
}


@dataclass(frozen=True)
class SnapshotConfig:
    directory: str
    writer_uid: int
    recipient_id: int

    @classmethod
    def from_env(cls):
        if os.getenv("HEALTH_ALERT_CALLBACKS") != "1" or not hasattr(os, "O_PATH"):
            return None
        directory = os.getenv("HEALTH_ALERT_SNAPSHOT_DIR", "")
        uid = os.getenv("HEALTH_ALERT_WRITER_UID", "")
        chat_id = os.getenv("HEALTH_ALERT_CHAT_ID", "")
        allowed = os.getenv("ALLOWED_TELEGRAM_USER_IDS", "").split(",")
        allowed = [value.strip() for value in allowed]
        path = Path(directory)
        if (
            path.anchor != "/"
            or len(path.parts) < 3
            or ".." in path.parts
            or "\0" in directory
            or not re.fullmatch(r"0|[1-9][0-9]{0,9}", uid)
            or int(uid) >= 2**32 - 1
            or not all(valid_recipient_id(value) for value in allowed)
            or chat_id not in allowed
        ):
            return None
        return cls(directory, int(uid), int(chat_id))


def _authorized(query, bot_id: int, recipient_id: int) -> bool:
    message = query.message
    return (
        isinstance(message, Message)
        and message.is_accessible
        and query.inline_message_id is None
        and query.from_user.id == recipient_id
        and message.chat.type == ChatType.PRIVATE
        and message.chat.id == recipient_id
        and message.from_user is not None
        and message.from_user.is_bot
        and message.from_user.id == bot_id
        and message.forward_origin is None
        and not message.is_automatic_forward
        and message.reply_markup is not None
        and any(
            button.callback_data == query.data
            for row in message.reply_markup.inline_keyboard
            for button in row
        )
    )


def _render(record: dict, section: str) -> str:
    if section == "report":
        return f"점검 결과\n{record['report']}"
    detail = record["analysis"]
    if detail is None:
        return NO_ANALYSIS
    if section == "commands":
        commands = "\n".join(detail["verification_commands"])
        return (
            f"확인 명령어 (수동 확인용)\n{commands or '제안된 확인 명령어가 없습니다.'}"
        )
    header = [
        "LLM 상세 분석 (추정)",
        f"조치 의견 · {ADVISORIES[detail['advisory']]}",
        f"불확실성 · {UNCERTAINTY[detail['uncertainty']]}",
    ]
    for key, label in LABELS.items():
        header.extend(f"{label} · {item}" for item in detail[key])
    return "\n".join(header)


def _read_section(config: SnapshotConfig, snapshot_id: str, section: str) -> str:
    try:
        record = read_snapshot(
            config.directory,
            snapshot_id,
            writer_uid=config.writer_uid,
            recipient_id=config.recipient_id,
        )
        return _render(record, section)
    except (OSError, ValueError, RecursionError):
        return UNAVAILABLE


def register_health_callbacks(app, split_text) -> None:
    config = SnapshotConfig.from_env()
    if config is None:
        return

    active = False
    next_request = 0.0
    read_task = None

    async def handle(update, context):
        nonlocal active, next_request, read_task
        query = update.callback_query
        match = CALLBACK.fullmatch(query.data) if isinstance(query.data, str) else None
        acquired = False
        try:
            if match is None or not _authorized(
                query, context.bot.id, config.recipient_id
            ):
                await asyncio.wait_for(query.answer(DENIED), TELEGRAM_TIMEOUT)
                return

            reader_busy = read_task is not None and not read_task.done()
            if active or reader_busy or monotonic() < next_request:
                await asyncio.wait_for(query.answer(BUSY), TELEGRAM_TIMEOUT)
                return

            active = acquired = True
            await asyncio.wait_for(query.answer(), TELEGRAM_TIMEOUT)
            snapshot_id, section = match.groups()
            read_task = asyncio.create_task(
                asyncio.to_thread(_read_section, config, snapshot_id, section)
            )
            try:
                # Keep the slot occupied if the local filesystem stalls past the timeout.
                text = await asyncio.wait_for(asyncio.shield(read_task), READ_TIMEOUT)
            except TimeoutError:
                text = UNAVAILABLE
            # 2,000 code points also fit Telegram's limit for UTF-16 surrogate pairs.
            for chunk in split_text(text, limit=2_000):
                await asyncio.wait_for(
                    context.bot.send_message(
                        chat_id=config.recipient_id,
                        text=chunk,
                        parse_mode=None,
                        disable_web_page_preview=True,
                    ),
                    TELEGRAM_TIMEOUT,
                )
        except (TelegramError, TimeoutError):
            return
        finally:
            if acquired:
                next_request = monotonic() + 1
                active = False

    app.add_handler(CallbackQueryHandler(handle, pattern=r"\Ahealth:", block=False))
