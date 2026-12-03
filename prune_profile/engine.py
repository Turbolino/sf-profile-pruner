# -*- coding: utf-8 -*-
"""Parallel pruning engine: the per-section worker and its section loop."""

import json
import os
import re

from .constants import LISTABLE, LIST_METADATA_NAME, M, MIN_API, is_standard_api_name, version_ge, \
    meta_filename, meta_folder, meta_manifest
from .parallel import run_parallel
from .sfcli import dry_run, list_metadata, tooling_query
from .xmlio import (
    build_subprofile,
    dangling_members,
    remove_from_list,
    resolve_error,
    write_package_xml,
)


_LAYOUT_NS_RE = re.compile(r'^[A-Za-z][A-Za-z0-9]*__')


def _normalize_layout_name(name):
    """Strip the namespace prefix from the LAYOUT part of a layout full name.

    The profile stores managed-package layouts WITH the namespace on the layout
    name (``et4ae5__Obj__c-et4ae5__Layout Name``), while ``sf org list metadata
    --metadata-type Layout`` returns them WITHOUT it (``et4ae5__Obj__c-Layout
    Name``). Both sides are normalized before comparing, so a namespace
    difference is never treated as dangling.
    """
    if '-' not in name:
        return name
    obj, layout = name.split('-', 1)
    return '%s-%s' % (obj, _LAYOUT_NS_RE.sub('', layout))


