import pytest
import mobile.nestscroll as mod

CASES = [
    ("nsc_axis_lock", (1,)),
    ("nsc_edge_handoff", (1,)),
    ("nsc_tap_break", (1,)),
    ("nsc_inset_recalc", (1,)),
    ("nsc_refresh_mutex", (1,)),
    ("nsc_nested_priority", (1,)),
    ("load_nestscroll", (1,)),
    ("build_nestscroll", (1,)),
    ("render_nestscroll", (1,)),
    ("validate_nestscroll", (1,)),
    ("metrics_nestscroll", (1,)),
    ("audit_nestscroll", (1,)),
    ("fallback_nestscroll", (1,)),
    ("determinism_nestscroll", (1,)),
    ("replay_nestscroll", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
