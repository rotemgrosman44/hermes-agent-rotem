"""A registered external physical home keeps its own legacy history authority after the storage move."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['cli', 'ios'])
@pytest.mark.parametrize('case', [
    'own', 'default', 'foreign-profile', 'routed', 'foreign-owner',
    'missing-alias', 'tombstoned-alias', 'wrong-physical-home',
])
async def test_registered_external_home_legacy_adoption_keeps_exact_authority(tmp_path, monkeypatch, case, source):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local_migration import resolve_local_target
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    root = tmp_path / '.hermes'
    profiles = root / 'profiles'
    profiles.mkdir(parents=True)
    home = tmp_path / 'external-operator'
    home.mkdir()
    (home / 'config.yaml').write_text(json.dumps({'model': {'provider': 'custom', 'default': 'fixture',
                                                           'base_url': 'http://127.0.0.1:1/v1'}}))
    (profiles / 'examplebot').symlink_to(home, target_is_directory=True)
    foreign = profiles / 'researcher'
    foreign.mkdir()
    (foreign / 'config.yaml').write_text('{}')
    if case == 'missing-alias':
        (profiles / 'examplebot').unlink()
    elif case == 'tombstoned-alias':
        from hermes_constants import mark_named_profile_deleted
        mark_named_profile_deleted(profiles / 'examplebot')
    elif case == 'wrong-physical-home':
        (profiles / 'examplebot').unlink()
        (profiles / 'examplebot').symlink_to(foreign, target_is_directory=True)
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    token = set_hermes_home_override(home)
    store = SessionStore(home / 'sessions', GatewayConfig())
    db = store.persistence
    assert db.scope.profile_dir.resolve() == home.resolve()
    fields = {'profile_name': 'examplebot'}
    if case == 'default':
        fields['profile_name'] = 'default'
    elif case == 'foreign-profile':
        fields['profile_name'] = 'researcher'
    elif case == 'routed':
        fields['session_key'] = 'agent:examplebot:telegram:dm:fixture'
    elif case == 'foreign-owner':
        fields['user_id'] = 'foreign-principal'
    seed_session(db, 'old-local', source, model='fixture', cwd=str(home), **fields)
    original = session_row(db, 'old-local')
    runner = SimpleNamespace(session_store=store, _session_db=db, adapters={}, _draining=False)
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='fixture')
    actor = SessionActor('native-owner', str(home), frozenset({'session:read', 'session:create'}), 'fixture-socket')
    authority._native_legacy_transports = {actor.transport_id: actor}
    try:
        if case in ('own', 'default'):
            assert resolve_local_target(authority, actor, 'old-local').session_id == 'old-local'
            assert session_row(db, 'old-local')['user_id'] == actor.subject
        else:
            with pytest.raises(AuthorityRefusal, match='not_found'):
                resolve_local_target(authority, actor, 'old-local')
            assert session_row(db, 'old-local') == original
    finally:
        store.close_all_db_handles()
        reset_hermes_home_override(token)


@pytest.mark.parametrize('owner', ['default', 'researcher'])
def test_registered_alias_never_overrides_an_existing_store_owner(tmp_path, monkeypatch, owner):
    from hermes_cli.profiles import legacy_profile_owner
    from persistence.core.errors import AuthorityRefusal
    from session_rules.legacy_local import validate_legacy_row

    root = tmp_path / '.hermes'
    profiles = root / 'profiles'
    profiles.mkdir(parents=True)
    home = tmp_path / 'external-operator'
    home.mkdir()
    (home / 'config.yaml').write_text('{}')
    (profiles / 'examplebot').symlink_to(home, target_is_directory=True)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(root))

    resolved = legacy_profile_owner(home, owner, 'examplebot')

    assert resolved == owner
    with pytest.raises(AuthorityRefusal, match='not_found'):
        validate_legacy_row(resolved, {'source': 'cli', 'profile_name': 'examplebot'})


@pytest.mark.asyncio
@pytest.mark.parametrize('row_profile', ['examplebot', 'default'])
async def test_external_client_history_metadata_mount_promotes_on_native_resume(tmp_path, monkeypatch, row_profile):
    from gateway import run
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_contract import SessionRef
    from gateway.session_history_mount import is_history_mount
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    root = tmp_path / '.hermes'
    profiles = root / 'profiles'
    profiles.mkdir(parents=True)
    home = tmp_path / 'external-operator'
    home.mkdir()
    (home / 'config.yaml').write_text(json.dumps({'model': {'provider': 'custom', 'default': 'fixture',
                                                           'base_url': 'http://127.0.0.1:1/v1'}}))
    (profiles / 'examplebot').symlink_to(home, target_is_directory=True)
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'gui': []}})
    token = set_hermes_home_override(home)
    store = SessionStore(home / 'sessions', GatewayConfig())
    db = store.persistence
    try:
        assert db.scope.profile_dir.resolve() == home.resolve()
        seed_session(db, 'old-phone', 'ios', model='fixture', cwd=str(home), profile_name=row_profile)
        seed_messages(db, 'old-phone', {'role': 'user', 'content': 'existing phone history'},
                      {'role': 'assistant', 'content': 'existing reply'})
        runner = SimpleNamespace(session_store=store, _session_db=db, adapters={}, _draining=False,
                                 _cached_agent_for=lambda route: None, _restored_source=lambda entry: entry.origin,
                                 _delivery_adapter_for=lambda source: None, _adapter_for_source=lambda source: None)
        authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='fixture')
        connection = AuthorityConnection(authority, object(), {
            'provider': 'local', 'user_id': 'native-owner', 'profile_id': str(home), 'instance_id': 'fixture',
            'capabilities': ['session:read', 'session:create', 'session:submit'],
        })
        original = session_row(db, 'old-phone')

        info = await connection.dispatch({'id': 1, 'method': 'session.info',
                                          'params': {'session_id': 'old-phone'}})

        assert 'error' not in info, info
        mounted = authority.sessions['old-phone']
        assert is_history_mount(mounted)
        assert session_row(db, 'old-phone') == original

        resumed = await connection.dispatch({'id': 2, 'method': 'session.resume',
                                             'params': {'session_id': 'old-phone'}})

        assert resumed.get('result', {}).get('session_id') == 'old-phone', resumed
        assert [message['content'] for message in resumed['result']['messages']] == [
            'existing phone history', 'existing reply',
        ]
        live = authority.sessions['old-phone']
        assert live is mounted
        assert not is_history_mount(live)
        assert live.source.platform == Platform.LOCAL
        assert live.source.user_id == connection.actor.subject
        authority.authorize(connection.actor, SessionRef(str(home), 'old-phone'), 'session:submit')
        assert session_row(db, 'old-phone')['user_id'] == connection.actor.subject
        assert session_row(db, 'old-phone')['source'] == 'desktop'
        assert session_row(db, 'old-phone')['message_count'] == original['message_count']
    finally:
        store.close_all_db_handles()
        reset_hermes_home_override(token)
