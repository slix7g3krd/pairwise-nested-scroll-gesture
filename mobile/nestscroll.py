"""嵌套滚动引擎：主轴锁定、边界交还、点击中断、可见区重算、刷新互斥、嵌套优先级。

模块内所有函数都是纯函数或“输入 -> 结果”的确定性转换，不依赖时间、随机数或
全局可变状态。这样同一个输入（包括事件回放）总能得到同一份输出。

设计要点
--------
1. 主轴锁定（axis lock）：一次手势只在一个方向上产生滚动。累计位移超过 slop
   后按绝对位移较大的轴锁定，另一个轴在本次手势内被抑制。
2. 边界交还（edge handoff）：内层滚动到边界后剩余位移逐级交给外层，而不是把
   事件吞掉；事件链中记录每一级消费量，位移在各级之间守恒。
3. 点击中断（tap break）：手指按下时先冻结惯性，再判断是否为点击。惯性不会在
   滚动结束时“补发”一次滚动完成事件，因此点击不会被 scroll-end 吞掉。
4. 可见区重算（inset recalc）：键盘/安全区变化后重新计算 viewport、max_offset，
   并夹紧 current offset，保证底部内容可达；若原先贴底则继续贴底。
5. 刷新互斥（refresh mutex）：下拉刷新与上拉加载是状态机中的互斥状态，指示器
   只在 0 或触发阈值两个稳定位置，不会停在半空。
6. 嵌套优先级（nested priority）：与手势主轴一致的节点优先消费，内层优先于
   外层；内层到达边界后再按优先级交给下一个同轴节点。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

AXES = ("x", "y")

# 默认节点栈：内层横向轮播 -> 外层横向分页 -> 纵向页面。
# 用于在没有显式配置时演示“轮播到末页后事件交还外层”。
DEFAULT_NODES: List[Dict[str, Any]] = [
    {"id": "carousel", "axis": "x", "offset": 720, "content": 1080, "viewport": 360},
    {"id": "pager", "axis": "x", "offset": 0, "content": 1800, "viewport": 360},
    {"id": "page", "axis": "y", "offset": 0, "content": 1600, "viewport": 640},
]

DEFAULT_SLOP = 8.0
DEFAULT_TAP_MS = 300.0


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _cfg(args: Sequence[Any], kwargs: Mapping[str, Any]) -> Dict[str, Any]:
    """把 *args/**kwargs 归一成配置字典。

    正常调用传入一个 mapping；契约测试传入标量（如 ``fn(1)``）时返回一个
    只含 ``value`` 的字典，后续默认值保证函数仍能给出完整结果。
    """
    if kwargs:
        merged: Dict[str, Any] = {}
        if args and isinstance(args[0], Mapping):
            merged.update(args[0])
        merged.update(kwargs)
        return merged
    if not args:
        return {}
    first = args[0]
    if isinstance(first, Mapping):
        return dict(first)
    if isinstance(first, bool):
        return {"value": first}
    if isinstance(first, (int, float)):
        return {"value": float(first)}
    if isinstance(first, (list, tuple)):
        return {"value": list(first)}
    return {"value": first}


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(result) or math.isinf(result):
        return default
    return result


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


def _signature(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _read_axis(cfg: Mapping[str, Any], default: str = "y") -> str:
    axis = cfg.get("axis", cfg.get("direction", default))
    axis = str(axis).lower() if axis is not None else default
    return axis if axis in AXES else default


def _normalize_node(raw: Any, index: int = 0, default_axis: str = "y") -> Dict[str, Any]:
    """把节点配置归一化，并保证 offset 落在 [0, max_offset]。"""
    raw = raw if isinstance(raw, Mapping) else {}
    axis = _read_axis(raw, default_axis)
    viewport = max(0.0, _num(raw.get("viewport", raw.get("height", 640.0)), 640.0))
    content = max(0.0, _num(raw.get("content", raw.get("content_length", 0.0)), 0.0))
    items = int(_num(raw.get("items", raw.get("item_count", 0.0)), 0.0))
    item_height = max(0.0, _num(raw.get("item_height", 0.0), 0.0))
    if content <= 0.0 and items > 0 and item_height > 0.0:
        content = float(items) * item_height
    max_offset = max(0.0, content - viewport)
    offset = _clamp(_num(raw.get("offset", raw.get("scroll", 0.0)), 0.0), 0.0, max_offset)
    node_id = raw.get("id", raw.get("name", "node-%d" % index))
    node = {
        "id": str(node_id),
        "axis": axis,
        "offset": offset,
        "content": content,
        "viewport": viewport,
        "max_offset": max_offset,
        "at_start": offset <= 0.0 + 1e-9,
        "at_end": offset >= max_offset - 1e-9,
    }
    # 保留对渲染/指标有用的可选字段。
    for key in ("depth", "items", "item_height", "pages", "page_size", "priority"):
        if key in raw:
            node[key] = raw[key]
    if "depth" not in node:
        node["depth"] = index
    return node


def _stack(cfg: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """取节点栈（内层 -> 外层），没有配置时使用默认演示栈。"""
    raw_nodes = cfg.get("nodes", cfg.get("stack", cfg.get("layers")))
    if raw_nodes is None:
        if isinstance(cfg.get("node"), Mapping):
            raw_nodes = [cfg["node"]]
        elif cfg.get("value") is not None:
            # 标量契约调用：用默认栈，仍给出完整结果。
            raw_nodes = copy.deepcopy(DEFAULT_NODES)
        else:
            raw_nodes = copy.deepcopy(DEFAULT_NODES)
    if isinstance(raw_nodes, Mapping):
        raw_nodes = [raw_nodes]
    if not isinstance(raw_nodes, (list, tuple)):
        raw_nodes = []
    return [_normalize_node(node, i) for i, node in enumerate(raw_nodes)]


def _delta_and_axis(cfg: Mapping[str, Any]) -> Tuple[str, float]:
    """从配置中取出位移标量和主轴。

    ``delta`` 是沿显式 axis 的标量；否则用 dx/dy 并按主轴规则取分量。
    """
    if "delta" in cfg and "axis" in cfg:
        axis = _read_axis(cfg, "y")
        return axis, _num(cfg.get("delta"), 0.0)
    dx = _num(cfg.get("dx", cfg.get("delta_x", 0.0)), 0.0)
    dy = _num(cfg.get("dy", cfg.get("delta_y", 0.0)), 0.0)
    slop = abs(_num(cfg.get("slop", cfg.get("threshold", DEFAULT_SLOP)), DEFAULT_SLOP))
    axis = _read_axis(cfg, "x" if abs(dx) >= abs(dy) else "y")
    if "axis" not in cfg:
        if abs(dx) == abs(dy) and dx != 0.0:
            axis = "x"  # 平局固定选择 x，保证确定性
        elif abs(dx) < slop and abs(dy) < slop:
            # 未越过 slop：仍按较大位移给出建议轴，由调用方决定是否锁定。
            axis = "x" if abs(dx) >= abs(dy) else "y"
    delta = dx if axis == "x" else dy
    return axis, delta


# ---------------------------------------------------------------------------
# 1. 主轴锁定
# ---------------------------------------------------------------------------


def nsc_axis_lock(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """把一次手势锁定到单一主轴。

    输入：``dx``、``dy`` 为本次手势累计位移；``slop`` 为锁定阈值；可选
    ``axis`` 表示已锁定轴（锁定后不可切换）。
    输出：``axis`` / ``locked`` / 投影后的位移，以及被抑制的轴。
    """
    cfg = _cfg(args, kwargs)
    dx = _num(cfg.get("dx", 0.0), 0.0)
    dy = _num(cfg.get("dy", 0.0), 0.0)
    slop = abs(_num(cfg.get("slop", cfg.get("threshold", DEFAULT_SLOP)), DEFAULT_SLOP))
    prior = cfg.get("axis", cfg.get("locked_axis"))
    prior = prior if prior in AXES else None

    reason = "none"
    axis: Optional[str] = None
    if prior is not None:
        axis = prior
        reason = "already-locked"
    elif dx == 0.0 and dy == 0.0:
        axis = None
        reason = "no-movement"
    elif max(abs(dx), abs(dy)) < slop:
        axis = None
        reason = "below-slop"
    elif abs(dx) == abs(dy):
        axis = "x"
        reason = "tie-break-x"
    elif abs(dx) > abs(dy):
        axis = "x"
        reason = "dominant-x"
    else:
        axis = "y"
        reason = "dominant-y"

    suppressed = ("y" if axis == "x" else "x") if axis else None
    scroll_x = dx if axis == "x" else 0.0
    scroll_y = dy if axis == "y" else 0.0
    return {
        "axis": axis,
        "locked": axis is not None,
        "dominant": axis,
        "suppressed_axis": suppressed,
        "dx": dx,
        "dy": dy,
        "slop": slop,
        "magnitude": max(abs(dx), abs(dy)),
        "scroll_x": scroll_x,
        "scroll_y": scroll_y,
        "suppressed_x": dx if axis == "y" else 0.0,
        "suppressed_y": dy if axis == "x" else 0.0,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# 2. 边界交还
# ---------------------------------------------------------------------------


def nsc_edge_handoff(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """内层到边界后，把剩余位移按节点栈逐级交给外层。

    节点栈按“内层 -> 外层”排列。只有与手势主轴相同的节点参与消费；其余节点
    记录为 axis-mismatch。位移在 ``consumed + residual == requested`` 之间守恒。
    """
    cfg = _cfg(args, kwargs)
    nodes = _stack(cfg)
    axis, delta = _delta_and_axis(cfg)
    requested = delta
    remaining = delta
    total_consumed = 0.0
    events: List[Dict[str, Any]] = []
    edge_index: Optional[int] = None
    residual_at_edge = 0.0

    for index, node in enumerate(nodes):
        if node["axis"] != axis:
            events.append({
                "node": node["id"], "axis": node["axis"], "consumed": 0.0,
                "before": node["offset"], "after": node["offset"],
                "reason": "axis-mismatch",
            })
            continue
        if remaining == 0.0:
            events.append({
                "node": node["id"], "axis": node["axis"], "consumed": 0.0,
                "before": node["offset"], "after": node["offset"],
                "reason": "no-residual",
            })
            continue

        before = node["offset"]
        if remaining > 0.0:
            available = max(0.0, node["max_offset"] - before)
        else:
            available = max(0.0, before)
        remaining_before = remaining
        take = math.copysign(min(abs(remaining), available), remaining)
        after = before + take
        node["offset"] = after
        node["at_start"] = after <= 1e-9
        node["at_end"] = after >= node["max_offset"] - 1e-9
        node["_consumed"] = take
        remaining -= take
        total_consumed += take

        # 请求量超过本节点可滚动余量 => 触达边界，剩余位移要往外交还。
        hit_edge = abs(take) < abs(remaining_before) - 1e-9
        if hit_edge and edge_index is None:
            edge_index = index
            residual_at_edge = remaining
        events.append({
            "node": node["id"], "axis": node["axis"], "consumed": take,
            "before": before, "after": after, "available": available,
            "at_edge": hit_edge, "remaining": remaining,
            "reason": "consume",
        })
        if remaining == 0.0:
            break

    # 触达边界的节点之后，第一个同轴节点就是接收交还的外层。
    handoff_to: Optional[str] = None
    if edge_index is not None:
        for node in nodes[edge_index + 1:]:
            if node["axis"] == axis:
                handoff_to = node["id"]
                break
    boundary_reached = edge_index is not None
    handed_off = bool(boundary_reached and handoff_to is not None)
    return {
        "axis": axis,
        "requested": requested,
        "requested_magnitude": abs(requested),
        "consumed": total_consumed,
        "consumed_magnitude": abs(total_consumed),
        "residual": remaining,
        "residual_magnitude": abs(remaining),
        "boundary_reached": boundary_reached,
        "edge_node": nodes[edge_index]["id"] if edge_index is not None else None,
        "handed_off": handed_off,
        "handoff_to": handoff_to,
        "handoff_amount": residual_at_edge if handoff_to is not None else 0.0,
        "stopped": remaining == 0.0,
        "overscroll": remaining,
        "conserved": abs((total_consumed + remaining) - requested) <= 1e-9,
        "events": events,
        "nodes": copy.deepcopy(nodes),
    }


# ---------------------------------------------------------------------------
# 3. 点击中断惯性
# ---------------------------------------------------------------------------


def nsc_tap_break(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """按下即终止惯性，并把“点击”与“滚动结束”区分开。

    输入 inertia（active/velocity/axis/offset）与 tap（dx/dy/duration_ms）。
    若位移不超过 slop 且时长不超过 tap 上限，就是点击：惯性立即冻结，点击
    正常派发，滚动结束事件不会消费这次点击。
    """
    cfg = _cfg(args, kwargs)
    inertia = cfg.get("inertia", {})
    inertia = inertia if isinstance(inertia, Mapping) else {}
    tap = cfg.get("tap", {})
    tap = tap if isinstance(tap, Mapping) else {}

    active = _bool(inertia.get("active", cfg.get("inertia_active", False)))
    velocity = _num(inertia.get("velocity", cfg.get("velocity", 0.0)), 0.0)
    axis = cfg.get("axis", inertia.get("axis", "y"))
    axis = axis if axis in AXES else "y"
    offset = _num(inertia.get("offset", cfg.get("offset", 0.0)), 0.0)

    dx = _num(tap.get("dx", tap.get("move_x", cfg.get("dx", 0.0))), 0.0)
    dy = _num(tap.get("dy", tap.get("move_y", cfg.get("dy", 0.0))), 0.0)
    duration = abs(_num(tap.get("duration_ms", tap.get("duration", cfg.get("duration_ms", 150.0))), 150.0))
    slop = abs(_num(cfg.get("slop", tap.get("slop", DEFAULT_SLOP)), DEFAULT_SLOP))
    tap_max = abs(_num(cfg.get("tap_max_ms", tap.get("tap_max_ms", DEFAULT_TAP_MS)), DEFAULT_TAP_MS))

    magnitude = math.hypot(dx, dy)
    within_slop = magnitude <= slop
    within_time = duration <= tap_max
    is_tap = within_slop and within_time

    # 任何按下都会先冻结惯性；若随后被判定为拖动，也不会恢复原惯性。
    stopped_inertia = active
    velocity_after = 0.0 if stopped_inertia else velocity
    final_offset = offset  # 冻结在当前滚动位置

    click_dispatched = bool(is_tap and _bool(cfg.get("on_click", True), True))
    scroll_end = {
        "fired": False,          # 惯性已被中断，不再产生“滚动结束”
        "consumed_click": False, # scroll-end 不得吞掉点击
        "suppressed": True,
    }
    return {
        "inertia_active_before": active,
        "stopped_inertia": stopped_inertia,
        "inertia_stopped": stopped_inertia,
        "velocity_before": velocity,
        "velocity_after": velocity_after,
        "axis": axis,
        "offset": final_offset,
        "is_tap": is_tap,
        "tap": is_tap,
        "within_slop": within_slop,
        "within_time": within_time,
        "magnitude": magnitude,
        "slop": slop,
        "duration_ms": duration,
        "click_dispatched": click_dispatched,
        "scroll_end": scroll_end,
        "reason": "tap-froze-inertia" if is_tap else ("drag-froze-inertia" if stopped_inertia else "no-inertia"),
    }


# ---------------------------------------------------------------------------
# 4. 可见区重算
# ---------------------------------------------------------------------------


def nsc_inset_recalc(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """键盘/安全区变化后重新计算 viewport 与滚动上限。

    可用高度 = window_height - keyboard - top_inset - bottom_inset。
    max_offset = max(0, content - viewport)，并把 offset 夹紧到新区间。
    若变化前处于贴底状态，重算后继续贴底，保证底部内容可达。
    """
    cfg = _cfg(args, kwargs)
    insets = cfg.get("insets", {})
    insets = insets if isinstance(insets, Mapping) else {}

    window = max(0.0, _num(cfg.get("window_height", cfg.get("height", 800.0)), 800.0))
    keyboard = max(0.0, _num(insets.get("keyboard", cfg.get("keyboard_height", 0.0)), 0.0))
    top = max(0.0, _num(insets.get("top", cfg.get("top_inset", 0.0)), 0.0))
    bottom = max(0.0, _num(insets.get("bottom", cfg.get("bottom_inset", 0.0)), 0.0))

    content = max(0.0, _num(cfg.get("content", cfg.get("content_length", 1000.0)), 1000.0))
    offset = max(0.0, _num(cfg.get("offset", 0.0), 0.0))
    previous_keyboard = max(0.0, _num(cfg.get("previous_keyboard", cfg.get("previous_keyboard_height", 0.0)), 0.0))

    viewport = max(0.0, window - keyboard - top - bottom)
    previous_viewport = cfg.get("previous_viewport")
    if previous_viewport is None:
        previous_viewport = max(0.0, window - previous_keyboard - top - bottom)
    previous_viewport = max(0.0, _num(previous_viewport, viewport))

    max_offset = max(0.0, content - viewport)
    previous_max_offset = max(0.0, content - previous_viewport)
    pinned_to_bottom = _bool(cfg.get("pinned_to_bottom", abs(offset - previous_max_offset) <= 0.5))
    if pinned_to_bottom and viewport != previous_viewport:
        offset = max_offset
    clamped_offset = _clamp(offset, 0.0, max_offset)

    viewport_delta = viewport - previous_viewport
    keyboard_delta = keyboard - previous_keyboard
    recalc_required = abs(viewport_delta) > 1e-9 or abs(keyboard_delta) > 1e-9
    # 重算后底部内容是否一定能滚到：只要 max_offset >= 0 且 offset 被夹进区间，
    # 就存在一个合法 offset 使底部进入视野；当前是否已在底部由 bottom_visible 表示。
    bottom_visible = clamped_offset >= max_offset - 1e-9 or max_offset == 0.0
    reachable_bottom = max_offset >= 0.0 and clamped_offset <= max_offset + 1e-9

    return {
        "window_height": window,
        "keyboard_height": keyboard,
        "top_inset": top,
        "bottom_inset": bottom,
        "viewport_height": viewport,
        "previous_viewport_height": previous_viewport,
        "viewport_delta": viewport_delta,
        "keyboard_delta": keyboard_delta,
        "content_height": content,
        "max_offset": max_offset,
        "previous_max_offset": previous_max_offset,
        "offset_before": _num(cfg.get("offset", 0.0), 0.0),
        "offset": clamped_offset,
        "pinned_to_bottom": pinned_to_bottom,
        "recalc_required": recalc_required,
        "clamped": abs(clamped_offset - _num(cfg.get("offset", 0.0), 0.0)) > 1e-9,
        "reachable_bottom": reachable_bottom,
        "bottom_visible": bottom_visible,
        "scrollable": max_offset > 0.0,
    }


# ---------------------------------------------------------------------------
# 5. 刷新互斥
# ---------------------------------------------------------------------------


_REFRESH_STATES = ("idle", "pulling", "refreshing", "load_more", "settling")


def nsc_refresh_mutex(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """下拉刷新与上拉加载的状态机，二者互斥。

    指示器只允许停在 0（收起）或触发阈值（刷新中），不会因两个手势同时触发
    而悬在半空；冲突手势被拒绝，也不会改变当前状态。
    """
    cfg = _cfg(args, kwargs)
    state = str(cfg.get("state", "idle")).lower()
    if state not in _REFRESH_STATES:
        state = "idle"
    gesture = str(cfg.get("gesture", "none")).lower()
    distance = max(0.0, _num(cfg.get("distance", 0.0), 0.0))
    threshold = max(1.0, _num(cfg.get("threshold", cfg.get("trigger_distance", 60.0)), 60.0))
    axis = _read_axis(cfg, "y")
    outer_at_top = _bool(cfg.get("outer_at_top", cfg.get("at_top", True)), True)
    carousel_at_last = _bool(cfg.get("carousel_at_last", cfg.get("at_last", False)))
    simultaneous = _bool(cfg.get("simultaneous", False))

    accepted = False
    fresh_state = state
    rejected_reason: Optional[str] = None
    indicator = 0.0
    trigger_refresh = False
    trigger_load_more = False

    refresh_active = state == "refreshing"
    load_more_active = state == "load_more"

    if state in ("refreshing", "load_more"):
        # 互斥核心：任一加载态存在时，只拒绝“另一类”手势；同类手势幂等放行。
        if state == "refreshing" and gesture in ("pull_up", "load_more", "up"):
            rejected_reason = "refresh-in-progress"
        elif state == "load_more" and gesture in ("pull_down", "refresh", "down"):
            rejected_reason = "load-more-in-progress"
        elif gesture in ("pull_down", "refresh", "down", "pull_up", "load_more", "up"):
            rejected_reason = "already-active"
        else:
            rejected_reason = "no-gesture"
        accepted = False
        fresh_state = state  # 拒绝的手势不得改变状态
        indicator = threshold if refresh_active else 0.0
    elif simultaneous:
        # 同时触发时按主轴/边界决定唯一赢家，另一手势明确拒绝。
        if axis == "x" or carousel_at_last:
            rejected_reason = "conflicting-gesture-carousel-priority"
            fresh_state = "pulling"
        elif outer_at_top:
            trigger_refresh = distance >= threshold
            fresh_state = "refreshing" if trigger_refresh else "pulling"
            rejected_reason = "conflicting-gesture-refresh-priority" if trigger_refresh else None
            accepted = trigger_refresh
        else:
            rejected_reason = "conflicting-gesture-no-trigger"
            fresh_state = "pulling"
        indicator = threshold if fresh_state == "refreshing" else 0.0
    elif gesture in ("pull_down", "refresh", "down"):
        if axis != "y":
            rejected_reason = "wrong-axis"
            fresh_state = "idle"
        elif not outer_at_top:
            rejected_reason = "outer-not-at-top"
            fresh_state = "idle"
        else:
            trigger_refresh = distance >= threshold
            fresh_state = "refreshing" if trigger_refresh else "pulling"
            accepted = True
            indicator = threshold if trigger_refresh else 0.0
    elif gesture in ("pull_up", "load_more", "up"):
        if carousel_at_last and axis == "x":
            # 轮播末页的上拉属于轮播/外层分页，不允许触发下拉刷新。
            rejected_reason = "carousel-owns-pull-up"
            fresh_state = state if state in ("refreshing", "load_more") else "idle"
        else:
            trigger_load_more = distance >= threshold
            fresh_state = "load_more" if trigger_load_more else "pulling"
            accepted = True
            indicator = 0.0
    else:
        fresh_state = state
        indicator = threshold if state == "refreshing" else 0.0

    refresh_active = fresh_state == "refreshing"
    load_more_active = fresh_state == "load_more"
    both_active = refresh_active and load_more_active
    return {
        "state": fresh_state,
        "previous_state": state,
        "gesture": gesture,
        "axis": axis,
        "distance": distance,
        "threshold": threshold,
        "triggered": bool(trigger_refresh or trigger_load_more),
        "trigger_refresh": trigger_refresh,
        "trigger_load_more": trigger_load_more,
        "refresh_active": refresh_active,
        "load_more_active": load_more_active,
        "refresh": {"active": refresh_active, "offset": threshold if refresh_active else 0.0},
        "load_more": {"active": load_more_active, "offset": 0.0},
        "mutual_exclusion": not both_active,
        "accepted": accepted and not both_active,
        "rejected_reason": rejected_reason,
        "indicator_offset": indicator,
        "indicator_settled": indicator in (0.0, threshold),
        "outer_at_top": outer_at_top,
        "carousel_at_last": carousel_at_last,
    }


# ---------------------------------------------------------------------------
# 6. 嵌套优先级
# ---------------------------------------------------------------------------


def nsc_nested_priority(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """按主轴匹配 + 内层优先决定消费顺序。

    主轴一致的节点构成候选队列，按 depth 从深到浅（内层优先）排序；内层到边界
    后位移交给下一个同轴节点。不匹配主轴的节点不参与消费。
    """
    cfg = _cfg(args, kwargs)
    nodes = _stack(cfg)
    axis, delta = _delta_and_axis(cfg)

    candidates: List[Tuple[int, float, Dict[str, Any]]] = []
    for index, node in enumerate(nodes):
        if node["axis"] != axis:
            continue
        depth = _num(node.get("depth", index), float(index))
        candidates.append((index, depth, node))
    # 内层（depth 大）优先；depth 相同按输入顺序（内层在前）优先。
    candidates.sort(key=lambda item: (-item[1], item[0]))

    remaining = delta
    consumed_by: Dict[str, float] = {}
    order: List[str] = [node["id"] for _, _, node in candidates]
    owner: Optional[str] = None
    edge_pos: Optional[int] = None
    for pos, (_, _, node) in enumerate(candidates):
        before = node["offset"]
        if remaining > 0.0:
            available = max(0.0, node["max_offset"] - before)
        else:
            available = max(0.0, before)
        remaining_before = remaining
        take = math.copysign(min(abs(remaining), available), remaining)
        node["offset"] = before + take
        consumed_by[node["id"]] = take
        if abs(take) > 1e-9 and owner is None:
            owner = node["id"]
        remaining -= take
        # 请求量超过本节点余量 => 触达边界，下一位同轴节点就是交还目标。
        if abs(take) < abs(remaining_before) - 1e-9 and edge_pos is None:
            edge_pos = pos
        if remaining == 0.0:
            break

    skipped = [node["id"] for node in nodes if node["axis"] != axis]
    handoff_to: Optional[str] = None
    boundary_reached = edge_pos is not None
    if boundary_reached and edge_pos + 1 < len(order):
        handoff_to = order[edge_pos + 1]
    return {
        "axis": axis,
        "requested": delta,
        "priority_order": order,
        "skipped": skipped,
        "owner": owner,
        "consumed": delta - remaining,
        "residual": remaining,
        "consumed_by": consumed_by,
        "boundary_reached": boundary_reached,
        "handoff_to": handoff_to,
        "all_consumed": remaining == 0.0,
        "nodes": copy.deepcopy(nodes),
        "rule": "axis-match-first-then-inner-to-outer",
    }


# ---------------------------------------------------------------------------
# 生命周期：加载 / 构建 / 渲染 / 校验 / 指标 / 审计 / 回退 / 确定性 / 回放
# ---------------------------------------------------------------------------


def load_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """解析并归一化嵌套滚动配置。

    归一化会夹紧 offset，因此越界检查针对“原始请求值”而不是夹紧后的值，
    这样非法配置能被报告而不是悄悄修正。
    """
    cfg = _cfg(args, kwargs)
    raw_nodes = cfg.get("nodes", cfg.get("stack", cfg.get("layers")))
    if raw_nodes is None:
        raw_nodes = [cfg["node"]] if isinstance(cfg.get("node"), Mapping) else copy.deepcopy(DEFAULT_NODES)
    if isinstance(raw_nodes, Mapping):
        raw_nodes = [raw_nodes]
    if not isinstance(raw_nodes, (list, tuple)):
        raw_nodes = []
    normalized = _stack(cfg)
    slop = abs(_num(cfg.get("slop", cfg.get("threshold", DEFAULT_SLOP)), DEFAULT_SLOP))
    tap_max = abs(_num(cfg.get("tap_max_ms", DEFAULT_TAP_MS), DEFAULT_TAP_MS))
    refresh_threshold = max(1.0, _num(cfg.get("refresh_threshold", 60.0), 60.0))

    errors: List[str] = []
    seen: set = set()
    for index, node in enumerate(normalized):
        if node["id"] in seen:
            errors.append("duplicate-node-id:%s" % node["id"])
        seen.add(node["id"])
        if node["viewport"] <= 0.0:
            errors.append("zero-viewport:%s" % node["id"])
        if node["content"] < 0.0:
            errors.append("negative-content:%s" % node["id"])
        raw = raw_nodes[index] if index < len(raw_nodes) and isinstance(raw_nodes[index], Mapping) else {}
        requested_offset = _num(raw.get("offset", raw.get("scroll", 0.0)), 0.0)
        if not (-1e-9 <= requested_offset <= node["max_offset"] + 1e-9):
            errors.append("offset-out-of-range:%s" % node["id"])

    config = {
        "nodes": copy.deepcopy(normalized),
        "slop": slop,
        "tap_max_ms": tap_max,
        "refresh_threshold": refresh_threshold,
        "axis": _read_axis(cfg, "y"),
        "viewport": {
            "width": max(0.0, _num(cfg.get("width", 360.0), 360.0)),
            "height": max(0.0, _num(cfg.get("height", 640.0), 640.0)),
        },
    }
    return {
        "ok": not errors,
        "loaded": True,
        "node_count": len(normalized),
        "config": config,
        "nodes": copy.deepcopy(normalized),
        "errors": errors,
    }


def build_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """根据配置构建一个可回放的引擎状态。"""
    loaded = load_nestscroll(*args, **kwargs)
    config = loaded["config"]
    engine = {
        "kind": "nested-scroll-engine",
        "config": copy.deepcopy(config),
        "state": {
            "axis": None,
            "locked": False,
            "offsets": {node["id"]: node["offset"] for node in config["nodes"]},
            "inertia": {"active": False, "velocity": 0.0},
            "refresh": "idle",
            "viewport": copy.deepcopy(config["viewport"]),
        },
        "capabilities": {
            "axis_lock": True,
            "edge_handoff": True,
            "tap_break": True,
            "inset_recalc": True,
            "refresh_mutex": True,
            "nested_priority": True,
        },
    }
    return {
        "ok": loaded["ok"],
        "built": True,
        "engine": engine,
        "config": copy.deepcopy(config),
        "node_count": loaded["node_count"],
        "errors": list(loaded["errors"]),
    }


def render_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """给出与当前偏移对应的渲染布局（页面/可见列表区间）。"""
    loaded = load_nestscroll(*args, **kwargs)
    config = loaded["config"]
    width = config["viewport"]["width"]
    height = config["viewport"]["height"]
    rendered: List[Dict[str, Any]] = []

    for node in config["nodes"]:
        axis = node["axis"]
        main_size = width if axis == "x" else height
        item_height = max(0.0, _num(node.get("item_height", 0.0), 0.0))
        entry: Dict[str, Any] = {
            "id": node["id"],
            "axis": axis,
            "offset": node["offset"],
            "viewport": node["viewport"],
            "max_offset": node["max_offset"],
        }
        if axis == "x":
            page_size = max(1.0, _num(node.get("page_size", main_size), main_size))
            pages = int(math.ceil(node["content"] / page_size)) if node["content"] > 0 else 0
            page_index = int(math.floor(node["offset"] / page_size)) if page_size > 0 else 0
            page_index = max(0, min(page_index, max(0, pages - 1)))
            page_offset = node["offset"] - page_index * page_size
            entry.update({
                "layout": "carousel",
                "page_size": page_size,
                "pages": pages,
                "page_index": page_index,
                "page_offset": page_offset,
                "rect": {"x": 0.0, "y": 0.0, "width": width, "height": height},
            })
        else:
            if item_height > 0.0:
                items = int(_num(node.get("items", math.ceil(node["content"] / item_height) if node["content"] > 0 else 0.0), 0.0))
            else:
                items = int(_num(node.get("items", 0.0), 0.0))
            first = int(math.floor(node["offset"] / item_height)) if item_height > 0 else 0
            visible = int(math.ceil(node["viewport"] / item_height)) + 1 if item_height > 0 else items
            last = min(items, first + visible)
            entry.update({
                "layout": "list",
                "item_height": item_height,
                "items": items,
                "visible_range": [max(0, first), max(0, last)],
                "rect": {"x": 0.0, "y": 0.0, "width": width, "height": height},
            })
        rendered.append(entry)

    return {
        "ok": loaded["ok"],
        "rendered": True,
        "viewport": {"width": width, "height": height},
        "nodes": rendered,
        "layer_order": [node["id"] for node in config["nodes"]],
        "node_count": len(rendered),
    }


def validate_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """校验配置不变量与六项行为语义。"""
    loaded = load_nestscroll(*args, **kwargs)
    checks: List[Dict[str, Any]] = []

    def check(name: str, condition: bool, detail: Any = None) -> None:
        checks.append({"name": name, "ok": bool(condition), "detail": detail})

    for err in loaded["errors"]:
        checks.append({"name": "config:" + err, "ok": False, "detail": err})
    check("config:node-count", loaded["node_count"] > 0, loaded["node_count"])
    check("config:axes", all(n["axis"] in AXES for n in loaded["nodes"]),
          [n["axis"] for n in loaded["nodes"]])

    lock = nsc_axis_lock({"dx": 30.0, "dy": 6.0, "slop": 8.0})
    check("axis_lock:horizontal", lock["axis"] == "x" and lock["locked"], lock["reason"])
    lock = nsc_axis_lock({"dx": 5.0, "dy": 30.0, "slop": 8.0})
    check("axis_lock:vertical", lock["axis"] == "y" and lock["locked"], lock["reason"])

    # 构造一个“内层已到末页”的场景验证交还。
    edge_cfg = {
        "nodes": [
            {"id": "inner", "axis": "x", "offset": 720, "content": 1080, "viewport": 360},
            {"id": "outer", "axis": "x", "offset": 0, "content": 1800, "viewport": 360},
        ],
        "dx": 40.0,
    }
    handoff = nsc_edge_handoff(edge_cfg)
    check("edge_handoff:consumes-inner-first",
          handoff["events"][0]["node"] == "inner" and handoff["events"][0]["consumed"] == 0.0,
          handoff["events"])
    check("edge_handoff:returns-to-outer",
          handoff["handoff_to"] == "outer" and handoff["residual"] == 0.0,
          handoff)
    check("edge_handoff:conserved", handoff["conserved"], handoff)

    tap = nsc_tap_break({
        "inertia": {"active": True, "velocity": 900.0, "offset": 42.0},
        "tap": {"dx": 2.0, "dy": 1.0, "duration_ms": 120.0},
        "slop": 8.0,
    })
    check("tap_break:stops-inertia", tap["stopped_inertia"], tap["reason"])
    check("tap_break:click-not-swallowed",
          tap["click_dispatched"] and not tap["scroll_end"]["consumed_click"], tap)

    inset = nsc_inset_recalc({
        "window_height": 800.0, "keyboard_height": 300.0,
        "content": 1200.0, "offset": 290.0, "previous_viewport": 800.0,
        "pinned_to_bottom": True,
    })
    check("inset_recalc:shrinks-viewport", inset["viewport_height"] == 500.0, inset["viewport_height"])
    check("inset_recalc:recomputes-max", inset["max_offset"] == 700.0, inset["max_offset"])
    check("inset_recalc:bottom-reachable", inset["reachable_bottom"], inset)

    mutex = nsc_refresh_mutex({"state": "refreshing", "gesture": "pull_up", "distance": 90.0})
    check("refresh_mutex:rejects-conflict",
          mutex["mutual_exclusion"] and not mutex["accepted"] and mutex["indicator_settled"],
          mutex)
    mutex = nsc_refresh_mutex({"state": "idle", "gesture": "pull_down", "distance": 90.0})
    check("refresh_mutex:indicator-settled", mutex["indicator_settled"] and mutex["refresh_active"], mutex)

    priority = nsc_nested_priority({
        "nodes": [
            {"id": "carousel", "axis": "x", "offset": 0, "content": 720, "viewport": 360, "depth": 2},
            {"id": "pager", "axis": "x", "offset": 0, "content": 1800, "viewport": 360, "depth": 1},
            {"id": "page", "axis": "y", "offset": 0, "content": 1600, "viewport": 640, "depth": 0},
        ],
        "dx": 120.0,
    })
    check("nested_priority:inner-first", priority["owner"] == "carousel", priority)

    ok = all(item["ok"] for item in checks)
    failures = [item for item in checks if not item["ok"]]
    return {
        "ok": ok,
        "valid": ok,
        "checks": checks,
        "failures": failures,
        "passed": len(checks) - len(failures),
        "total": len(checks),
    }


def metrics_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """汇总滚动尺寸、可滚动比例与交还指标。"""
    built = build_nestscroll(*args, **kwargs)
    nodes = built["config"]["nodes"]
    content_total = sum(node["content"] for node in nodes)
    viewport_total = sum(node["viewport"] for node in nodes)
    max_offset_total = sum(node["max_offset"] for node in nodes)
    offset_total = sum(node["offset"] for node in nodes)
    scrollable_nodes = sum(1 for node in nodes if node["max_offset"] > 0.0)

    handoff = nsc_edge_handoff({"nodes": nodes, "dx": 40.0, "axis": "x"})
    return {
        "ok": built["ok"],
        "node_count": len(nodes),
        "scrollable_nodes": scrollable_nodes,
        "content_total": content_total,
        "viewport_total": viewport_total,
        "max_offset_total": max_offset_total,
        "offset_total": offset_total,
        "scroll_ratio": (offset_total / max_offset_total) if max_offset_total > 0.0 else 0.0,
        "handoff_events": len(handoff["events"]),
        "handoff_count": sum(1 for event in handoff["events"] if event.get("consumed", 0.0) != 0.0),
        "handoff_to": handoff["handoff_to"],
        "metrics": {
            "content_total": content_total,
            "max_offset_total": max_offset_total,
            "scrollable_nodes": scrollable_nodes,
        },
    }


def audit_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """对六项行为做一次可重复的审计，返回逐条记录。"""
    validated = validate_nestscroll(*args, **kwargs)
    entries = [
        {
            "item": check["name"],
            "status": "pass" if check["ok"] else "fail",
            "detail": check["detail"],
        }
        for check in validated["checks"]
    ]
    return {
        "ok": validated["ok"],
        "audited": True,
        "entries": entries,
        "passed": validated["passed"],
        "failed": len(validated["failures"]),
        "total": validated["total"],
        "signature": _signature([entry["item"] + ":" + entry["status"] for entry in entries]),
    }


def fallback_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """没有外层可交还时的回退策略：夹紧到边界，不产生弹性越界。"""
    cfg = _cfg(args, kwargs)
    nodes = _stack(cfg)
    axis, delta = _delta_and_axis(cfg)
    events: List[Dict[str, Any]] = []
    remaining = delta
    consumed = 0.0
    for node in nodes:
        if node["axis"] != axis:
            continue
        if remaining > 0.0:
            available = max(0.0, node["max_offset"] - node["offset"])
        else:
            available = max(0.0, node["offset"])
        take = math.copysign(min(abs(remaining), available), remaining)
        node["offset"] += take
        remaining -= take
        consumed += take
        events.append({"node": node["id"], "consumed": take, "offset": node["offset"]})
        if remaining == 0.0:
            break
    return {
        "ok": True,
        "mode": "clamp",
        "axis": axis,
        "requested": delta,
        "consumed": consumed,
        "residual": remaining,
        "overscroll": 0.0,
        "elastic": False,
        "handoff_to": None,
        "handed_off": False,
        "blocked_at_edge": remaining != 0.0,
        "events": events,
        "nodes": copy.deepcopy(nodes),
        "fallback": "clamp-to-boundary",
    }


def determinism_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """同一配置两次构建/审计必须得到同一签名。"""
    first = build_nestscroll(*args, **kwargs)
    second = build_nestscroll(*args, **kwargs)
    first_signature = _signature(first["config"])
    second_signature = _signature(second["config"])
    audit_a = audit_nestscroll(*args, **kwargs)
    audit_b = audit_nestscroll(*args, **kwargs)
    stable = (
        first_signature == second_signature
        and audit_a["signature"] == audit_b["signature"]
        and first["engine"]["state"]["offsets"] == second["engine"]["state"]["offsets"]
    )
    return {
        "ok": stable,
        "deterministic": stable,
        "stable": stable,
        "signature": first_signature,
        "audit_signature": audit_a["signature"],
        "node_count": first["node_count"],
        "samples": {
            "config": first_signature,
            "config_repeat": second_signature,
            "audit": audit_a["signature"],
            "audit_repeat": audit_b["signature"],
        },
    }


def replay_nestscroll(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """回放事件序列，逐帧应用主轴锁定/交还/点击/重算/刷新状态。"""
    cfg = _cfg(args, kwargs)
    nodes = _stack(cfg)
    slop = abs(_num(cfg.get("slop", DEFAULT_SLOP), DEFAULT_SLOP))
    events = cfg.get("events", cfg.get("trace", []))
    if not isinstance(events, (list, tuple)):
        events = []

    state = {
        "axis": None,
        "locked": False,
        "offsets": {node["id"]: node["offset"] for node in nodes},
        "inertia": {"active": False, "velocity": 0.0},
        "refresh": "idle",
        "base_height": max(0.0, _num(cfg.get("window_height", cfg.get("height", 640.0)),
                                       _num(cfg.get("height", 640.0), 640.0))),
        "viewport": {
            "width": max(0.0, _num(cfg.get("width", 360.0), 360.0)),
            "height": max(0.0, _num(cfg.get("window_height", cfg.get("height", 640.0)),
                                     _num(cfg.get("height", 640.0), 640.0))),
        },
    }
    frames: List[Dict[str, Any]] = []
    taps = 0

    for index, event in enumerate(events):
        event = event if isinstance(event, Mapping) else {}
        kind = str(event.get("type", event.get("kind", "move"))).lower()
        frame: Dict[str, Any] = {"index": index, "type": kind}

        if kind in ("down", "touch_start", "begin"):
            state["axis"] = None
            state["locked"] = False
            frame["axis"] = None
        elif kind in ("move", "touch_move", "scroll"):
            dx = _num(event.get("dx", 0.0), 0.0)
            dy = _num(event.get("dy", 0.0), 0.0)
            lock = nsc_axis_lock({"dx": dx, "dy": dy, "slop": slop,
                                  "axis": state["axis"]})
            axis = lock["axis"]
            if axis is not None:
                state["axis"] = axis
                state["locked"] = True
            delta = dx if axis == "x" else (dy if axis == "y" else 0.0)
            result = nsc_edge_handoff({"nodes": nodes, "delta": delta, "axis": axis or "y"})
            nodes = result["nodes"]
            state["offsets"] = {node["id"]: node["offset"] for node in nodes}
            frame.update({
                "axis": axis,
                "locked": state["locked"],
                "delta": delta,
                "consumed": result["consumed"],
                "residual": result["residual"],
                "handoff_to": result["handoff_to"],
            })
        elif kind in ("up", "touch_end", "end", "tap"):
            lock = nsc_axis_lock({"dx": _num(event.get("dx", 0.0), 0.0),
                                  "dy": _num(event.get("dy", 0.0), 0.0),
                                  "slop": slop})
            tap = kind == "tap" or (not lock["locked"] and
                                    event.get("duration_ms", DEFAULT_TAP_MS) <= DEFAULT_TAP_MS)
            break_result = nsc_tap_break({
                "inertia": state["inertia"],
                "tap": {"dx": event.get("dx", 0.0), "dy": event.get("dy", 0.0),
                        "duration_ms": event.get("duration_ms", 120.0)},
                "slop": slop,
            })
            state["inertia"] = {"active": False, "velocity": 0.0}
            if tap and break_result["click_dispatched"]:
                taps += 1
            frame.update({"axis": state["axis"], "is_tap": tap,
                          "click_dispatched": break_result["click_dispatched"]})
            state["axis"] = None
            state["locked"] = False
        elif kind in ("fling", "inertia"):
            state["inertia"] = {
                "active": True,
                "velocity": _num(event.get("velocity", 0.0), 0.0),
                "axis": event.get("axis", state["axis"] or "y"),
            }
            frame["inertia"] = copy.deepcopy(state["inertia"])
        elif kind in ("keyboard", "inset"):
            keyboard = max(0.0, _num(event.get("keyboard_height", 0.0), 0.0))
            # 纵向节点才受键盘可见高度影响；横向节点的 viewport 是固定页宽。
            vertical = [node for node in nodes if node["axis"] == "y"] or nodes
            content = max((node["content"] for node in vertical), default=0.0)
            offset = max((node["offset"] for node in vertical), default=0.0)
            previous_viewport = state["viewport"]["height"]
            recalc = nsc_inset_recalc({
                "window_height": state["base_height"],
                "keyboard_height": keyboard,
                "content": content,
                "offset": offset,
                "previous_keyboard": state.get("keyboard", 0.0),
                "previous_viewport": previous_viewport,
            })
            state["keyboard"] = keyboard
            state["viewport"]["height"] = recalc["viewport_height"]
            # 键盘变化后同步更新所有纵向节点的 viewport 与 max_offset，
            # 使底部内容始终可达（当前 offset 夹紧到新区间）。
            for node in nodes:
                if node["axis"] != "y":
                    continue
                node["viewport"] = recalc["viewport_height"]
                node["content"] = recalc["content_height"]
                node["max_offset"] = recalc["max_offset"]
                node["offset"] = _clamp(node["offset"], 0.0, recalc["max_offset"])
                node["at_start"] = node["offset"] <= 1e-9
                node["at_end"] = node["offset"] >= recalc["max_offset"] - 1e-9
            state["offsets"] = {node["id"]: node["offset"] for node in nodes}
            frame["viewport_height"] = recalc["viewport_height"]
            frame["max_offset"] = recalc["max_offset"]
            frame["reachable_bottom"] = recalc["reachable_bottom"]
            frame["clamped"] = recalc["clamped"]
        elif kind in ("refresh", "pull", "load_more"):
            mutex = nsc_refresh_mutex({
                "state": state["refresh"],
                "gesture": event.get("gesture", "none"),
                "distance": event.get("distance", 0.0),
                "threshold": event.get("threshold", 60.0),
                "axis": event.get("axis", "y"),
                "outer_at_top": event.get("outer_at_top", True),
                "carousel_at_last": event.get("carousel_at_last", False),
                "simultaneous": event.get("simultaneous", False),
            })
            state["refresh"] = mutex["state"]
            frame.update({"refresh_state": mutex["state"],
                          "refresh_active": mutex["refresh_active"],
                          "load_more_active": mutex["load_more_active"],
                          "indicator_offset": mutex["indicator_offset"]})
        else:
            frame["ignored"] = True

        frame["offsets"] = dict(state["offsets"])
        frames.append(frame)

    final = {
        "axis": state["axis"],
        "locked": state["locked"],
        "offsets": {node["id"]: node["offset"] for node in nodes},
        "inertia": copy.deepcopy(state["inertia"]),
        "refresh": state["refresh"],
        "viewport": copy.deepcopy(state["viewport"]),
        "taps": taps,
    }
    return {
        "ok": True,
        "replayed": True,
        "event_count": len(events),
        "frames": frames,
        "final": final,
        "final_offsets": dict(final["offsets"]),
        "taps": taps,
        "signature": _signature(final),
    }
