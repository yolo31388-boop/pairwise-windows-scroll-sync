"""六个真实缺陷场景的行为测试（不改动原始契约测试）。

对应题目：
1. 左窗口滚到第三节，右窗口找不到对应段落 -> 段落锚点
2. 右窗口编辑后左窗口跳回顶部           -> 编辑位置保持
3. 两侧内容高度不同，比例换算定位不齐     -> 按可滚动高度换算
4. 快速滚动消息被节流丢弃，对侧停在中间   -> 最新覆盖
5. 关窗后仍发消息并等确认，滚动卡顿       -> 订阅解绑
6. 同步消息来回回环                       -> 单向回环抑制
"""

import copy
import json

import pytest

from desktop.scrollsync import (
    LatestWinsChannel,
    LoopGuard,
    SubscriptionRegistry,
    audit_scrollsync,
    build_scrollsync,
    determinism_scrollsync,
    fallback_scrollsync,
    load_scrollsync,
    metrics_scrollsync,
    render_scrollsync,
    replay_scrollsync,
    validate_scrollsync,
    wss_keep_on_edit,
    wss_latest_wins,
    wss_loop_suppress,
    wss_paragraph_anchor,
    wss_ratio_by_height,
    wss_unsubscribe,
)


# --------------------------------------------------------------------------- #
# 1. 同步按段落锚点
# --------------------------------------------------------------------------- #


def test_paragraph_anchor_aligns_same_paragraph_across_different_heights():
    # 两侧同锚点但段落高度不同：右侧每个段落比左侧高 50px。
    left = [
        {"anchor": "p1", "height": 100},
        {"anchor": "p2", "height": 100},
        {"anchor": "p3", "height": 100},
        {"anchor": "p4", "height": 100},
    ]
    right = [
        {"anchor": "p1", "height": 150},
        {"anchor": "p2", "height": 150},
        {"anchor": "p3", "height": 150},
        {"anchor": "p4", "height": 150},
    ]

    # 左窗口滚到第三节开头：p3.top = 200。
    result = wss_paragraph_anchor(left, scroll_y=200, target_layout=right)

    assert result["anchor"] == "p3"
    assert result["delta"] == 0
    # 右侧 p3.top = 300，而不是按像素比例得到的 300 之外的错误值。
    assert result["target_scroll_y"] == 300


def test_paragraph_anchor_keeps_intra_paragraph_delta():
    left = [
        {"anchor": "p1", "height": 100},
        {"anchor": "p2", "height": 100},
    ]
    right = [
        {"anchor": "p1", "height": 400},
        {"anchor": "p2", "height": 400},
    ]
    # 视口停在 p2 内部 30px 处。
    result = wss_paragraph_anchor(left, scroll_y=130, target_layout=right)
    assert result["anchor"] == "p2"
    assert result["delta"] == 30
    assert result["target_scroll_y"] == 430


# --------------------------------------------------------------------------- #
# 2. 编辑按位置保持
# --------------------------------------------------------------------------- #


def test_keep_on_edit_above_viewport_shifts_position():
    paras = [
        {"anchor": "p1", "height": 100},
        {"anchor": "p2", "height": 100},
        {"anchor": "p3", "height": 100},
    ]
    # 视口在 p2 顶部（y=100），上方的 p1 被拉长 60px。
    result = wss_keep_on_edit(paras, {"anchor": "p1", "height": 160}, scroll_y=100)
    assert result["anchor"] == "p2"
    # 锚点 p2 的新 top 是 160，视口跟着内容平移，而不是跳回顶部。
    assert result["scroll_y"] == 160
    assert result["scroll_y"] != 0


def test_keep_on_edit_below_viewport_keeps_position():
    paras = [
        {"anchor": "p1", "height": 100},
        {"anchor": "p2", "height": 100},
        {"anchor": "p3", "height": 100},
    ]
    result = wss_keep_on_edit(paras, {"anchor": "p3", "height": 300}, scroll_y=100)
    assert result["anchor"] == "p2"
    # 编辑发生在视口段落之下，视口纹丝不动。
    assert result["scroll_y"] == 100


