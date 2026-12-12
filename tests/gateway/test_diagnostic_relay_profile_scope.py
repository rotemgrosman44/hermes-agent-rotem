from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from gateway import session_controls
from gateway.session_controls import AuthorityConnection
from persistence.core.errors import AuthorityRefusal


@asynccontextmanager
async def scope(_authority):
    yield


@pytest.fixture
def connection(tmp_path, monkeypatch):
    import gateway.session_authorities as authorities
    import gateway.session_bot as relay
    from hermes_cli import profiles
    import tools.bot_relay as tools

    monkeypatch.setattr(authorities, 'async_owner_scope', scope)
    monkeypatch.setattr(authorities, 'require_serving', lambda _: None)
    monkeypatch.setattr(authorities, 'served_profile_name', lambda _: 'examplebot')
    monkeypatch.setattr(relay, '_home', lambda *args: None)
    monkeypatch.setattr(profiles, 'profile_matches_home', lambda name, _: name == 'examplebot')
    effects = []
    monkeypatch.setattr(tools, 'write_remote_roster', lambda home, agents: effects.append(('roster', agents)) or 0)
    monkeypatch.setattr(tools, 'claim_pending_envelopes', lambda home: effects.append(('outbox', None)) or [])
    monkeypatch.setattr(tools, 'write_reply', lambda home, ident, **kw: effects.append(('reply', ident)))

    conn = object.__new__(AuthorityConnection)
    conn._identity = {'profile_scope': 'profile'}
    conn._operator = False
    conn.actor = SimpleNamespace(profile_id=str(tmp_path), capabilities={'session:control', 'session:submit'})
    conn.authority = SimpleNamespace(profile_id=str(tmp_path), persistence=SimpleNamespace(scope=SimpleNamespace(profile_dir=tmp_path)), runner=None)
    return conn, effects


@pytest.mark.asyncio
@pytest.mark.parametrize('method,payload,effect', [
    ('bot_relay.roster.sync', {'agents': []}, 'roster'),
    ('bot_relay.outbox.drain', {}, 'outbox'),
    ('bot_relay.reply', {'id': 'x', 'reply': 'ok'}, 'reply'),
])
async def test_routed_relay_strips_scope_after_owner_validation(connection, method, payload, effect):
    conn, effects = connection
    response = await conn.dispatch({'id': 1, 'method': method, 'params': {'profile': 'examplebot', **payload}})
    assert 'result' in response, response
    assert effects[0][0] == effect
    effects.clear()
    refused = await conn.dispatch({'id': 2, 'method': method, 'params': {'profile': 'another', **payload}})
    assert refused['error']['data']['reason'] == 'profile_mismatch'
    assert effects == []


@pytest.mark.asyncio
async def test_deliver_keeps_its_profile_payload(connection, monkeypatch):
    conn, _ = connection
    seen = []

    async def capture(ref, params):
        seen.append(params)
        raise AuthorityRefusal('diagnostic_sentinel')

    monkeypatch.setattr(conn, 'bot_deliver', capture)
    response = await conn.dispatch({'id': 3, 'method': 'bot_relay.deliver', 'params': {
        'profile': 'examplebot', 'id': 'abc', 'message': 'synthetic'}})
    assert response['error']['data']['reason'] == 'diagnostic_sentinel'
    assert seen[0]['profile'] == 'examplebot'
