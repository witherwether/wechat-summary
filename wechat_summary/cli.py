"""命令行入口。所有子命令都支持 --json，供 Agent 解析。"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable

from . import __version__
from .config import load_config, redact
from .errors import EXIT_FAIL, EXIT_OK, WSError

PERIODS = ("daily", "weekly", "monthly", "custom")


def _csv_list(values: list[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        result.extend(v.strip() for v in str(value).split(",") if v.strip())
    return result


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="配置文件路径（默认 ~/.wechat-report/config.yaml，或环境变量 WS_CONFIG）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出，便于 Agent 解析")


def _add_source(p: argparse.ArgumentParser) -> None:
    p.add_argument("--source-dir", help="临时指定解密镜像目录，覆盖配置 source.path")
    p.add_argument("--source-json", help="临时使用统一消息 JSON 作为数据源（离线/演示）")
    p.add_argument("--source-qq-jsonl", help="使用 QQ 用户导出/脱敏 JSONL（不读取 QQ 数据库）")
    p.add_argument("--source-qq-nt", help="只读解析 NTQQ 已解密明文副本；不取钥、不接受加密原库")
    p.add_argument("--source-qq-official-events",
                   help="读取已导出的 QQ 官方群消息事件 JSON/JSONL（离线；不联网、不取钥）")
    p.add_argument("--group-info", help="可选的 NTQQ group_info.db 明文副本，用于群名和成员数")
    p.add_argument("--account", help="镜像下有多个账号时选择其一（目录名片段）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-summary",
        description="把本机微信群聊整理成日报/周报/月报（只读）。语义编辑由调用方 Agent 完成。",
    )
    parser.add_argument("--version", action="version", version=f"wechat-summary {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("setup", help="一键接入：安装外部解密工具、定位微信数据、取钥解密、写好配置并体检")
    _add_common(p)
    p.add_argument("--extract-key", action="store_true",
                   help="允许取钥（会关闭微信，需要用户在桌面重新打开）；没有密钥或密钥失效时必须加")
    p.add_argument("--key-wait", type=int, default=180, help="取钥时等待用户重新打开微信的秒数")
    p.add_argument("--tool-dir", help="外部工具目录（默认沿用配置 refresh.cwd，否则 ~/.wechat-report/wechat-decrypt）")
    p.add_argument("--repo", help="外部工具仓库地址（默认 WeinanHu/wechat-decrypt）")
    p.add_argument("--wechat-data", help="微信数据目录（xwechat_files 或其上级），默认自动查找")
    p.add_argument("--skip-decrypt", action="store_true", help="跳过解密，只更新配置")
    p.add_argument("--me-name", action="append", help="你在群里的昵称，可重复；覆盖自动识别结果")
    p.add_argument("--me-id", action="append", help="你的 wxid，可重复；默认从账号目录识别")
    p.add_argument("--group-set", help="保存群集合：集合名（配合 --chats）")
    p.add_argument("--chats", action="append", help="群集合的群名或群 ID，可重复或逗号分隔")
    p.add_argument("--remove-group-set", help="删除一个群集合")
    p.add_argument("--theme", action="append", help="设为默认的主题，可多个；all 表示全部")
    p.add_argument("--format", action="append", help="默认导出格式：md,html,png 任意组合")
    p.add_argument("--schedule-skip", action="store_true", help="记录用户不需要定时任务，之后不再追问")
    p.add_argument("--status", dest="status_only", action="store_true", help="只返回首次接入进度（下一步该问什么）")

    p = sub.add_parser("install", help="把技能装进 Agent（默认 Codex）：环境预检、补依赖、链接到 skills 目录")
    _add_common(p)
    p.add_argument("--agent", action="append", help="codex（默认）/ claude / with / all / auto（Codex + 本机检测到的其他 Agent），可重复或逗号分隔")
    p.add_argument("--force", action="store_true", help="目标位置已有同名技能时替换")

    p = sub.add_parser("previews", help="用示例数据渲染全部主题，生成并排对比的风格预览页")
    _add_common(p)
    p.add_argument("--out", help="输出目录（默认 ~/.wechat-report/previews）")
    p.add_argument("--png", action="store_true", help="同时生成 PNG 长图（需要 Chrome/Edge）")

    p = sub.add_parser("schedule", help="定时出报告（Windows 任务计划程序 + Codex 无人值守）")
    ssub = p.add_subparsers(dest="schedule_cmd", required=True)
    sp = ssub.add_parser("add", help="新增或覆盖一个定时任务")
    _add_common(sp)
    sp.add_argument("--name", required=True, help="任务名，例如 647-daily")
    sp.add_argument("--group-set", help="配置里的群集合名")
    sp.add_argument("--chats", action="append", help="或直接给群名/群 ID")
    sp.add_argument("--period", choices=("daily", "weekly", "monthly"), default="daily")
    sp.add_argument("--time", default="09:00", help="触发时间 HH:MM")
    sp.add_argument("--weekday", help="周报在周几触发（默认 monday）")
    sp.add_argument("--monthday", type=int, help="月报在几号触发（默认 1）")
    sp.add_argument("--mode", choices=("merged", "separate"), default="merged")
    sp.add_argument("--runner", choices=("codex", "claude", "stats"), help="默认 codex；stats 只出统计版")
    sp.add_argument("--theme", action="append", help="覆盖默认主题")
    sp.add_argument("--format", action="append", help="覆盖默认格式")
    sp.add_argument("--dry-run", action="store_true", help="只打印将注册的任务，不落地")
    sp = ssub.add_parser("list", help="列出定时任务、下次运行时间与上次结果")
    _add_common(sp)
    sp = ssub.add_parser("remove", help="删除定时任务")
    _add_common(sp)
    sp.add_argument("--name", required=True)
    sp = ssub.add_parser("run", help="立即执行一次（任务计划程序调用的就是它）")
    _add_common(sp)
    sp.add_argument("--name", required=True)
    sp.add_argument("--force", action="store_true", help="忽略“已出过/未到月报日期”的判断，重出最新一期")
    sp.add_argument("--dry-run", action="store_true", help="只打印将执行的 Agent 命令与提示词")
    p = sub.add_parser(
        "relay",
        help="把粘贴/导出的聊天文本转成 qq_jsonl（离线、reported，不冒充实时全群监听）",
    )
    _add_common(p)
    p.add_argument("--file", help="输入文本；不填则读 stdin")
    p.add_argument("--out", required=True, help="输出 qq_jsonl 路径；已存在则拒绝覆盖")
    p.add_argument("--chat", default="", help="TXT 导出/时间戳行的群名；极简行可自带群名")
    p.add_argument("--source-kind", choices=("relay", "export"), default="relay",
                   help="relay=人工转贴（记采集时钟）；export=用户导出文件（采集时钟未知）")
    p.add_argument("--owner-name", action="append",
                   help="负责人昵称；只有显式 @ 该昵称才标 addressee=me，可重复")
    p.add_argument("--from-ocr", action="store_true",
                   help="OCR 文本行严格模式：时间栏可留空（sent_at=null + sent_time_unknown），发言人不可缺，@ 认错就降级")
    p.add_argument("--now", help=argparse.SUPPRESS)

    p = sub.add_parser("doctor", help="检查数据源可读性、覆盖范围与配置")
    _add_common(p)
    _add_source(p)
    p.add_argument("--stats-only", action="store_true",
                   help="NTQQ 库只统计表结构/计数/时间/缺口，不导出正文")
    p.add_argument("--allow-real-nt-db", action="store_true",
                   help="显式授权读取真实 NTQQ 库路径；默认只接受合成夹具")

    p = sub.add_parser("refresh", help="调用配置中的外部解密命令刷新明文镜像")
    _add_common(p)

    p = sub.add_parser("list-chats", help="列出群聊（群名、ID、成员数、最近消息时间）")
    _add_common(p)
    _add_source(p)
    p.add_argument("--filter", default="", help="按关键词过滤群名/备注/ID")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--all-chats", action="store_true", help="同时列出私聊（默认只列群聊）")
    p.add_argument("--stats-only", action="store_true", help="NTQQ 库只统计，不导出正文")
    p.add_argument("--allow-real-nt-db", action="store_true", help="显式授权真实 NTQQ 库路径")

    p = sub.add_parser("prepare", help="取数、统计并生成供 Agent 阅读的素材包")
    _add_common(p)
    _add_source(p)
    p.add_argument("--chats", action="append", help="群名或群 ID，可重复或逗号分隔")
    p.add_argument("--group-set", help="配置 group_sets 中的集合名")
    p.add_argument("--period", choices=PERIODS, default="daily")
    p.add_argument("--date", help="周期内任一天（YYYY-MM-DD）；daily 即该日，weekly 即所在周，monthly 即所在月")
    p.add_argument("--since", help="custom 起点（含），如 2026-10-01 或 2026-10-01T08:00")
    p.add_argument("--until", help="custom 终点（不含）")
    p.add_argument("--mode", choices=("merged", "separate"), default="merged", help="多群时合并为一份或各出一份")
    p.add_argument("--out-root", help="输出根目录（默认配置 output.root）")
    p.add_argument("--now", help=argparse.SUPPRESS)

    p = sub.add_parser("brief", help="生成 Allen 风格的 NOW/LATER 私聊情报简报（规则分流）")
    _add_common(p)
    _add_source(p)
    p.add_argument("--chats", action="append", help="群/私聊名称或 ID，可重复或逗号分隔")
    p.add_argument("--group-set", help="配置 group_sets 中的集合名")
    p.add_argument("--period", choices=PERIODS, default="daily")
    p.add_argument("--date", help="周期内任一天（YYYY-MM-DD）")
    p.add_argument("--since", help="custom 起点（含）")
    p.add_argument("--until", help="custom 终点（不含）")
    p.add_argument("--out", help="输出目录；目录内不得已有 brief.json/brief.md")
    p.add_argument("--out-root", help="未指定 --out 时的输出根目录")
    p.add_argument("--later-limit", type=int, default=100, help="Markdown 展开的 LATER 条数；JSON 始终完整保留")
    p.add_argument("--now", help=argparse.SUPPRESS)

    p = sub.add_parser(
        "ask",
        help="离线用户命令：today=总结今天 / mine=只看与我相关 / open=未完成事项 / person=这个人之前怎么说",
    )
    _add_common(p)
    _add_source(p)
    p.add_argument("action", choices=("today", "mine", "open", "person"),
                   help="要执行的离线命令")
    p.add_argument("--name", help="person 动作：要回查的发言人姓名或 ID")
    p.add_argument("--chats", action="append", help="群/私聊名称或 ID，可重复或逗号分隔")
    p.add_argument("--group-set", help="配置 group_sets 中的集合名")
    p.add_argument("--date", help="today 等命令的日期（YYYY-MM-DD）；默认配置时区的今天")
    p.add_argument("--since", help="custom 起点（含）")
    p.add_argument("--until", help="custom 终点（不含）")
    p.add_argument("--all-time", action="store_true",
                   help="person 动作：读取所选会话的全部可用消息（仍为离线快照）")
    p.add_argument("--now", help=argparse.SUPPRESS)

    p = sub.add_parser("validate", help="校验 Agent 写的 semantic.json 并合成 report.json")
    _add_common(p)
    p.add_argument("--run", required=True, help="prepare 生成的输出目录")
    p.add_argument("--semantic", help="语义稿路径（默认 <run>/semantic.json）")

    p = sub.add_parser("render", help="按主题渲染 Markdown / HTML / PNG")
    _add_common(p)
    p.add_argument("--run", required=True)
    p.add_argument("--theme", action="append", help="主题名，可重复或逗号分隔；all 表示全部")
    p.add_argument("--format", action="append", help="md,html,png 任意组合")
    p.add_argument("--stats-only", action="store_true", help="跳过语义稿，只渲染统计版")

    p = sub.add_parser("list-themes", help="列出可用主题")
    _add_common(p)
    return parser


# ---------------------------------------------------------------- 子命令
def _source_overrides(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "source_dir": getattr(args, "source_dir", None),
        "source_json": getattr(args, "source_json", None),
        "source_qq_jsonl": getattr(args, "source_qq_jsonl", None),
        "source_qq_nt": getattr(args, "source_qq_nt", None),
        "source_qq_official_events": getattr(args, "source_qq_official_events", None),
        "group_info": getattr(args, "group_info", None),
        "account": getattr(args, "account", None),
        "stats_only": bool(getattr(args, "stats_only", False)),
        "allow_real": bool(getattr(args, "allow_real_nt_db", False)),
    }


def _source_gaps(source) -> list:
    """取数据源显式记录的缺口；没有覆盖审计的源返回空列表，不猜测缺口。"""
    audit = getattr(source, "coverage", None)
    if not callable(audit):
        return []
    return list(getattr(audit(), "gaps", []) or [])


def cmd_relay(args, config):
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo

    from .errors import EXIT_FAIL, EXIT_OK
    from .relay import build_relay, write_relay

    tz = ZoneInfo(config.get("timezone") or "Asia/Shanghai")
    if args.file:
        path = Path(args.file).expanduser()
        if not path.is_file():
            raise WSError("source_not_found", f"转贴文本不存在：{path}")
        text = path.read_text(encoding="utf-8-sig")
        source_ref = path.name
    else:
        # Windows 的默认 stdin 编码可能是 GBK；转贴内容按 UTF-8 显式解码。
        text = (sys.stdin.buffer.read().decode("utf-8-sig", "replace")
                if hasattr(sys.stdin, "buffer") else sys.stdin.read())
        source_ref = "stdin"
    result = build_relay(
        text, tz=tz, source_kind=args.source_kind, source_ref=source_ref,
        owner_names=args.owner_name or (), default_chat=args.chat,
        ocr_mode=args.from_ocr,
        captured_at=(datetime.fromisoformat(args.now).astimezone(tz).isoformat(timespec="seconds")
                     if getattr(args, "now", None) else None),
    )
    out = write_relay(result, args.out)
    payload = result.to_dict(out=out, source_kind=args.source_kind)
    return payload, EXIT_OK if result.accepted else EXIT_FAIL


def cmd_doctor(args, config):
    from .sources import open_source

    report: dict[str, Any] = {"ok": True, "config_path": config.get("_path"), "config": redact(_public_config(config))}
    with open_source(config, **_source_overrides(args)) as source:
        report["source"] = source.doctor()
    from .themes import list_themes

    report["themes"] = [t["name"] for t in list_themes()]
    report["me_configured"] = bool(config["me"]["ids"] or config["me"]["names"])
    if source.type_name in ("qq_jsonl", "qq_nt", "qq_official_events"):
        report["onboarding"] = None
        report["collection_notice"] = "QQ 离线输入无需微信 setup；官方 Bot 权限不因数据源适配而改变"
    else:
        from .config import resolve_config_path
        from .onboarding import load_state, onboarding

        report["onboarding"] = onboarding(config, load_state(resolve_config_path(args.config)), with_candidates=False)
    return report, EXIT_OK


def _public_config(config: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in config.items() if not k.startswith("_")}


def cmd_refresh(args, config):
    from .sources.refresh import run_refresh

    return run_refresh(config), EXIT_OK


def cmd_list_chats(args, config):
    from .sources import open_source

    with open_source(config, **_source_overrides(args)) as source:
        chats = source.list_chats(include_private=args.all_chats)
    keyword = args.filter.strip().lower()
    if keyword:
        chats = [c for c in chats if keyword in c.name.lower() or keyword in c.remark.lower() or keyword in c.id.lower()]
    chats.sort(key=lambda c: (c.last_time is None, -(c.last_time.timestamp() if c.last_time else 0)))
    total = len(chats)
    chats = chats[: max(1, args.limit)]
    return {"ok": True, "total": total, "chats": [c.to_dict() for c in chats]}, EXIT_OK


def cmd_prepare(args, config):
    from .prepare import prepare

    result = prepare(
        config,
        chats=_csv_list(args.chats),
        group_set=args.group_set,
        period=args.period,
        date=args.date,
        since=args.since,
        until=args.until,
        mode=args.mode,
        out_root=args.out_root,
        now=args.now,
        source_overrides=_source_overrides(args),
    )
    return result, EXIT_OK


def cmd_brief(args, config):
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo

    from .intelligence import build_private_brief
    from .intelligence.brief import write_private_brief
    from .prepare import slugify
    from .selection import resolve_chats
    from .sources import open_source
    from .window import compute_window

    tz_name = config.get("timezone") or "Asia/Shanghai"
    tz = ZoneInfo(tz_name)
    now_dt = datetime.fromisoformat(args.now).astimezone(tz) if args.now else datetime.now(tz)
    window = compute_window(
        args.period, tz=tz, tz_name=tz_name, week_start=config.get("week_start", "monday"),
        date_text=args.date, since=args.since, until=args.until, now=now_dt,
    )
    with open_source(config, **_source_overrides(args)) as source:
        selected, set_label = resolve_chats(
            source.list_chats(include_private=True), names=_csv_list(args.chats),
            group_set=args.group_set, group_sets=config.get("group_sets") or {},
        )
        messages = [m for chat in selected for m in source.messages(chat, window.since, window.until)]
        diagnosis = source.doctor()
        latest = source.latest_time()
    warnings = list(diagnosis.get("warnings") or [])
    if not (config["me"]["ids"] or config["me"]["names"]):
        warnings.append("未配置负责人 me.ids/me.names；只能依赖显式元数据和私聊识别 NOW")
    if latest and latest < window.until and (window.until - latest).total_seconds() > 3600:
        warnings.append(f"数据源最新消息时间为 {latest:%Y-%m-%d %H:%M}，早于简报结束时间，可能不完整")
    brief = build_private_brief(config, chats=selected, messages=messages, window=window,
                                generated_at=now_dt, warnings=warnings,
                                source_gaps=_source_gaps(source))
    if args.out:
        out_dir = Path(args.out).expanduser()
    else:
        root = Path(args.out_root or config["output"]["root"]).expanduser()
        out_dir = root / "intelligence" / f"{window.slug()}_{slugify(set_label)}_{now_dt:%H%M%S}"
    return write_private_brief(brief, out_dir, later_limit=max(0, args.later_limit)), EXIT_OK


def cmd_ask(args, config):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from .intelligence.commands import OfflineCommandEngine
    from .selection import resolve_chats
    from .sources import open_source
    from .window import Window, compute_window

    if args.action == "person" and not (args.name or "").strip():
        raise WSError("person_required", "人物回查需要 --name 指定发言人姓名或 ID")

    tz_name = config.get("timezone") or "Asia/Shanghai"
    tz = ZoneInfo(tz_name)
    now_dt = datetime.fromisoformat(args.now).astimezone(tz) if args.now else datetime.now(tz)
    if args.since or args.until:
        window = compute_window(
            "custom", tz=tz, tz_name=tz_name, since=args.since, until=args.until, now=now_dt,
        )
    elif args.all_time:
        window = Window("custom", datetime(1970, 1, 1, tzinfo=tz), now_dt + timedelta(days=1), tz_name)
    else:
        # “今天”按配置时区取当天，而不是日报默认的前一天。
        window = compute_window(
            "daily", tz=tz, tz_name=tz_name, week_start=config.get("week_start", "monday"),
            date_text=args.date or now_dt.date().isoformat(), now=now_dt,
        )

    with open_source(config, **_source_overrides(args)) as source:
        selected, _label = resolve_chats(
            source.list_chats(include_private=True), names=_csv_list(args.chats),
            group_set=args.group_set, group_sets=config.get("group_sets") or {},
        )
        messages = [m for chat in selected for m in source.messages(chat, window.since, window.until)]
        warnings = list((source.doctor().get("warnings") or []))
    warnings.append("离线命令：只读取显式指定的只读数据源，不代表实时接入或全量覆盖。")

    engine = OfflineCommandEngine(
        config, chats=selected, messages=messages, window=window,
        generated_at=now_dt, warnings=warnings, source_gaps=_source_gaps(source),
    )
    if args.action == "person":
        payload = engine.person_recall(args.name)
    else:
        payload = {
            "today": engine.summarize_today,
            "mine": engine.only_related_to_me,
            "open": engine.list_open_items,
        }[args.action]()
    return payload, EXIT_OK


def cmd_validate(args, config):
    from .semantic import validate_run

    return validate_run(args.run, args.semantic)


def cmd_render(args, config):
    from .render import render_run

    return render_run(
        config,
        args.run,
        themes=_csv_list(args.theme),
        formats=_csv_list(args.format),
        stats_only=args.stats_only,
    )


def cmd_list_themes(args, config):
    from .themes import list_themes

    return {"ok": True, "themes": list_themes()}, EXIT_OK


def cmd_setup(args, config):
    from .setup_env import run_setup

    args.me_name = _csv_list(args.me_name)
    args.me_id = _csv_list(args.me_id)
    args.chats = _csv_list(args.chats)
    args.theme = _csv_list(args.theme)
    args.format = _csv_list(args.format)
    return run_setup(config, args)


def cmd_install(args, config):
    from .install import run_install

    args.agent = _csv_list(args.agent)
    return run_install(args)


def cmd_previews(args, config):
    from .previews import build_previews

    return build_previews(config, args)


def cmd_schedule(args, config):
    from . import schedule

    if hasattr(args, "chats"):
        args.chats = _csv_list(args.chats)
    for key in ("theme", "format"):
        if hasattr(args, key):
            setattr(args, key, _csv_list(getattr(args, key)))
    handler = {"add": schedule.add_schedule, "list": schedule.cmd_list,
               "remove": schedule.remove_schedule, "run": schedule.run_schedule}[args.schedule_cmd]
    return handler(config, args)


COMMANDS: dict[str, Callable] = {
    "setup": cmd_setup,
    "install": cmd_install,
    "previews": cmd_previews,
    "schedule": cmd_schedule,
    "doctor": cmd_doctor,
    "refresh": cmd_refresh,
    "relay": cmd_relay,
    "list-chats": cmd_list_chats,
    "prepare": cmd_prepare,
    "brief": cmd_brief,
    "ask": cmd_ask,
    "validate": cmd_validate,
    "render": cmd_render,
    "list-themes": cmd_list_themes,
}


# ---------------------------------------------------------------- 输出
def _human(command: str, payload: dict[str, Any]) -> str:
    from .humanize import format_human

    return format_human(command, payload)


def emit(command: str, payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")
    else:
        sys.stdout.write(_human(command, payload) + "\n")


def _configure_stdio() -> None:
    import os

    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:  # pythonw（定时任务）没有控制台
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        payload, code = COMMANDS[args.command](args, config)
    except WSError as exc:
        if getattr(args, "json", False):
            emit(args.command, exc.to_dict(), True)
        else:
            sys.stderr.write(str(exc) + "\n")
        return EXIT_FAIL
    except KeyboardInterrupt:
        sys.stderr.write("已取消\n")
        return EXIT_FAIL
    emit(args.command, payload, args.json)
    return code


if __name__ == "__main__":
    sys.exit(main())
