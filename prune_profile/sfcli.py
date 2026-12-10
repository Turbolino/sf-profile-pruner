# -*- coding: utf-8 -*-
"""Salesforce CLI integration: run `sf` commands, poll deploy jobs, and
discover a compatible `sf`/Node installation."""

import functools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time

from .constants import TERMINAL_STATUSES, decode_bytes
from .parallel import run_parallel
from .xmlio import humanize_status


# Rate-limit `sf deploy start` submissions. The Salesforce CLI serializes deploy
# operations with a per-org lock file; many workers submitting at once trip
# "Lock file is already being held". A minimum interval between submissions
# (plus a sane minimum chunk size) keeps the lock from being hammered.
_deploy_start_lock = threading.Lock()
_last_deploy_start = 0.0
_deploy_start_interval = 1.0  # seconds

# Serializes the actual `sf deploy start` call across workers. The per-org lock
# file means only ONE deploy start can be in flight per org at a time; without
# this mutex, N workers all submit at once, N-1 of them trip the lock and burn
# retry cycles. Serializing our own submissions makes the contention disappear
# (the CLI lock is only ever contended by an external `sf` process, not by our
# own threads).
_deploy_mutex = threading.Lock()


def _acquire_deploy_slot(control):
    """Wait for the exclusive deploy-start slot, honoring a stop request.
    Returns True when acquired, False when a stop was requested."""
    while True:
        if control is not None and control.stop.is_set():
            return False
        if _deploy_mutex.acquire(timeout=0.2):
            return True


def set_deploy_start_interval(seconds):
    """Set the minimum interval (seconds) between deploy start submissions.
    Zero disables the throttle."""
    global _deploy_start_interval
    _deploy_start_interval = max(0.0, float(seconds))


def _throttle_deploy_start():
    """Block until the minimum interval since the previous deploy start has
    elapsed, then record this submission as the new last start."""
    global _last_deploy_start
    if _deploy_start_interval <= 0:
        return
    with _deploy_start_lock:
        now = time.monotonic()
        wait = _last_deploy_start + _deploy_start_interval - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _last_deploy_start = now


def _sf_invocation(cmd, node):
    """Return the argv to actually run.

    The Salesforce CLI ships `sf.cmd`, a cmd.exe batch shim. If that batch
    shares our console, a Ctrl-C also hits its cmd.exe and raises ITS
    "Terminate batch job (Y/N)?" prompt, which blocks the worker polling it and
    deadlocks our own shutdown. So on Windows we invoke node + run.js directly
    (exactly what sf.ps1 does), bypassing the batch entirely. Falls back to the
    original argv when run.js is not found next to the shim."""
    sf = cmd[0]
    if os.name == 'nt' and node and sf.lower().endswith(('.cmd', '.bat')):
        base = os.path.dirname(os.path.abspath(sf))
        run_js = os.path.join(base, 'node_modules', '@salesforce', 'cli', 'bin', 'run.js')
        if os.path.isfile(run_js):
            return [node, '--no-deprecation', run_js] + list(cmd[1:])
    return cmd


