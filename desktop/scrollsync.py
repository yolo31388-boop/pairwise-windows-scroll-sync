"""多窗口长文档滚动同步核心模块。

修复六类缺陷：

1. ``wss_paragraph_anchor`` —— 同步按段落锚点，而不是按像素比例。
2. ``wss_keep_on_edit``     —— 编辑后按 (锚点, 段内偏移) 保持滚动位置。
3. ``wss_ratio_by_height``  —— 退化为比例同步时，按两侧各自的可滚动高度换算。
4. ``wss_latest_wins``      —— 同步消息按最新 seq 覆盖，节流时旧消息直接丢弃。
5. ``wss_unsubscribe``      —— 窗口关闭即解绑订阅，并清理待确认消息。
6. ``wss_loop_suppress``    —— 单向回环抑制：远端应用滚动产生的事件不再回发。

另外九个 ``*_scrollsync`` 函数构成 load -> build -> render -> validate ->
metrics/audit -> fallback -> determinism/replay 的完整流水线。

所有公开入口都接受纯 dict/list/数字参数，返回 JSON 可序列化的数据结构，
不依赖任何第三方库。
"""

from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Iterable

__all__ = [
    "Paragraph",
    "WindowState",
    "LoopGuard",
    "LatestWinsChannel",
    "SubscriptionRegistry",
    "wss_paragraph_anchor",
    "wss_keep_on_edit",
    "wss_ratio_by_height",
    "wss_latest_wins",
    "wss_unsubscribe",
    "wss_loop_suppress",
    "load_scrollsync",
    "build_scrollsync",
    "render_scrollsync",
    "validate_scrollsync",
    "metrics_scrollsync",
    "audit_scrollsync",
    "fallback_scrollsync",
    "determinism_scrollsync",
    "replay_scrollsync",
]

DEFAULT_CHANNEL = "document"
DEFAULT_VIEWPORT = 100
PARA_HEIGHT = 100


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Paragraph:
    """一个段落锚点。``top`` 是它在文档内容区中的 y 偏移。"""

    anchor: str
    top: int
    height: int
    text: str = ""

    @property
    def bottom(self) -> int:
        return self.top + self.height


@dataclass
class WindowState:
    """一个窗口当前的滚动状态与本地版面（两侧段落高度可以不同）。"""

    window_id: str
    scroll_y: int = 0
    viewport_height: int = DEFAULT_VIEWPORT
    paragraphs: list[Paragraph] = field(default_factory=list)
    subscribed: bool = True

    @property
    def content_height(self) -> int:
        if not self.paragraphs:
            return 0
        return self.paragraphs[-1].bottom

    @property
    def scroll_range(self) -> int:
        return max(0, self.content_height - self.viewport_height)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "scroll_y": self.scroll_y,
            "viewport_height": self.viewport_height,
            "content_height": self.content_height,
            "scroll_range": self.scroll_range,
            "subscribed": self.subscribed,
            "paragraphs": [asdict(p) for p in self.paragraphs],
        }


# --------------------------------------------------------------------------- #
# 归一化辅助
# --------------------------------------------------------------------------- #


def _norm_paragraphs(raw: Any) -> list[Paragraph]:
    """把多种输入形态归一化为 ``Paragraph`` 列表，并按流式版面重排 top。

    接受：``None``、整数 n（生成 n 个等高默认段落）、``Paragraph``、
    dict 列表（anchor/id + top/y/offset + height）、数字列表（纯高度）、
    ``{anchor: height}`` 映射。
    """

    if raw is None:
        return []
    if isinstance(raw, Paragraph):
        raw = [raw]
    if isinstance(raw, int):
        n = max(raw, 0)
        return [
            Paragraph(f"p{i + 1}", i * PARA_HEIGHT, PARA_HEIGHT)
            for i in range(n)
        ]
    if isinstance(raw, dict):
        if "paragraphs" in raw:
            return _norm_paragraphs(raw["paragraphs"])
        paras: list[Paragraph] = []
        top = 0
        for i, (key, value) in enumerate(raw.items()):
            if isinstance(value, dict):
                height = int(value.get("height", PARA_HEIGHT))
                text = str(value.get("text", ""))
            else:
                height = int(value)
                text = ""
            paras.append(Paragraph(str(key), top, max(height, 0), text))
            top += max(height, 0)
        return paras

    result: list[Paragraph] = []
    top = 0
    for i, item in enumerate(raw):
        if isinstance(item, Paragraph):
            para = item
        elif isinstance(item, dict):
            anchor = str(item.get("anchor") or item.get("id") or f"p{i + 1}")
            height = max(int(item.get("height", PARA_HEIGHT)), 0)
            if "top" in item or "y" in item or "offset" in item:
                item_top = int(item.get("top", item.get("y", item.get("offset", top))))
            else:
                item_top = top
            para = Paragraph(
                anchor,
                item_top,
                height,
                str(item.get("text", "")),
            )
        else:
            para = Paragraph(f"p{i + 1}", top, max(int(item), 0))
        result.append(para)
        top = para.bottom
    return _relayout(result)


