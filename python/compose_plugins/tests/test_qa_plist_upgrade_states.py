"""REQ-PLIST-UPGRADE / REQ-PLIST-PAGE-ENTRIES across every install state."""
import re
import pytest
from test_qa_plist import _listed_app, D, staged
from v02_helpers import wsgi
from wave2_helpers import fixture_copy, install


def entry_of(page):
    m = re.search(r'<article class="pm-entry[^"]*">.*?</article>', page, re.S)
    return m.group(0)


@pytest.mark.parametrize("state,want", [("installed", "review upgrade"), ("enabled", "review upgrade"),
                                        ("disabled", None), ("uninstalled", "review install")])
def test_state_matrix(tmp_path, state, want):
    pm, app, net, data = _listed_app(tmp_path, "v2")
    install(pm, fixture_copy(tmp_path, "v1"))
    if state in ("enabled", "disabled"):
        pm.enable(D, operator="op")
    if state == "disabled":
        pm.disable(D, operator="op")
    if state == "uninstalled":
        pm.uninstall(D, operator="op") if hasattr(pm, "uninstall") else pytest.skip("no uninstall")
    assert pm.state(D) == state
    st, _, page = wsgi(app, "", "/")
    art = entry_of(page)
    state_p = re.search(r'<p class="pm-state">(.*?)</p>', art).group(1)
    print(f"\n[{state}] pm-state={state_p!r} buttons={re.findall(r'<button>(.*?)</button>', art)} classes={art[:60]}")
    if want is None:
        assert "installed 1.0.0" in state_p and "<form" not in art
        asked = len(net.calls)
        st, _, _ = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": D})
        assert st == "409 Conflict" and len(net.calls) == asked and staged(pm) == []
    else:
        assert want in art
        if state != "uninstalled":
            assert "installed 1.0.0" in state_p and "pm-entry-installed" in art
        st, _, page2 = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": D})
        assert st == "200 OK", st
        action = "plugin/hello_world/upgrade/decide" if want == "review upgrade" else "install/decide"
        assert action in page2