def test_keep_on_edit_deleted_anchor_falls_forward_not_to_top():
    paras = [
        {"anchor": "p1", "height": 100},
        {"anchor": "p2", "height": 100},
        {"anchor": "p3", "height": 100},
    ]
    # 视口在 p2 内部，p2 被删除 -> 落到接替段落 p3 顶部，而不是文档开头。
    result = wss_keep_on_edit(paras, {"anchor": "p2", "delete": True}, scroll_y=120)
    assert result["anchor"] == "p3"
    assert result["scroll_y"] == 100


def test_keep_on_edit_no_edit_is_identity():
    paras = [
        {"anchor": "p1", "height": 100},
        {"anchor": "p2", "height": 100},
    ]
    result = wss_keep_on_edit(paras, scroll_y=75)
    assert result["scroll_y"] == 75
    assert result["anchor"] == "p1"


# --------------------------------------------------------------------------- #
# 3. 比例按内容高度
# --------------------------------------------------------------------------- #


def test_ratio_uses_each_sides_own_scroll_range():
    source = {"content_height": 1100, "viewport_height": 100, "scroll_y": 500}
    target = {"content_height": 2100, "viewport_height": 100, "scroll_y": 0}

    result = wss_ratio_by_height(source, target)

    # 源侧分位 500 / 1000 = 0.5，目标侧可滚动范围 2000 -> 1000。
    assert result["fraction"] == pytest.approx(0.5)
    assert result["target_scroll_y"] == 1000


def test_ratio_clamps_target_to_its_range():
    source = {"content_height": 10000, "viewport_height": 100, "scroll_y": 9900}
    target = {"content_height": 300, "viewport_height": 100, "scroll_y": 0}

    result = wss_ratio_by_height(source, target)
    assert result["fraction"] == 1.0
    assert result["target_scroll_y"] == 200
    assert result["clamped"] is False  # 分位本身就是 1.0，无需额外夹紧


def test_ratio_zero_range_source_does_not_divide_by_zero():
    source = {"content_height": 100, "viewport_height": 100, "scroll_y": 0}
    target = {"content_height": 500, "viewport_height": 100, "scroll_y": 0}
    result = wss_ratio_by_height(source, target)
    assert result["fraction"] == 0.0
    assert result["target_scroll_y"] == 0


# --------------------------------------------------------------------------- #
# 4. 消息按最新覆盖
# --------------------------------------------------------------------------- #


def test_latest_wins_keeps_only_newest_per_channel():
    pending = [
        {"seq": 1, "channel": "doc", "scroll_y": 100},
        {"seq": 2, "channel": "doc", "scroll_y": 200},
        {"seq": 1, "channel": "other", "scroll_y": 5},
    ]
    incoming = {"seq": 3, "channel": "doc", "scroll_y": 999}

    result = wss_latest_wins(pending, incoming)

    assert result["selected"]["scroll_y"] == 999
    assert result["selected"]["seq"] == 3
    assert result["dropped_count"] == 2  # seq 1/2 的 doc 消息被覆盖
    channels = {m["channel"]: m for m in result["pending"]}
    assert channels["doc"]["scroll_y"] == 999
    assert channels["other"]["scroll_y"] == 5


def test_latest_wins_discards_stale_incoming_message():
    channel = LatestWinsChannel()
    channel.post({"seq": 10, "channel": "doc", "scroll_y": 500})
    channel.post({"seq": 4, "channel": "doc", "scroll_y": 10})  # 迟到的旧消息

    kept = channel.flush()
    assert len(kept) == 1
    assert kept[0]["scroll_y"] == 500
    assert channel.dropped_count == 1


def test_latest_wins_rapid_scroll_collapses_to_final_position():
    channel = LatestWinsChannel()
    for i, y in enumerate(range(0, 1000, 10)):
        channel.post({"seq": i + 1, "channel": "doc", "scroll_y": y})

    kept = channel.flush()
    assert len(kept) == 1
    assert kept[0]["scroll_y"] == 990


# --------------------------------------------------------------------------- #
# 5. 关闭按订阅解绑
# --------------------------------------------------------------------------- #


def test_unsubscribe_removes_window_targets_and_pending_acks():
    registry = {
        "subscribers": {"left": {}, "right": {}, "third": {}},
        "pending_acks": {
            "left": [{"seq": 1}],
            "right": [{"seq": 2}, {"seq": 3}],
            "third": [],
        },
    }

    result = wss_unsubscribe(registry, "right")

    assert result["removed"] is True
    assert result["acks_purged"] == 2
    assert "right" not in result["registry"]["subscribers"]
    assert "right" not in result["registry"]["pending_acks"]
    # 扇出目标里不再出现已关闭窗口。
    assert "right" not in result["fanout_targets"]


