"""A shared-bot satellite borrows the primary per platform, not all-or-nothing.

``ops`` owns its own Telegram bot but is route-only on Discord (a ``profile_routes`` entry through the
default bot). Restored sources and synthetic injections (async-delegation completions, heartbeats,
goal notices) carry no transport ref, so they resolve through ``_adapters_for_profile``; before the
fix a non-empty map skipped the satellite fallback and the Discord lane had no transport — durable
completion rows stayed ``pending`` forever with no log line.

The borrow is destination-gated: only a chat a default-bot route sends to ``ops`` reaches the primary
bot. A platform-only lookup (``send_message``, the platform-events API) never gets the primary bot.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter
from gateway.profile_routing import parse_profile_routes
from gateway.session import SessionSource
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tests.fixtures.storage_read import transcript_rows


class _Stub(BasePlatformAdapter):
    pass


_Stub.__abstractmethods__ = frozenset()


def _stub(platform, runner, label, owner=None):
    adapter = _Stub.__new__(_Stub)
    adapter.platform, adapter.gateway_runner, adapter.label = platform, runner, label
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._pending_messages, adapter._active_sessions = {}, {}
    if owner:
        adapter.set_owner_profile(owner)
    return adapter


@pytest.fixture
def rig(tmp_path, monkeypatch):
    from gateway.run import GatewayRunner

    home = tmp_path / "hh"
    for name in ("ops", "team_b"):
        (home / "profiles" / name).mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner.config.platforms = {p: PlatformConfig(enabled=True, extra={}) for p in (Platform.DISCORD, Platform.TELEGRAM)}
    runner.config.profile_routes = parse_profile_routes([
        {"name": "ops-thread", "platform": "discord", "profile": "ops", "chat_id": "123"},
    ])
    runner._primary_profile_name = "default"
    runner._profile_failed_platforms = {}
    # Set on connect, as the gateway does: each secondary owns its Telegram bot.
    runner._profile_bot_platforms = {"ops": {Platform.TELEGRAM}, "team_b": {Platform.TELEGRAM}}
    primary_discord = _stub(Platform.DISCORD, runner, "PRIMARY_DISCORD")
    primary_tg = _stub(Platform.TELEGRAM, runner, "PRIMARY_TELEGRAM")
    ops_tg = _stub(Platform.TELEGRAM, runner, "OPS_TELEGRAM", owner="ops")
    team_b_tg = _stub(Platform.TELEGRAM, runner, "TEAM_B_TELEGRAM", owner="team_b")
    runner.adapters = {Platform.DISCORD: primary_discord, Platform.TELEGRAM: primary_tg}
    runner._profile_adapters = {"ops": {Platform.TELEGRAM: ops_tg}, "team_b": {Platform.TELEGRAM: team_b_tg}}
    served = [("default", home), ("ops", home / "profiles" / "ops"), ("team_b", home / "profiles" / "team_b")]
    with patch("hermes_cli.profiles.profiles_to_serve", return_value=served), \
            patch("hermes_cli.profiles.get_profile_dir",
                  side_effect=lambda n: home if n == "default" else home / "profiles" / n), \
            patch("hermes_cli.profiles.profile_exists", return_value=True):
        yield SimpleNamespace(runner=runner, home=home, primary_discord=primary_discord,
                              primary_tg=primary_tg, ops_tg=ops_tg)


def _restored(profile, platform=Platform.DISCORD, chat_id="123"):
    return SessionSource(platform=platform, chat_id=chat_id, chat_type="thread", user_id="7", profile=profile)


def test_mixed_credential_satellite_borrows_only_its_routed_platform(rig):
    r = rig.runner
    # It owns a Telegram bot, so it is a satellite on Discord only.
    assert r._is_shared_bot_satellite("ops") is False
    assert r._is_shared_bot_satellite("ops", Platform.DISCORD) is True
    assert r._is_shared_bot_satellite("ops", Platform.TELEGRAM) is False
    # Routed Discord: the default bot is the only transport those chats can reach.
    assert r._resolve_injection_adapter("discord", _restored("ops")) is rig.primary_discord
    assert r._delivery_adapter_for(_restored("ops")) is rig.primary_discord
    # Its own Telegram bot stays its boundary on Telegram — never the primary's.
    assert r._resolve_injection_adapter("telegram", _restored("ops", Platform.TELEGRAM)) is rig.ops_tg
    # Platform-only lookups name no destination, so they never borrow.
    assert r._authorization_adapter(Platform.DISCORD, "ops") is None
    assert r._adapters_for_profile("ops") == {Platform.TELEGRAM: rig.ops_tg}


def test_satellite_cannot_send_to_an_unrouted_chat_through_the_primary_bot(rig):
    from gateway.outbound.senders import _live_adapter

    r = rig.runner
    # A Discord channel no route sends to ops: no injection, no restored-source reply.
    assert r._resolve_injection_adapter("discord", _restored("ops", chat_id="999")) is None
    assert r._delivery_adapter_for(_restored("ops", chat_id="999")) is None
    # send_message from an ops turn takes a caller-chosen chat_id: it must not get the primary bot.
    with patch("gateway.run._gateway_runner_ref", return_value=r), \
            patch("hermes_cli.profiles.get_active_profile_name", return_value="ops"):
        assert _live_adapter(Platform.DISCORD) == (r, None)
        assert _live_adapter(Platform.TELEGRAM) == (r, rig.ops_tg)
    # A more specific route giving one chat to another profile wins over ops's channel route.
    r.config.profile_routes = parse_profile_routes([
        {"name": "ops-thread", "platform": "discord", "profile": "ops", "chat_id": "123"},
        {"name": "b-thread", "platform": "discord", "profile": "team_b", "chat_id": "123", "thread_id": "5"},
    ])
    restored_b = SessionSource(platform=Platform.DISCORD, chat_id="123", thread_id="5", chat_type="thread",
                               user_id="7", profile="ops")
    assert r._resolve_injection_adapter("discord", restored_b) is None


def test_inferred_transport_is_not_a_receiving_bot(rig):
    """``run_inbound`` canonicalizes hand-built internal/voice sources; the identity it pins guesses
    the primary as transport (``transport_inferred``). That guess must still pass the route gate."""
    from gateway.session_identity import identity_of, resolve_identity

    r = rig.runner

    def _canonical(chat_id="123", platform=Platform.DISCORD):
        source = _restored("ops", platform, chat_id)
        resolve_identity(source, runner=r)
        assert getattr(identity_of(source), "transport_inferred", None) is True
        return source

    unrouted = _canonical("999")
    assert r._delivery_adapter_for(unrouted) is None
    assert r._resolve_injection_adapter("discord", unrouted) is None
    routed = _canonical("123")
    assert r._delivery_adapter_for(routed) is rig.primary_discord
    assert r._resolve_injection_adapter("discord", routed) is rig.primary_discord
    # ops owns a Telegram bot that is down: never the primary's Telegram bot.
    del r._profile_adapters["ops"][Platform.TELEGRAM]
    tg = _canonical(platform=Platform.TELEGRAM)
    assert r._delivery_adapter_for(tg) is None
    assert r._resolve_injection_adapter("telegram", tg) is None


def test_satellite_own_adapter_on_the_routed_platform_wins(rig):
    r = rig.runner
    ops_discord = _stub(Platform.DISCORD, r, "OPS_DISCORD", owner="ops")
    r._profile_adapters["ops"][Platform.DISCORD] = ops_discord
    assert r._resolve_injection_adapter("discord", _restored("ops")) is ops_discord


def test_fail_closed_rows_are_unchanged(rig):
    r = rig.runner
    # Not a satellite (no default-bot route targets it): its Telegram map never grows a Discord entry.
    assert r._is_shared_bot_satellite("team_b") is False
    assert r._resolve_injection_adapter("discord", _restored("team_b")) is None
    assert Platform.DISCORD not in r._adapters_for_profile("team_b")
    # A Discord bot of its own that is down still owns the platform: never borrow.
    r._profile_bot_platforms["ops"] = {Platform.TELEGRAM, Platform.DISCORD}
    assert r._resolve_injection_adapter("discord", _restored("ops")) is None
    r._profile_bot_platforms["ops"] = {Platform.TELEGRAM}
    # The primary has no transport for the routed platform: nothing to borrow.
    del r.adapters[Platform.DISCORD]
    assert r._resolve_injection_adapter("discord", _restored("ops")) is None
    r.adapters[Platform.DISCORD] = rig.primary_discord
    # Standalone gateway: no satellites at all.
    r.config.multiplex_profiles = False
    assert r._resolve_injection_adapter("discord", _restored("ops")) is None


def test_async_delegation_completion_is_deliverable_and_a_held_lane_logs_once(rig, caplog):
    r = rig.runner
    evt = {"type": "async_delegation", "delegation_id": "d1", "session_key": "agent:ops:discord:thread:123"}

    async def _no_parent(_sid):
        return "deliver"

    r._classify_completion_target = _no_parent
    r._build_process_event_source = lambda _evt: _restored("ops")
    assert asyncio.run(r._completion_delivery_ready(evt)) is True

    # A genuinely missing transport stays not-ready, but is no longer invisible — once per lane.
    del r.adapters[Platform.DISCORD]
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert asyncio.run(r._completion_delivery_ready(evt)) is False
    held = [rec for rec in caplog.records if "Async completion held" in rec.getMessage()]
    assert len(held) == 1 and "'ops'" in held[0].getMessage() and "discord" in held[0].getMessage()

    # A lane that reconnects and drops again is reported again.
    r.adapters[Platform.DISCORD] = rig.primary_discord
    assert asyncio.run(r._completion_delivery_ready(evt)) is True
    del r.adapters[Platform.DISCORD]
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(r._completion_delivery_ready(evt)) is False
    assert len([rec for rec in caplog.records if "Async completion held" in rec.getMessage()]) == 2


def _store(tmp_path):
    from gateway.session import SessionStore
    return SessionStore(sessions_dir=tmp_path / "routes", config=GatewayConfig(multiplex_profiles=True))


def _inferred(r, chat_id):
    from gateway.session_identity import identity_of, resolve_identity
    source = _restored("ops", chat_id=chat_id)
    resolve_identity(source, runner=r)
    assert identity_of(source).transport_inferred is True
    return source


def test_inferred_transport_is_not_saved_as_the_receiving_bot_across_a_restart(rig, tmp_path):
    """A session created from a source whose transport was only guessed must not come back from disk
    pinned to the primary bot: the restored identity is trusted, so an unrouted chat would borrow it."""
    from gateway.session_identity import resolve_identity

    r = rig.runner
    key = _store(tmp_path).get_or_create_session(_inferred(r, "999")).session_key
    entry = _store(tmp_path).lookup_by_session_key(key)
    assert entry.transport_profile is None
    assert r._resolve_injection_adapter("discord", r._restored_source(entry)) is None
    # Genuine provenance (the primary bot received a routed chat) still survives the restart.
    live = _restored("ops")
    resolve_identity(live, runner=r, adapter=rig.primary_discord)
    entry = _store(tmp_path).lookup_by_session_key(_store(tmp_path).get_or_create_session(live).session_key)
    assert entry.transport_profile == "default"
    assert r._resolve_injection_adapter("discord", r._restored_source(entry)) is rig.primary_discord


def test_recovered_rows_and_saved_guesses_never_lend_the_primary_bot(rig, tmp_path):
    """The recovery writers drop a guessed transport too, and a route an older gateway already saved
    with the primary guess borrows the primary bot only where a default-bot route sends the chat."""
    from datetime import datetime

    r = rig.runner
    store, inferred = _store(tmp_path), _inferred(r, "999")
    recovered = store._create_entry_from_recovered_row(
        row={"id": "s1", "started_at": 0}, session_key="agent:ops:discord:thread:999", source=inferred,
        now=datetime.now())
    assert recovered.transport_profile is None
    assert store._session_create_kwargs(
        session_id="s2", session_key="k", origin=inferred, source_value="discord", display_name=None,
        parent_session_id=None)["transport_profile"] is None

    def saved_guess(chat_id):
        return r._restored_source(SimpleNamespace(origin=_restored("ops", chat_id=chat_id), transport_profile="default"))

    assert r._resolve_injection_adapter("discord", saved_guess("999")) is None
    assert r._resolve_injection_adapter("discord", saved_guess("123")) is rig.primary_discord


def test_a_saved_guess_never_answers_through_the_primary_bot_after_a_restart(rig):
    """Auto-resume, heartbeat restore and plugin turns answer a restored row through
    ``_delivery_adapter_for``: an older gateway's primary guess is the receiving bot only where a
    default-bot route sends the chat to that runtime. The API-server listener is pinned, never guessed."""
    r = rig.runner
    primary_api = _stub(Platform.API_SERVER, r, "PRIMARY_API")
    r.adapters[Platform.API_SERVER] = primary_api

    def restored(profile, platform, chat_id, transport_profile):
        return r._restored_source(SimpleNamespace(
            origin=_restored(profile, platform, chat_id), transport_profile=transport_profile))

    assert r._delivery_adapter_for(restored("ops", Platform.DISCORD, "999", "default")) is None
    assert r._delivery_adapter_for(restored("ops", Platform.TELEGRAM, "555", "default")) is rig.ops_tg
    assert r._delivery_adapter_for(restored("ops", Platform.DISCORD, "123", "default")) is rig.primary_discord
    assert r._delivery_adapter_for(restored("ops", Platform.TELEGRAM, "555", "ops")) is rig.ops_tg
    assert r._delivery_adapter_for(restored(None, Platform.DISCORD, "999", "default")) is rig.primary_discord
    assert r._delivery_adapter_for(restored("ops", Platform.API_SERVER, "api-1", "default")) is primary_api


def test_api_shared_listener_completion_uses_verified_saved_transport(rig):
    """A profile-routed API completion uses its recorded shared listener, never a bot guess."""
    r=rig.runner
    api=_stub(Platform.API_SERVER,r,'PRIMARY_API')
    api.supports_async_delivery=False
    api._ensure_store=lambda: object()
    r.adapters[Platform.API_SERVER]=api
    source=r._restored_source(SimpleNamespace(origin=_restored('ops',Platform.API_SERVER,'api-1'),
                                               transport_profile='default'))
    r._build_process_event_source=lambda evt:source
    evt={'type':'async_delegation','delegation_id':'fixture','session_key':'agent:ops:api_server:thread:api-1'}
    assert r._resolve_injection_adapter('api_server',source) is api
    assert asyncio.run(r._completion_delivery_ready(evt)) is True
    del r.adapters[Platform.API_SERVER]
    assert asyncio.run(r._completion_delivery_ready(evt)) is False


@pytest.mark.asyncio
async def test_shared_api_completion_respects_profile_scoped_session_db(rig, monkeypatch):
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.session_authorities import SessionAuthorities
    from gateway import run as runmod
    root=rig.home; secondary=root/'profiles/ops'
    primary_db=open_persistence(profile_scope(home=root)); secondary_db=open_persistence(profile_scope(home=secondary))
    seed_session(primary_db,'different-session','api_server')
    seed_session(primary_db,'api-1','api_server')  # Deliberate cross-profile ID collision.
    seed_session(primary_db,'api-only-primary','api_server')
    seed_session(secondary_db,'api-1','api_server')
    authorities=SessionAuthorities(root,multiplexed=True)
    authorities.add(root,SimpleNamespace(persistence=primary_db),name='default')
    authorities.add(secondary,SimpleNamespace(persistence=secondary_db),name='ops')
    runner=rig.runner; runner.session_authorities=authorities
    api=APIServerAdapter(PlatformConfig()); api.gateway_runner=runner
    runner.adapters[Platform.API_SERVER]=api
    source=_restored('ops',Platform.API_SERVER,'api-1')
    key='agent:ops:api_server:thread:api-1'
    entry=SimpleNamespace(origin=source,transport_profile='default')
    runner.session_store=SimpleNamespace(_ensure_loaded=lambda:None,_entries={key:entry},persistence=secondary_db)
    monkeypatch.setattr(runmod,'_load_profile_secret_scope',lambda path:{})
    event={'type':'async_delegation','delegation_id':'fixture-event','session_key':key}
    try:
        async with runner._completion_event_scope(event):
            assert await runner._completion_delivery_ready(event) is True
            assert await runner._inject_watch_notification('synthetic result',event) is True
        assert len(transcript_rows(secondary_db,'api-1'))==1
        assert transcript_rows(primary_db,'different-session')==[]
        assert transcript_rows(primary_db,'api-1')==[]
        missing_key='agent:ops:api_server:thread:api-only-primary'
        missing_source=_restored('ops',Platform.API_SERVER,'api-only-primary')
        runner.session_store._entries[missing_key]=SimpleNamespace(origin=missing_source,transport_profile='default')
        missing={'type':'async_delegation','delegation_id':'fixture-missing','session_key':missing_key}
        async with runner._completion_event_scope(missing):
            assert await runner._completion_delivery_ready(missing) is True
            assert await runner._inject_watch_notification('synthetic missing result',missing) is False
        assert transcript_rows(primary_db,'api-only-primary')==[]
        # The missing authority cannot redirect the same event to default.
        authorities.remove(secondary)
        async with runner._completion_event_scope(event):
            assert await runner._completion_delivery_ready(event) is False
        assert transcript_rows(primary_db,'different-session')==[]
    finally:
        primary_db.close();secondary_db.close()


def test_shared_webhook_restored_route_does_not_borrow_unavailable_listener(rig):
    r=rig.runner
    webhook=_stub(Platform.WEBHOOK,r,'PRIMARY_WEBHOOK')
    source=r._restored_source(SimpleNamespace(origin=_restored('ops',Platform.WEBHOOK,'hook-1'),
                                               transport_profile='default'))
    assert r._resolve_injection_adapter('webhook',source) is None
    r.adapters[Platform.WEBHOOK]=webhook
    assert r._resolve_injection_adapter('webhook',source) is webhook
    del r.adapters[Platform.WEBHOOK]
    assert r._resolve_injection_adapter('webhook',source) is None


@pytest.mark.asyncio
async def test_scoped_completion_claim_ack_replay_and_missing_owner(rig, monkeypatch):
    import threading,time
    from collections import OrderedDict
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.session_authorities import SessionAuthorities
    from gateway import run as runmod
    from hermes_constants import get_hermes_home
    from tools import async_delegation as ledger
    root=rig.home; secondary=root/'profiles/ops'
    primary=open_persistence(profile_scope(home=root)); target=open_persistence(profile_scope(home=secondary))
    seed_session(primary,'synthetic-parent','api_server');seed_session(target,'synthetic-parent','api_server')
    seed_session(primary,'wrong-owner-only','api_server')
    authorities=SessionAuthorities(root,multiplexed=True)
    authorities.add(root,SimpleNamespace(persistence=primary,logical_owner=lambda x:x),name='default');authorities.add(secondary,SimpleNamespace(persistence=target,logical_owner=lambda x:x),name='ops')
    r=rig.runner;r.session_authorities=authorities
    r._session_db_pinned=runmod._SESSION_DB_UNPINNED
    r._open_session_db_for_active_scope=lambda: target if get_hermes_home().resolve()==secondary.resolve() else primary
    r._completion_delivery_lock=threading.Lock();r._completion_deliveries_inflight=set();r._completion_deliveries_delivered=OrderedDict();r._completion_delivery_retention=128
    api=APIServerAdapter(PlatformConfig());api.gateway_runner=r;r.adapters[Platform.API_SERVER]=api
    source=_restored('ops',Platform.API_SERVER,'synthetic-parent');key='agent:ops:api_server:thread:synthetic-parent'
    from gateway.session import SessionStore
    r.session_store=SessionStore(sessions_dir=root/'sessions',config=r.config)
    r.session_store._ensure_loaded()
    r.session_store._entries[key]=SimpleNamespace(origin=source,transport_profile='default',session_id='synthetic-parent',platform=Platform.API_SERVER)
    monkeypatch.setattr(runmod,'_load_profile_secret_scope',lambda path:{})
    event={'type':'async_delegation','delegation_id':'synthetic-claim','session_key':key,'parent_session_id':'synthetic-parent',
           'dispatched_at':time.time(),'status':'completed','summary':'synthetic'}
    try:
        async with r._completion_event_scope(event):
            ledger._persist_dispatch(event);ledger._persist_completion(event,{'status':'completed','summary':'synthetic'})
        del r.adapters[Platform.API_SERVER]
        assert await r._deliver_completion_notification('synthetic result',event) is False
        async with r._completion_event_scope(event):
            row=ledger.get_durable_delegation('synthetic-claim')
            assert (row['delivery_state'],row['delivery_attempts'])==('pending',0)
        r.adapters[Platform.API_SERVER]=api
        assert await r._deliver_completion_notification('synthetic result',event) is True
        assert await r._deliver_completion_notification('synthetic result',event) is None
        async with r._completion_event_scope(event):
            row=ledger.get_durable_delegation('synthetic-claim')
            assert row['delivery_state']=='delivered'
        assert len(transcript_rows(target,'synthetic-parent'))==1
        assert transcript_rows(primary,'synthetic-parent')==[]
        wrong={**event,'delegation_id':'synthetic-wrong-owner','parent_session_id':'wrong-owner-only'}
        async with r._completion_event_scope(wrong):
            ledger._persist_dispatch(wrong);ledger._persist_completion(wrong,{'status':'completed','summary':'synthetic'})
        await r._deliver_completion_notification('synthetic wrong owner',wrong)
        assert transcript_rows(primary,'wrong-owner-only')==[]
        assert len(transcript_rows(target,'synthetic-parent'))==1
        async with r._completion_event_scope(wrong):
            assert ledger.get_durable_delegation('synthetic-wrong-owner')['delivery_state'] == 'dropped'
        # Simulate loss after the SessionDB insert but before durable ACK. A
        # restarted watcher has no in-memory seen set; after lease expiry it
        # reclaims the same batch without duplicating the transcript row.
        crash={**event,'delegation_id':'synthetic-crash','is_batch':True}
        async with r._completion_event_scope(crash):
            ledger._persist_dispatch(crash);ledger._persist_completion(crash,{'status':'completed','summary':'synthetic'})
        with patch.object(r,'_settle_durable_claim',return_value=None):
            assert await r._deliver_completion_notification('synthetic crash result',crash) is True
        async with r._completion_event_scope(crash):
            row=ledger.get_durable_delegation('synthetic-crash')
            assert row['delivery_state']=='pending' and row['delivery_attempts']==1
            import sqlite3
            with sqlite3.connect((secondary/'state.db').as_uri()+'?mode=ro',uri=True) as check:
                assert check.execute('select delivery_claim from async_delegations where delegation_id=?',('synthetic-crash',)).fetchone()[0]
        assert len(transcript_rows(target,'synthetic-parent'))==2
        r._completion_deliveries_delivered.clear();r._completion_deliveries_inflight.clear()
        with patch('persistence.sqlite.authority.coordination.DELEGATION_CLAIM_STALE_SECONDS',0.0):
            assert await r._deliver_completion_notification('synthetic crash result',crash) is True
        async with r._completion_event_scope(crash):
            row=ledger.get_durable_delegation('synthetic-crash')
            assert row['delivery_state']=='delivered' and row['delivery_attempts']==2
        assert len(transcript_rows(target,'synthetic-parent'))==2
        assert transcript_rows(primary,'synthetic-parent')==[]
    finally:
        primary.close();target.close()