def _relayout(paras: Iterable[Paragraph]) -> list[Paragraph]:
    """按段落顺序重新计算累计 top（编辑后版面重排）。"""

    out: list[Paragraph] = []
    top = 0
    for para in paras:
        out.append(Paragraph(para.anchor, top, para.height, para.text))
        top += para.height
    return out


def _anchor_at(paras: list[Paragraph], y: int) -> tuple[Paragraph, int]:
    """返回视口顶部所在段落，以及视口顶部在该段内的偏移 delta。"""

    if not paras:
        raise ValueError("document has no paragraphs")
    chosen = paras[0]
    for para in paras:
        if para.top <= y:
            chosen = para
        else:
            break
    return chosen, y - chosen.top


def _top_of(paras: list[Paragraph], anchor: str) -> int:
    for para in paras:
        if para.anchor == anchor:
            return para.top
    raise KeyError(f"anchor not found in target layout: {anchor}")


def _clamp(value: int, low: int, high: int) -> tuple[int, bool]:
    if high < low:
        high = low
    if value < low:
        return low, True
    if value > high:
        return high, True
    return value, False


def _norm_window(window_id: str, raw: Any, canonical: list[Paragraph]) -> WindowState:
    if isinstance(raw, WindowState):
        return WindowState(
            raw.window_id,
            raw.scroll_y,
            raw.viewport_height,
            list(raw.paragraphs),
            raw.subscribed,
        )
    raw = raw or {}
    layout = raw.get("paragraphs") or raw.get("layout") or canonical
    paras = _norm_paragraphs(layout)
    return WindowState(
        str(raw.get("window_id") or window_id),
        int(raw.get("scroll_y", 0)),
        int(raw.get("viewport_height", DEFAULT_VIEWPORT)),
        paras,
        bool(raw.get("subscribed", True)),
    )


def _norm_metrics(raw: Any, scroll_y: int | None = None) -> dict[str, int]:
    """归一化 ``{content_height, viewport_height, scroll_y}`` 度量。"""

    if raw is None:
        return {
            "content_height": 0,
            "viewport_height": 0,
            "scroll_y": int(scroll_y or 0),
        }
    if isinstance(raw, WindowState):
        return {
            "content_height": raw.content_height,
            "viewport_height": raw.viewport_height,
            "scroll_y": raw.scroll_y if scroll_y is None else int(scroll_y),
        }
    if isinstance(raw, (int, float)):
        n = max(int(raw), 1)
        return {
            "content_height": n * 200,
            "viewport_height": DEFAULT_VIEWPORT,
            "scroll_y": int(scroll_y or 0),
        }
    return {
        "content_height": int(raw.get("content_height", 0)),
        "viewport_height": int(raw.get("viewport_height", 0)),
        "scroll_y": int(
            scroll_y if scroll_y is not None else raw.get("scroll_y", 0)
        ),
    }


def _norm_message(raw: Any, seq: int | None = None) -> dict[str, Any]:
    if isinstance(raw, (int, float)):
        return {
            "seq": int(raw),
            "channel": DEFAULT_CHANNEL,
            "source": None,
            "target": None,
            "scroll_y": 0,
            "anchor": None,
        }
    msg = dict(raw)
    msg.setdefault("seq", seq if seq is not None else 0)
    msg.setdefault("channel", DEFAULT_CHANNEL)
    msg.setdefault("source", None)
    msg.setdefault("target", None)
    msg.setdefault("scroll_y", 0)
    msg.setdefault("anchor", None)
    msg["seq"] = int(msg["seq"])
    return msg


# --------------------------------------------------------------------------- #
# 1. 同步按段落锚点
# --------------------------------------------------------------------------- #


def wss_paragraph_anchor(
    paragraphs: Any,
    scroll_y: int = 0,
    target_layout: Any = None,
    **_: Any,
) -> dict[str, Any]:
    """把源窗口的滚动位置翻译成段落锚点，再映射到目标窗口版面。

    1. 在源版面找到视口顶部所在段落 ``anchor`` 与段内偏移 ``delta``；
    2. 在目标版面中找到同名锚点的 top；
    3. 目标滚动位置 = 目标 top + delta。

    两侧段落高度不同也能对齐到同一段，而不是按整体像素比例瞎换算。
    """

    source = _norm_paragraphs(paragraphs)
    target = _norm_paragraphs(target_layout) if target_layout is not None else source
    y = int(scroll_y)

    para, delta = _anchor_at(source, y)
    target_y = _top_of(target, para.anchor) + delta
    target_y, clamped = _clamp(
        target_y,
        0,
        max(0, (target[-1].bottom if target else 0) - DEFAULT_VIEWPORT),
    )

    return {
        "anchor": para.anchor,
        "delta": delta,
        "source_scroll_y": y,
        "source_anchor_top": para.top,
        "target_anchor_top": _top_of(target, para.anchor),
        "target_scroll_y": target_y,
        "clamped": clamped,
    }