def prefetch_dangling(sf, org, groups, api_version, logger, status=None,
                      io_threads=8):
    """Detect dangling references by listing existing org metadata per type.

    Returns a deduplicated list of (type, member) pairs to remove. Each `type`
    is a BLOCK_MAP key, so the removals are applied and re-applied (on resume)
    through the exact same code path as dry-run findings.

    `status` is an optional callable(message) used to show live progress on the
    console (the pre-fetch phase owns the status line while logger.console is
    off); every message is also written to the run log via `logger`. The per-type
    `sf org list metadata` calls run in parallel (``io_threads``) and are merged
    in the original type order for a deterministic result."""
    def _report(msg):
        logger.log('PREFETCH: %s' % msg)
        if status:
            status('prefetch: %s' % msg)

    active = []
    for mdtype, mappings in LISTABLE.items():
        minv = MIN_API.get(mdtype)
        if minv and not version_ge(api_version, minv):
            continue
        blocks = [(b, c) for b, c in mappings if groups.get(b)]
        if blocks:
            active.append((mdtype, blocks))
    # Layout and CustomMetadataType are NOT in LISTABLE: they need dedicated,
    # conservative logic (see the helpers below), so they are appended here.
    if groups.get('layoutAssignments'):
        active.append(('Layout', [('layoutAssignments', 'layout')]))
    if groups.get('customMetadataTypeAccesses'):
        active.append(('CustomMetadataType', [('customMetadataTypeAccesses', 'name')]))

    n_types = len(active)
    _report('%d metadata type(s) to check' % n_types)

    def _txt(el, child):
        ce = el.find(M + child)
        return (ce.text or '').strip() if ce is not None else ''

    def _refs(blocks):
        """Referenced member names for `blocks`, deduplicated, in file order."""
        refs = []
        for block, child in blocks:
            for el in groups.get(block, []):
                v = _txt(el, child)
                if v and v != '*' and v not in refs:
                    refs.append(v)
        return refs

    def _entity_definition_present(objects):
        """Set of `objects` (API names) that EXIST in the org, via EntityDefinition
        (Tooling API, batched IN filters). Returns ``(present_or_None, err)``."""
        present = set()
        for i in range(0, len(objects), 40):
            chunk = objects[i:i + 40]
            in_clause = ', '.join("'%s'" % o.replace("'", "\\'") for o in chunk)
            recs, err = tooling_query(
                sf, org,
                'SELECT QualifiedApiName FROM EntityDefinition '
                'WHERE QualifiedApiName IN (%s)' % in_clause)
            if recs is None:
                return None, err
            for r in recs:
                if r.get('QualifiedApiName'):
                    present.add(str(r['QualifiedApiName']))
        return present, None

    def _layout_prefetch(blocks):
        names, err = list_metadata(sf, org, 'Layout')
        if names is None:
            return {'err': err}
        if not names:
            return {'empty': True}
        existing = {_normalize_layout_name(n) for n in names}
        dangling = [v for v in _refs(blocks)
                    if _normalize_layout_name(v) not in existing]
        if dangling:
            # An unmatched layout whose OBJECT exists in the org is left to the
            # authoritative dry-run: listMetadata does not enumerate every
            # layout (__hd/analytics layouts, some managed-package layouts), so
            # absence from the listing is NOT proof of absence from the org.
            objects = sorted({v.split('-', 1)[0] for v in dangling})
            present, ed_err = _entity_definition_present(objects)
            if ed_err is not None:
                return {'skip': ed_err}
            dangling = [v for v in dangling
                        if v.split('-', 1)[0] not in present]
        return {'existing': len(existing),
                'removals': [('Layout', m) for m in dangling]}

    def _mdt_prefetch(blocks):
        # Custom metadata TYPES exist in EntityDefinition (QualifiedApiName
        # 'X__mdt') but `sf org list metadata --metadata-type CustomMetadata`
        # does not enumerate them; EntityDefinition is the existence oracle.
        refs = _refs(blocks)
        if not refs:
            return {'empty': True}
        present, err = _entity_definition_present(sorted(refs))
        if err is not None:
            return {'skip': err}
        dangling = sorted(set(refs) - present)
        return {'existing': len(present),
                'removals': [('CustomMetadataType', m) for m in dangling]}

    def _one(mdtype_blocks):
        mdtype, blocks = mdtype_blocks
        if mdtype == 'Layout':
            return _layout_prefetch(blocks)
        if mdtype == 'CustomMetadataType':
            return _mdt_prefetch(blocks)
        list_name = LIST_METADATA_NAME.get(mdtype, mdtype)
        names, err = list_metadata(sf, org, list_name)
        if names is None:
            return {'err': err}
        if not names:
            # An empty list is almost always a permissions/feature problem, not
            # a genuinely empty org; removing everything would be destructive.
            return {'empty': True}
        existing = set(names)
        removals = []
        for block, child in blocks:
            for member in dangling_members(groups[block], child, existing):
                if mdtype == 'CustomTab' and member.lower().startswith('standard-'):
                    # `standard-*` are standard tabs, not CustomTab;
                    # listMetadata --metadata-type CustomTab cannot see them, so
                    # they must never be treated as dangling.
                    continue
                if mdtype == 'RecordType' and member.startswith('PersonAccount.'):
                    # The person-account pseudo-object's record types live on
                    # Account (IsPersonType=true) and are NOT enumerated by
                    # `list metadata --metadata-type RecordType`: absence from
                    # the listing is not proof of dangling. Leave them to the
                    # authoritative dry-run.
                    continue
                removals.append((mdtype, member))
        return {'existing': len(existing), 'removals': removals}

    results, errors = run_parallel(active, _one, max_workers=io_threads)

    removals = []
    seen = set()
    for i, ((mdtype, _blocks), err) in enumerate(zip(active, errors), 1):
        list_name = LIST_METADATA_NAME.get(mdtype, mdtype)
        if err:
            _report('[%d/%d] %s: skipped (%s)' % (i, n_types, list_name, err))
            continue
        r = results[i - 1]
        if r.get('err'):
            _report('[%d/%d] %s: skipped (%s)' % (i, n_types, list_name, r['err']))
            continue
        if r.get('skip'):
            _report('[%d/%d] %s: skipped (%s)' % (i, n_types, list_name, r['skip']))
            continue
        if r.get('empty'):
            _report('[%d/%d] %s: zero members, skipping' % (i, n_types, mdtype))
            continue
        before = len(removals)
        for key in r['removals']:
            if key not in seen:
                seen.add(key)
                removals.append(key)
        dangled = len(removals) - before
        _report('[%d/%d] %s: %d existing, %d dangling' %
                (i, n_types, list_name, r['existing'], dangled))
    return removals


