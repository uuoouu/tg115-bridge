"""User-facing text rendering (Telegram HTML)."""

from __future__ import annotations

import html
from datetime import datetime, timezone

from ..config import Settings
from ..db import Store
from ..paths import format_bytes

STATUS_LABELS = {
    "queued": "排队中",
    "downloading": "下载中",
    "uploading": "上传中",
    "offline_submitting": "提交中",
    "done": "已完成",
    "failed": "失败",
    "paused": "已暂停",
}

STATUS_ICONS = {
    "queued": "🕒",
    "downloading": "⬇️",
    "uploading": "⏫",
    "offline_submitting": "📥",
    "done": "✅",
    "failed": "❌",
    "paused": "⏸️",
}


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def task_line(task: dict) -> str:
    icon = STATUS_ICONS.get(task.get("status", ""), "•")
    name = task.get("filename") or (
        "离线下载" if task.get("kind") == "offline" else "未命名文件"
    )
    created = task.get("created_at") or ""
    try:
        moment = datetime.fromisoformat(created).astimezone()
        stamp = moment.strftime("%m-%d %H:%M")
    except ValueError:
        stamp = ""
    line = f"{icon} <b>#{task['id']}</b> {esc(name)} — {esc(status_label(task.get('status', '')))}"
    if stamp:
        line += f" <i>{stamp}</i>"
    if task.get("error"):
        line += f"\n   <code>{esc(task['error'])}</code>"
    return line


def progress_bar(current: int, total: int, width: int = 14) -> str:
    if total <= 0:
        return ""
    ratio = min(1.0, max(0.0, current / total))
    filled = int(round(ratio * width))
    return "[" + "█" * filled + "░" * (width - filled) + f"] {ratio * 100:.1f}%"


def format_eta(seconds: float) -> str:
    if seconds <= 0 or seconds != seconds:  # NaN guard
        return ""
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def progress_text(
    name: str,
    current: int,
    total: int,
    speed: float = 0.0,
    eta: float = 0.0,
) -> str:
    lines = ["⬇️ <b>下载中</b>"]
    bar = progress_bar(current, total)
    if bar:
        lines.append(f"<code>{bar}</code>")
    lines.append(f"📄 <code>{esc(name)}</code>")
    if total > 0:
        detail = f"📦 {format_bytes(current)} / {format_bytes(total)}"
    else:
        detail = f"📦 已下载 {format_bytes(current)}"
    if speed > 0:
        detail += f" · ⚡ {format_bytes(int(speed))}/s"
    eta_text = format_eta(eta)
    if eta_text:
        detail += f" · 剩余 {eta_text}"
    lines.append(detail)
    return "\n".join(lines)


def help_text(settings: Settings, bot: str, user_id: int | None) -> str:
    uid = esc(user_id) if user_id is not None else "未知"
    common = (
        "<b>可用命令</b>\n"
        "/start /help — 显示本帮助\n"
        "/id — 显示你的 Telegram 数字 ID\n"
        "/dir — 查看当前 115 目标目录\n"
        "/dir &lt;115 路径&gt; — 设置本聊天的目标目录，例如 <code>/dir /Telegram/电影</code>\n"
        "/status — 查看总体状态\n"
        "/files — 最近 10 个任务\n"
    )
    if bot == "ingest":
        specific = (
            "\n<b>发送文件</b>\n"
            "直接发送视频、音频、图片或任意文件，我会先下载到本地暂存目录，"
            "再上传到 115 的 <code>目标目录/年/月</code>。\n"
            "下载时状态消息里有实时进度条、速度和剩余时间；"
            "115 上传接口不返回进度，上传阶段只显示状态。\n"
            "上传完成后默认删除本地文件（<code>KEEP_LOCAL=true</code> 可保留）。\n"
        )
        default_dir = settings.p115_upload_base
    else:
        specific = (
            "\n<b>发送下载链接</b>\n"
            "直接发送磁力链、ed2k 或 http(s) 链接（一行一个或混在文本中均可），"
            "我会把它们提交到 115 离线下载的目标目录。\n"
            f"一次最多 {settings.max_offline_urls} 个链接。\n"
        )
        default_dir = settings.p115_offline_dir
    limits = (
        f"\n<b>限制</b>\n"
        f"单文件上限：{format_bytes(settings.max_file_bytes)}\n"
        f"默认目录：<code>{esc(default_dir)}</code>\n"
        f"当前用户 ID：<code>{uid}</code>"
    )
    return common + specific + limits


def status_text(store: Store, settings: Settings, chat_id: int, bot: str) -> str:
    counts = store.counts_by_status()
    active = sum(
        counts.get(key, 0)
        for key in ("queued", "downloading", "uploading", "offline_submitting")
    )
    done = counts.get("done", 0)
    failed = counts.get("failed", 0)
    directory = store.get_dir(
        chat_id,
        bot,
        settings.p115_upload_base if bot == "ingest" else settings.p115_offline_dir,
    )
    auth = "开放平台 access_token" if settings.p115_auth == "open" else "网页 cookie"
    return (
        "<b>运行状态</b>\n"
        f"进行中：{active}　已完成：{done}　失败：{failed}\n"
        f"本聊天目标目录：<code>{esc(directory)}</code>\n"
        f"115 授权：{auth}\n"
        f"上传并发：{settings.workers}"
    )


def files_text(tasks: list[dict]) -> str:
    if not tasks:
        return "暂时没有任务记录。"
    lines = ["<b>最近任务</b>"]
    lines.extend(task_line(task) for task in tasks)
    return "\n".join(lines)


def now_local(settings: Settings) -> str:
    return datetime.now(timezone.utc).astimezone(settings.tz).strftime("%Y-%m-%d %H:%M")