def _terminate_proc(proc):
    """Kill a spawned sf child (and its tree on Windows). Best-effort."""
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_sf(cmd, sf, what, cwd=None, control=None):
    """Run an sf command and parse its JSON. Returns (data_or_None, error).

    Transient network failures ("fetch failed", connection reset, DNS, TLS,
    timeout, …) are retried automatically up to ``NETWORK_RETRIES`` attempts
    with a short backoff, because a single blip should not abort a whole run.
    Non-network errors are returned immediately.

    When `control` is provided, the child is polled in a loop so a stop request
    terminates it promptly (otherwise a slow `sf deploy report` would block the
    worker and, in turn, the Ctrl-C shutdown)."""
    env = os.environ.copy()
    good_node = find_node()
    if good_node:
        # Prepend the compatible Node so any `node` lookup on PATH resolves to a
        # version sf supports (sf needs Node >= 18.11).
        env['PATH'] = os.path.dirname(os.path.abspath(good_node)) + os.pathsep + env.get('PATH', '')
    run_cmd = _sf_invocation(cmd, good_node)

    attempt = 0
    while True:
        attempt += 1
        res, err = _run_sf_once(run_cmd, sf, what, env, cwd, control)
        net = _is_network_error(res, err)
        lock = _is_lock_error(res, err)
        if not net and not lock:
            return res, err
        max_retries = LOCK_RETRIES if lock else NETWORK_RETRIES
        if attempt >= max_retries:
            detail = err or (json.dumps(res)[:300] if res else 'unknown transient failure')
            if lock:
                return None, ('LOCK ERROR running %s after %d attempts: %s. '
                              'Another sf command is holding the per-org deploy '
                              'lock; the tool retried with backoff but the lock did '
                              'not clear. Retry the run (or lower -tn / raise -bs).'
                              % (what, attempt, detail))
            return None, ('NETWORK ERROR running %s after %d attempts: %s. '
                          'This is a connection problem (org/network), not a '
                          'profile or org-content error; check your connection, '
                          'VPN/proxy and that the org is reachable, then retry.'
                          % (what, attempt, detail))
        if control is not None and control.stop.is_set():
            return None, 'stopped by user'
        # Jittered backoff: without jitter, N parallel workers that all hit the
        # same blip would retry in lockstep and keep hammering the org together.
        # The lock is held for seconds (not milliseconds), so it gets a slower
        # backoff and more attempts than a plain network blip.
        if lock:
            delay = 3.0 * attempt * (0.5 + random.random())
        else:
            delay = 2.0 * attempt * (0.5 + random.random())
        kind = 'LOCK' if lock else 'NETWORK'
        hint = err or (json.dumps(res)[:120] if isinstance(res, (dict, list)) else str(res)[:120])
        print('%s ERROR running %s (attempt %d/%d): %s - retrying in %.0fs...'
              % (kind, what, attempt, max_retries, hint, delay),
              file=sys.stderr, flush=True)
        time.sleep(delay)


NETWORK_RETRIES = 5
LOCK_RETRIES = 12
_NETWORK_HINTS = (
    'fetch failed', 'connection reset', 'econnreset', 'econnrefused',
    'etimedout', 'timed out', 'enotfound', 'getaddrinfo', 'socket hang up',
    'network error', 'network', 'proxy', 'dns', 'unreachable', 'certificate',
    'tls', 'ssl',
    # Org API rate limits are transient: retrying after a short backoff is the
    # right move. These are deliberately SPECIFIC so the Tooling API's
    # EXCEEDED_ID_LIMIT (a fixed single-batch ceiling, already handled by the
    # caller's batch-splitting) is NOT caught here — its error code does not
    # contain any of these substrings.
    'rate limit', 'ratelimit', 'request_limit_exceeded',
    'totalrequests limit', 'too many requests',
)
_LOCK_HINTS = (
    'lock file is already being held',
    'already being held',
    'another sf command is in progress',
)


def _error_text(res, err):
    """Flatten an sf result/error pair into one searchable string."""
    text = ''
    if err:
        text += str(err)
    if isinstance(res, dict):
        for key in ('message', 'stack', 'name'):
            v = res.get(key)
            if isinstance(v, str):
                text += ' ' + v
    return text.lower()


def _is_network_error(res, err):
    """True when an sf result/error is a transient network failure (as opposed
    to a real org/metadata error)."""
    low = _error_text(res, err)
    return any(h in low for h in _NETWORK_HINTS)


def _is_lock_error(res, err):
    """True when an sf result/error is the Salesforce CLI's per-org deploy lock
    ("Lock file is already being held"), i.e. another sf deploy command is in
    progress. This is transient — retry the same command after a short wait —
    and must not fail the section as if it were a real org error."""
    low = _error_text(res, err)
    return any(h in low for h in _LOCK_HINTS)


def _sf_failed(res):
    """True when `res` is an sf JSON error envelope (a non-zero ``status``)."""
    if isinstance(res, dict):
        status = res.get('status')
        if status is not None and status != 0:
            return True
    return False