def prefetch_standard_dangling(sf, org, groups, logger, status=None,
                               io_threads=8):
    """Detect standard metadata the target org does not have, via its Tooling
    API, and return (type, member, source) removals.

    Covers ONE profile section with one source:

      - ``tabVisibilities`` ``standard-*`` -> TabDefinition (`StandardTab`)

    Standard OBJECTS and standard FIELDS are deliberately NOT pruned here:
    EntityDefinition does not enumerate external-data / Data Cloud objects and
    FieldDefinition does not enumerate feature-gated fields (Milestones, Live
    Chat, Entitlements, Analytics, ...) that the Profile schema still accepts.
    Both are left to the authoritative per-section dry-run.

    `status` is an optional callable(message) for live console progress."""
    def _report(msg):
        logger.log('STD-PREFETCH: %s' % msg)
        if status:
            status('standards: %s' % msg)

    def _txt(el, child):
        ce = el.find(M + child)
        return (ce.text or '').strip() if ce is not None else ''

    removals = []  # (type, member, source)

    # ---------- standard tabs (tabVisibilities / tabSettings: standard-*) ----------
    std_tabs = set()
    for section in ('tabVisibilities', 'tabSettings'):
        for el in groups.get(section, []):
            v = _txt(el, 'tab')
            if v.startswith('standard-'):
                std_tabs.add(v)
    if std_tabs:
        _report('listing %d standard tab(s) via TabDefinition...' % len(std_tabs))
        recs, err = tooling_query(sf, org, 'SELECT Name FROM TabDefinition')
        if recs is None:
            _report('TabDefinition skipped: %s' % err)
        else:
            valid = set(r.get('Name', '') for r in recs
                        if (r.get('Name') or '').startswith('standard-'))
            dangling = sorted(std_tabs - valid)
            for v in dangling:
                removals.append(('StandardTab', v, 'TabDefinition'))
            _report('TabDefinition: %d valid, %d dangling' % (len(valid), len(dangling)))

    # ---------- standard objects (objectPermissions: non-custom) ----------
    std_objs = set()
    for el in groups.get('objectPermissions', []):
        v = _txt(el, 'object')
        if v and is_standard_api_name(v):
            std_objs.add(v)
    # NOTE: standard OBJECTS are NOT removed via EntityDefinition here.
    # EntityDefinition does not enumerate a whole family of valid standard
    # objects (external data sources — ExternalDataConnector /
    # ExternalDataTranObject —, Data Cloud objects, AI grounding, identity
    # resolution, …). Treating "absent from EntityDefinition" as "dangling"
    # removed ~91 VALID standard objects from a single PermissionSet, breaking
    # the final dry-run with dependency errors ("Read ExternalDataTranObject
    # depends on Read ExternalDataConnector"). The per-section dry-run + final
    # gate remain authoritative: they catch a genuinely missing standard object
    # via resolve_error ("no StandardObject named X found").
    if std_objs:
        _report('%d standard object(s) present (not pruned via EntityDefinition, which is incomplete for external/Data Cloud objects)' % len(std_objs))

    # ---------- standard fields: NOT pruned (see docstring) ----------
    # FieldDefinition does not enumerate feature-gated fields (Milestones,
    # Live Chat, Entitlements, Analytics, ...) that the Profile schema still
    # accepts: pruning them removed ~22 VALID standard fields from a single
    # Profile, silently stripping real permission entries. The per-section
    # dry-run + final gate remain authoritative.
    if groups.get('fieldPermissions'):
        _report('standard field(s) present (not pruned via FieldDefinition, which is incomplete for feature-gated fields)')

    return removals


