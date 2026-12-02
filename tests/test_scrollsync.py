import pytest
import desktop.scrollsync as mod

CASES = [
    ("wss_paragraph_anchor", (1,)),
    ("wss_keep_on_edit", (1,)),
    ("wss_ratio_by_height", (1,)),
    ("wss_latest_wins", (1,)),
    ("wss_unsubscribe", (1,)),
    ("wss_loop_suppress", (1,)),
    ("load_scrollsync", (1,)),
    ("build_scrollsync", (1,)),
    ("render_scrollsync", (1,)),
    ("validate_scrollsync", (1,)),
    ("metrics_scrollsync", (1,)),
    ("audit_scrollsync", (1,)),
    ("fallback_scrollsync", (1,)),
    ("determinism_scrollsync", (1,)),
    ("replay_scrollsync", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
