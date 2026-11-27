"""数据源适配器。

适配器只负责把底层存储读成 Chat / Member / 原始行；消息语义解析在 parsing.py。
"""
from __future__ import annotations

from typing import Any

from ..errors import WSError
from .base import Source


def open_source(
    config: dict[str, Any],
    *,
    source_dir: str | None = None,
    source_json: str | None = None,
    source_qq_jsonl: str | None = None,
    source_qq_nt: str | None = None,
    source_qq_official_events: str | None = None,
    group_info: str | None = None,
    account: str | None = None,
    stats_only: bool = False,
    allow_real: bool = False,
) -> Source:
    """按配置（命令行参数优先）打开数据源。"""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(config.get("timezone") or "Asia/Shanghai")
    src = config.get("source") or {}
    me = config.get("me") or {}
    if source_json:
        from .json_source import JsonSource

        return JsonSource(source_json, tz=tz, me=me)
    if source_qq_jsonl:
        from .qq_jsonl import QqJsonlSource

        return QqJsonlSource(source_qq_jsonl, tz=tz, me=me)
    if source_qq_nt:
        from .qq_nt import QqNtSource

        return QqNtSource(
            source_qq_nt, tz=tz, me=me, group_info_path=group_info,
            stats_only=stats_only, allow_real=allow_real,
        )
    if source_qq_official_events:
        from .qq_official_events import QqOfficialEventSource

        return QqOfficialEventSource(
            source_qq_official_events, tz=tz, me=me,
            bot_app_id=(src.get("qq_bot_app_id") or None),
        )
    if source_dir:
        from .decrypted_dir import DecryptedDirSource

        return DecryptedDirSource(source_dir, tz=tz, me=me, account=account or src.get("account") or "", paths={})
    kind = (src.get("type") or "decrypted_dir").lower()
    if kind == "json":
        from .json_source import JsonSource

        if not src.get("path"):
            raise WSError("source_not_configured", "source.type=json 但未填写 source.path")
        return JsonSource(src["path"], tz=tz, me=me)
    if kind == "qq_jsonl":
        from .qq_jsonl import QqJsonlSource

        if not src.get("path"):
            raise WSError("source_not_configured", "source.type=qq_jsonl 但未填写 source.path")
        return QqJsonlSource(src["path"], tz=tz, me=me)
    if kind == "qq_nt":
        from .qq_nt import QqNtSource

        if not src.get("path"):
            raise WSError("source_not_configured", "source.type=qq_nt 但未填写明文副本 source.path")
        return QqNtSource(
            src["path"], tz=tz, me=me, group_info_path=src.get("group_info_path") or None,
            stats_only=stats_only, allow_real=allow_real,
        )
    if kind == "qq_official_events":
        from .qq_official_events import QqOfficialEventSource

        if not src.get("path"):
            raise WSError("source_not_configured", "source.type=qq_official_events 但未填写事件导出 source.path")
        return QqOfficialEventSource(
            src["path"], tz=tz, me=me, bot_app_id=(src.get("qq_bot_app_id") or None),
        )
    if kind == "decrypted_dir":
        from .decrypted_dir import DecryptedDirSource

        if not src.get("path") and not (src.get("paths") or {}):
            raise WSError("source_not_configured", "未配置解密镜像目录 source.path")
        return DecryptedDirSource(
            src.get("path") or "",
            tz=tz,
            me=me,
            account=account or src.get("account") or "",
            paths=src.get("paths") or {},
        )
    raise WSError(
        "config_invalid",
        f"不支持的 source.type：{kind}（可选 decrypted_dir / json / qq_jsonl / qq_nt / qq_official_events）",
    )


__all__ = ["Source", "open_source"]