# A deploy dependency error looks like
#   "Permission Override Forecasts depends on permission(s): Read Opportunity"
# or, with several required permissions on the same object,
#   "Permission Convert Leads depends on permission(s): Edit Lead, Read Lead".
# It appears in TWO situations:
#   1. per-section source prune with chunking: the prerequisite lives in another
#      chunk, so the sub-package deploy fails even though the full profile has
#      both -> skip (chunking artifact).
#   2. a merged profile where a preserved (license-bound) userPermission depends
#      on an objectPermission the merge turned off -> genuine: keep the dependent
#      objectPermission ON by removing its OFF entry.
_DEPENDENCY_RE = re.compile(r'depends on permission\(s\):\s*(.+)')
_OBJECT_PERMISSION_FLAGS = (
    'allowRead', 'allowCreate', 'allowEdit', 'allowDelete',
    'viewAllRecords', 'modifyAllRecords',
)


def _txt_child(el, child):
    ce = el.find(M + child)
    return (ce.text or '').strip() if ce is not None else ''


def _dependency_target(problem):
    """The object API name a dependency error refers to, or None.

    Handles both a single permission ("Read Opportunity") and a comma-separated
    list on the same object ("Edit Lead, Read Lead"): the object is the last
    token of any item, with trailing punctuation stripped."""
    m = _DEPENDENCY_RE.search(problem)
    if not m:
        return None
    rest = m.group(1).strip()
    obj = None
    for item in rest.split(','):
        parts = item.strip().split()
        if parts:
            obj = parts[-1].rstrip('.;,')
    return obj


def _dependency_granted_in_state(state, obj):
    """True when `obj` has at least one object permission granted (not fully
    OFF) in the current profile — i.e. the dependency is satisfied elsewhere and
    this is only a chunking artifact."""
    with state.lock:
        els = list(state.groups.get('objectPermissions', []))
    for el in els:
        if _txt_child(el, 'object') == obj:
            return any(_txt_child(el, f) == 'true' for f in _OBJECT_PERMISSION_FLAGS)
    return False