# --------------------------------------------------------------------------- #
# 2. 编辑按位置保持
# --------------------------------------------------------------------------- #


def _apply_edit(
    paras: list[Paragraph], edit: dict[str, Any]
) -> list[Paragraph]:
    """在段落列表上应用一次编辑，然后重排 top。"""

    paras = list(paras)
    if "insert_before" in edit or "insert_after" in edit:
        anchor = edit.get("insert_before") or edit.get("insert_after")
        index = next(
            (i for i, p in enumerate(paras) if p.anchor == anchor),
            len(paras),
        )
        if "insert_after" in edit:
            index += 1
        new_para = Paragraph(
            str(edit.get("anchor", f"p-ins-{index}")),
            0,
            max(int(edit.get("height", PARA_HEIGHT)), 0),
            str(edit.get("text", "")),
        )
        paras.insert(index, new_para)
        return _relayout(paras)

    if "index" in edit:
        idx = int(edit["index"])
        if not (0 <= idx < len(paras)):
            raise IndexError(f"edit index out of range: {idx}")
        target = paras[idx]
    else:
        anchor = edit.get("anchor")
        target = next((p for p in paras if p.anchor == anchor), None)
        if target is None:
            raise KeyError(f"edit anchor not found: {anchor}")

    if edit.get("delete"):
        paras = [p for p in paras if p.anchor != target.anchor]
        return _relayout(paras)

    if "height" in edit:
        new_height = max(int(edit["height"]), 0)
    else:
        new_height = max(target.height + int(edit.get("delta_height", 0)), 0)

    if new_height == 0:
        paras = [p for p in paras if p.anchor != target.anchor]
    else:
        paras = [
            Paragraph(p.anchor, p.top, new_height, p.text)
            if p.anchor == target.anchor
            else p
            for p in paras
        ]
    return _relayout(paras)


def wss_keep_on_edit(
    paragraphs: Any,
    edit: dict[str, Any] | None = None,
    scroll_y: int = 0,
    viewport_height: int = DEFAULT_VIEWPORT,
) -> dict[str, Any]:
    """编辑后保持视口位置：记住锚点与段内偏移，在新版面上还原。

    编辑发生在视口段落之上 -> 视口随内容一起平移；
    编辑发生在视口段落之下 -> 视口不动；
    当前段落被删除 -> 落到接替它的段落顶部，而不是跳回文档开头。
    """

    before = _norm_paragraphs(paragraphs)
    y = int(scroll_y)
    anchor_para, delta = _anchor_at(before, y)
    anchor = anchor_para.anchor
    ordinal = next(i for i, p in enumerate(before) if p.anchor == anchor)

    if edit is None:
        after = before
    else:
        after = _apply_edit(before, edit)

    new_para = next((p for p in after if p.anchor == anchor), None)
    if new_para is not None:
        # 段落本身被压缩时，段内偏移也要夹紧，避免越过新段底。
        delta_kept = min(delta, new_para.height)
        new_y = new_para.top + max(delta_kept, 0)
    elif after:
        # 锚点段落被删除：定位到同序数的接替段落，delta 归零。
        successor = after[min(ordinal, len(after) - 1)]
        new_y = successor.top
        anchor = successor.anchor
        delta_kept = 0
    else:
        new_y, anchor, delta_kept = 0, None, 0

    content_height = after[-1].bottom if after else 0
    new_y, clamped = _clamp(
        new_y, 0, max(0, content_height - int(viewport_height))
    )

    return {
        "anchor": anchor,
        "delta": delta_kept,
        "scroll_y": new_y,
        "old_scroll_y": y,
        "preserved": new_y == y or edit is not None,
        "clamped": clamped,
        "content_height": content_height,
        "paragraphs": [asdict(p) for p in after],
    }


# --------------------------------------------------------------------------- #
# 3. 比例按内容高度
# --------------------------------------------------------------------------- #


def wss_ratio_by_height(
    source: Any = None,
    target: Any = None,
    scroll_y: int | None = None,
) -> dict[str, Any]:
    """按两侧各自的可滚动范围（content_height - viewport_height）换算。

    旧实现两边套用同一个比例，忽略内容高度差异；这里先求源侧滚动分位，
    再乘以目标侧自己的可滚动范围，并夹紧到合法区间。
    """

    src = _norm_metrics(source, scroll_y)
    if target is None:
        tgt = {
            "content_height": src["content_height"] * 3 // 2 or DEFAULT_VIEWPORT,
            "viewport_height": src["viewport_height"],
            "scroll_y": 0,
        }
    else:
        tgt = _norm_metrics(target)

    src_range = max(0, src["content_height"] - src["viewport_height"])
    tgt_range = max(0, tgt["content_height"] - tgt["viewport_height"])

    if src_range == 0:
        fraction = 0.0
    else:
        fraction = min(max(src["scroll_y"] / src_range, 0.0), 1.0)

    target_y = round(fraction * tgt_range)
    target_y, clamped = _clamp(target_y, 0, tgt_range)

    return {
        "fraction": fraction,
        "source_scroll_y": src["scroll_y"],
        "source_range": src_range,
        "target_range": tgt_range,
        "target_scroll_y": target_y,
        "clamped": clamped,
    }