def sf_error(res, err):
    """Turn an sf error envelope (or a transport error) into one short,
    human-readable message.

    The Salesforce CLI prints its failures as JSON on stdout (``name``,
    ``message``, ``actions``, ``status``); those fields carry the real problem
    (e.g. ``NamedOrgNotFoundError`` + ``No authorization information found for
    <org>`` + the ``Did you mean ...?`` hint) and are flattened here so callers
    never surface a raw JSON blob or a generic ``no username``.
    """
    if err:
        return str(err)
    if isinstance(res, dict):
        name = str(res.get('name') or res.get('code') or '').strip()
        # The envelope often spells the code as 'sf:INVALID_TYPE': strip the
        # tool prefix so the label does not read 'sf sf:INVALID_TYPE'.
        for prefix in ('sfdx:', 'sf:'):
            if name.lower().startswith(prefix):
                name = name[len(prefix):]
                break
        message = str(res.get('message') or '').strip()
        lines = [ln.strip() for ln in message.splitlines() if ln.strip()]
        noise = ('parsing --target-org', 'see more help with --help')
        kept = [ln for ln in lines if ln.lower() not in noise]
        # Strip the repeated error-name prefix from message lines (e.g. the
        # leading 'INVALID_TYPE: Unknown type:X' when name is 'INVALID_TYPE').
        if name:
            prefix = name.lower() + ':'
            stripped = []
            for ln in kept:
                if ln.lower().startswith(prefix):
                    rest = ln[len(prefix):].strip()
                    if rest:
                        stripped.append(rest)
                else:
                    stripped.append(ln)
            kept = stripped
        hints = []
        actions = res.get('actions')
        if isinstance(actions, list):
            for a in actions:
                a = str(a).strip()
                if a and a.lower().startswith('it looks like'):
                    hints.append(a)
        parts = (kept[:2] + hints)[:3]
        if name or parts:
            label = ('sf %s' % name) if name else 'sf'
            return '%s: %s' % (label, ' '.join(parts)) if parts else label
    if isinstance(res, dict):
        return json.dumps(res)[:400]
    return str(res)[:400]


def _run_sf_once(run_cmd, sf, what, env, cwd, control):
    """Single sf invocation: spawn, wait (interruptibly), parse JSON."""
    try:
        proc = subprocess.Popen(run_cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, cwd=cwd)
    except FileNotFoundError:
        return None, ('sf executable not found: %s. Install the Salesforce CLI '
                      '(run `sf plugins install` / `python first_config.py`), or pass --sf <path>.' % sf)
    except OSError as e:
        return None, 'failed to run %s: %s' % (what, e)

    if control is None:
        # Poll with a short timeout even without a control object: `sf org
        # display` (and any other blocking call) must be interruptible, and a
        # Ctrl-C has to kill the child tree rather than leak it. We re-raise
        # the interrupt so the top-level handler can stop cleanly.
        out, err = '', ''
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                continue
            except KeyboardInterrupt:
                _terminate_proc(proc)
                raise
            except OSError:
                break
    else:
        out, err = '', ''
        while True:
            if control.stop.is_set():
                _terminate_proc(proc)
                return None, 'stopped by user'
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                continue
            except KeyboardInterrupt:
                _terminate_proc(proc)
                raise
            except OSError:
                break
    out = decode_bytes(out or b'').strip()
    err = decode_bytes(err or b'').strip()
    if not out:
        return None, '%s returned no output (stderr: %s)' % (what, err[:400])
    try:
        return json.loads(out), None
    except Exception as e:
        return None, 'unparseable JSON from %s (%s). stderr: %s | stdout head: %s' % (
            what, e, err[:300], out[:300])


def list_metadata(sf, org, metadata_type, cwd=None, control=None):
    """List the `fullName` of every component of `metadata_type` in the org.
    Returns (list_of_names_or_None, error)."""
    cmd = [sf, 'org', 'list', 'metadata', '--metadata-type', metadata_type,
           '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'list metadata %s' % metadata_type,
                       cwd=cwd, control=control)
    if err:
        return None, err
    result = res.get('result')
    if not isinstance(result, list):
        return None, ('could not list metadata of type %s: %s'
                      % (metadata_type, sf_error(res, err)))
    names = []
    for item in result:
        if isinstance(item, dict) and item.get('fullName'):
            names.append(str(item['fullName']))
    return names, None


