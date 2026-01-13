from __future__ import annotations

from contextlib import asynccontextmanager, suppress
import asyncio

import logging

from fastapi import FastAPI
from httpx import HTTPStatusError
from starlette.middleware.sessions import SessionMiddleware

from .config import get_settings
from .routes import router
from .models.telegram import Update
from .services.message_processor import MessageProcessor
from .services.fava_manager import FavaManager
from .services.telegram import TelegramService
from .storage.database import Database

logger = logging.getLogger(__name__)


async def _poll_telegram_updates(
    telegram: TelegramService,
    processor: MessageProcessor,
    *,
    stop_event: asyncio.Event,
) -> None:
    offset: int | None = None
    while not stop_event.is_set():
        try:
            updates = await telegram.get_updates(offset=offset, timeout=30)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram polling failed: %s", exc)
            await asyncio.sleep(2)
            continue

        if not updates:
            continue

        for raw_update in updates:
            update_id = raw_update.get("update_id")
            if isinstance(update_id, int):
                offset = update_id + 1
            try:
                update = Update.model_validate(raw_update)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Skipping invalid Telegram update: %s", exc)
                continue
            try:
                await processor.handle_update(update)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Failed to process Telegram update: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    db = Database(settings.sqlite_path)
    await db.initialize()
    telegram = TelegramService()
    try:
        await telegram.set_my_commands(
            [
                {"command": "start", "description": "Show bot overview and current instruction"},
                {"command": "instruction", "description": "View or update your custom instruction"},
                {"command": "accounts", "description": "View ledger accounts and balances"},
            ]
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to set Telegram commands: %s", exc)

    try:
        await telegram.delete_webhook(drop_pending_updates=settings.telegram_drop_pending_updates)
        logger.info("Telegram webhook cleared; using long polling for updates.")
    except HTTPStatusError as exc:
        response_text = exc.response.text if exc.response is not None else "no response text"
        status = exc.response.status_code if exc.response else "unknown"
        logger.error("Failed to delete Telegram webhook (%s): %s", status, response_text)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to delete Telegram webhook: %s", exc)

    app.state.db = db
    fava_manager = FavaManager(settings.beancount_root, host="0.0.0.0", port=5001)
    await fava_manager.refresh()
    app.state.fava_manager = fava_manager
    stop_event = asyncio.Event()
    processor = MessageProcessor(db, fava_manager=fava_manager)
    poll_task = asyncio.create_task(
        _poll_telegram_updates(
            telegram,
            processor,
            stop_event=stop_event,
        )
    )
    try:
        yield
    finally:
        stop_event.set()
        poll_task.cancel()
        with suppress(asyncio.CancelledError):
            await poll_task
        await fava_manager.stop()
        await db.close()


def create_app() -> FastAPI:
    app = FastAPI(title="Beancount Telegram Bot", lifespan=lifespan)
    settings = get_settings()
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret_key,
        https_only=bool(settings.telegram_webhook_url),
        same_site="lax",
    )
    app.include_router(router)
    return app


app = create_app()
