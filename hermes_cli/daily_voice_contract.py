"""Private Daily Desk request contract for the native owner admission path.

The file check binds a card to the existing local approval record. It does not
establish an OS security boundary against another process running as the owner.
"""
import hashlib
import json
import unicodedata
import fcntl
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import hermes_yaml as yaml

# A second fail-closed boundary: a fabricated or stale operation ledger must
# not enable the worker lane merely because the ingress feature is disabled.
OPERATION_WORKER_ENABLED = False
TYPED_COMMENT_WORKER_ENABLED = False
STANDING_INTERNAL_CONTRACT_VERSION = 1
OWNER_REQUEST_SPAN_CONTRACT_VERSION = 2
MANAGER_CAMPAIGN_CONTRACT_VERSION = 1
CAMPAIGN_PACKET_CONTRACT_VERSION = 1
CAMPAIGN_CORRECTION_CONTRACT_VERSION = 1


class VoiceLedgerBusy(TimeoutError):
    """The scoped owner ledger could not be locked within the bounded wait."""


@contextmanager
def voice_ledger_lock(profile_home, *, timeout=2.0):
    """Serialize against the plugin's existing voice-requests.json.lock writers."""
    path = Path(profile_home) / 'daily-desk' / 'voice-requests.json.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise VoiceLedgerBusy('voice ledger lock unavailable') from None
                time.sleep(0.02)
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def card_content(request, plan, *, scope='internal_readonly_draft', proposal=None):
    title = ('Voice request: ' + request)[:180]
    if scope == 'kanban_comment_v1':
        if not valid_typed_comment(proposal):
            raise ValueError('invalid_typed_comment')
        # JSON quoting disambiguates newlines and delimiters in the exact body.
        body = ('Owner-approved single Kanban comment.\nOwner request: ' + request
                + '\nApproved action: ' + json.dumps(proposal, ensure_ascii=False, sort_keys=True)
                + '\nNo other action is authorized by this card.')
        return title, body
    if scope == 'proposed_operation_v1':
        if not valid_operation(proposal):
            raise ValueError('invalid_operation_proposal')
        body = ('Owner explicitly approved this specific operational plan.\n'
                'Owner request: ' + request + '\n' +
                '\n'.join(name + ':\n' + '\n'.join('- ' + value for value in proposal[name])
                          for name in ('actions', 'targets', 'exclusions', 'evidence')) +
                '\nExecute only the approved plan and targets. Respect exclusions and existing '
                'profile, account and safety controls. If the work requires unapproved actions '
                'or access, block and explain rather than expanding scope. Report actual outcome '
                'and evidence; do not claim a side effect was reversed without verification.')
        return title, body
    if scope != 'internal_readonly_draft':
        raise ValueError('unknown_voice_scope')
    body = 'Owner-approved internal read-only analysis/draft.\n' + request + '\nApproved plan:\n' + '\n'.join(plan) + (
        '\nNo publications, messages, paid actions, credentials, settings, memory or other-profile changes. '
        'Declare the draft as a native attachment when completing; the owner reviews it afterward. '
        'Stop on missing access; no repeated retries.')
    return title, body


# Keep the capture adapter's fixed internal plan; arbitrary plan text cannot
# expand standing authority even when its hashes and rendered card are updated.
def _standing_plan(request):
    return ['לבדוק מקורות קיימים ורלוונטיים לבקשה: ' + request,
            'להכין ממצאים וטיוטה פנימית עם מקורות ומגבלות',
            'להציג תוצר לבדיקה או לדווח על חסם מדויק']


def standing_card_content(request, plan):
    """Render policy-authorized preparation without inventing spoken approval."""
    title = ('Voice request: ' + request)[:180]
    body = ('Standing owner policy: internal read-only preparation only.\n'
            'Owner request: ' + request + '\nPreparation plan:\n' + '\n'.join(plan)
            + '\nNo publications, messages, paid actions, credentials, settings, memory or '
            'other-profile changes. Requested external actions are proposals only, not '
            'authorized execution. Declare the dated draft with sources and limitations '
            'as a native attachment when completing; completion is not managerial acceptance. '
            'Stop on missing access; no repeated retries.')
    return title, body