def process_section(tid, block, chunk_id, state, board, sf, org, poll_interval,
                    job_timeout, profile_name, api_version, worker_proj, logger,
                    max_iter, control, mdtype='Profile'):
    """Prune a single chunk (a slice of a section) until its sub-profile
    dry-runs clean. Returns (ok, reason)."""
    manifest_path = os.path.join(worker_proj, 'manifest.xml')
    profile_path = os.path.join(worker_proj, 'force-app', 'main', 'default',
                                meta_folder(mdtype), meta_filename(mdtype, profile_name))
    os.makedirs(os.path.dirname(profile_path), exist_ok=True)
    write_package_xml(manifest_path, {meta_manifest(mdtype): [profile_name]}, api_version)

    with state.lock:
        initial = state.chunk_initials.get(block, [0])[chunk_id]

    guard = 0
    while True:
        guard += 1
        if guard > max_iter:
            return False, 'iteration cap %d reached' % max_iter
        if control.stop.is_set():
            return False, 'stopped by user'
        with state.lock:
            elements = list(state.chunks[block][chunk_id])
        if not elements:
            return True, 'no entries left'
        with open(profile_path, 'wb') as f:
            f.write(build_subprofile(elements, mdtype, label=profile_name))

        board.set(tid, 'dry-run', block, 'polling', initial, initial - len(elements))
        res, err = dry_run(sf, manifest_path, org, poll_interval, job_timeout,
                           logger, cwd=worker_proj,
                           on_status=lambda s: board.set(tid, 'dry-run', block, s,
                                                         initial, initial - len(elements)),
                           control=control)
        if res is None:
            if err == 'stopped by user':
                return False, 'stopped by user'
            return False, err or 'dry-run failed'
        result = res.get('result', {})
        if result.get('success') is True:
            return True, 'clean'

        details = result.get('details', {})
        failures = details.get('componentFailures') or []
        if not failures:
            diag = {'status': res.get('status'),
                    'message': result.get('message'),
                    'errorMessage': result.get('errorMessage'),
                    'numberComponentErrors': result.get('numberComponentErrors')}
            return False, json.dumps(diag)[:400]

        board.set(tid, 'removing', block, '%d errors' % len(failures),
                  initial, initial - len(elements))
        # Salesforce objectPermissions can express cross-object dependencies
        # ("Permission Read X depends on permission(s): Read Y"). When a
        # section is split into chunks, Y may live in a different chunk, so the
        # deploy of this chunk fails even though both X and Y exist in the org.
        # That is a chunking artifact, NOT a dangling reference: skip it. When
        # Y is NOT granted anywhere (a preserved userPermission depends on an
        # objectPermission the merge turned off), keep Y ON by removing its OFF
        # entry.
        dependency_only = bool(failures)
        removals = []
        for f in failures:
            problem = str(f.get('problem', ''))
            if 'depends on permission(s):' in problem:
                obj = _dependency_target(problem)
                if obj and not _dependency_granted_in_state(state, obj):
                    # The depended-on entry is not granted anywhere, so the
                    # chunk-local repair removes it - but when it lives in
                    # ANOTHER chunk there is nothing to remove here: a
                    # chunking artifact, not a failure.
                    if not remove_from_list(list(elements), block, obj)[1]:
                        logger.log('[T%d][%s] dependency (cross-chunk), '
                                   'skipped: %s' % (tid, block, problem))
                        continue
                    # genuine: keep the dependent objectPermission ON.
                    typ = 'CustomObject' if not is_standard_api_name(obj) else 'StandardObject'
                    removals.append((typ, obj, problem))
                    dependency_only = False
                    logger.log('[T%d][%s] dependency (keep %s ON), removing OFF: %s'
                               % (tid, block, obj, problem))
                else:
                    logger.log('[T%d][%s] dependency (cross-chunk), skipped: %s'
                               % (tid, block, problem))
                continue
            dependency_only = False
            rr = resolve_error(problem)
            if rr is None:
                logger.log('[T%d][%s] unmappable, skipped: %s' % (tid, block, problem))
                continue
            removals.append((rr[0], rr[1], problem))

        if not removals:
            if dependency_only:
                return True, 'clean (cross-chunk dependencies only)'
            return False, 'no mappable error among %d failure(s)' % len(failures)

        new_elements = list(elements)
        for typ, member, _problem in removals:
            new_elements, _n = remove_from_list(new_elements, block, member)
        if len(new_elements) == len(elements):
            return False, 'no progress: reported member(s) not found in section %s' % block
        state.apply_chunk_removals(block, chunk_id, new_elements, removals, tid)


def worker(tid, state, queue, queue_lock, board, progress, control, sf, org,
           poll_interval, job_timeout, profile_name, api_version, worker_proj,
           logger, max_iter, mdtype='Profile'):
    """Consume one chunk at a time until the queue is empty."""
    while True:
        if control.stop.is_set():
            return
        with queue_lock:
            if not queue:
                board.set(tid, 'completed', '', 'no more work', 0, 0)
                return
            block, chunk_id = queue.popleft()
        progress.start()
        board.set(tid, 'start', block, 'queued')
        ok, reason = process_section(tid, block, chunk_id, state, board, sf, org,
                                     poll_interval, job_timeout, profile_name,
                                     api_version, worker_proj, logger, max_iter,
                                     control, mdtype)
        state.record_chunk(block, chunk_id, ok, reason)
        progress.finish(ok)
        if control.stop.is_set():
            return
        board.set(tid, 'ok' if ok else 'fail', block,
                  reason if not ok else 'clean', 0, 0)
        logger.log('[T%d][%s] %s' % (tid, block, ('DONE: ' + reason) if ok else ('FAILED: ' + reason)))
