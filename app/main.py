"""Application wiring and entry point."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

from .config import ConfigError, Settings, ensure_runtime_dirs, load_settings
from .core.control import ServiceControl
from .core.downloader import DownloadJob, MediaDownloader
from .core.ingest import IngestService
from .core.offline import OfflineService
from .core.p115 import P115Service
from .core.queue import TaskQueue
from .db import Store
from .health import HealthServer
from .paths import local_download_path
from .tg.client import build_client
from .tg.ingest_bot import IngestBot
from .tg.notifier import Notifier
from .tg.offline_bot import OfflineBot
from .webadmin import AdminPanel

LOGGER = logging.getLogger("tg115")


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)


async def _run() -> None:
    settings: Settings = load_settings()
    configure_logging(settings.log_level)
    ensure_runtime_dirs(settings)

    store = Store(settings.state_dir / "tasks.sqlite3")
    recovered = store.fail_unfinished("服务重启，任务中断")
    if recovered:
        LOGGER.warning("marked %s interrupted tasks as failed", recovered)

    p115 = P115Service(
        settings.p115_cookie_file,
        auth=settings.p115_auth,
        app_id=settings.p115_app_id,
        token_file=settings.p115_token_file,
        logger=LOGGER,
    )
    if not p115.ready():
        if settings.p115_auth == "open":
            LOGGER.error(
                "115 开放平台令牌尚未就绪: %s（先在容器内运行 python -m app.p115_login 扫码授权）",
                settings.p115_token_file,
            )
        else:
            LOGGER.error(
                "115 cookie 文件缺失或为空: %s（或在容器内运行 python -m app.p115_login --cookie）",
                settings.p115_cookie_file,
            )

    try:
        version = await p115.warmup()
        LOGGER.info("115 client ready: p115client %s", version)
    except Exception as exc:  # noqa: BLE001 - must not stop Telegram bots
        LOGGER.error("115 client import warmup failed: %s", exc)

    if settings.proxy is None:
        LOGGER.warning("telegram proxy: disabled（国内网络通常需要设置 TG_PROXY）")
    else:
        LOGGER.info("telegram proxy: %s", settings.proxy.describe())

    clients = {
        "ingest": build_client(settings, settings.ingest_token, "ingest"),
        "offline": build_client(settings, settings.offline_token, "offline"),
    }
    notifier = Notifier(clients, store, LOGGER)
    services: dict[str, object] = {}

    async def dispatcher(task: dict) -> None:
        kind = task.get("kind")
        service = services.get(kind)
        if service is None:
            raise ValueError(f"未知任务类型: {kind}")
        await service.handle(task)  # type: ignore[attr-defined]

    queue = TaskQueue(
        store,
        dispatcher,
        workers=settings.workers,
        logger=LOGGER,
        on_failure=notifier.failure,
    )
    downloader = MediaDownloader(
        store,
        workers=settings.workers,
        logger=LOGGER,
        on_progress=notifier.progress,
        on_downloaded=queue.put,
        on_failure=notifier.failure,
        tz=settings.tz,
    )
    services["upload"] = IngestService(settings, store, p115, notifier, LOGGER)
    services["offline"] = OfflineService(settings, store, p115, notifier, LOGGER)

    control = ServiceControl()

    async def pause_all() -> dict:
        """Pause downloads and queued uploads; no new work starts."""

        control.paused = True
        paused = store.pause_unfinished()
        cancelled = 0
        for task_id in downloader.active_ids():
            if downloader.cancel(task_id):
                cancelled += 1
        LOGGER.info("pause all: %s tasks paused, %s downloads cancelled", paused, cancelled)
        return {"paused": paused, "cancelled": cancelled}

    async def resume_all() -> dict:
        """Requeue every paused task; re-fetch media when the local file is gone."""

        control.paused = False
        tasks = store.list_tasks(statuses=("paused",), limit=10000)
        tasks.reverse()
        counts = {"requeued": 0, "restarted": 0, "failed": 0}
        semaphore = asyncio.Semaphore(3)

        async def restore(task: dict) -> None:
            async with semaphore:
                if task["kind"] == "offline":
                    store.update_task(task["id"], status="queued", error=None)
                    await queue.put(task["id"])
                    counts["requeued"] += 1
                    return
                local = task.get("local_path") or ""
                try:
                    ready = (
                        bool(local)
                        and Path(local).is_file()
                        and Path(local).stat().st_size > 0
                    )
                except OSError:
                    ready = False
                if ready:
                    store.update_task(task["id"], status="queued", error=None)
                    await queue.put(task["id"])
                    counts["requeued"] += 1
                    return
                try:
                    await resume_media(task)
                    counts["restarted"] += 1
                except Exception as exc:  # noqa: BLE001 - report per task
                    store.update_task(
                        task["id"], status="failed", error=f"恢复失败: {exc}"
                    )
                    counts["failed"] += 1

        await asyncio.gather(*(restore(task) for task in tasks))
        LOGGER.info("resume all: %s", counts)
        return counts

    async def resume_media(task: dict) -> None:
        """Re-fetch the Telegram message and restart a paused download."""

        client = clients["ingest"]
        found = await client.get_messages(task["chat_id"], ids=task["message_id"])
        message = found[0] if isinstance(found, list) else found
        if message is None:
            raise RuntimeError("原始 Telegram 消息已不存在，无法重新下载")
        destination = local_download_path(
            settings.download_dir,
            message.date,
            settings.tz,
            message.id,
            task["filename"] or f"message-{task['message_id']}",
        )
        store.update_task(task["id"], status="queued", error=None)
        await downloader.submit(DownloadJob(task["id"], message, destination))

    ingest_bot = IngestBot(
        clients["ingest"], settings, store, queue, downloader, LOGGER, control
    )
    offline_bot = OfflineBot(
        clients["offline"], settings, store, queue, LOGGER, control
    )
    ingest_bot.register()
    offline_bot.register()

    admin = AdminPanel(
        settings,
        store,
        p115,
        LOGGER,
        downloader=downloader,
        queue=queue,
        resume_media=resume_media,
        pause_all=pause_all,
        resume_all=resume_all,
    )
    if admin.enabled:
        LOGGER.info("web admin enabled at /admin (port %s)", settings.health_port)
    else:
        LOGGER.info("web admin disabled (set ADMIN_PASSWORD to enable)")

    health = HealthServer(
        settings.health_port,
        lambda: {"downloads": downloader.pending(), "uploads": queue.pending()},
        LOGGER,
        admin=admin,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):  # Windows dev environment
            pass

    ping_task: asyncio.Task | None = None
    started: list = []
    try:
        for name, token in (
            ("ingest", settings.ingest_token),
            ("offline", settings.offline_token),
        ):
            client = clients[name]
            try:
                await client.start(bot_token=token)
            except Exception as exc:
                LOGGER.error("could not start %s bot: %s", name, exc)
                if settings.proxy is None:
                    hint = (
                        "当前没有配置 TG_PROXY。若在中国大陆网络，需要代理才能连接 Telegram："
                        "在 .env 设置 TG_PROXY=socks5://host.docker.internal:1080"
                        "（HTTP 代理用 http://host.docker.internal:10809），然后重新部署。"
                    )
                else:
                    hint = (
                        f"已配置代理 {settings.proxy.describe()}，但仍无法连接 Telegram："
                        "请确认该地址/端口能从容器访问、代理支持 SOCKS5 或 HTTP、"
                        "且 NAS 到代理的网络通畅。"
                    )
                raise RuntimeError(f"无法连接 Telegram（{name} bot）。{hint}") from exc
            started.append(client)
            try:
                me = await client.get_me()
                LOGGER.info("%s bot online: @%s", name, getattr(me, "username", "?"))
            except Exception:  # pragma: no cover - cosmetic
                LOGGER.info("%s bot online", name)

        try:
            version = await p115.warmup()
            LOGGER.info("115 client ready: p115client %s", version)
        except Exception as exc:  # noqa: BLE001 - must not stop Telegram bots
            LOGGER.error("115 client import warmup failed: %s", exc)

        downloader.start()
        queue.start()
        await health.start()

        if settings.session_ping_interval > 0:
            ping_task = asyncio.create_task(
                _pinger(clients, settings.session_ping_interval, LOGGER),
                name="session-ping",
            )

        LOGGER.info(
            "service ready: workers=%s download_dir=%s upload_base=%s offline_dir=%s",
            settings.workers,
            settings.download_dir,
            settings.p115_upload_base,
            settings.p115_offline_dir,
        )
        await stop_event.wait()
        LOGGER.info("shutdown requested")
    finally:
        if ping_task is not None:
            ping_task.cancel()
            try:
                await ping_task
            except (asyncio.CancelledError, Exception):
                pass
        await health.stop()
        await queue.stop()
        await downloader.stop()
        for client in started:
            try:
                await client.disconnect()
            except Exception:
                LOGGER.debug("client disconnect failed", exc_info=True)
        store.close()


async def _pinger(clients: dict, interval: float, logger: logging.Logger) -> None:
    while True:
        await asyncio.sleep(interval)
        for name, client in clients.items():
            try:
                await client.get_me()
            except Exception as exc:
                logger.warning("session ping for %s failed: %s", name, exc)


def run() -> None:
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass
    except ConfigError as exc:
        configure_logging("INFO")
        LOGGER.error("configuration error: %s", exc)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    run()