def test_unsubscribe_unknown_window_is_idempotent():
    registry = SubscriptionRegistry()
    registry.subscribe("left")
    result = wss_unsubscribe(registry, "ghost")
    assert result["removed"] is False
    assert result["acks_purged"] == 0


def test_registry_class_fanout_excludes_closed_and_source():
    reg = SubscriptionRegistry()
    for wid in ("A", "B", "C"):
        reg.subscribe(wid)
    reg.unsubscribe("C")
    assert reg.fanout_targets("A") == ["B"]


# --------------------------------------------------------------------------- #
# 6. 滚动按单向回环抑制
# --------------------------------------------------------------------------- #


def test_loop_suppress_user_scroll_emits_remote_scroll_silent():
    events = [
        {"type": "scroll", "window": "A", "origin": "user", "y": 300, "seq": 1},
        {"type": "scroll", "window": "B", "origin": "remote", "y": 300, "seq": 2},
    ]
    result = wss_loop_suppress(events)

    assert result["emitted_count"] == 1
    assert result["emitted"][0]["source"] == "A"
    assert result["suppressed_count"] == 1
    assert result["suppressed"][0]["window"] == "B"
    assert result["loops_prevented"] == 1
    assert result["guard_active_at_end"] == []  # 守卫必须释放


def test_loop_suppress_no_echo_under_rapid_back_and_forth():
    # 多轮 A(用户) -> B(远端)，任何一轮 B 都不能回发。
    result = wss_loop_suppress(4)
    assert result["emitted_count"] == 4
    assert result["suppressed_count"] == 4
    assert all(m["source"] == "A" for m in result["emitted"])


def test_loop_guard_context_manager_releases_on_exception():
    guard = LoopGuard()
    with pytest.raises(RuntimeError):
        with guard.remote_scroll("A"):
            assert guard.should_emit("A") is False
            raise RuntimeError("render failure")
    assert guard.should_emit("A") is True


# --------------------------------------------------------------------------- #
# 流水线九个函数
# --------------------------------------------------------------------------- #


def test_load_scrollsync_normalizes_layouts():
    state = load_scrollsync(3)
    assert set(state["windows"]) == {"left", "right"}
    # 右侧段落更高 -> 右侧内容高度严格大于左侧。
    left_h = state["windows"]["left"]["content_height"]
    right_h = state["windows"]["right"]["content_height"]
    assert right_h > left_h


def test_load_scrollsync_accepts_json_string():
    state = load_scrollsync(json.dumps({"paragraphs": 2, "windows": {"w1": {}}}))
    assert "w1" in state["windows"]


def test_build_and_render_plan_syncs_via_anchor():
    state = load_scrollsync(4)
    state["windows"]["left"]["scroll_y"] = 300  # 左窗口滚到 p4 附近

    plan = build_scrollsync(state)
    assert plan["strategy"] == "paragraph_anchor"
    assert plan["entries"], "should produce fanout entries"

    rendered = render_scrollsync(state, plan)
    right_view = rendered["views"]["right"]
    # 右窗口必须对齐到同一段落 p4，而不是按比例落到别的段落。
    assert right_view["anchor"] == "p4"
    assert 0 <= right_view["scroll_y"] <= rendered["windows"]["right"]["scroll_range"]


def test_validate_scrollsync_detects_bad_scroll_range():
    state = load_scrollsync(3)
    state["windows"]["left"]["scroll_y"] = 999999
    result = validate_scrollsync(state)
    assert result["ok"] is False
    assert any("out of range" in e for e in result["errors"])


def test_validate_scrollsync_detects_missing_anchor():
    state = load_scrollsync(3)
    del state["windows"]["right"]["paragraphs"][1]
    # 重排 top，制造锚点缺失。
    result = validate_scrollsync(state)
    assert result["ok"] is False
    assert any("missing anchors" in e for e in result["errors"])