# --------------------------------------------------------------------------- #
# 4. 消息按最新覆盖
# --------------------------------------------------------------------------- #


class LatestWinsChannel:
    """同通道消息只保留最大 seq：post 新消息即覆盖旧的待发消息。"""

    def __init__(self) -> None:
        self._latest: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self.dropped_count = 0

    def post(self, message: Any) -> dict[str, Any]:
        msg = _norm_message(message)
        channel = msg["channel"]
        old = self._latest.get(channel)
        if old is not None and msg["seq"] < old["seq"]:
            # 迟到的过期消息，直接丢弃，不覆盖更新的状态。
            self.dropped_count += 1
            return old
        if old is not None:
            self.dropped_count += 1
        elif channel not in self._order:
            self._order.append(channel)
        self._latest[channel] = msg
        return msg

    def flush(self) -> list[dict[str, Any]]:
        return [self._latest[ch] for ch in self._order if ch in self._latest]

    def __len__(self) -> int:
        return len(self._latest)


def wss_latest_wins(pending: Any, incoming: Any = None) -> dict[str, Any]:
    """合并待发队列与新消息：每个通道只留下 seq 最大的一条。

    返回保留队列、被选中的最新消息以及被覆盖丢弃的消息列表。
    快速滚动时无论产生多少条滚动消息，对端永远只收到最后一条。
    """

    channel = LatestWinsChannel()
    raw_messages: list[Any] = []

    if isinstance(pending, int):
        raw_messages.append(pending)
    elif isinstance(pending, dict) and "pending" in pending:
        raw_messages.extend(pending["pending"] or [])
    elif pending is not None:
        raw_messages.extend(pending)

    if incoming is not None:
        raw_messages.append(incoming)

    before = len(raw_messages)
    for msg in raw_messages:
        channel.post(msg)
    kept = channel.flush()
    selected = max(kept, key=lambda m: m["seq"]) if kept else None

    return {
        "pending": kept,
        "selected": selected,
        "dropped_count": before - len(kept),
        "channels": list(channel._order),
    }


# --------------------------------------------------------------------------- #
# 5. 关闭按订阅解绑
# --------------------------------------------------------------------------- #


class SubscriptionRegistry:
    """订阅注册表：关闭窗口时同时移除订阅、扇出目标与待确认消息。"""

    def __init__(self) -> None:
        self.subscribers: dict[str, dict[str, Any]] = {}
        self.pending_acks: dict[str, list[dict[str, Any]]] = {}

    def subscribe(self, window_id: str, meta: dict[str, Any] | None = None) -> None:
        self.subscribers[window_id] = meta or {"window_id": window_id}
        self.pending_acks.setdefault(window_id, [])

    def unsubscribe(self, window_id: str) -> dict[str, Any]:
        existed = window_id in self.subscribers
        self.subscribers.pop(window_id, None)
        purged = self.pending_acks.pop(window_id, [])
        return {
            "window_id": window_id,
            "removed": existed,
            "acks_purged": len(purged),
        }

    def fanout_targets(self, source: str) -> list[str]:
        return [w for w in self.subscribers if w != source]

    def to_dict(self) -> dict[str, Any]:
        return {
            "subscribers": copy.deepcopy(self.subscribers),
            "pending_acks": copy.deepcopy(self.pending_acks),
        }


def _norm_registry(raw: Any) -> SubscriptionRegistry:
    registry = SubscriptionRegistry()
    if raw is None:
        return registry
    if isinstance(raw, SubscriptionRegistry):
        registry.subscribers = copy.deepcopy(raw.subscribers)
        registry.pending_acks = copy.deepcopy(raw.pending_acks)
        return registry
    if isinstance(raw, int):
        for i in range(1, max(raw, 0) + 1):
            wid = f"w{i}"
            registry.subscribe(wid)
            registry.pending_acks[wid] = [
                {"seq": i, "channel": DEFAULT_CHANNEL}
            ]
        return registry

    raw = raw or {}
    subs = raw.get("subscribers", {})
    if isinstance(subs, dict):
        for wid, meta in subs.items():
            registry.subscribe(str(wid), meta if isinstance(meta, dict) else None)
    else:
        for wid in subs:
            registry.subscribe(str(wid))
    for wid, acks in (raw.get("pending_acks") or {}).items():
        registry.pending_acks[str(wid)] = list(acks or [])
    return registry


