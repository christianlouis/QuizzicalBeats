from musicround import _proxy_fix_x_for


def test_proxy_fix_x_for_defaults_and_bounds(monkeypatch):
    monkeypatch.delenv('PROXY_FIX_X_FOR', raising=False)
    assert _proxy_fix_x_for() == 1
    monkeypatch.setenv('PROXY_FIX_X_FOR', '2')
    assert _proxy_fix_x_for() == 2
    for bad in ('0', '9', 'abc', ''):
        monkeypatch.setenv('PROXY_FIX_X_FOR', bad)
        assert _proxy_fix_x_for() == 1
