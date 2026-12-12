"""External profile discovery must preserve exact canonical home authority."""
from pathlib import Path
import pytest

@pytest.fixture
def homes(tmp_path, monkeypatch):
    import hermes_constants as hc
    root = tmp_path / '.hermes'; root.mkdir(mode=0o700)
    (root / 'profiles').mkdir(mode=0o700)
    external = tmp_path / 'external'; external.mkdir(mode=0o700)
    (external / 'config.yaml').write_text('gateway: {}\n')
    alias = root / 'profiles' / 'external'; alias.symlink_to(external, target_is_directory=True)
    monkeypatch.setattr(hc, 'get_default_hermes_root', lambda: root)
    monkeypatch.setattr(hc, 'account_default_hermes_home', lambda: root)
    return root, external, alias

def payload(home):
    return {'runtime_protocol': 1, 'state': 'ready', 'instance_id': 'inst',
            'authority_epoch': 3, 'capabilities': ['session-authority-v1'],
            'api_origin': 'http://127.0.0.1:4321', 'supervisor': 'none',
            'served_profiles': [{'profile_id': str(home), 'home': str(home)}]}

def test_external_and_lexical_alias_discover_same_live_owner(homes, monkeypatch):
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    import hermes_cli.gateway_runtime_discovery as discovery
    root, external, alias = homes
    def identify(home, **kwargs):
        if home == root: return payload(external)
        raise FileNotFoundError
    monkeypatch.setattr(discovery, 'query_identify', identify)
    for home in (external, alias):
        result = discover_gateway_endpoint(home)
        assert result.state == 'ready'
        assert result.endpoint.profile_id == str(external)
        assert result.endpoint.control_home == str(root)

def test_unrelated_external_refused(homes, tmp_path):
    from hermes_cli.gateway_runtime_multiplex import multiplexer_root_for
    other = tmp_path / 'other'; other.mkdir()
    assert multiplexer_root_for(other) is None

@pytest.mark.parametrize('invalid', ['markerless', 'deleted', 'unsafe'])
def test_invalid_alias_or_root_refused(homes, invalid):
    from hermes_cli.gateway_runtime_multiplex import multiplexer_root_for
    root, external, _alias = homes
    if invalid == 'markerless': (external / 'config.yaml').unlink()
    elif invalid == 'deleted':
        (root / 'profiles' / '.deleted').mkdir()
        (root / 'profiles' / '.deleted' / 'external').write_text('deleted')
    else: root.chmod(0o707)
    assert multiplexer_root_for(external) is None

def test_ambiguous_roots_refused(homes, tmp_path, monkeypatch):
    import hermes_constants as hc
    from hermes_cli.gateway_runtime_multiplex import multiplexer_root_for
    _root, external, _alias = homes
    other = tmp_path / 'other-root'; other.mkdir(mode=0o700)
    (other / 'profiles').mkdir(mode=0o700)
    (other / 'profiles' / 'external').symlink_to(external, target_is_directory=True)
    monkeypatch.setattr(hc, 'account_default_hermes_home', lambda: other)
    assert multiplexer_root_for(external) is None

def test_standalone_opt_out_retained(homes):
    from hermes_cli.gateway_runtime_multiplex import implied_host_root, multiplexer_serves_home
    _root, external, _alias = homes
    (external / 'config.yaml').write_text('gateway:\n  standalone: true\n')
    assert implied_host_root(external) is None
    assert multiplexer_serves_home(external) is None

def test_live_descriptor_for_other_home_refused(homes, tmp_path, monkeypatch):
    from hermes_cli.gateway_runtime import _served_by_multiplexer
    import hermes_cli.gateway_runtime_discovery as discovery
    _root, external, _alias = homes
    monkeypatch.setattr(discovery, 'query_identify', lambda *a, **kw: payload(tmp_path / 'other'))
    assert _served_by_multiplexer(external, timeout=1) is None