def valid_owner_request_v2(key, item, *, profile, generation):
    """Independent worker-side verification; normalized intent never grants scope."""
    import re
    try:
        b = item['owner_request_binding']
        fields = {'schema', 'call_id', 'snapshot_revision', 'stable', 'spans', 'source_digest',
                  'scope_status', 'session_id', 'owner_id', 'profile', 'policy_generation',
                  'normalized_intent', 'exclusions', 'request_id'}
        if (item.get('request_version') != 'owner_request_v2' or set(b) != fields
                or b['schema'] != 'owner_request_v2' or b['stable'] is not True
                or b['scope_status'] != 'needs_interpretation' or b['profile'] != profile
                or type(b['policy_generation']) is not int or b['policy_generation'] != generation
                or type(b['snapshot_revision']) is not int or b['snapshot_revision'] < 1
                or b['normalized_intent'] != '' or b['exclusions'] != []):
            return False
        for name in ('session_id', 'owner_id', 'profile', 'call_id'):
            if not isinstance(b[name], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:@-]{0,159}', b[name]):
                return False
        spans = b['spans']
        if not isinstance(spans, list) or not 1 <= len(spans) <= 32:
            return False
        previous = 0
        for s in spans:
            if set(s) != {'span_id', 'revision', 'text', 'text_sha256'}:
                return False
            if not re.fullmatch(r'turn_[0-9]{6,12}', s['span_id']):
                return False
            position = int(s['span_id'][5:])
            if (position <= previous or type(s['revision']) is not int
                    or not 1 <= s['revision'] <= b['snapshot_revision']
                    or not isinstance(s['text'], str) or not s['text'].strip()
                    or any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} and c not in '\n\t' for c in s['text'])
                    or hashlib.sha256(s['text'].encode()).hexdigest() != s['text_sha256']):
                return False
            previous = position
        request = '\n'.join(s['text'] for s in spans)
        if sum(len(s['text']) for s in spans) > 16000 or item['request'] != request:
            return False
        def compact(value):
            return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                separators=(',', ':'), allow_nan=False).encode()).hexdigest()
        source = {k:b[k] for k in ('schema', 'call_id', 'snapshot_revision', 'stable', 'spans')}
        return (b['source_digest'] == compact(source)
                and b['request_id'] == 'owner_request_v2_' + compact({k:v for k,v in b.items() if k != 'request_id'})
                and key == _digest({'source':'owner_request_v2', 'binding':b['request_id']}))
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def campaign_packet_plan(request, ref):
    """The only packet extension to the fixed preparation plan (version 1)."""
    import re
    if (not isinstance(ref, dict)
            or set(ref) != {'campaign_id', 'revision', 'manifest_sha256', 'entry_ids'}
            or not isinstance(ref['campaign_id'], str)
            or not re.fullmatch('[a-f0-9]{64}', ref['campaign_id'])
            or type(ref['revision']) is not int or not 1 <= ref['revision'] <= 1000000
            or not isinstance(ref['manifest_sha256'], str)
            or not re.fullmatch('[a-f0-9]{64}', ref['manifest_sha256'])
            or not isinstance(ref['entry_ids'], list) or not 1 <= len(ref['entry_ids']) <= 128
            or any(not isinstance(e, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,95}', e)
                   or e == 'manifest' for e in ref['entry_ids'])
            or len(set(ref['entry_ids'])) != len(ref['entry_ids'])):
        raise ValueError('campaign_packet_binding_invalid')
    return _standing_plan(request) + ['\nContext packet: ' + json.dumps(ref, sort_keys=True, ensure_ascii=False)]