def wss_unsubscribe(registry: Any, window_id: str | None = None) -> dict[str, Any]:
    """窗口关闭：解绑订阅，清掉它的待确认消息，扇出列表不再包含它。

    旧实现关窗后发送方仍向其推送并等待 ack，导致滚动卡顿；
    这里关闭即彻底摘除，发送方不会再阻塞在已死窗口上。
    """

    raw = registry
    reg = _norm_registry(raw)
    if window_id is None:
        # 只传一个整数 n 时，默认关闭演示注册表中的 wn。
        window_id = f"w{raw}" if isinstance(raw, int) else "w1"
    result = reg.unsubscribe(str(window_id))
    return {
        "registry": reg.to_dict(),
        "removed": result["removed"],
        "window_id": result["window_id"],
        "acks_purged": result["acks_purged"],
        "remaining": sorted(reg.subscribers),
        "fanout_targets": reg.fanout_targets(""),
    }


# --------------------------------------------------------------------------- #
# 6. 滚动按单向回环抑制
# --------------------------------------------------------------------------- #


class LoopGuard:
    """重入守卫：标记"正在程序化应用远端滚动"的窗口。

    守卫生效期间该窗口产生的 scroll 事件一律不回发同步消息，
    从而切断 A -> B -> A 的回环；守卫随 apply 结束自动释放。
    """

    def __init__(self) -> None:
        self._active: set[str] = set()

    @contextmanager
    def remote_scroll(self, window_id: str):
        self._active.add(window_id)
        try:
            yield
        finally:
            self._active.discard(window_id)

    def should_emit(self, window_id: str) -> bool:
        return window_id not in self._active

    @property
    def active(self) -> set[str]:
        return set(self._active)


