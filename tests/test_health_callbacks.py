import asyncio
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Bot, CallbackQuery, Update
from telegram.error import TelegramError

import bot
import health_callbacks
import health_snapshot

RECIPIENT = 12345678
BOT_ID = 1337


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    directory = tmp_path / "alerts"
    directory.mkdir()
    directory.chmod(0o2750)
    fixture = Path(__file__).parent / "fixtures/health_alert_snapshot_v1.json"
    record = json.loads(fixture.read_text(encoding="utf-8"))
    path = directory / f"{record['id']}.json"
    path.write_bytes(fixture.read_bytes())
    path.chmod(0o640)
    settings = {
        "HEALTH_ALERT_CALLBACKS": "1",
        "HEALTH_ALERT_SNAPSHOT_DIR": str(directory),
        "HEALTH_ALERT_WRITER_UID": str(os.geteuid()),
        "HEALTH_ALERT_CHAT_ID": str(RECIPIENT),
        "ALLOWED_TELEGRAM_USER_IDS": f"{RECIPIENT},87654321",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 9, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(health_snapshot, "datetime", Clock)
    return path, record


@pytest.fixture
def receiver(monkeypatch):
    def register():
        app = Mock()
        health_callbacks.register_health_callbacks(app, bot.split_telegram_text)
        return app.add_handler.call_args.args[0]

    handler = register()

    def restart():
        nonlocal handler
        handler = register()

    api = SimpleNamespace(id=BOT_ID, send_message=AsyncMock())
    answer = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)

    for target in (
        "httpx.AsyncClient.send",
        "subprocess.Popen",
        "urllib.request.urlopen",
    ):
        monkeypatch.setattr(
            target, Mock(side_effect=AssertionError("Unexpected external call"))
        )

    async def click(data, *, query_changes=None, message_changes=None):
        user = {"id": RECIPIENT, "first_name": "Synthetic", "is_bot": False}
        message = {
            "message_id": 5,
            "date": 1796774400,
            "chat": {"type": "private", "id": RECIPIENT},
            "from": {"id": BOT_ID, "first_name": "Fixture", "is_bot": True},
            "reply_markup": {
                "inline_keyboard": [[{"text": "상세", "callback_data": data}]]
            },
        }
        message.update(message_changes or {})
        query = {
            "id": "synthetic-query",
            "from": user,
            "chat_instance": "synthetic-chat",
            "message": message,
            "data": data,
        }
        query.update(query_changes or {})
        update = Update.de_json({"update_id": 1, "callback_query": query}, None)
        if handler.check_update(update):
            await handler.callback(update, SimpleNamespace(bot=api))

    return click, api.send_message, answer, restart


def test_registers_on_existing_polling_application(snapshot, monkeypatch):
    from telegram.ext import Application, CallbackQueryHandler

    captured = []
    monkeypatch.setattr(bot, "BOT_TOKEN", "1337:synthetic")
    monkeypatch.setattr(bot, "AI_GATEWAY_BASE_URL", "http://unused.invalid")
    monkeypatch.setattr(bot, "configure_safe_logging", Mock())
    monkeypatch.setattr(bot, "load_bot_state", Mock())
    monkeypatch.setattr(bot.NotifyConfig, "from_env", lambda: None)
    monkeypatch.setattr(Bot, "get_updates", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(Application, "run_polling", lambda app: captured.append(app))
    bot.main()
    (app,) = captured
    assert app.post_init is bot.init_http_client
    assert app.post_shutdown is bot.close_http_client
    assert (
        sum(
            isinstance(handler, CallbackQueryHandler)
            for group in app.handlers.values()
            for handler in group
        )
        == 1
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HEALTH_ALERT_CALLBACKS", None),
        ("HEALTH_ALERT_CALLBACKS", "true"),
        ("HEALTH_ALERT_CHAT_ID", "-12345678"),
        ("HEALTH_ALERT_CHAT_ID", "87654320"),
        ("HEALTH_ALERT_CHAT_ID", "012345678"),
        ("ALLOWED_TELEGRAM_USER_IDS", ""),
        ("ALLOWED_TELEGRAM_USER_IDS", "12345678,broken"),
        ("HEALTH_ALERT_WRITER_UID", "4294967295"),
        ("HEALTH_ALERT_WRITER_UID", "-1"),
        ("HEALTH_ALERT_SNAPSHOT_DIR", "relative/alerts"),
        ("HEALTH_ALERT_SNAPSHOT_DIR", "/tmp/../alerts"),
    ],
)
def test_invalid_config_keeps_handler_disabled(snapshot, monkeypatch, key, value):
    if value is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, value)
    app = Mock()
    health_callbacks.register_health_callbacks(app, bot.split_telegram_text)
    app.add_handler.assert_not_called()


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        ("analysis", "불확실성 · 높음"),
        ("commands", "df -h /"),
        ("report", "WARN dual_momentum: created / 실행 이력 미확인"),
    ],
)
@pytest.mark.asyncio
async def test_exact_snapshot_by_section(snapshot, receiver, section, expected):
    path, record = snapshot
    # A newer entry must have no effect on the ID referenced by the button.
    newer = path.with_name("a" * 32 + ".json")
    newer.write_text("invalid", encoding="utf-8")
    click, send, answer, _ = receiver
    await click(f"health:v1:{record['id']}:{section}")
    answer.assert_awaited_once_with()
    send.assert_awaited_once()
    assert send.call_args.kwargs["chat_id"] == RECIPIENT
    assert expected in send.call_args.kwargs["text"]
    assert send.call_args.kwargs["parse_mode"] is None
    assert send.call_args.kwargs["disable_web_page_preview"] is True
    if section != "commands":
        assert "df -h /" not in send.call_args.kwargs["text"]


