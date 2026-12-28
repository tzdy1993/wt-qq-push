"""战争雷霆官方资讯 → QQ 群。

用法：
  python main.py --dry-run     只打印，不发送
  python main.py --init        首次初始化：把当前全部新闻记为已推送，不发消息
  python main.py               正常轮询一次（适合 GitHub Actions）
  python main.py --loop 900    本地常驻，每 900 秒跑一次

环境变量：
  QQ_APPID / QQ_SECRET / QQ_GROUP_OPENID
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from bili_live import BiliLiveError, LiveInfo, fetch_live_info
from qqbot import QQBot, QQBotError
from wtnews import (
    NewsItem, find_new, fetch_news_items, fetch_changelog_items,
)

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
SEND_GAP = 5.0        # 两条消息之间的间隔，别把群刷了
SUMMARY_LIMIT = 150   # 摘要截断长度
IMG_GAP = 1.0         # 图片和紧跟的文字之间


def _load_env(path: Path = ROOT / ".env") -> None:
    """极简 .env 加载，省一个 python-dotenv 依赖。已存在的环境变量优先。"""
    if not path.exists():
        return
    for line in path.read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_env()

SEND_IMAGE = os.environ.get("QQ_SEND_IMAGE", "1").lower() not in ("0", "false", "no")

# push 形态：
#   markdown  一条 markdown 消息 + 阅读全文按钮（推荐，链接可点）
#   both      封面图 + markdown 两条
#   text      纯文本一条，不带按钮
# 支持多个群：QQ_GROUP_OPENID 用逗号分隔
GROUP_OPENIDS = [
    g.strip() for g in os.environ.get("QQ_GROUP_OPENID", "").split(",") if g.strip()
]
# 私聊目标：QQ_C2C_OPENID 用逗号分隔。群和私聊可以同时配，也可以只配其中一种。
C2C_OPENIDS = [
    u.strip() for u in os.environ.get("QQ_C2C_OPENID", "").split(",") if u.strip()
]

MODE = os.environ.get("QQ_PUSH_MODE", "markdown").lower()

# 批量合并：默认**关闭**（0），每条单独发，保留封面图 + 标题 + 摘要 + 按钮。
# 只有显式设成 QQ_BURST_THRESHOLD=3 之类才会在超过阈值时合并成一条。
# 合并会丢掉图和摘要，只剩一行标题，按需启用。
BURST_THRESHOLD = int(os.environ.get("QQ_BURST_THRESHOLD", "0"))
BURST_MAX_ITEMS = int(os.environ.get("QQ_BURST_MAX_ITEMS", "20"))

# 最后一道保险：单次运行最多推这么多条。超出说明不正常（state 丢了、或长期停摆
# 后积压），此时只推最新的几条，其余静默标记已读，绝不把群刷爆。
MAX_PUSH_PER_RUN = int(os.environ.get("QQ_MAX_PUSH_PER_RUN", "5"))

# 时间过滤默认**禁用**（0）。
# 原因：官网页面的日期只精确到「天」，算出来的 age_hours 自带 ±24 小时误差，
# 拿它判断「是不是最近发的」会误杀刚发布的新闻。防重复/防积压靠编号过滤
# （见 wtnews.find_new 里的 _max_numeric），那个是精确的。
# 真要按时间粗筛，设成 168（一周）这种量级才有意义。
MAX_AGE_HOURS = float(os.environ.get("QQ_MAX_AGE_HOURS", "0"))

# B 站开播通知：只发群，不发私聊。
BILI_ROOM_ID = os.environ.get("BILI_ROOM_ID", "915132").strip()
BILI_LIVE_ENABLED = os.environ.get("BILI_LIVE_ENABLED", "1").lower() not in (
    "0", "false", "no"
)
LIVE_URL = f"https://live.bilibili.com/{BILI_ROOM_ID}"


# ---------------- state ----------------
# 屏蔽词：待发布内容命中任意一个就不推（标题、摘要、正文都算）。
# 用意是避免群里出现敏感表述导致机器人被判违规。命中后直接标记已读，
# 不会每轮反复重试。想临时调整用环境变量 QQ_BLOCK_WORDS="词1,词2"。
BLOCK_WORDS = [
    w.strip()
    for w in os.environ.get(
        "QQ_BLOCK_WORDS", "中华民国,中華民國,台湾,臺灣"
    ).split(",")
    if w.strip()
]


def find_block_word(text: str) -> str | None:
    """返回命中的第一个屏蔽词，没命中返回 None。"""
    if not text:
        return None
    for w in BLOCK_WORDS:
        if w in text:
            return w
    return None


# ---------------- 群推送失败补推 ----------------
# QQ 平台偶尔会临时关闭「允许主动推送消息」，导致群推送报 40034105，
# 过一阵又自己恢复。这里把失败的目标记下来，下一轮先补推，避免永久丢失。
PENDING_MAX_AGE_HOURS = float(os.environ.get("QQ_PENDING_HOURS", "24"))
PENDING_MAX_RETRY = int(os.environ.get("QQ_PENDING_RETRY", "6"))


def load_pending(state: dict) -> list[dict]:
    """state.pending 结构：[{key, title, url, kind, image, targets:[{kind,id}], retry, at}]"""
    return state.get("pending") or []


def add_pending(state: dict, item: NewsItem, failed: list[tuple[str, str]]) -> None:
    """记录失败目标。同一 key 已存在就合并目标、累加重试次数。"""
    pending = state.setdefault("pending", [])
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    for rec in pending:
        if rec["key"] == item.key:
            have = {(t["kind"], t["id"]) for t in rec["targets"]}
            for kind, tid in failed:
                if (kind, tid) not in have:
                    rec["targets"].append({"kind": kind, "id": tid})
            rec["retry"] = rec.get("retry", 0) + 1
            rec["at"] = now
            return
    pending.append({
        "key": item.key,
        "title": item.title,
        "url": item.url,
        "kind": item.kind,
        "image": item.image,
        "summary": item.summary or "",
        "targets": [{"kind": k, "id": i} for k, i in failed],
        "retry": 1,
        "at": now,
    })


def prune_pending(state: dict) -> int:
    """丢掉过期或重试太多次的记录，返回丢弃数量。"""
    pending = state.get("pending") or []
    keep, drop = [], 0
    now = datetime.now().astimezone()
    for rec in pending:
        try:
            at = datetime.strptime(rec.get("at", ""), "%Y-%m-%dT%H:%M:%S%z")
            age_h = (now - at).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            age_h = 0
        if age_h > PENDING_MAX_AGE_HOURS or rec.get("retry", 0) > PENDING_MAX_RETRY:
            drop += 1
            print(f"[pending-drop] {rec['key']} 放弃补推"
                  f"（{age_h:.0f} 小时前，重试 {rec.get('retry', 0)} 次）",
                  file=sys.stderr)
        else:
            keep.append(rec)
    state["pending"] = keep
    return drop


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text("utf-8"))
            data.setdefault("pushed", [])
            data.setdefault("pending", [])
            data.setdefault("live", {})
            return data
        except Exception:  # noqa: BLE001
            pass
    return {"pushed": [], "pending": [], "live": {}, "updated_at": None}


def save_state(state: dict) -> None:
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    # 只留最近 500 条，防止无限增长
    state["pushed"] = [str(x) for x in state["pushed"]][-500:]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------------- 渲染 ----------------
def render(item: NewsItem) -> str:
    lines = [f"【战争雷霆】{item.title}"]
    summary = (item.summary or "").strip()
    if summary:
        if len(summary) > SUMMARY_LIMIT:
            summary = summary[:SUMMARY_LIMIT].rstrip() + "…"
        lines.append("")
        lines.append(summary)
    lines.append("")
    lines.append(item.url)
    return "\n".join(lines)


MD_IMG_W = os.environ.get("QQ_MD_IMG_W", "520")
MD_IMG_H = os.environ.get("QQ_MD_IMG_H", "294")
# 更新日志的列表封面是 378x213 缩略图，按原尺寸显示才不糊
MD_CL_IMG_W = os.environ.get("QQ_MD_CL_IMG_W", "378")
MD_CL_IMG_H = os.environ.get("QQ_MD_CL_IMG_H", "213")
MD_IMAGE = os.environ.get("QQ_MD_IMAGE", "1").lower() not in ("0", "false", "no")


def render_markdown(item: NewsItem, image_url: str | None = None) -> str:
    """一条 markdown 消息的正文。

    要点（都是实测出来的）：
    - 图片必须带尺寸 `![alt #600px #338px](url)`，只写 `![]()` 会渲染成空白
    - 图片放最前面，观感比夹在标题和正文之间好
    - 标题用 ##，客户端渲染成大字加粗
    - 链接靠底部按钮，正文里不再重复放裸 URL
    - 更新日志只发标题，正文是条目清单，截在半句上反而难看
    - image_url 传空字符串表示本条不带图（转存失败时降级）
    """
    parts: list[str] = []
    img = item.image if image_url is None else image_url
    if MD_IMAGE and img:
        w, h = (
            (MD_CL_IMG_W, MD_CL_IMG_H)
            if item.kind == "changelog"
            else (MD_IMG_W, MD_IMG_H)
        )
        parts.append(f"![封面 #{w}px #{h}px]({img})")
    parts.append(f"## {item.title}")

    if item.kind != "changelog":
        summary = (item.summary or "").strip()
        if summary:
            if len(summary) > 220:
                summary = summary[:220].rstrip() + "…"
            parts.append(summary)

    return "\n\n".join(parts)


def render_digest(items: list[NewsItem]) -> str:
    """一次来了多条新内容时合并成一条消息，每条标题各自可点。

    版本更新当天官网常常一次性放出好几条（完整更新日志 + 若干开发日志 +
    商店活动），逐条发会把群刷爆，所以超过 BURST_THRESHOLD 就合并。
    """
    ordered = list(reversed(items))          # 最新的排最前
    lines = [f"## 📰 战争雷霆 · {len(items)} 条新内容", ""]
    for it in ordered[:BURST_MAX_ITEMS]:
        lines.append(f"[{it.title}]({it.url})")
        lines.append("")
    if len(items) > BURST_MAX_ITEMS:
        lines.append(f"…另有 {len(items) - BURST_MAX_ITEMS} 条，请到官网查看")
    return "\n".join(lines).strip()


def render_live_markdown(info: LiveInfo, image_url: str | None = None) -> str:
    """B 站开播通知卡片（markdown + 按钮，复用资讯卡片的样式规则）。"""
    parts: list[str] = []
    img = info.cover if image_url is None else image_url
    if MD_IMAGE and img:
        parts.append(f"![直播间封面 #{MD_IMG_W}px #{MD_IMG_H}px]({img})")
    parts.append("## 🔴 开播了！")
    title = (info.title or "").strip()
    if title:
        parts.append(f"**{title}**")
    parts.append("正在直播，点击下方按钮进入直播间")
    return "\n\n".join(parts)


def check_live(
    state: dict,
    dry_run: bool = False,
    init: bool = False,
    bot_factory=QQBot,
    fetch=fetch_live_info,
) -> bool:
    """检测 B 站是否开播；开播时只推送到群，不发私聊。

    用每场直播的 live_time 当 session key：同一场不会重复发，
    下播后重开（live_time 变了）会再通知。失败不记 state，下一轮重试。
    """
    if not BILI_LIVE_ENABLED:
        return False

    info = fetch(BILI_ROOM_ID)
    key = info.session_key
    if not key:
        print(f"[live] 未开播（live_status={info.live_status}）")
        return False

    prev = (state.get("live") or {}).get("last_live_time")
    if prev == key:
        return False

    if dry_run:
        print(f"[live] 检测到开播（dry-run，不发送）: {info.title} live_time={key}")
        return False
    if init:
        state["live"] = {
            "room_id": BILI_ROOM_ID,
            "last_live_time": key,
            "last_title": info.title,
        }
        save_state(state)
        return False

    bot = bot_factory()
    groups = GROUP_OPENIDS or bot.group_openids
    if not groups:
        print("[live-warn] 没有配置群目标，无法发送开播通知", file=sys.stderr)
        return False

    md_img: str | None = None
    if MD_IMAGE and info.cover:
        try:
            md_img = bot.upload_media_image_from_url(info.cover)
        except Exception as e:  # noqa: BLE001
            print(f"[live-warn] 直播间封面转存失败，本条不带图: {e}", file=sys.stderr)
            md_img = ""

    payload = render_live_markdown(info, image_url=md_img)
    hit = find_block_word(payload)
    if hit:
        print(f"[live-block] 直播间标题含屏蔽词「{hit}」，不推送")
        state["live"] = {
            "room_id": BILI_ROOM_ID,
            "last_live_time": key,
            "last_title": info.title,
            "blocked_word": hit,
        }
        save_state(state)
        return False

    ok = 0
    for gid in groups:
        try:
            bot.send_group_news(
                payload, LIVE_URL, label="📺 进入直播间", group_openid=gid
            )
            ok += 1
            print(f"[live-ok] 开播通知已发群 {gid[:8]}… | {info.title}")
        except QQBotError as e:
            print(f"[live-fail] 群 {gid[:8]}…: {e}", file=sys.stderr)

    if ok == len(groups):
        state["live"] = {
            "room_id": BILI_ROOM_ID,
            "last_live_time": key,
            "last_title": info.title,
            "notified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        save_state(state)
        return True

    print(
        f"[live-warn] 开播通知成功 {ok}/{len(groups)} 个群，下一轮重试",
        file=sys.stderr,
    )
    return False


# ---------------- 主流程 ----------------
def retry_pending(state: dict, bot_factory=QQBot) -> int:
    """补推 state.pending 里记录的失败目标，返回成功补推的条目数。"""
    pending = state.get("pending") or []
    if not pending:
        return 0

    print(f"[pending] 有 {len(pending)} 条待补推")
    bot = bot_factory()
    done = 0
    still: list[dict] = []

    for rec in pending:
        item = NewsItem(
            id=rec["key"].split(":")[-1] if ":" in rec["key"] else rec["key"],
            title=rec["title"],
            url=rec["url"],
            image=rec.get("image") or "",
            summary=rec.get("summary") or "",
            kind=rec.get("kind", "news"),
        )
        if rec["key"].startswith("cl:"):
            item.kind = "changelog"

        label = {
            "changelog": "📖 查看更新日志",
        }.get(item.kind, "📖 阅读全文")

        failed_now: list[dict] = []
        for tgt in rec["targets"]:
            kind, tid = tgt["kind"], tgt["id"]
            name = "群" if kind == "group" else "私聊"
            try:
                md_img = None
                if MD_IMAGE and item.image:
                    try:
                        md_img = bot.upload_media_image_from_url(item.image)
                    except Exception:  # noqa: BLE001
                        md_img = ""
                payload = render_markdown(item, image_url=md_img)
                if MODE in ("markdown", "both"):
                    if kind == "group":
                        bot.send_group_news(payload, item.url, label=label,
                                            group_openid=tid)
                    else:
                        bot.send_user_news(payload, item.url, label=label,
                                           user_openid=tid)
                else:
                    if kind == "group":
                        bot.send_group_text(payload, group_openid=tid)
                    else:
                        bot.send_user_text(payload, user_openid=tid)
                print(f"[pending-ok] {rec['key']} -> {name} {tid[:8]}…")
            except QQBotError as e:
                print(f"[pending-fail] {rec['key']} -> {name} {tid[:8]}…: {e}",
                      file=sys.stderr)
                failed_now.append(tgt)
        if failed_now:
            rec["targets"] = failed_now
            rec["retry"] = rec.get("retry", 0) + 1
            still.append(rec)
        else:
            done += 1

    state["pending"] = still
    save_state(state)
    if done:
        print(f"[pending] 补推成功 {done} 条，剩余 {len(still)} 条")
    return done


def run_once(dry_run: bool = False, init: bool = False, pages: int = 2) -> int:
    state = load_state()
    known = state["pushed"]
    items = find_new(known=known, pages=pages)

    # 先补推上一轮失败的目标（群被临时关权限之类），补完再处理新内容。
    if not dry_run and not init:
        prune_pending(state)
        if state.get("pending"):
            retry_pending(state, bot_factory=QQBot)

    # 开播通知独立于新闻：没有新闻也要检查；只发群，失败不影响新闻推送。
    if not init:
        try:
            check_live(state, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001
            print(f"[live-warn] 开播状态检查失败: {e}", file=sys.stderr)

    if not items:
        print("没有新消息")
        if init:
            save_state(state)
        return 0

    # 时间过滤（默认关闭）：只有显式设置 QQ_MAX_AGE_HOURS 才生效
    stale: list[NewsItem] = []
    if MAX_AGE_HOURS > 0:
        stale = [i for i in items if i.age_hours is not None and i.age_hours > MAX_AGE_HOURS]
    if stale:
        for i in stale:
            state["pushed"].append(i.key)
            print(f"[stale] 跳过 {i.key}《{i.title}》（约 {i.age_hours:.0f} 小时前，精度±24h）")
        items = [i for i in items if i not in stale]
        if not dry_run:
            save_state(state)
        if not items:
            print(f"本次没有 {MAX_AGE_HOURS:.0f} 小时内的新内容，已把 {len(stale)} 条旧内容标记为已读")
            return 0

    # 最后一道保险：items 此时是「最新在前」的页面顺序，保留最新的 N 条
    if len(items) > MAX_PUSH_PER_RUN:
        overflow = items[MAX_PUSH_PER_RUN:]
        print(f"[cap] 本次发现 {len(items)} 条，超过单次上限 {MAX_PUSH_PER_RUN}，"
              f"只推最新 {MAX_PUSH_PER_RUN} 条，其余 {len(overflow)} 条标记已读")
        for i in overflow:
            state["pushed"].append(i.key)
            print(f"[cap-skip] {i.key} {i.title[:40]}")
        items = items[:MAX_PUSH_PER_RUN]
        if not dry_run:
            save_state(state)

    # 官网顺序是最新在前，倒着发，让群里最后一条是最新的
    items.reverse()

    if init:
        state["pushed"].extend(i.key for i in items)
        for i in items:
            print(f"[init] 记为已推送 {i.key} {i.title}")
        save_state(state)
        return 0

    bot = None if dry_run else QQBot()

    # 批量合并（默认关闭）：BURST_THRESHOLD>0 且新内容超过阈值才启用
    if BURST_THRESHOLD > 0 and len(items) > BURST_THRESHOLD and MODE in ("markdown", "both"):
        digest = render_digest(items)
        if dry_run:
            print("-" * 60)
            print(f"[digest] 合并 {len(items)} 条")
            print(digest)
        else:
            assert bot is not None
            bot.send_group_markdown_text(digest)
            print(f"[digest] {len(items)} 条新内容合并成 1 条发送")
            for it in items:
                state["pushed"].append(it.key)
            save_state(state)
        return 0

    sent = 0
    for idx, item in enumerate(items):
        text = render_markdown(item) if MODE in ("markdown", "both") else render(item)

        # 屏蔽词检查：命中就不发，并标记已读，避免每轮重复命中
        hit = find_block_word(text)
        if hit:
            print(f"[block] {item.key}《{item.title[:36]}》含屏蔽词「{hit}」，不推送")
            if not dry_run:
                state["pushed"].append(item.key)
                save_state(state)
            continue

        if dry_run:
            print("-" * 60)
            print(f"[mode={MODE}]")
            print(text)
            sent += 1
            continue
        try:
            assert bot is not None
            # both 模式先补一张封面图，失败就跳过，不影响主消息
            if MODE == "both" and item.image:
                try:
                    bot.send_group_image_url(item.image)
                    print(f"[img] {item.id} {item.image[:70]}")
                    time.sleep(IMG_GAP)
                except QQBotError as e:
                    print(f"[img-skip] {item.id} 图片没发出去: {e}", file=sys.stderr)
            label = {
                "changelog": "📖 查看更新日志",
            }.get(item.kind, "📖 阅读全文")

            # 图片只转存一次，多个群共用同一个 qqbot-media:// 引用
            if MODE in ("markdown", "both"):
                md_img: str | None = None
                if MD_IMAGE and item.image:
                    try:
                        md_img = bot.upload_media_image_from_url(item.image)
                        print(f"[img-up] {item.id} 封面已转存素材库")
                    except Exception as e:  # noqa: BLE001
                        print(f"[img-skip] {item.id} 封面转存失败，本条不带图: {e}",
                              file=sys.stderr)
                        md_img = ""
                payload = render_markdown(item, image_url=md_img)
            else:
                payload = render(item)

            # 推送目标：群 + 私聊。任一为空就不发该类。
            groups = GROUP_OPENIDS or bot.group_openids
            users = C2C_OPENIDS or bot.user_openids
            targets = [("group", g) for g in groups] + [("user", u) for u in users]
            if not targets:
                raise QQBotError(None, "没有配置任何推送目标（QQ_GROUP_OPENID / QQ_C2C_OPENID）")

            ok_targets: list[str] = []
            fail_targets: list[tuple[str, str]] = []
            for kind, tid in targets:
                label_name = "群" if kind == "group" else "私聊"
                try:
                    if MODE in ("markdown", "both"):
                        if kind == "group":
                            bot.send_group_news(payload, item.url, label=label,
                                                group_openid=tid)
                        else:
                            bot.send_user_news(payload, item.url, label=label,
                                               user_openid=tid)
                    else:
                        if kind == "group":
                            bot.send_group_text(payload, group_openid=tid)
                        else:
                            bot.send_user_text(payload, user_openid=tid)
                    ok_targets.append(f"{label_name}{tid[:8]}")
                except QQBotError as e:
                    fail_targets.append((kind, tid))
                    print(f"[fail] {item.key} -> {label_name} {tid[:8]}…: {e}",
                          file=sys.stderr)

            if not ok_targets:
                # 一条都没发出去就不记 state，下一轮重试
                raise QQBotError(None, f"全部 {len(targets)} 个目标发送失败")

            sent += 1
            print(f"[ok] {item.key} {item.title} -> {len(ok_targets)}/{len(targets)} 个目标"
                  f"（{', '.join(ok_targets)}）")
            if fail_targets:
                # 记入 pending，下一轮先补推，避免永久丢失
                add_pending(state, item, fail_targets)
                save_state(state)
                print(f"[warn] {item.key} 有 {len(fail_targets)} 个目标失败，"
                      f"已记入待补推队列（下一轮自动重试）",
                      file=sys.stderr)
        except QQBotError as e:
            print(f"[fail] {item.id} {item.title} -> {e}", file=sys.stderr)
            # 权限/凭证类的错误重试也没用，直接停下等修
            if e.code in (40034105, 100016, 11255):
                save_state(state)
                return 1
            continue
        state["pushed"].append(item.key)
        save_state(state)
        if idx != len(items) - 1:
            time.sleep(SEND_GAP)

    save_state(state)
    print(f"完成，发送 {sent} 条")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印不发送")
    ap.add_argument("--init", action="store_true", help="把现有新闻全部标记为已推送")
    ap.add_argument("--pages", type=int, default=2,
                    help="每个源抓取页数，默认 2 页（新闻 36 条 / 更新日志 24 条），"
                         "防 Actions 停摆后恢复时漏中间的内容")
    ap.add_argument("--loop", type=int, default=0, help="常驻轮询间隔秒数")
    args = ap.parse_args()

    if args.loop:
        while True:
            try:
                run_once(dry_run=args.dry_run, pages=args.pages)
            except Exception as e:  # noqa: BLE001
                print(f"[error] {e}", file=sys.stderr)
            time.sleep(args.loop)

    return run_once(dry_run=args.dry_run, init=args.init, pages=args.pages)


if __name__ == "__main__":
    raise SystemExit(main())