def _campaign_packet_entries(profile_home, ref):
    """Independent bounded immutable reader; no plugin imports or locator access."""
    import stat
    root = Path(profile_home)
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError('invalid_profile_root')
    fds = []
    try:
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fds.append(fd)
        for part in root.parts[1:] + ('daily-desk', 'context-packets', ref['campaign_id'], str(ref['revision'])):
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            fds.append(fd)
        def read(name, limit):
            child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                before = os.fstat(child)
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
                    raise ValueError('invalid_packet_file')
                with os.fdopen(os.dup(child), 'rb') as stream:
                    raw = stream.read(limit + 1)
                after = os.fstat(child)
                if (len(raw) > limit or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                    raise ValueError('packet_changed')
                return raw
            finally:
                os.close(child)
        raw = read('manifest.json', 256 * 1024)
        if hashlib.sha256(raw).hexdigest() != ref['manifest_sha256']:
            raise ValueError('packet_digest_changed')
        manifest = json.loads(raw)
        if (manifest['schema'] != 'context_packet_v1' or manifest['campaign_id'] != ref['campaign_id']
                or type(manifest['revision']) is not int or manifest['revision'] != ref['revision']
                or set(manifest['entries']) != set(ref['entry_ids'])):
            raise ValueError('packet_scope_changed')
        entries = {}
        total = len(raw)
        for eid in ref['entry_ids']:
            raw = read(eid + '.json', 128 * 1024)
            total += len(raw)
            descriptor = manifest['entries'][eid]
            entry = json.loads(raw)
            if (total > 4 * 1024 * 1024 or descriptor != {'bytes':len(raw), 'sha256':hashlib.sha256(raw).hexdigest()}
                    or entry['entry_id'] != eid or entry['instruction_authority'] != 'none'
                    or hashlib.sha256(entry['content'].encode()).hexdigest() != entry['content_sha256']):
                raise ValueError('packet_entry_changed')
            entries[eid] = entry
        return manifest, entries
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _campaign_prior_native_valid(previous, admission, artifact):
    """Recheck immutable native bytes on every worker authorization/read.

    A separate read-only SQLite snapshot avoids re-entering controller ledger
    locks or invoking migration/claim code while a native transaction is open.
    """
    import sqlite3
    import stat
    from contextlib import closing
    from hermes_cli import kanban_db as kb
    fds = []
    try:
        with closing(sqlite3.connect(Path(kb.kanban_db_path(board='default')).absolute().as_uri() + '?mode=ro',
                             uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            prior = kb.get_task(conn, previous['pending_card_id'])
            attachment = kb.get_attachment(conn, artifact['attachment_id'])
            run = conn.execute('SELECT * FROM task_runs WHERE id = ?',
                               (admission['previous_run_id'],)).fetchone()
            if (not prior or not kb.is_daily_voice_task(prior) or prior.status != 'done'
                    or prior.idempotency_key != 'daily-desk:approved-voice:' + admission['previous_request_id']
                    or not attachment or attachment.task_id != prior.id or not run
                    or run['task_id'] != prior.id or run['status'] not in ('done', 'completed')):
                return False
            events = kb.list_events(conn, prior.id)
            attached = [e for e in events if e.kind == 'attached'
                        and (e.payload or {}).get('filename') == attachment.filename
                        and (e.payload or {}).get('size') == attachment.size
                        and e.created_at == attachment.created_at]
            completed = [e for e in events if e.kind == 'completed'
                         and e.run_id == admission['previous_run_id']]
            native_runs = [r for r in kb.list_runs(conn, prior.id)
                           if r.id == admission['previous_run_id']]
            if (len(attached) != 1 or len(completed) != 1 or len(native_runs) != 1
                    or native_runs[0].outcome != 'completed' or native_runs[0].ended_at is None
                    or not native_runs[0].started_at <= attachment.created_at <= native_runs[0].ended_at
                    or attached[0].id >= completed[0].id
                    or attached[0].run_id not in (None, admission['previous_run_id'])):
                return False
            path = Path(attachment.stored_path)
            expected = kb.task_attachments_dir(prior.id, board='default')
            if (not path.is_absolute() or '..' in path.parts or path.parent != expected
                    or path.suffix.lower() != '.md' or type(attachment.size) is not int
                    or not 0 < attachment.size <= 128 * 1024):
                return False
            fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fds.append(fd)
            for part in path.parts[1:-1]:
                fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                fds.append(fd)
            child = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            fds.append(child)
            before = os.fstat(child)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != attachment.size:
                return False
            with os.fdopen(os.dup(child), 'rb') as stream:
                raw = stream.read(128 * 1024 + 1)
            after = os.fstat(child)
            return (len(raw) == attachment.size
                and (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    == (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                and hashlib.sha256(raw).hexdigest() == artifact['content_sha256'])
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _campaign_plan_valid(profile_home, task, state, item, settings, *, depth):
    """Validate packet and correction lineage back to original standing authority."""
    from types import SimpleNamespace
    ref = item['context_packet']
    key = item['source_request_id']
    binding = item['campaign_packet_binding']
    if (settings.get('manager_campaign_enabled') is not True
            or not isinstance(binding, dict) or type(binding.get('schema_version')) is not int
            or binding != dict(schema_version=CAMPAIGN_PACKET_CONTRACT_VERSION,
                root_request_id=ref['campaign_id'], policy_generation=item['policy_generation'])
            or item.get('manager_campaign_required') is not True
            or item['plan'] != campaign_packet_plan(item['request'], ref)
            or item.get('internal_content_sha256') != _digest(dict(title=task.title, body=task.body))):
        return False
    root = state['items'][ref['campaign_id']]
    c = root['manager_campaign']
    if (type(c.get('schema_version')) is not int or c['schema_version'] != 1
            or c['owner_goal'] != root['request']
            or c['source_schema_version'] != root.get('request_version', 'owner_request_v1')
            or c['source_request_id'] != ref['campaign_id']
            or c['source_request_sha256'] != root['request_sha256']
            or c['policy_generation'] != item['policy_generation']
            or c['state'] in ('cancelled', 'blocked')):
        return False
    manifest, entries = _campaign_packet_entries(profile_home, ref)
    if manifest['goal'] != root['request']:
        return False
    if key == ref['campaign_id']:
        snapshot = item.get('transcript_snapshot', {})
        original = (item.get('request_version') == 'owner_request_v2'
                    or (isinstance(snapshot, dict)
                        and snapshot.get('last_length') == len(item['request'])
                        and snapshot.get('last_hash') == _digest(dict(role='owner', text=item['request']))))
        return bool(original and not item.get('campaign_admission') and ref['revision'] == 1)
    if depth >= 2:
        return False
    admission = item['campaign_admission']
    number = admission['number']
    if (set(admission) != {'schema_version', 'root_request_id', 'number', 'previous_request_id', 'previous_run_id'}
            or type(admission['schema_version']) is not int
            or admission['schema_version'] != CAMPAIGN_CORRECTION_CONTRACT_VERSION
            or type(admission['previous_run_id']) is not int or admission['previous_run_id'] <= 0
            or admission['root_request_id'] != ref['campaign_id']
            or type(number) is not int or number not in (2, 3) or ref['revision'] != number
            or c.get('admission_request_ids', {}).get(str(number)) != key
            or key != _digest({'revision_of':admission['previous_request_id'], 'automatic_quality_correction':1})
            or item['revision_of_request_id'] != admission['previous_request_id']):
        return False
    previous = state['items'][admission['previous_request_id']]
    attempt = c['attempts'][number - 2]
    correction = c['feedback_revisions'][number - 2]
    artifact = correction['previous_artifact']
    evidence = [{'check':correction['feedback'], 'content_sha256':artifact['content_sha256']}]
    expected_request = previous['request'] + '\nINTERNAL REVIEWER CORRECTION (not owner feedback):\n' + '\n'.join('- ' + e['check'] for e in evidence)
    if (attempt['number'] != number - 1 or attempt['run_id'] != admission['previous_run_id']
            or attempt['task_id'] != previous['pending_card_id'] or attempt['settlement'] != 'settled'
            or attempt['artifact'] != artifact or artifact['run_id'] != admission['previous_run_id']
            or item['prior_task_id'] != attempt['task_id']
            or item['prior_attachment_id'] != artifact['attachment_id']
            or item['prior_content_sha256'] != artifact['content_sha256']
            or item['quality_correction_evidence'] != evidence or item['request'] != expected_request
            or type(item['automatic_quality_corrections']) is not int
            or item['automatic_quality_corrections'] != number - 1
            or item['plan_revision'] != previous['plan_revision'] + 1
            or item['policy_generation'] != previous['policy_generation']
            or item['call_identity'] != previous['call_identity']
            or item['transcript_snapshot'] != previous['transcript_snapshot']):
        return False
    prior = entries[manifest['previous_artifact_entry_id']]
    if (prior['source_kind'] != 'prior_artifact' or prior['status'] != 'retrieved'
            or prior['content_sha256'] != artifact['content_sha256']
            or not manifest['owner_correction_ids']
            or not any(entries[e]['content'] == correction['feedback']
                       and entries[e]['source_kind'] == 'manager_feedback'
                       and entries[e]['status'] == 'retrieved' for e in manifest['owner_correction_ids'])):
        return False
    if not _campaign_prior_native_valid(previous, admission, artifact):
        return False
    previous_title, previous_body = standing_card_content(previous['request'], previous['plan'])
    previous_task = SimpleNamespace(id=previous['pending_card_id'], title=previous_title, body=previous_body,
        idempotency_key='daily-desk:approved-voice:' + admission['previous_request_id'], status='done')
    return bool(standing_authorized_contract(profile_home, previous_task, state, previous, _depth=depth + 1))


def standing_authorized_contract(profile_home, task, state, item, *, _depth=0):
    """Validate a new standing-policy row independently of legacy human consent.

    Re-read only this profile's policy on every check (including guarded tool
    calls). This is a local integrity contract, not an OS security boundary.
    """
    try:
        config = yaml.safe_load((Path(profile_home) / 'config.yaml').read_text(encoding='utf-8'))
        settings = config['plugins']['entries']['daily-voice-guard']['settings']
        generation = settings.get('internal_preparation_policy_generation')
        key = (task.idempotency_key or '').removeprefix('daily-desk:approved-voice:')
        request, plan = item.get('request'), item.get('plan')
        if 'request_version' in item or 'owner_request_binding' in item:
            if (settings.get('owner_span_capture_enabled') is not True
                    or not valid_owner_request_v2(key, item, profile=Path(profile_home).name, generation=generation)):
                return None
        snapshot = item.get('transcript_snapshot')
        # Installed capture stores DecisionService._snapshot as an object.
        valid_snapshot = isinstance(snapshot, str) and bool(snapshot.strip())
        if isinstance(snapshot, dict):
            valid_snapshot = (set(snapshot) == {'count', 'prefix', 'last_length', 'last_hash'}
                and type(snapshot.get('count')) is int and snapshot['count'] > 0
                and type(snapshot.get('last_length')) is int and snapshot['last_length'] > 0
                and all(isinstance(snapshot.get(name), str) and len(snapshot[name]) == 64
                        and all(ch in '0123456789abcdef' for ch in snapshot[name])
                        for name in ('prefix', 'last_hash')))
        if (settings.get('internal_preparation_enabled') is not True
                or type(generation) is not int or generation <= 0
                or type(item.get('policy_generation')) is not int
                or item['policy_generation'] != generation
                or item.get('origin') != 'standing_owner_internal_v1'
                or item.get('scope') != 'internal_readonly_draft'
                or item.get('authorization_source') != 'standing_owner_policy'
                or item.get('status') not in ('authorized_internal', 'queued')
                or not (task.idempotency_key or '').startswith('daily-desk:approved-voice:')
                or len(key) != 64 or any(ch not in '0123456789abcdef' for ch in key)
                or item.get('source_request_id') != key
                or not isinstance(state, dict) or state.get('items', {}).get(key) != item
                or not isinstance(request, str) or not request.strip()
                or item.get('request_sha256') != _digest(request)
                or not isinstance(plan, list)
                or (not _campaign_plan_valid(profile_home, task, state, item, settings, depth=_depth)
                    if any(k in item for k in ('context_packet', 'campaign_packet_binding', 'campaign_admission'))
                    else plan != _standing_plan(request))
                or type(item.get('plan_revision')) is not int or item['plan_revision'] < 1
                or item.get('task_ids') != [task.id]
                or not valid_snapshot
                or not isinstance(item.get('call_identity'), str)
                or len(item['call_identity']) != 64
                or any(ch not in '0123456789abcdef' for ch in item['call_identity'])
                # These records are policy authorization, not fabricated consent.
                or 'approved_at' in item or 'approval_source' in item):
            return None
        refusal_flags = (
            'approval_revoked', 'authorization_revoked', 'revoked',
            'post_approval_review', 'voice_hold_at_approval', 'voice_hold',
            'pending_card_reconciliation', 'capture_reconciliation_required',
            'proposal_needs_reconciliation', 'reconciliation_required',
            'conflicting_transcripts', 'pending_card_stage_error', 'pending_card_stage_stopped',
        )
        if (item.get('internal_dispatch_state') == 'reconciliation_required'
                or any(item.get(name) is not None and item.get(name) is not False
                       for name in refusal_flags)):
            return None
        if (item.get('manager_campaign_required') and not item.get('context_packet')
                and (getattr(task, 'status', None) != 'blocked' or getattr(task, 'assignee', None))):
            return None
        recovery = state.get('call_recovery', {}).get(item['call_identity'], {})
        if recovery.get('transcript_reconciliation_required'):
            return None
        created = datetime.fromisoformat(item['created_at'])
        authorized = datetime.fromisoformat(item['authorization_at'])
        expires = datetime.fromisoformat(item['expires_at'])
        if any(v.tzinfo is None or v.utcoffset() is None for v in (created, authorized, expires)):
            return None
        now = datetime.now(timezone.utc)
        if (not created <= authorized <= now or expires - created != timedelta(hours=24)
                or authorized > expires
                or (expires <= now and getattr(task, 'status', None) != 'running')):
            return None
        scope = {'request': request, 'scope': 'internal_readonly_draft', 'plan': plan}
        if (item.get('scope_hash') != _digest(scope)
                or standing_card_content(request, plan) != (task.title, task.body)):
            return None
        return {'scope': 'internal_readonly_draft', 'required_evidence': ()}
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, yaml.YAMLError):
        return None


def valid_operation(proposal):
    return (isinstance(proposal, dict) and set(proposal) == {'actions','targets','exclusions','evidence'}
            and all(isinstance(proposal[key], list) and 1 <= len(proposal[key]) <= 5
                    and all(isinstance(v, str) and 2 <= len(v) <= 240 for v in proposal[key])
                    for key in proposal))


def valid_typed_comment(proposal):
    """An exact action, not a free-text grant or an authorization decision."""
    if (not isinstance(proposal, dict)
            or set(proposal) != {'kind', 'board', 'target_task_id', 'target_title', 'body'}
            or proposal.get('kind') != 'kanban_comment' or proposal.get('board') != 'default'):
        return False
    body = proposal.get('body')
    title = proposal.get('target_title')
    # Direction/format controls and hidden control bytes can make a human
    # approval display differ from the underlying mutation. Newlines are
    # allowed and JSON-quoted by card_content.
    if (not isinstance(title, str) or not title or len(title) > 180
            or any(unicodedata.category(ch) in {'Cc', 'Cf'} for ch in title)
            or not isinstance(body, str) or any(
            unicodedata.category(ch) in {'Cc', 'Cf'} and ch != '\n' for ch in body)):
        return False
    try:
        from agent.redact import redact_sensitive_text
        if redact_sensitive_text(body, force=True) != body or redact_sensitive_text(title, force=True) != title:
            return False
    except Exception:
        # Do not display or persist a candidate when the shared redactor is
        # unavailable; this is a pattern check, not proof of no private data.
        return False
    from hermes_cli.daily_voice_operation_receipts import validate_comment_request
    try:
        validate_comment_request(operation_id='0' * 64, target_id=proposal['target_task_id'], body=proposal['body'])
        return True
    except (ValueError, TypeError):
        return False


def provisional_gate_authorizes(state, item):
    """One shared opt-in generation; missing/malformed/old generations fail closed."""
    gate = state.get('provisional_draft_gate') if isinstance(state, dict) else None
    return (isinstance(gate, dict) and gate.get('enabled') is True
            and type(gate.get('generation')) is int and gate['generation'] > 0
            and isinstance(item, dict) and type(item.get('provisional_gate_generation')) is int
            and item['provisional_gate_generation'] == gate['generation'])


def authorized_contract(profile_home, task):
    """Return the verified ledger contract or None; card text is not a sandbox."""
    prefix = 'daily-desk:approved-voice:'
    key = (task.idempotency_key or '').removeprefix(prefix)
    if not (task.idempotency_key or '').startswith(prefix) or len(key) != 64:
        return None
    try:
        if any(ch not in '0123456789abcdef' for ch in key):
            return None
        raw = (Path(profile_home) / 'daily-desk' / 'voice-requests.json').read_text(encoding='utf-8')
        state = json.loads(raw)
        item = state['items'][key]
        if item.get('origin') == 'standing_owner_internal_v1':
            return standing_authorized_contract(profile_home, task, state, item)
        # Corrupted standing origins must not fall through into human-consent
        # validation, even if someone adds legacy approval fields to the row.
        if any(name in item for name in ('request_version', 'owner_request_binding', 'authorization_source', 'authorization_at',
                                         'policy_generation', 'source_request_id', 'plan_revision')):
            return None
        request, plan = item['request'], item.get('plan')
        # A damaged or deliberately altered origin must not turn a new
        # provisional approval into an ungated legacy draft. Legacy rows do
        # not contain these dedicated markers.
        provisional_markers = ('provisional_gate_generation', 'provisional_readback_binding')
        if (any(name in item for name in provisional_markers)
                and item.get('origin') != 'owner_telegram_capture_review'):
            return None
        if (not isinstance(request, str)
                or item.get('scope') not in ('internal_readonly_draft','proposed_operation_v1','kanban_comment_v1')
                or item.get('status') not in ('approved', 'queued')
                or not isinstance(item.get('approved_at'), str)
                # A later owner turn can qualify or revoke the instruction.
                # Do not admit or continue new calls while that change is
                # explicitly awaiting reconciliation.
                or (item.get('post_approval_review') is not None
                    and item.get('post_approval_review') is not False)
                or (item.get('approval_revoked') is not None
                    and item.get('approval_revoked') is not False)
                # The hold is durable and may not be bypassed by reaching a
                # native worker through a path other than the inbox.
                or (item.get('voice_hold_at_approval') is not None
                    and item.get('voice_hold_at_approval') is not False)
                or item.get('task_ids') != [task.id]):
            return None
        created = datetime.fromisoformat(item['created_at'])
        approved = datetime.fromisoformat(item['approved_at'])
        expires = datetime.fromisoformat(item['expires_at'])
        if any(v.tzinfo is None or v.utcoffset() is None for v in (created, approved, expires)):
            return None
        if not created <= approved <= expires:
            return None
        if item.get('origin') == 'owner_telegram_restatement':
            generation = item.get('call_completion_generation')
            if (type(generation) is not int or generation <= 0
                    or item.get('owner_restatement_after_completion_generation') != generation
                    or not item.get('owner_restatement_transcript_snapshot')):
                return None
        if item.get('origin') == 'owner_telegram_capture_review':
            generation = item.get('call_completion_generation')
            revision = item.get('proposal_revision')
            snapshot = item.get('owner_restatement_transcript_snapshot')
            binding = {'scope_hash':item.get('scope_hash'), 'revision':revision,
                       'generation':generation, 'transcript_snapshot':snapshot}
            if (not provisional_gate_authorizes(state, item) or item.get('scope') != 'internal_readonly_draft'
                    or item.get('approval_source') != 'telegram_text'
                    or type(generation) is not int or generation <= 0
                    or type(revision) is not int or revision < 1 or not snapshot
                    or item.get('owner_restatement_after_completion_generation') != generation
                    or item.get('provisional_readback_binding') != _digest(binding)):
                return None
        scope_name = item['scope']
        if scope_name == 'internal_readonly_draft':
            if not isinstance(plan, list) or not all(isinstance(step, str) for step in plan):
                return None
            scope = {'request': request, 'scope': scope_name, 'plan': plan}
            expected_card = card_content(request, plan)
        elif scope_name == 'kanban_comment_v1':
            if not TYPED_COMMENT_WORKER_ENABLED:
                return None
            proposal, revision = item.get('proposal'), item.get('proposal_revision')
            if (not valid_typed_comment(proposal) or type(revision) is not int or revision < 1
                    or item.get('approval_source') not in ('voice','telegram_text','telegram_button')):
                return None
            scope = {'request': request, 'scope': scope_name, 'proposal': proposal, 'revision': revision}
            expected_card = card_content(request, plan, scope=scope_name, proposal=proposal)
        else:
            if not OPERATION_WORKER_ENABLED:
                return None
            proposal, revision = item.get('proposal'), item.get('proposal_revision')
            if (not valid_operation(proposal) or type(revision) is not int or revision < 1
                    or item.get('approval_source') not in ('voice','telegram_text','telegram_button')):
                return None
            scope = {'request': request, 'scope': scope_name, 'proposal': proposal, 'revision': revision}
            expected_card = card_content(request, plan, scope=scope_name, proposal=proposal)
        if item.get('scope_hash') != _digest(scope) or expected_card != (task.title, task.body):
            return None
        return {'scope':scope_name,
                'required_evidence':tuple(proposal['evidence']) if scope_name == 'proposed_operation_v1' else ()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def authorized_scope(profile_home, task):
    record = authorized_contract(profile_home, task)
    return record['scope'] if record else None


def ledger_authorizes(profile_home, task):
    return authorized_scope(profile_home, task) is not None