@pytest.mark.parametrize(
    ("query_changes", "message_changes"),
    [
        ({"from": {"id": 87654321, "first_name": "Other", "is_bot": False}}, {}),
        ({}, {"chat": {"id": 87654321, "type": "private"}}),
        ({}, {"chat": {"id": RECIPIENT, "type": "group"}}),
        ({}, {"from": {"id": 23, "first_name": "Foreign", "is_bot": True}}),
        ({}, {"reply_markup": None}),
        (
            {},
            {
                "reply_markup": {
                    "inline_keyboard": [[{"text": "Other", "callback_data": "other"}]]
                }
            },
        ),
        ({"inline_message_id": "other", "message": None}, {}),
        ({}, {"date": 0}),
        ({}, {"is_automatic_forward": True}),
        (
            {},
            {
                "forward_origin": {
                    "type": "hidden_user",
                    "date": 1796774400,
                    "sender_user_name": "Fixture",
                }
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_unbound_context_denied_before_io(
    snapshot, receiver, monkeypatch, query_changes, message_changes
):
    read = Mock(side_effect=AssertionError("Unauthorized storage read"))
    monkeypatch.setattr(health_callbacks, "read_snapshot", read)
    click, send, answer, _ = receiver
    await click(
        f"health:v1:{snapshot[1]['id']}:report",
        query_changes=query_changes,
        message_changes=message_changes,
    )
    answer.assert_awaited_once_with(health_callbacks.DENIED)
    read.assert_not_called()
    send.assert_not_awaited()


@pytest.mark.parametrize(
    ("data", "claimed"),
    [
        ("wiki:ignored", False),
        ("unrelated:health:v1:ignored", False),
        ("health:v2:ignored", True),
        ("health:v1:../ignored:report", True),
        (f"health:v1:{'A' * 32}:report", True),
        (f"health:v1:{'a' * 32}:diagnostics", True),
        (f"health:v1:{'a' * 32}:report\n", True),
    ],
)
@pytest.mark.asyncio
async def test_namespace_and_payload(snapshot, receiver, monkeypatch, data, claimed):
    read = Mock(side_effect=AssertionError("Malformed payload caused a read"))
    monkeypatch.setattr(health_callbacks, "read_snapshot", read)
    click, send, answer, _ = receiver
    await click(data)
    assert answer.await_count == int(claimed)
    if claimed:
        answer.assert_awaited_once_with(health_callbacks.DENIED)
    read.assert_not_called()
    send.assert_not_awaited()


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "expired",
        "future",
        "bad-lifetime",
        "binding",
        "duplicate",
        "unsupported",
        "corrupt",
        "oversized",
        "file-mode",
        "dir-mode",
        "file-symlink",
        "dir-symlink",
        "hardlink",
        "fifo",
        "uid",
        "unsafe-report",
        "unsafe-command",
        "unsafe-model",
        "unsafe-control",
        "denied-read",
    ],
)
@pytest.mark.asyncio
async def test_unavailable_is_generic(snapshot, receiver, monkeypatch, problem, caplog):
    path, record = snapshot
    errors = {
        "expired": {
            "created_at": "2026-12-01T00:00:00Z",
            "expires_at": "2026-12-08T00:00:00Z",
        },
        "future": {
            "created_at": "2026-12-10T00:00:00Z",
            "expires_at": "2026-12-17T00:00:00Z",
        },
        "bad-lifetime": {"expires_at": "2026-12-16T00:00:00Z"},
        "binding": {"recipient_binding": "0" * 64},
        "unsupported": {"schema_version": True},
        "unsafe-report": {"report": "Authorization: Bearer synthetic-sensitive"},
        "unsafe-control": {"report": "점검\u202e 결과"},
    }
    if problem in errors:
        path.write_text(json.dumps(record | errors[problem]), encoding="utf-8")
    elif problem == "unsafe-model":
        record["analysis"]["evidence"] = ["credential: synthetic"]
        path.write_text(json.dumps(record), encoding="utf-8")
    elif problem == "unsafe-command":
        record["analysis"]["verification_commands"] = ["systemctl restart docker"]
        path.write_text(json.dumps(record), encoding="utf-8")
    elif problem == "duplicate":
        path.write_text('{"id": 1,' + json.dumps(record)[1:], encoding="utf-8")
    elif problem == "oversized":
        path.write_bytes(b"x" * (health_snapshot.MAX_FILE_BYTES + 1))
    elif problem == "corrupt":
        path.write_bytes(b"\xff")
    elif problem in {"missing", "file-symlink", "fifo"}:
        path.unlink()
        if problem == "file-symlink":
            other = path.with_suffix(".other")
            other.write_text(json.dumps(record), encoding="utf-8")
            other.chmod(0o640)
            path.symlink_to(other)
        elif problem == "fifo":
            os.mkfifo(path, 0o640)
    elif problem == "dir-symlink":
        directory = path.parent
        moved = directory.with_name("moved")
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
    elif problem == "hardlink":
        os.link(path, path.with_suffix(".other"))
    elif problem == "file-mode":
        path.chmod(0o644)
    elif problem == "dir-mode":
        path.parent.chmod(0o2770)
    elif problem == "uid":
        read = health_callbacks.read_snapshot
        monkeypatch.setattr(
            health_callbacks,
            "read_snapshot",
            lambda *args, **kwargs: read(*args, **(kwargs | {"writer_uid": 42})),
        )
    elif problem == "denied-read":
        monkeypatch.setattr(
            health_callbacks,
            "read_snapshot",
            Mock(side_effect=PermissionError("synthetic-sensitive")),
        )
    click, send, answer, _ = receiver
    await click(f"health:v1:{record['id']}:report")
    answer.assert_awaited_once_with()
    assert send.call_args.kwargs["text"] == health_callbacks.UNAVAILABLE
    assert record["id"] not in caplog.text
    assert "synthetic-sensitive" not in caplog.text


@pytest.mark.parametrize("section", ["analysis", "commands", "report"])
@pytest.mark.asyncio
async def test_null_analysis_keeps_report_available(snapshot, receiver, section):
    path, record = snapshot
    path.write_text(json.dumps(record | {"analysis": None}), encoding="utf-8")
    click, send, _, _ = receiver
    await click(f"health:v1:{record['id']}:{section}")
    expected = (
        f"점검 결과\n{record['report']}"
        if section == "report"
        else health_callbacks.NO_ANALYSIS
    )
    assert send.call_args.kwargs["text"] == expected


@pytest.mark.asyncio
async def test_bounded_retries_restart_and_long_plain_text(snapshot, receiver):
    path, record = snapshot
    record["report"] = "정상 😀\n" * 1800
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    data = f"health:v1:{record['id']}:report"
    click, send, answer, restart = receiver
    before = path.read_bytes()
    await click(data)
    chunks = [call.kwargs["text"] for call in send.call_args_list]
    assert len(chunks) > 1
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 4000 for chunk in chunks)
    assert "".join(chunks) == "점검 결과\n" + record["report"]
    send.reset_mock()
    await click(data)
    answer.assert_awaited_with(health_callbacks.BUSY)
    send.assert_not_awaited()

    restart()
    await click(data)
    assert send.await_count == len(chunks)
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_slow_reader_times_out_and_holds_single_slot(
    snapshot, receiver, monkeypatch
):
    release = threading.Event()
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_read(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        release.wait(3)
        return snapshot[1]

    read = Mock(side_effect=slow_read)
    monkeypatch.setattr(health_callbacks, "read_snapshot", read)
    monkeypatch.setattr(health_callbacks, "READ_TIMEOUT", 0.05)
    click, send, answer, _ = receiver
    data = f"health:v1:{snapshot[1]['id']}:report"
    try:
        first = asyncio.create_task(click(data))
        await asyncio.wait_for(started.wait(), 2)
        answer.assert_awaited_once_with()
        await first
        assert send.call_args.kwargs["text"] == health_callbacks.UNAVAILABLE
        monkeypatch.setattr(health_callbacks, "monotonic", lambda: 1e12)
        await click(data)
        answer.assert_awaited_with(health_callbacks.BUSY)
        read.assert_called_once()
    finally:
        release.set()


@pytest.mark.asyncio
async def test_ack_failure_does_not_start_read(snapshot, receiver, monkeypatch):
    read = Mock(side_effect=AssertionError("Read started before acknowledgement"))
    monkeypatch.setattr(health_callbacks, "read_snapshot", read)
    click, send, answer, _ = receiver
    answer.side_effect = TelegramError("synthetic")
    await click(f"health:v1:{snapshot[1]['id']}:report")
    read.assert_not_called()
    send.assert_not_awaited()