def describe_object(sf, org, entity, cwd=None, control=None):
    """Return the full ``sobject describe`` result dict for `entity`, or
    ``(None, error)``. The result has object-level flags (``updateable``,
    ``createable``, …) and a ``fields`` list with per-field ``updateable``."""
    cmd = [sf, 'sobject', 'describe', '-s', entity, '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'describe %s' % entity, cwd=cwd, control=control)
    if err:
        return None, err
    result = res.get('result')
    if not isinstance(result, dict):
        return None, 'unexpected describe result for %s: %s' % (entity, json.dumps(res)[:200])
    return result, None


def tooling_query(sf, org, soql, cwd=None, control=None):
    """Run a Tooling API SOQL query and return its records.
    Returns (list_of_record_dicts_or_None, error).

    `sf data query` already follows pagination for Tooling objects that support
    it (TabDefinition, FieldDefinition, ...). For objects that reject queryMore
    (EntityDefinition) the caller must keep the result within a single batch via
    a WHERE IN filter; a truncated single batch is still returned as-is."""
    cmd = [sf, 'data', 'query', '--query', soql, '--use-tooling-api',
           '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'tooling query', cwd=cwd, control=control)
    if err:
        return None, err
    result = res.get('result', {})
    records = result.get('records')
    if not isinstance(records, list):
        return None, 'unexpected tooling query result: %s' % json.dumps(res)[:200]
    return records, None


def soql_query(sf, org, soql, cwd=None, control=None):
    """Run a standard (non-Tooling) SOQL query and return its records.
    Returns (list_of_record_dicts_or_None, error).

    Used for setup objects that are not reachable through the Tooling API but
    are queryable with plain SOQL (e.g. Profile, PermissionSet)."""
    cmd = [sf, 'data', 'query', '--query', soql, '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'data query', cwd=cwd, control=control)
    if err:
        return None, err
    result = res.get('result', {})
    records = result.get('records')
    if not isinstance(records, list):
        return None, 'unexpected query result: %s' % json.dumps(res)[:200]
    return records, None


def standard_entities(sf, org, entities, cwd=None, control=None, batch=200,
                      io_threads=8):
    """Return the subset of ``entities`` that are STANDARD objects present in
    ``org`` (``IsCustomizable=false`` in EntityDefinition). Used to scope the
    ``sobject describe`` read-only pass: system read-only fields live on
    standard objects, and custom objects (or objects absent from the org) are
    never describable/interesting for that pass — skipping them removes
    ``NOT_FOUND`` noise and wasted round-trips. Returns ``(set_or_None, error)``;
    a ``None`` result means "assume all standard" so a transient failure degrades
    to extra describes instead of skipping a real object. The batches are queried
    in parallel (``io_threads``) and merged in input order for determinism."""
    entities = [str(e) for e in entities if e]
    batches = [entities[i:i + batch] for i in range(0, len(entities), batch)]

    def _one(chunk):
        in_list = ', '.join("'%s'" % e.replace("'", "\\'") for e in chunk)
        records, err = tooling_query(
            sf, org,
            "SELECT QualifiedApiName FROM EntityDefinition "
            "WHERE IsCustomizable = false AND QualifiedApiName IN (%s)" % in_list,
            cwd=cwd, control=control)
        if err:
            return err, set()
        return None, {str(r.get('QualifiedApiName')) for r in records
                      if r.get('QualifiedApiName')}

    results, errors = run_parallel(batches, _one, max_workers=io_threads,
                                   control=control)
    found = set()
    for i in range(len(batches)):
        if errors[i]:
            return None, errors[i]
        err, batch_found = results[i]
        if err:
            return None, err
        found |= batch_found
    return found, None


def field_data_types(sf, org, entities, cwd=None, control=None, batch=40,
                     on_progress=None, io_threads=8):
    """Return ``{fieldFullName: DataType}`` for every field of ``entities`` via
    FieldDefinition (Tooling API). Returns (dict_or_None, error).

    FieldDefinition requires a reified filter on ``EntityDefinitionId``, so
    entities are queried in batches with ``EntityDefinitionId IN (...)``. This
    keeps the number of `sf` round-trips to ``ceil(len(entities)/batch)``
    instead of one per entity (which stalls for hundreds of objects). Field full
    names are reconstructed as ``<EntityDefinitionId>.<QualifiedApiName>`` so
    they match the Profile XML. Batches are queried in parallel (``io_threads``)
    and merged in input order for determinism.

    ``on_progress(done, total)`` is called as batches complete (``done`` = number
    of entities whose fields have been fetched so far)."""
    out = {}
    entities = [str(e) for e in entities if e]
    total = len(entities)
    batches = [entities[i:i + batch] for i in range(0, total, batch)]

    def _one(chunk):
        in_list = ', '.join("'%s'" % e.replace("'", "\\'") for e in chunk)
        records, err = tooling_query(
            sf, org,
            "SELECT EntityDefinition.QualifiedApiName, QualifiedApiName, DataType "
            "FROM FieldDefinition WHERE EntityDefinitionId IN (%s)" % in_list,
            cwd=cwd, control=control)
        if err:
            return err, {}
        batch_out = {}
        for r in records:
            # ``EntityDefinitionId`` resolves to a DurableId (e.g. ``01I...``)
            # for custom objects, so reconstruct the field full name from the
            # parent EntityDefinition's QualifiedApiName, which always matches
            # the Profile XML (``ObjectApiName.FieldApiName``).
            ent = (r.get('EntityDefinition') or {}).get('QualifiedApiName') \
                or r.get('EntityDefinitionId')
            qn = r.get('QualifiedApiName')
            if ent and qn:
                batch_out['%s.%s' % (ent, qn)] = str(r.get('DataType') or '')
        return None, batch_out

    results, errors = run_parallel(batches, _one, max_workers=io_threads,
                                   control=control)
    done = 0
    for i, chunk in enumerate(batches):
        if errors[i]:
            return None, errors[i]
        err, batch_out = results[i]
        if err:
            return None, err
        out.update(batch_out)
        done += len(chunk)
        if on_progress:
            on_progress(done, total)
    return out, None


def org_api_version(sf, org, cwd=None, control=None):
    """Return the org's API version (the latest it supports) via `sf org display`.
    Returns (version_string_or_None, error)."""
    cmd = [sf, 'org', 'display', '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'org display', cwd=cwd, control=control)
    if err:
        return None, err
    result = res.get('result', {})
    v = result.get('apiVersion')
    if not v:
        if _sf_failed(res):
            return None, ('org %r not found or not authenticated in the '
                          'Salesforce CLI config: %s'
                          % (org, sf_error(res, err)))
        return None, 'org display returned no apiVersion for %r' % org
    return str(v), None


def org_username(sf, org, cwd=None, control=None):
    """Return the resolved username (not the alias) for an org via `sf org display`.
    Returns (username_or_None, error)."""
    cmd = [sf, 'org', 'display', '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'org display', cwd=cwd, control=control)
    if err:
        return None, err
    u = (res.get('result') or {}).get('username')
    if not u:
        if _sf_failed(res):
            return None, ('org %r not found or not authenticated in the '
                          'Salesforce CLI config: %s'
                          % (org, sf_error(res, err)))
        return None, 'org display returned no username for %r' % org
    return str(u), None


def start_deploy(sf, manifest_path, org, dry_run=False, cwd=None, control=None):
    """Start an async deploy. Returns (job_id, error).

    Serialized across workers: the per-org CLI lock allows only one `deploy
    start` at a time, so submitting them one-by-one (instead of N at once)
    removes the self-inflicted "Lock file is already being held" contention.
    """
    _throttle_deploy_start()
    if not _acquire_deploy_slot(control):
        return None, 'stopped by user'
    try:
        cmd = [sf, 'project', 'deploy', 'start', '--async']
        if dry_run:
            cmd.append('--dry-run')
        cmd += ['--manifest', manifest_path, '--target-org', org, '--json']
        res, err = _run_sf(cmd, sf, 'deploy start', cwd=cwd, control=control)
        if err:
            return None, err
        result = res.get('result', {})
        job_id = result.get('id') or result.get('jobId')
        if not job_id:
            return None, 'deploy start failed: %s' % sf_error(res, err)
        return job_id, None
    finally:
        _deploy_mutex.release()


def report_deploy(sf, job_id, org, cwd=None, control=None):
    """Fetch the status/details of a deploy job. Returns (result_dict, error)."""
    cmd = [sf, 'project', 'deploy', 'report', '--job-id', job_id,
           '--target-org', org, '--json']
    return _run_sf(cmd, sf, 'deploy report', cwd=cwd, control=control)


def poll_deploy(sf, job_id, org, poll_interval, job_timeout, logger, cwd=None,
                on_status=None, control=None):
    """Poll a deploy job until it reaches a terminal status. Returns (result_dict, error).

    `job_timeout` is in minutes; 0 (or negative) means no timeout."""
    deadline = time.time() + job_timeout * 60 if job_timeout and job_timeout > 0 else None
    last_status = ''
    while deadline is None or time.time() < deadline:
        if control and control.stop.is_set():
            return None, 'stopped by user'
        res, err = report_deploy(sf, job_id, org, cwd=cwd, control=control)
        if res is None:
            return None, err
        result = res.get('result', {})
        status = str(result.get('status', ''))
        if status and status != last_status:
            logger.log('  [job %s] status: %s' % (job_id, status))
            last_status = status
            if on_status:
                on_status(humanize_status(status))
        if status in TERMINAL_STATUSES:
            return res, None
        if control:
            # Interruptible sleep: wake early on stop.
            waited = 0.0
            while waited < poll_interval:
                if control.stop.is_set():
                    break
                time.sleep(0.2)
                waited += 0.2
        else:
            time.sleep(poll_interval)
    if deadline is None:
        return None, 'deploy job %s was stopped before reaching a terminal status' % job_id
    return None, 'deploy job %s did not reach a terminal status within %d min (last status: %s)' % (
        job_id, job_timeout, last_status or '?')


# A deploy validation can fail with UNABLE_TO_LOCK_ROW while ANOTHER metadata
# job (deploy/retrieve) holds a row lock in the org. When NO component error is
# reported (numberComponentErrors == 0) the lock is transient: retry the
# validation with backoff instead of hard-failing the section. A lock WITH
# component errors is a real failure and is never retried.
_LOCK_BACKOFF_S = (2, 4, 8, 16, 30)
LOCK_RETRY_COUNT = len(_LOCK_BACKOFF_S)

# Baseline Salesforce CLI version for which profile validation results have
# been verified. Older CLIs can pass invalid Profile references ("In field:
# field - no CustomField named X found") that newer CLIs reject, silently
# producing deliverables that fail the real deploy.
MIN_SF_CLI_VERSION = (2, 156, 0)

_SF_VERSION_RE = re.compile(r'@salesforce/cli/(\d+)\.(\d+)\.(\d+)')


def is_transient_row_lock(res):
    """True when a polled deploy result failed ONLY with a transient
    UNABLE_TO_LOCK_ROW (no component errors)."""
    if not isinstance(res, dict):
        return False
    result = res.get('result', {})
    if not isinstance(result, dict) or result.get('success') is True:
        return False
    return ('UNABLE_TO_LOCK_ROW' in (result.get('errorMessage') or '').upper()
            and result.get('numberComponentErrors') == 0)


def parse_sf_version(text):
    """Parse `sf --version` output into (major, minor, patch), or None."""
    m = _SF_VERSION_RE.search(text or '')
    if not m:
        return None
    return tuple(int(g) for g in m.groups())


def sf_cli_version(sf):
    """Return the Salesforce CLI version as (major, minor, patch), or None."""
    try:
        proc = subprocess.run([sf, '--version'], capture_output=True, timeout=30)
    except Exception:
        return None
    return parse_sf_version(decode_bytes(proc.stdout or b''))


def _log_lock_retry(logger, attempt, delay, res):
    if logger is None:
        return
    result = res.get('result', {}) if isinstance(res, dict) else {}
    logger.log('  WARNING: transient row lock (attempt %d/%d, retrying in %ds): %s'
               % (attempt + 1, LOCK_RETRY_COUNT, delay,
                  (result.get('errorMessage') or 'UNABLE_TO_LOCK_ROW')[:120]))


def dry_run(sf, manifest_path, org, poll_interval, job_timeout, logger, cwd=None,
            on_status=None, control=None):
    """Start an async dry-run and poll to completion. Returns
    (result_dict_or_None, error).

    A validation that failed ONLY with a transient UNABLE_TO_LOCK_ROW (no
    component errors) is retried with backoff: the row lock belongs to a
    concurrent metadata job in the org, not to the profile itself.
    """
    for attempt in range(LOCK_RETRY_COUNT + 1):
        job_id, err = start_deploy(sf, manifest_path, org, dry_run=True, cwd=cwd,
                                   control=control)
        if err:
            return None, err
        res, err = poll_deploy(sf, job_id, org, poll_interval, job_timeout,
                               logger, cwd=cwd, on_status=on_status,
                               control=control)
        if res is None or not is_transient_row_lock(res) or attempt >= LOCK_RETRY_COUNT:
            return res, err
        delay = _LOCK_BACKOFF_S[attempt]
        _log_lock_retry(logger, attempt, delay, res)
        time.sleep(delay)
    return None, 'transient row lock did not clear after %d attempts' % LOCK_RETRY_COUNT


def deploy(sf, manifest_path, org, poll_interval, job_timeout, logger, cwd=None,
           on_status=None, control=None):
    """Real async deploy. Returns (ok, detail).

    Shares the transient-lock retry of :func:`dry_run`. On failure the detail
    also carries the component failure problems, so the deploy-driven heal can
    map them onto profile entries.
    """
    for attempt in range(LOCK_RETRY_COUNT + 1):
        job_id, err = start_deploy(sf, manifest_path, org, dry_run=False, cwd=cwd,
                                   control=control)
        if err:
            return False, err
        res, err = poll_deploy(sf, job_id, org, poll_interval, job_timeout,
                               logger, cwd=cwd, on_status=on_status,
                               control=control)
        if res is None:
            return False, err or 'unparseable deploy output'
        if not is_transient_row_lock(res) or attempt >= LOCK_RETRY_COUNT:
            break
        delay = _LOCK_BACKOFF_S[attempt]
        _log_lock_retry(logger, attempt, delay, res)
        time.sleep(delay)
    result = res.get('result', {})
    if result.get('success') is True:
        return True, 'deployed successfully'
    details = result.get('details', {}) if isinstance(result, dict) else {}
    problems = [str(f.get('problem', '')).strip()
                for f in (details.get('componentFailures') or [])
                if isinstance(f, dict) and f.get('problem')]
    return False, 'deploy failed: %s' % json.dumps({
        'status': res.get('status'),
        'message': result.get('message'),
        'errorMessage': result.get('errorMessage'),
        'numberComponentErrors': result.get('numberComponentErrors'),
        'componentFailures': problems[:100],
    })[:2000]


def _candidate_dirs():
    """User-agnostic directories where the Salesforce CLI may live."""
    dirs = []
    for var in ('APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'PROGRAMFILES', 'PROGRAMFILES(X86)'):
        v = os.environ.get(var)
        if v:
            dirs.append(v)
    home = os.path.expanduser('~')
    dirs.append(home)
    dirs.append(os.path.join(home, 'AppData', 'Roaming'))
    dirs.append(os.path.join(home, 'AppData', 'Local'))
    out = []
    for d in dirs:
        d = os.path.normpath(d)
        if d and d not in out:
            out.append(d)
    return out


def _node_version(node_path):
    """Return (major, minor) of a Node.js executable, or None."""
    try:
        proc = subprocess.run([node_path, '--version'], capture_output=True,
                              timeout=15)
    except Exception:
        return None
    raw = decode_bytes(proc.stdout or b'').strip().lstrip('v')
    nums = []
    for part in raw.split('.')[:2]:
        digit = part.split('-')[0]
        nums.append(int(digit) if digit.isdigit() else 0)
    if not nums:
        return None
    return (nums[0], nums[1] if len(nums) > 1 else 0)


@functools.lru_cache(maxsize=1)
def find_node(min_version=(18, 11)):
    """Locate a Node.js executable >= min_version. The Salesforce CLI needs
    Node >= 18.11 (the `constants` export of `node:fs/promises`)."""
    import glob
    candidates = []
    for name in ('node.exe', 'node'):
        w = shutil.which(name)
        if w and w not in candidates:
            candidates.append(w)
    subpaths = [
        ('Programs', 'AutoClaw*', 'resources', 'vendor', 'node', 'node.exe'),
        ('AutoClaw*', 'resources', 'vendor', 'node', 'node.exe'),
        ('nodejs', 'node.exe'),
        ('Programs', 'nodejs', 'node.exe'),
    ]
    for base in _candidate_dirs():
        for parts in subpaths:
            for hit in glob.glob(os.path.join(base, *parts)):
                if os.path.isfile(hit) and hit not in candidates:
                    candidates.append(hit)
    for c in candidates:
        v = _node_version(c)
        if v is not None and v >= min_version:
            return c
    return None


@functools.lru_cache(maxsize=1)
def find_sf_node_modules():
    """Locate the directory holding the Salesforce CLI's global node_modules
    (with @salesforce/core and @jsforce/jsforce-node). The readMetadata helper
    needs both to authenticate against an org. Returns a path or None."""
    candidates = []
    for var in ('SF_HOME', 'SF_DATA_DIR', 'SFXDX_HOME'):
        v = os.environ.get(var)
        if v:
            candidates.append(os.path.join(v, 'node_modules'))
    home = os.path.expanduser('~')
    candidates.append(os.path.join(home, '.local', 'share', 'sf', 'node_modules'))
    for var in ('LOCALAPPDATA', 'APPDATA'):
        v = os.environ.get(var)
        if v:
            candidates.append(os.path.join(v, 'sf', 'node_modules'))
    seen = set()
    for c in candidates:
        c = os.path.normpath(c)
        if not c or c in seen:
            continue
        seen.add(c)
        if (os.path.isfile(os.path.join(c, '@salesforce', 'core', 'package.json'))
                and os.path.isdir(os.path.join(c, '@jsforce', 'jsforce-node'))):
            return c
    return None


def find_sf(default='sf'):
    """Locate the Salesforce CLI (sf.cmd/sf.exe/sfdx). Returns a path or the
    fallback string if nothing is found."""
    if default and os.path.isfile(default):
        return default

    # 1) on PATH
    for name in ('sf.cmd', 'sf.exe', 'sf.bat', 'sf', 'sfdx.cmd', 'sfdx.exe', 'sfdx'):
        found = shutil.which(name)
        if found:
            return found

    # 2) common install locations + toolchain prefixes (account-agnostic glob)
    import glob
    subpaths = [
        ('sfdx', 'client', 'bin', 'sf.cmd'),
        ('sfdx', 'client', 'bin', 'sfdx.cmd'),
        ('sf', 'client', 'bin', 'sf.cmd'),
        ('Salesforce CLI', 'bin', 'sf.exe'),
        ('Salesforce CLI', 'bin', 'sf.cmd'),
        ('AutoClaw*', 'toolchain', 'node', 'prefix', 'sf.cmd'),
        ('AutoClaw*', 'toolchain', 'node', 'prefix', 'sfdx.cmd'),
    ]
    for base in _candidate_dirs():
        for parts in subpaths:
            for hit in glob.glob(os.path.join(base, *parts)):
                if os.path.isfile(hit):
                    return hit

    return default