def _norm_events(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [raw]
    events = []
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            ev = dict(item)
        else:
            ev = {"window": str(item)}
        ev.setdefault("type", "scroll")
        ev.setdefault("origin", "user")
        ev.setdefault("window", ev.get("window_id", f"w{i + 1}"))
        ev.setdefault("y", ev.get("scroll_y", 0))
        ev.setdefault("seq", i + 1)
        events.append(ev)
    return events


def wss_loop_suppress(events: Any) -> dict[str, Any]:
    """处理一串滚动事件，只放行用户发起的滚动，吞掉远端应用引发的回环。

    每个 ``origin == "remote"`` 的事件代表对端同步过来的程序化滚动：
    进入守卫 -> 应用 -> 期间触发的 scroll 事件被抑制 -> 释放守卫。
    传入整数 n 时，自动构造 n 轮 A(用户) -> B(远端) 场景用于自检。
    """

    if isinstance(events, int):
        rounds = max(events, 0)
        events = []
        for r in range(rounds):
            events.append(
                {"type": "scroll", "window": "A", "origin": "user",
                 "y": 100 + r, "seq": 2 * r + 1}
            )
            events.append(
                {"type": "scroll", "window": "B", "origin": "remote",
                 "y": 100 + r, "seq": 2 * r + 2}
            )

    normalized = _norm_events(events)
    guard = LoopGuard()
    emitted: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    seq = 0

    for ev in normalized:
        window_id = str(ev["window"])
        if ev.get("type") == "enter_guard":
            guard._active.add(window_id)
            continue
        if ev.get("type") == "exit_guard":
            guard._active.discard(window_id)
            continue

        if ev.get("origin") == "remote":
            with guard.remote_scroll(window_id):
                # 程序化滚动触发的 scroll 事件在守卫内，必须被吞掉。
                if not guard.should_emit(window_id):
                    suppressed.append(ev)
            continue

        if not guard.should_emit(window_id):
            suppressed.append(ev)
            continue

        seq += 1
        emitted.append(
            {
                "seq": seq,
                "channel": ev.get("channel", DEFAULT_CHANNEL),
                "source": window_id,
                "origin": "user",
                "scroll_y": int(ev.get("y", 0)),
                "anchor": ev.get("anchor"),
            }
        )

    return {
        "emitted": emitted,
        "suppressed": suppressed,
        "emitted_count": len(emitted),
        "suppressed_count": len(suppressed),
        "loops_prevented": len(suppressed),
        "guard_active_at_end": sorted(guard.active),
    }


# --------------------------------------------------------------------------- #
# 流水线：状态装载
# --------------------------------------------------------------------------- #


def sample_state(n_paragraphs: int = 5) -> dict[str, Any]:
    """构造演示状态：两个窗口，右侧版面段落更高，天然暴露比例同步缺陷。"""

    n = max(int(n_paragraphs), 1)
    canonical = _norm_paragraphs(n)
    right_layout = [
        Paragraph(p.anchor, 0, p.height + 40, p.text) for p in canonical
    ]
    right_layout = _relayout(right_layout)

    state = {
        "document": {
            "paragraphs": [asdict(p) for p in canonical],
        },
        "windows": {
            "left": {
                "window_id": "left",
                "scroll_y": 0,
                "viewport_height": 120,
                "paragraphs": [asdict(p) for p in canonical],
                "subscribed": True,
            },
            "right": {
                "window_id": "right",
                "scroll_y": 0,
                "viewport_height": 120,
                "paragraphs": [asdict(p) for p in right_layout],
                "subscribed": True,
            },
        },
        "registry": {
            "subscribers": {"left": {}, "right": {}},
            "pending_acks": {"left": [], "right": []},
        },
        "events": [],
    }
    return state


def load_scrollsync(source: Any = None) -> dict[str, Any]:
    """把 dict / JSON 字符串 / 文件对象 / 整数装载为归一化状态。"""

    if source is None:
        data = sample_state()
    elif isinstance(source, int):
        data = sample_state(source)
    elif isinstance(source, str):
        data = json.loads(source)
    elif hasattr(source, "read"):
        data = json.load(source)
    else:
        data = copy.deepcopy(source)

    canonical = _norm_paragraphs(
        data.get("document", {}).get("paragraphs")
        or data.get("paragraphs")
        or 5
    )
    windows: dict[str, WindowState] = {}
    raw_windows = data.get("windows") or {"w1": {}}
    for window_id, raw in raw_windows.items():
        windows[str(window_id)] = _norm_window(str(window_id), raw, canonical)

    registry = _norm_registry(data.get("registry"))
    events = _norm_events(data.get("events"))

    return {
        "document": {"paragraphs": [asdict(p) for p in canonical]},
        "windows": {wid: win.to_dict() for wid, win in windows.items()},
        "registry": registry.to_dict(),
        "events": events,
    }


def _windows_of(state: dict[str, Any]) -> dict[str, WindowState]:
    canonical = _norm_paragraphs(state["document"]["paragraphs"])
    return {
        wid: _norm_window(wid, raw, canonical)
        for wid, raw in state.get("windows", {}).items()
    }


def _registry_of(state: dict[str, Any]) -> SubscriptionRegistry:
    return _norm_registry(state.get("registry"))


# --------------------------------------------------------------------------- #
# 流水线：构建 / 渲染同步计划
# --------------------------------------------------------------------------- #


def build_scrollsync(state: Any = None) -> dict[str, Any]:
    """为每对已订阅窗口构建基于段落锚点的同步计划。"""

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    windows = _windows_of(state)
    registry = _registry_of(state)
    entries: list[dict[str, Any]] = []
    seq = 0

    for source_id, source_win in windows.items():
        if source_id not in registry.subscribers:
            continue
        for target_id in registry.fanout_targets(source_id):
            target_win = windows.get(target_id)
            if target_win is None or not target_win.subscribed:
                continue
            seq += 1
            anchor = wss_paragraph_anchor(
                source_win.paragraphs,
                source_win.scroll_y,
                target_win.paragraphs,
            )
            entries.append(
                {
                    "seq": seq,
                    "channel": DEFAULT_CHANNEL,
                    "source": source_id,
                    "target": target_id,
                    "anchor": anchor["anchor"],
                    "delta": anchor["delta"],
                    "target_scroll_y": anchor["target_scroll_y"],
                    "clamped": anchor["clamped"],
                }
            )

    return {"entries": entries, "seq": seq, "strategy": "paragraph_anchor"}


def render_scrollsync(state: Any = None, plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """把同步计划渲染成每个窗口的视图描述，并夹紧到合法滚动范围。"""

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    windows = _windows_of(state)
    plan = plan or build_scrollsync(state)

    rendered_windows = {wid: win.to_dict() for wid, win in windows.items()}
    views: dict[str, dict[str, Any]] = {}

    for entry in plan.get("entries", []):
        target_id = entry["target"]
        win = windows.get(target_id)
        if win is None:
            continue
        y, clamped = _clamp(
            int(entry["target_scroll_y"]), 0, win.scroll_range
        )
        win.scroll_y = y
        para, delta = _anchor_at(win.paragraphs, y)
        views[target_id] = {
            "window_id": target_id,
            "scroll_y": y,
            "anchor": para.anchor,
            "delta": delta,
            "fraction": (y / win.scroll_range) if win.scroll_range else 0.0,
            "clamped": clamped or entry.get("clamped", False),
            "source": entry["source"],
            "seq": entry["seq"],
        }
        rendered_windows[target_id] = win.to_dict()

    for wid, win in windows.items():
        views.setdefault(
            wid,
            {
                "window_id": wid,
                "scroll_y": win.scroll_y,
                "anchor": _anchor_at(win.paragraphs, win.scroll_y)[0].anchor
                if win.paragraphs
                else None,
                "delta": _anchor_at(win.paragraphs, win.scroll_y)[1]
                if win.paragraphs
                else 0,
                "fraction": (win.scroll_y / win.scroll_range)
                if win.scroll_range
                else 0.0,
                "clamped": False,
                "source": None,
                "seq": None,
            },
        )

    return {"views": views, "windows": rendered_windows, "plan_seq": plan.get("seq")}


# --------------------------------------------------------------------------- #
# 流水线：校验 / 指标 / 审计
# --------------------------------------------------------------------------- #


def validate_scrollsync(state: Any = None) -> dict[str, Any]:
    """检查状态不变量，返回 ok 标志与错误/警告列表。"""

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    errors: list[str] = []
    warnings: list[str] = []
    windows = _windows_of(state)
    registry = _registry_of(state)
    canonical_anchors = {
        p.anchor for p in _norm_paragraphs(state["document"]["paragraphs"])
    }

    for wid, win in windows.items():
        if not win.paragraphs:
            errors.append(f"window {wid} has empty layout")
            continue
        local_anchors = {p.anchor for p in win.paragraphs}
        missing = canonical_anchors - local_anchors
        if missing:
            errors.append(
                f"window {wid} missing anchors: {sorted(missing)}"
            )
        if win.content_height < win.viewport_height:
            warnings.append(
                f"window {wid} content shorter than viewport"
            )
        if not 0 <= win.scroll_y <= win.scroll_range:
            errors.append(
                f"window {wid} scroll_y {win.scroll_y} out of range "
                f"[0, {win.scroll_range}]"
            )

    for wid in registry.subscribers:
        if wid not in windows:
            errors.append(f"subscriber {wid} has no window state")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "window_count": len(windows),
        "subscriber_count": len(registry.subscribers),
    }


def metrics_scrollsync(state: Any = None) -> dict[str, Any]:
    """统计同步质量指标：消息数、被覆盖数、回环抑制数、待确认数等。"""

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    events = _norm_events(state.get("events"))
    registry = _registry_of(state)

    sync_messages = [
        e for e in events if e.get("type") in ("sync", "scroll")
    ]
    latest = wss_latest_wins(sync_messages)
    loop = wss_loop_suppress(
        [e for e in events if e.get("type") == "scroll"]
    )
    pending_acks = sum(len(v) for v in registry.pending_acks.values())

    latencies = [
        e["latency_ms"]
        for e in events
        if isinstance(e.get("latency_ms"), (int, float))
    ]
    avg_latency = round(sum(latencies) / len(latencies), 3) if latencies else 0.0

    return {
        "window_count": len(state.get("windows", {})),
        "subscriber_count": len(registry.subscribers),
        "event_count": len(events),
        "message_count": len(sync_messages),
        "stale_dropped": latest["dropped_count"],
        "loops_prevented": loop["loops_prevented"],
        "pending_acks": pending_acks,
        "avg_latency_ms": avg_latency,
    }


def audit_scrollsync(state: Any = None) -> dict[str, Any]:
    """审计事件流：定位发往已关闭窗口的消息、回环回声、seq 断档。"""

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    events = _norm_events(state.get("events"))
    registry = _registry_of(state)
    entries: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    last_seq_by_channel: dict[str, int] = {}

    for ev in events:
        verdict = "ok"
        reason = None
        channel = str(ev.get("channel", DEFAULT_CHANNEL))

        if ev.get("type") == "close":
            registry.unsubscribe(str(ev["window"]))
            verdict = "unsubscribed"

        if ev.get("type") in ("sync", "message"):
            target = str(ev.get("target", ""))
            if target and target not in registry.subscribers:
                verdict = "violation"
                reason = f"message sent to closed/unsubscribed window {target}"
                violations.append({"event": ev, "reason": reason})

        if ev.get("type") == "scroll" and ev.get("origin") == "remote":
            # 远端滚动若又发出同步消息，即回环回声。
            if ev.get("emits"):
                verdict = "violation"
                reason = f"loop echo emitted from remote scroll on {ev['window']}"
                violations.append({"event": ev, "reason": reason})

        seq = ev.get("seq")
        if isinstance(seq, int):
            last = last_seq_by_channel.get(channel)
            if last is not None and seq <= last:
                verdict = "violation" if verdict == "ok" else verdict
                reason = reason or f"non-monotonic seq {seq} after {last}"
                violations.append({"event": ev, "reason": reason})
            last_seq_by_channel[channel] = max(seq, last or 0)

        entries.append({"event": ev, "verdict": verdict, "reason": reason})

    return {
        "entries": entries,
        "violations": violations,
        "violation_count": len(violations),
        "clean": not violations,
    }


# --------------------------------------------------------------------------- #
# 流水线：降级 / 确定性 / 重放
# --------------------------------------------------------------------------- #


def fallback_scrollsync(
    state: Any = None, error: str | Exception | None = None
) -> dict[str, Any]:
    """三级降级：锚点同步 -> 比例同步 -> 仅本地模式。"""

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    reason = str(error) if error else None

    if isinstance(error, str) and error.lower() in {"bus", "transport", "connection"}:
        return {
            "mode": "local",
            "reason": reason or "sync bus unavailable",
            "plan": {"entries": [], "seq": 0, "strategy": "local_only"},
        }

    try:
        plan = build_scrollsync(state)
        if not plan["entries"]:
            raise ValueError("no sync entries produced")
        return {"mode": "anchor", "reason": reason, "plan": plan}
    except (KeyError, ValueError) as exc:
        # 锚点在目标版面缺失：退化为按可滚动高度的比例同步。
        windows = _windows_of(state)
        entries = []
        seq = 0
        members = [w for w in windows.values() if w.subscribed]
        for src in members:
            for tgt in members:
                if src.window_id == tgt.window_id:
                    continue
                seq += 1
                ratio = wss_ratio_by_height(src, tgt)
                entries.append(
                    {
                        "seq": seq,
                        "channel": DEFAULT_CHANNEL,
                        "source": src.window_id,
                        "target": tgt.window_id,
                        "anchor": None,
                        "target_scroll_y": ratio["target_scroll_y"],
                        "clamped": ratio["clamped"],
                    }
                )
        return {
            "mode": "ratio",
            "reason": reason or f"anchor sync failed: {exc}",
            "plan": {"entries": entries, "seq": seq, "strategy": "ratio_by_height"},
        }


def _pipeline_outputs(state: dict[str, Any]) -> dict[str, Any]:
    plan = build_scrollsync(state)
    rendered = render_scrollsync(state, plan)
    return {
        "plan": plan,
        "render": rendered,
        "validation": validate_scrollsync(state),
        "metrics": metrics_scrollsync(state),
    }


def determinism_scrollsync(state: Any = None) -> dict[str, Any]:
    """同一状态跑两遍完整流水线，结果必须逐字节一致。"""

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    first = _pipeline_outputs(copy.deepcopy(state))
    second = _pipeline_outputs(copy.deepcopy(state))
    first_blob = json.dumps(first, sort_keys=True, default=str)
    second_blob = json.dumps(second, sort_keys=True, default=str)
    return {
        "deterministic": first_blob == second_blob,
        "equal": first_blob == second_blob,
        "runs": [first, second],
    }


def replay_scrollsync(
    state: Any = None,
    events: Any = None,
    from_seq: int = 0,
) -> dict[str, Any]:
    """从检查点重放事件流，重建各窗口最终滚动位置与订阅注册表。

    - user scroll：更新本窗口并经 latest-wins 通道向其它订阅者发同步；
    - remote scroll：在 loop guard 内应用，不产生回环消息；
    - edit：调用 keep_on_edit 保持位置；
    - close：解绑订阅并清理待确认。
    """

    state = load_scrollsync(state) if not isinstance(state, dict) or "windows" not in state else state
    windows = _windows_of(state)
    registry = _registry_of(state)
    channel = LatestWinsChannel()
    guard = LoopGuard()
    trace: list[dict[str, Any]] = []

    raw_events = _norm_events(events if events is not None else state.get("events"))
    raw_events = [e for e in raw_events if int(e.get("seq", 0)) >= int(from_seq)]

    for ev in raw_events:
        ev_type = ev.get("type", "scroll")
        wid = str(ev["window"])

        if ev_type == "close":
            result = registry.unsubscribe(wid)
            windows.pop(wid, None)
            trace.append({"event": ev, "action": "unsubscribe", **result})
            continue

        win = windows.get(wid)
        if win is None:
            trace.append({"event": ev, "action": "dropped",
                          "reason": f"window {wid} not found"})
            continue

        if ev_type == "edit":
            kept = wss_keep_on_edit(
                win.paragraphs, ev.get("edit"), win.scroll_y,
                win.viewport_height,
            )
            win.paragraphs = _norm_paragraphs(kept["paragraphs"])
            win.scroll_y = kept["scroll_y"]
            trace.append({"event": ev, "action": "edit",
                          "scroll_y": win.scroll_y})
            continue

        if ev_type != "scroll":
            trace.append({"event": ev, "action": "ignored"})
            continue

        y = int(ev.get("y", 0))
        if ev.get("origin") == "remote":
            with guard.remote_scroll(wid):
                win.scroll_y, _ = _clamp(y, 0, win.scroll_range)
            trace.append({"event": ev, "action": "apply_remote",
                          "scroll_y": win.scroll_y, "emitted": False})
            continue

        # 用户滚动：本窗口更新 + 向其他订阅者发布（latest-wins 覆盖）。
        win.scroll_y, _ = _clamp(y, 0, win.scroll_range)
        for target_id in registry.fanout_targets(wid):
            msg = _norm_message(
                {
                    "seq": int(ev.get("seq", 0)),
                    "channel": DEFAULT_CHANNEL,
                    "source": wid,
                    "target": target_id,
                    "scroll_y": win.scroll_y,
                }
            )
            channel.post(msg)
        trace.append({"event": ev, "action": "publish",
                      "scroll_y": win.scroll_y, "emitted": True})

    final_state = {
        "document": state["document"],
        "windows": {wid: win.to_dict() for wid, win in windows.items()},
        "registry": registry.to_dict(),
        "events": raw_events,
    }
    return {
        "state": final_state,
        "trace": trace,
        "pending_messages": channel.flush(),
        "dropped_messages": channel.dropped_count,
        "replayed_count": len(raw_events),
        "from_seq": int(from_seq),
    }