def test_metrics_scrollsync_counts_drops_and_loops():
    state = load_scrollsync(2)
    state["events"] = [
        {"type": "scroll", "window": "left", "origin": "user", "seq": 1, "y": 10},
        {"type": "scroll", "window": "left", "origin": "user", "seq": 2, "y": 20},
        {"type": "scroll", "window": "right", "origin": "remote", "seq": 3, "y": 20},
    ]
    metrics = metrics_scrollsync(state)
    assert metrics["stale_dropped"] >= 1
    assert metrics["loops_prevented"] == 1
    assert metrics["event_count"] == 3


def test_audit_flags_message_to_closed_window():
    state = load_scrollsync(2)
    state["events"] = [
        {"type": "close", "window": "right", "seq": 1},
        {"type": "message", "window": "left", "target": "right", "seq": 2},
    ]
    audit = audit_scrollsync(state)
    assert audit["clean"] is False
    assert audit["violation_count"] == 1
    assert "closed" in audit["violations"][0]["reason"]


def test_audit_clean_event_stream_passes():
    state = load_scrollsync(2)
    state["events"] = [
        {"type": "scroll", "window": "left", "origin": "user", "seq": 1, "y": 10},
        {"type": "scroll", "window": "right", "origin": "remote", "seq": 2, "y": 10},
    ]
    audit = audit_scrollsync(state)
    assert audit["clean"] is True


def test_fallback_anchor_mode_then_ratio_mode():
    state = load_scrollsync(3)
    normal = fallback_scrollsync(state)
    assert normal["mode"] == "anchor"

    # 目标版面缺锚点 -> 降级为比例同步而不是抛异常。
    broken = copy.deepcopy(state)
    broken["windows"]["right"]["paragraphs"] = [
        {"anchor": "x1", "height": 500},
        {"anchor": "x2", "height": 500},
    ]
    degraded = fallback_scrollsync(broken)
    assert degraded["mode"] == "ratio"
    assert degraded["plan"]["entries"]

    # 总线故障 -> 仅本地模式，不产生任何扇出。
    local = fallback_scrollsync(state, error="bus")
    assert local["mode"] == "local"
    assert local["plan"]["entries"] == []


def test_determinism_same_input_same_output():
    state = load_scrollsync(4)
    state["windows"]["left"]["scroll_y"] = 250
    result = determinism_scrollsync(state)
    assert result["deterministic"] is True


def test_replay_rebuilds_positions_and_cleans_up_on_close():
    state = load_scrollsync(3)
    events = [
        {"type": "scroll", "window": "left", "origin": "user",
         "y": 200, "seq": 1},
        {"type": "scroll", "window": "right", "origin": "remote",
         "y": 200, "seq": 2},
        {"type": "close", "window": "right", "seq": 3},
    ]
    result = replay_scrollsync(state, events)

    # 左窗 3 段 * 100px、视口 120 -> 可滚动范围上限 180，200 被合法夹紧。
    assert result["state"]["windows"]["left"]["scroll_y"] == 180
    assert "right" not in result["state"]["windows"]
    assert "right" not in result["state"]["registry"]["subscribers"]
    # 重放期间没有回环回声：远端滚动不产生新消息。
    assert all(step.get("emitted") is not False or step["action"] != "publish"
               for step in result["trace"])
    remote_steps = [t for t in result["trace"] if t.get("action") == "apply_remote"]
    assert remote_steps and remote_steps[0]["emitted"] is False


def test_replay_supports_from_seq_checkpoint():
    state = load_scrollsync(2)
    events = [
        {"type": "scroll", "window": "left", "origin": "user", "y": 10, "seq": 1},
        {"type": "scroll", "window": "left", "origin": "user", "y": 80, "seq": 2},
    ]
    result = replay_scrollsync(state, events, from_seq=2)
    assert result["replayed_count"] == 1
    assert result["state"]["windows"]["left"]["scroll_y"] == 80


def test_replay_edit_keeps_viewport():
    state = load_scrollsync(3)
    events = [
        {"type": "scroll", "window": "left", "origin": "user", "y": 100, "seq": 1},
        {"type": "edit", "window": "left",
         "edit": {"anchor": "p1", "height": 180}, "seq": 2},
    ]
    result = replay_scrollsync(state, events)
    # p1 变高后，原本在 p2 顶部的视口平移到 180。
    assert result["state"]["windows"]["left"]["scroll_y"] == 180
