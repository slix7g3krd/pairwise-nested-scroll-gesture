"""嵌套滚动：主轴锁定、边界事件交还、点击惯性中断。

约定：
- 手势先按主轴锁定（|dy| 与 |dx| 比较，超过阈值才锁定）；
- 到边界时把剩余位移交还给父级；
- 点击立即中断惯性滑动；
- 父级优先于子级（nested priority），刷新互斥，insets 变化时重算。
"""

# 主轴锁定阈值（px）：位移超过该值才允许锁定方向
_AXIS_LOCK_THRESHOLD = 8
# 父级优先于子级的默认优先级表（数值越小优先级越高）
_DEFAULT_PRIORITY = {"parent": 0, "child": 1}


def _pair(args):
    """从参数中取出 (dy, dx)，缺省补 0。"""
    dy = args[0] if len(args) > 0 else 0
    dx = args[1] if len(args) > 1 else 0
    return dy, dx


def nsc_axis_lock(*args):
    """按主轴锁定手势方向。

    返回 "vertical" / "horizontal"；位移未超阈值时返回 "unlocked"。
    """
    dy, dx = _pair(args)
    ay, ax = abs(dy), abs(dx)
    if max(ay, ax) < _AXIS_LOCK_THRESHOLD:
        return "unlocked"
    return "vertical" if ay >= ax else "horizontal"


def nsc_edge_handoff(*args):
    """边界事件交还：子级到边后，把剩余位移交给父级。

    参数：(remaining, can_scroll_further)
    返回交给父级的剩余位移；子级还能继续滚时返回 0。
    """
    remaining = args[0] if len(args) > 0 else 0
    can_scroll_further = args[1] if len(args) > 1 else False
    if can_scroll_further:
        return 0
    return remaining


def nsc_tap_break(*args):
    """点击中断惯性：返回中断后的滑动状态。"""
    velocity = args[0] if len(args) > 0 else 0
    return {"flinging": False, "velocity": 0, "interrupted": velocity != 0}


def nsc_inset_recalc(*args):
    """按当前窗口 insets 重算内容偏移。"""
    inset = args[0] if len(args) > 0 else 0
    extra = args[1] if len(args) > 1 else 0
    return {"top": inset, "bottom": inset, "offset": inset + extra}


def nsc_refresh_mutex(*args):
    """刷新互斥：同一时间只允许一个刷新持有锁。"""
    state = {"locked": False}

    def acquire():
        if state["locked"]:
            return False
        state["locked"] = True
        return True

    def release():
        state["locked"] = False

    first = acquire()
    if args and args[0]:
        release()
    return {"acquired": first, "second_try": acquire() if not first else False}


def nsc_nested_priority(*args):
    """嵌套滚动按优先级仲裁：数值小者优先，父级默认先于子级。"""
    claimants = args[0] if args else None
    if claimants is None:
        return "parent"
    if isinstance(claimants, dict):
        table = {**_DEFAULT_PRIORITY, **claimants}
    else:
        table = _DEFAULT_PRIORITY
    return min(table, key=lambda k: table[k])


def load_nestscroll(*args):
    """加载配置，返回带默认值的配置字典。"""
    cfg = dict(args[0]) if args and isinstance(args[0], dict) else {}
    cfg.setdefault("axis_lock_threshold", _AXIS_LOCK_THRESHOLD)
    cfg.setdefault("priority", dict(_DEFAULT_PRIORITY))
    return cfg


def build_nestscroll(*args):
    """按配置构建滚动状态机。"""
    cfg = load_nestscroll(*args)
    return {
        "config": cfg,
        "axis": "unlocked",
        "offset": 0,
        "flinging": False,
    }


def render_nestscroll(*args):
    """渲染当前滚动状态为可展示的帧描述。"""
    state = args[0] if args and isinstance(args[0], dict) else build_nestscroll()
    return {
        "axis": state.get("axis", "unlocked"),
        "offset": state.get("offset", 0),
        "flinging": state.get("flinging", False),
    }


def validate_nestscroll(*args):
    """校验滚动状态：offset 非负、axis 合法。"""
    state = args[0] if args and isinstance(args[0], dict) else build_nestscroll()
    ok = state.get("offset", 0) >= 0 and state.get("axis") in (
        "unlocked", "vertical", "horizontal",
    )
    return {"valid": ok, "errors": [] if ok else ["invalid state"]}


def metrics_nestscroll(*args):
    """统计一次手势序列的指标。"""
    events = args[0] if args and isinstance(args[0], (list, tuple)) else [args[0] if args else 0]
    total = sum(abs(e) for e in events if isinstance(e, (int, float)))
    return {"events": len(events), "total_delta": total}


def audit_nestscroll(*args):
    """审计：对状态做完整校验并给出结论。"""
    state = args[0] if args and isinstance(args[0], dict) else build_nestscroll()
    report = validate_nestscroll(state)
    report["audited"] = True
    return report


def fallback_nestscroll(*args):
    """降级：异常时退回不锁轴、不交还的保守行为。"""
    return {"axis": "unlocked", "handoff": 0, "degraded": True}


def determinism_nestscroll(*args):
    """确定性：同一输入序列重放结果一致。"""
    seq = args[0] if args and isinstance(args[0], (list, tuple)) else [args[0] if args else 0]
    run1 = [nsc_axis_lock(e) for e in seq]
    run2 = [nsc_axis_lock(e) for e in seq]
    return {"deterministic": run1 == run2, "result": run1}


def replay_nestscroll(*args):
    """重放事件序列，返回最终滚动状态。"""
    events = args[0] if args and isinstance(args[0], (list, tuple)) else [args[0] if args else 0]
    state = build_nestscroll()
    for e in events:
        if isinstance(e, (int, float)):
            state["offset"] += e
            state["axis"] = nsc_axis_lock(e)
    return state
