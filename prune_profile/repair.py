# -*- coding: utf-8 -*-
"""``--onniscent``: full-access Profile repair.

Flip ON every permission entry already present, grant every org element
missing from the profile (enumerated via listMetadata / ``sf sobject list``
+ EntityDefinition / FieldDefinition + sobject describe ``permissionable`` /
TabDefinition / the PermissionSet schema for userPermissions), and let the
dry-run + targeted heal drop whatever the deploy rejects. Everything here is
read-only against the org; the dry-run stays authoritative.

The only Profile sections deliberately untouched are the non-permission
ones: ``layoutAssignments``, ``loginFlows``, ``loginIpRanges``,
``loginHours``, ``userLicense``, ``custom`` and ``description``. The
``default`` app / record-type children of existing entries are never
modified; a default record type is synthesized only for objects that had NO
``recordTypeVisibilities`` entry before the grant (a Profile deploy without
a default record type fails with "No default record type specified").
"""

import concurrent.futures
import functools
import json
import os
import re
import sys
import tempfile
import threading
from copy import deepcopy

from lxml import etree

from .constants import BLOCK_MAP, M, MIN_API, version_ge
from .merge import MERGE_TABLE, _element_ignored
from .sfcli import (_run_sf, describe_object, list_metadata, soql_query,
                    tooling_query)
from .xmlio import resolve_error, tostring_xml

# ---------------------------------------------------------------------------
# ON values per permission section (full admin access). Sections absent from
# this table are deliberately never touched.
# ---------------------------------------------------------------------------
_ON_VALUES = {
    'applicationVisibilities': {'visible': 'true'},
    'classAccesses': {'enabled': 'true'},
    'pageAccesses': {'enabled': 'true'},
    'flowAccesses': {'enabled': 'true'},
    'customPermissions': {'enabled': 'true'},
    'customMetadataTypeAccesses': {'enabled': 'true'},
    'customSettingAccesses': {'enabled': 'true'},
    'externalDataSourceAccesses': {'enabled': 'true'},
    'servicePresenceStatusAccesses': {'enabled': 'true'},
    'agentAccesses': {'enabled': 'true'},
    'genComputingSummaryDefAccesses': {'enabled': 'true'},
    'userPermissions': {'enabled': 'true'},
    'categoryGroupVisibilities': {'visibility': 'ALL'},
    'objectPermissions': {
        'allowRead': 'true', 'allowCreate': 'true', 'allowEdit': 'true',
        'allowDelete': 'true', 'viewAllRecords': 'true',
        'modifyAllRecords': 'true', 'viewAllFields': 'true',
    },
    'fieldPermissions': {'readable': 'true', 'editable': 'true'},
    'recordTypeVisibilities': {'visible': 'true'},
    'tabVisibilities': {'visibility': 'DefaultOn'},
}

# listMetadata type -> Profile section. Types not listable in the current
# org (AgentDefinition / GenComputingSummaryDefinition raise INVALID_TYPE)
# are skipped silently: no grants, existing entries still flipped.
_LIST_UNIVERSE = {    'ApexClass': 'classAccesses',
    'ApexPage': 'pageAccesses',
    'Flow': 'flowAccesses',
    'CustomApplication': 'applicationVisibilities',
    'CustomTab': 'tabVisibilities',
    'CustomPermission': 'customPermissions',
    'ExternalDataSource': 'externalDataSourceAccesses',
    'RecordType': 'recordTypeVisibilities',
    'ServicePresenceStatus': 'servicePresenceStatusAccesses',
    'DataCategoryGroup': 'categoryGroupVisibilities',
    'AgentDefinition': 'agentAccesses',
    'GenComputingSummaryDefinition': 'genComputingSummaryDefAccesses',
}

# Canonical order for sections the profile does not contain at all: they are
# appended at the end of the file in this order (deterministic).
_SECTION_TAIL_ORDER = (
    'applicationVisibilities', 'classAccesses', 'customMetadataTypeAccesses',
    'customPermissions', 'customSettingAccesses', 'externalDataSourceAccesses',
    'fieldPermissions', 'flowAccesses', 'objectPermissions', 'pageAccesses',
    'recordTypeVisibilities', 'tabVisibilities', 'userPermissions',
    'categoryGroupVisibilities', 'servicePresenceStatusAccesses',
    'agentAccesses', 'genComputingSummaryDefAccesses',
)

# sObject name suffixes that CANNOT carry objectPermissions (junction /
# tracking / localization objects): the deploy rejects them, so they are
# excluded from the grant universe. The dry-run + heal remains authoritative
# for anything this list misses.
_NON_PERMISSIONABLE_SUFFIXES = ('Feed', 'Share', 'History', 'Localization')

# System-generated objects the deploy rejects as objectPermissions targets
# ("no CustomObject named X found"). Detected with TWO oracles (R12): the
# name family AND the describe flags (see ``_object_excluded``). The dry-run
# heal stays authoritative for anything this misses.
#  * Knowledge article derivatives: <Article>__ViewStat / __VoteStat /
#    __DataCategorySelection (read-only, never user-permissionable);
#  * the Case Team family (standard names below).
_KNOWLEDGE_DERIVED_SUFFIXES = ('__ViewStat', '__VoteStat',
                               '__DataCategorySelection')
_CASE_TEAM_OBJECTS = frozenset({
    'CaseTeamMember', 'CaseTeamRole', 'CaseTeamTemplate',
    'CaseTeamTemplateMember', 'CaseTeamTemplateRecord',
})

# userPermissions that RESTRICT or FORCE behaviour (security / UX limits).
# "Full access" must never switch these on: ForceTwoFactor turns on mandatory
# two-factor login for every user of the profile and TwoFactorApi depends on
# it. Their existing value is left exactly as retrieved and they are never
# granted. The explicit set is complemented by the schema-name prefixes below
# (PermissionSet fields such as Hide*, Force*, Disable*, Bypass*, Enforce*):
# a wrongly skipped permission only costs one missing grant, a wrongly
# enabled one can lock users out.
_RESTRICTIVE_USER_PERMISSIONS = frozenset({
    'ForceTwoFactor', 'TwoFactorApi', 'TwoFactorLogin',
    'BypassMFAForUiLogins',
})
_RESTRICTIVE_USER_PERMISSION_PREFIXES = ('Hide', 'Force', 'Disable',
                                         'Bypass', 'Enforce')

# Hard cap on targeted-heal rounds (each round must also make progress, see
# cli._onniscent_heal) and the share of failed object describes tolerated
# before the run aborts instead of delivering an incomplete profile.
ONNISCENT_MAX_HEAL_ROUNDS = 200
# standard profile: lock rounds before every userPermission is bulk-restored
ONNISCENT_STANDARD_LOCK_ROUNDS = 8
_NO_ELEMENT_RE = re.compile(r'no\s+(\w+)\s+named\s+(\S+)\s+found')
_MAX_DESCRIBE_FAIL_RATIO = 0.20

# Composite batch size for the describe fan-out (API limit: 25 subrequests).
_DESCRIBE_BATCH = 25
# default application preference for a profile that has none (standard first)
_PREFERRED_DEFAULT_APPS = ('standard__LightningSales',
                           'standard__LightningService', 'standard__Sales')


def is_restrictive_permission(name):
    """True for a userPermission that restricts / forces behaviour and must
    never be turned on or granted by the onniscent repair."""
    n = str(name or '')
    return (n in _RESTRICTIVE_USER_PERMISSIONS
            or n.startswith(_RESTRICTIVE_USER_PERMISSION_PREFIXES))

# System-only field names the fieldPermissions schema rejects (audit /
# virtual sharing / connection fields).
_NON_PERMISSIONABLE_FIELDS = {
    'Id', 'IsDeleted', 'CreatedById', 'CreatedDate', 'LastModifiedById',
    'LastModifiedDate', 'SystemModstamp', 'RecordVisibilityId',
    'UserRecordAccessId', 'MasterRecordId', 'OwnerId',
    'ConnectionReceivedId', 'ConnectionSentId',
}

# EntityDefinition / FieldDefinition IN-clause chunk size (Tooling API).
_ENTITY_CHUNK = 40

# Extra deploy-failure patterns the prune machinery's resolve_error does not
# cover (the dry-run surfaces them when it rejects an ON entry).
_EXTRA_PROBLEM_RES = [
    re.compile(r'Unknown user permission:\s*(\S+)'),
    re.compile(r'You cannot deploy to a required field:\s*(\S+)'),
]
_STANDARD_PROFILE_RES = re.compile(
    r'You may not modify the permission (.+?) while editing a Standard '
    r'Profile')
_DEPENDS_RE = re.compile(
    r'Permission\s+(?P<dep>.+?)\s+depends on\s+(?:permission\(s\):?\s*)?'
    r'(?P<req>.+?)\.?\s*$')
_DEFAULT_APP_RE = re.compile(r'remove the only default app', re.I)
_INVALID_FIELD_PERM_RE = re.compile(
    r'Invalid field permission field name\s*:?\s*(\S+?)\s+field\s*:?\s*'
    r'(\S+?)[\s.]*$', re.I)
_LICENSE_PERM_RE = re.compile(
    r"user license doesn'?t allow the permission\s*:?\s*([A-Za-z0-9_]+)",
    re.I)
_PARSE_ERROR_RE = re.compile(
    r'error parsing file|parse error|premature end|not well-formed|'
    r'unexpected element|content is not allowed in prolog', re.I)

# "Element {ns}agent invalid at this location in type ProfileAgentAccess" and
# "'V' is not a valid value for the enum 'Zzz'": the deploy rejects the shape
# of a whole section. The heal reverts that section to its original state.
_INVALID_ELEMENT_RE = re.compile(
    r"Element\s+\{[^}]*\}(\w+)\s+invalid at this location in type\s+(\w+)")
_INVALID_ENUM_RE = re.compile(
    r"'([^']*)'\s+is not a valid value for the enum\s+'(\w+)'")

# top-level Profile elements outside the merge table
_PROFILE_SINGLETONS = ('loginHours', 'loginIpRanges', 'layoutAssignments',
                       'profileActionOverrides')

# Metadata API type (as named in the parse error) -> Profile section.
_PARSE_TYPE_SECTION = {
    'ProfileApplicationVisibility': 'applicationVisibilities',
    'ProfileApexClassAccess': 'classAccesses',
    'ProfileApexPageAccess': 'pageAccesses',
    'ProfileFlowAccess': 'flowAccesses',
    'ProfileObjectPermissions': 'objectPermissions',
    'ProfileFieldLevelSecurity': 'fieldPermissions',
    'ProfileRecordTypeVisibility': 'recordTypeVisibilities',
    'ProfileTabVisibility': 'tabVisibilities',
    'ProfileCustomPermissions': 'customPermissions',
    'ProfileCustomMetadataTypeAccess': 'customMetadataTypeAccesses',
    'ProfileCustomSettingAccess': 'customSettingAccesses',
    'ProfileExternalDataSourceAccess': 'externalDataSourceAccesses',
    'ProfileServicePresenceStatusAccess': 'servicePresenceStatusAccesses',
    'ProfileCategoryGroupVisibility': 'categoryGroupVisibilities',
    'ProfileUserPermission': 'userPermissions',
    'ProfileAgentAccess': 'agentAccesses',
    'ProfileGenComputingSummaryDefAccess': 'genComputingSummaryDefAccesses',
}
_PARSE_ENUM_SECTION = {
    'TabVisibility': 'tabVisibilities',
    'DataCategoryGroupVisibility': 'categoryGroupVisibilities',
}

# objectPermissions flag named by the permission label prefix of a
# "Permission <label> depends on ..." failure (longest prefix first).
_OBJECT_FLAG_LABELS = (
    ('View All Fields', 'viewAllFields'), ('View All', 'viewAllRecords'),
    ('Modify All', 'modifyAllRecords'), ('Read', 'allowRead'),
    ('Create', 'allowCreate'), ('Edit', 'allowEdit'),
    ('Delete', 'allowDelete'),
)

_PERM_LABEL_CACHE = {}


def _labels_from_describe(desc):
    out = {}
    for f in (desc or {}).get('fields', []):
        name = str(f.get('name', ''))
        if name.startswith('Permissions'):
            out[str(f.get('label', '')).strip()] = name[11:]
    return out


def _user_permission_label_map(sf, org):
    """{label: api_name} of every userPermission, from the PermissionSet
    describe (the same schema used for the grant universe). Empty when the
    describe is unavailable; an empty result is NEVER cached, so a transient
    describe failure does not poison the rest of the run."""
    key = (sf, org)
    cached = _PERM_LABEL_CACHE.get(key)
    if cached:
        return cached
    desc, _derr = describe_object(sf, org, 'PermissionSet')
    out = _labels_from_describe(desc) if desc is not None else {}
    if out:
        _PERM_LABEL_CACHE[key] = out
    return out


def _user_permission_at_line(profile_path, line):
    """The userPermissions member whose XML element starts at `line` in
    `profile_path`, or None."""
    section, name = _element_at_line(profile_path, line)
    if section == 'userPermissions':
        return name
    return None


def _element_at_line(profile_path, line):
    """``(section, key)`` of the top-level element starting at `line` in
    `profile_path` (key = its identifying child text), else ``(None, None)``."""
    try:
        root = etree.parse(profile_path).getroot()
    except Exception:
        return None, None
    for el in root:
        if getattr(el, 'sourceline', None) != line:
            continue
        section = el.tag.split('}')[-1]
        if section not in MERGE_TABLE:
            return None, None
        key = (el.findtext(M + MERGE_TABLE[section][0]) or '').strip()
        return section, (key or None)
    return None, None


def _parallel_map(callables, io_threads, on_error=None):
    """Run `callables` in parallel, returning results in submission order
    (None where a callable failed - the caller treats that as a skip). A
    failure is never swallowed silently: it is reported through
    ``on_error(index, exception)`` (stderr when no handler is given)."""

    def _report(i, exc):
        if on_error is not None:
            on_error(i, exc)
        else:
            print('ONNISCENT: parallel task %d failed: %s' % (i, exc),
                  file=sys.stderr, flush=True)

    results = [None] * len(callables)
    if not callables:
        return results
    if io_threads <= 1:
        for i, fn in enumerate(callables):
            try:
                results[i] = fn()
            except Exception as e:
                _report(i, e)
                results[i] = None
        return results
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(io_threads, len(callables))) as ex:
        futures = [ex.submit(fn) for fn in callables]
        for i, fut in enumerate(futures):
            try:
                results[i] = fut.result()
            except Exception as e:
                _report(i, e)
                results[i] = None
    return results


def _on_element(section, name, flags=None):
    """One full-access entry in the Profile schema (key child + ON flags).
    `flags` overrides the ON values (objectPermissions capabilities)."""
    el = etree.Element(M + section)
    key_child = MERGE_TABLE[section][0]
    etree.SubElement(el, M + key_child).text = name
    for child, value in (flags or _ON_VALUES[section]).items():
        etree.SubElement(el, M + child).text = value
    return el


def object_flags(caps):
    """objectPermissions flags allowed for an object whose describe-derived
    capabilities are `caps` (``None`` = unknown -> every flag ON; the heal
    handles stragglers). A flag the object cannot carry is written 'false'."""
    full = _ON_VALUES['objectPermissions']
    if not caps:
        return dict(full)
    return {flag: ('true' if caps.get(flag, True) else 'false')
            for flag in full}


def object_caps_from_describe(desc, sharing_model=None):
    """Per-flag capability map of one object from its sobject describe plus
    (optionally) the EntityDefinition ``InternalSharingModel``: viewAll /
    modifyAll are not allowed on objects controlled by a parent (detail side
    of a master-detail relationship). None when `desc` is unusable."""
    if not isinstance(desc, dict) or 'queryable' not in desc:
        return None
    q = bool(desc.get('queryable'))
    c = bool(desc.get('createable'))
    u = bool(desc.get('updateable'))
    d = bool(desc.get('deletable'))
    va = q and not str(sharing_model or '').startswith('ControlledBy')
    return {
        'allowRead': q, 'allowCreate': c, 'allowEdit': u, 'allowDelete': d,
        'viewAllRecords': va, 'modifyAllRecords': va and u and d,
        'viewAllFields': q,
    }


def flip_profile_on(profile_path, ignore=None, object_caps=None, info=None,
                    standard_profile=False):
    """Turn every permission entry already present ON, in place (new XML).

    Sections absent from ``_ON_VALUES`` (layoutAssignments, loginFlows,
    loginIpRanges, loginHours, userLicense, custom, description) and entries
    matched by ``--ignore`` are left exactly as they are; the ``default``
    app / record-type children are never written. Restrictive userPermissions
    (``is_restrictive_permission``) keep their existing value and are listed
    in ``info['skipped_restrictive']``. ``object_caps`` (``{object: flag
    capabilities}``) keeps objectPermissions flags the object cannot carry
    untouched. Returns ``(xml_bytes, flipped_by_section, already_on)`` where
    ``already_on`` is the number of entries already at their full-access
    value. With `standard_profile` the objectPermissions of STANDARD objects
    are left as they are (Metadata API: from API 50.0 editing standard objects
    on standard profiles is disabled; listed in `info['standard_objects_skipped']`)."""
    root = etree.parse(profile_path).getroot()
    counts = {}
    already_on = 0
    skipped = []
    std_skipped = []
    for el in root:
        section = el.tag.split('}')[-1]
        if section not in _ON_VALUES:
            continue
        if _element_ignored(el, section, ignore):
            continue
        values = _ON_VALUES[section]
        if section == 'userPermissions':
            pname = (el.findtext(M + 'name') or '').strip()
            if is_restrictive_permission(pname):
                skipped.append(pname)
                continue
        elif section == 'objectPermissions' and standard_profile and (
                '__' not in (el.findtext(M + 'object') or '')):
            std_skipped.append((el.findtext(M + 'object') or '').strip())
            continue
        elif section == 'objectPermissions' and object_caps:
            oname = (el.findtext(M + 'object') or '').strip()
            allowed = object_flags(object_caps.get(oname))
            values = {k: v for k, v in values.items() if allowed[k] == 'true'}
        changed = False
        for child, value in values.items():
            ce = el.find(M + child)
            if ce is None:
                ce = etree.SubElement(el, M + child)
            if (ce.text or '').strip() != value:
                ce.text = value
                changed = True
        if changed:
            counts[section] = counts.get(section, 0) + 1
        else:
            already_on += 1
    if info is not None:
        info['skipped_restrictive'] = sorted(
            set(info.get('skipped_restrictive') or ()) | set(skipped))
        info['standard_objects_skipped'] = sorted(
            set(info.get('standard_objects_skipped') or ()) | set(std_skipped))
    etree.indent(root, space='    ')
    return tostring_xml(root), counts, already_on


def _sobject_list(sf, org):
    """Every sObject name via ``sf sobject list``. Returns (list_or_None, err).

    Runs through the shared ``_run_sf`` machinery (compatible Node on PATH +
    shim bypass + transient retries) like every other sf call: a raw
    ``subprocess.run`` here used the ambient ``node``, and a pre-18.11 Node
    crashed the CLI with a ``node:fs/promises constants`` SyntaxError.
    """
    cmd = [sf, 'sobject', 'list', '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'sobject list')
    if err:
        return None, err
    result = res.get('result')
    if isinstance(result, list):
        return [str(x) for x in result if x], None
    if isinstance(result, dict):
        names = []
        for key in ('standard', 'custom'):
            chunk = result.get(key)
            if isinstance(chunk, list):
                names.extend(str(x) for x in chunk if x)
        if names:
            return names, None
    return None, 'unexpected sobject list output shape'


def _classify_objects(sf, org, names, io_threads):
    """EntityDefinition IN-chunk probe: returns
    ``([(QualifiedApiName, IsCustomSetting, InternalSharingModel), ...],
    err)`` for the names that EXIST in EntityDefinition (external objects /
    Data Cloud objects are not enumerated there and are therefore dropped).
    The sharing model is None when the column cannot be queried."""

    def _chunk(chunk):
        in_clause = ', '.join("'%s'" % n.replace("'", "\\'") for n in chunk)
        recs, err = tooling_query(
            sf, org,
            'SELECT QualifiedApiName, IsCustomSetting, InternalSharingModel '
            'FROM EntityDefinition '
            'WHERE QualifiedApiName IN (%s)' % in_clause)
        if recs is None:
            recs, err = tooling_query(
                sf, org,
                'SELECT QualifiedApiName, IsCustomSetting FROM '
                'EntityDefinition WHERE QualifiedApiName IN (%s)' % in_clause)
        if recs is None:
            return None
        return [(str(r['QualifiedApiName']),
                 str(r.get('IsCustomSetting')).lower() == 'true',
                 r.get('InternalSharingModel'))
                for r in recs if r.get('QualifiedApiName')]

    chunks = [names[i:i + _ENTITY_CHUNK]
              for i in range(0, len(names), _ENTITY_CHUNK)]
    results = _parallel_map([(lambda c=c: _chunk(c)) for c in chunks],
                            io_threads)
    if any(r is None for r in results):
        return None, 'one or more EntityDefinition probes failed'
    out = []
    for res in results:
        out.extend(res)
    return out, None


def _composite_describe(sf, org, api_version, names, reason=None):
    """Describe up to ``_DESCRIBE_BATCH`` sObjects in ONE call through the
    REST composite batch resource (``sf api request rest``), via the same
    protected ``_run_sf`` machinery as every other sf call. Returns
    ``{name: describe_dict_or_None}`` (None for a failed subrequest) or None
    when the whole batch call failed / has an unexpected shape."""
    body = {'batchRequests': [
        {'method': 'GET', 'url': 'v%s/sobjects/%s/describe' % (api_version, n)}
        for n in names]}
    fd, tmp = tempfile.mkstemp(suffix='.json')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(body, f)
        cmd = [sf, 'api', 'request', 'rest',
               '/services/data/v%s/composite/batch' % api_version,
               '--method', 'POST', '--body', '@' + tmp,
               '-H', 'Content-Type: application/json',
               '--target-org', org]
        res, err = _run_sf(cmd, sf, 'composite describe')
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if err or not isinstance(res, dict):
        if reason is not None:
            reason.append('sf error: %s' % (str(err or res)[:300],))
        return None
    payload = res
    if 'results' not in payload and isinstance(res.get('result'), dict):
        payload = res['result']
    results = payload.get('results')
    if not isinstance(results, list) or len(results) != len(names):
        if reason is not None:
            reason.append('unexpected response shape: %s' % (str(res)[:300],))
        return None
    out = {}
    for n, r in zip(names, results):
        body_r = r.get('result') if isinstance(r, dict) else None
        ok = (isinstance(r, dict) and r.get('statusCode') == 200
              and isinstance(body_r, dict)
              and isinstance(body_r.get('fields'), list))
        out[n] = body_r if ok else None
    return out


def _describe_many(sf, org, api_version, names, io_threads, log=None):
    """Describe every object in `names`: composite batches of
    ``_DESCRIBE_BATCH`` first (one call instead of 25), with a per-object
    ``sf sobject describe`` fallback for every subrequest (or whole batch)
    that fails. Batches run in parallel (``io_threads``). Returns
    ``({name: describe_or_None}, stats)``; ``stats`` counts batch calls and
    single-describe fallbacks."""
    state = {'ok': 0, 'fail': 0, 'singles': 0, 'reason': ''}
    lock = threading.Lock()
    groups = [names[i:i + _DESCRIBE_BATCH]
              for i in range(0, len(names), _DESCRIBE_BATCH)]

    def _single(n):
        with lock:
            state['singles'] += 1
        try:
            desc, _derr = describe_object(sf, org, n)
        except Exception as e:
            if log:
                log('describe %s failed: %s' % (n, e))
            return None
        return desc

    def _group(g):
        out = {}
        with lock:
            use_batch = not state.get('disabled')
        if use_batch:
            why = []
            res = _composite_describe(sf, org, api_version, g, reason=why)
            with lock:
                state['ok' if res is not None else 'fail'] += 1
                if res is None and not state['reason']:
                    state['reason'] = why[0] if why else 'unknown'
            if res:
                out.update(res)
        for n in g:
            if out.get(n) is None:
                out[n] = _single(n)
        return out

    def _on_error(i, exc):
        if log:
            log('describe batch %d failed: %s' % (i, exc))

    # ONE sequential probe batch first: the batch path is parallelized only
    # when it works, otherwise every object goes straight to singles.
    results = []
    if groups:
        results.append(_group(groups[0]))
        if state['ok'] == 0:
            state['disabled'] = True
            if log:
                log('describe: composite batch probe failed (%s); using '
                    'single describes' % state['reason'])
        results += _parallel_map(
            [(lambda g=g: _group(g)) for g in groups[1:]],
            io_threads, on_error=_on_error)
    described = {n: None for n in names}
    for res in results:
        if res:
            described.update(res)
    return described, {'batches_ok': state['ok'],
                       'batches_failed': state['fail'],
                       'singles': state['singles'],
                       'reason': state['reason']}


def _object_excluded(name, desc):
    """True when the deploy cannot accept `name` as an objectPermissions
    target, confirmed by TWO oracles (R12): the system-generated name family
    AND the describe flags (describe unavailable -> the name signal alone
    decides; the dry-run heal remains authoritative)."""
    custom = bool((desc or {}).get('custom')) if desc else False
    if name in _CASE_TEAM_OBJECTS:
        return not custom
    if name.endswith(_KNOWLEDGE_DERIVED_SUFFIXES):
        if desc is None:
            return True
        return not (desc.get('createable') or desc.get('updateable')
                    or desc.get('deletable'))
    return False


def _tl_tooling(sf, org, table, field, where=''):
    """Tooling-API fallback oracle: every `field` of `table` in the org."""
    recs, err = tooling_query(sf, org, 'SELECT %s FROM %s%s' % (field, table, where))
    if recs is None:
        return None, err
    return [str(r.get(field)) for r in recs if r.get(field)], None


def _tl_recordtype_fallback(sf, org):
    """Standard-SOQL fallback oracle for RecordType (listMetadata does not
    list person-account record types, so this is only a fallback)."""
    recs, err = soql_query(
        sf, org, 'SELECT SobjectType, DeveloperName FROM RecordType')
    if recs is None:
        return None, err
    names = []
    for r in recs:
        sobj = r.get('SobjectType') or r.get('SObjectType')
        dev = r.get('DeveloperName')
        if sobj and dev:
            names.append('%s.%s' % (sobj, dev))
    return names, None


def _tl_agent_fallback(sf, org):
    """Agent fallback oracle: this org's describeMetadata has no
    AgentDefinition, its Agentforce agents live under AiAgentDefinition."""
    return list_metadata(sf, org, 'AiAgentDefinition')


# listMetadata type -> fallback oracle(s) tried IN ORDER when listMetadata
# fails. Every fallback name still passes through the authoritative deploy
# dry-run, so a wrong guess is dropped by the heal instead of polluting the
# deliverable.
_LIST_FALLBACKS = {
    'ApexClass': lambda sf, org: _tl_tooling(sf, org, 'ApexClass', 'Name'),
    'ApexPage': lambda sf, org: _tl_tooling(sf, org, 'ApexPage', 'Name'),
    'Flow': lambda sf, org: _tl_tooling(
        sf, org, 'FlowDefinition', 'DeveloperName',
        ' WHERE ActiveVersionId != null'),
    'CustomPermission': lambda sf, org: _tl_tooling(
        sf, org, 'CustomPermission', 'DeveloperName'),
    'RecordType': _tl_recordtype_fallback,
    'AgentDefinition': _tl_agent_fallback,
}


@functools.lru_cache(maxsize=4)
def _org_metadata_types(sf, org):
    """The set of metadata type XML names the org's describeMetadata exposes
    (``sf org list metadata-types``), or None when unavailable. Used to tell
    a genuine 'type not supported by this org' apart from a listMetadata
    failure."""
    cmd = [sf, 'org', 'list', 'metadata-types', '--target-org', org, '--json']
    res, err = _run_sf(cmd, sf, 'list metadata-types')
    if err:
        return None
    result = res.get('result')
    if not isinstance(result, dict):
        return None
    objs = result.get('metadataObjects')
    if not isinstance(objs, list):
        return None
    return {str(m.get('xmlName')) for m in objs if m.get('xmlName')}


def _picklist_values(sf, org, sobject, field):
    """Active values of a (restricted) picklist field via describe, as a set.
    Returns (set_or_None, err). Used as an authoritative oracle: the
    ``SobjectType`` picklists of ObjectPermissions / FieldPermissions list the
    objects the platform accepts in those permission rows."""
    d, err = describe_object(sf, org, sobject)
    if d is None:
        return None, err or 'describe failed'
    for f in d.get('fields') or []:
        if f.get('name') == field:
            vals = {str(v.get('value')) for v in f.get('picklistValues') or []
                    if v.get('value') and v.get('active', True)}
            if vals:
                return vals, None
            return None, '%s.%s has no picklist values' % (sobject, field)
    return None, '%s.%s not found in the describe' % (sobject, field)


# Standard Account fields that are NOT Person Account mirrors.
_PERSON_NON_MIRRORS = {'IsPersonAccount', 'PersonContactId'}


def person_mirror_fields(account_names, contact_names=None):
    """Account fields that merely mirror Contact fields on a Person Account.
    Their field-level security lives on the Contact field, a deploy rejects
    them on Account. Data rule first: ``X__pc`` mirrors Contact ``X__c`` and
    a standard ``PersonXxx`` mirrors Contact ``Xxx`` when the Contact describe
    is available; otherwise the name rule (any ``__pc`` / ``Person*``)."""
    out = set()
    for n in account_names:
        if n in _PERSON_NON_MIRRORS:
            continue
        if n.endswith('__pc'):
            if contact_names is None or (n[:-4] + '__c') in contact_names:
                out.add(n)
        elif n.startswith('Person') and not n.endswith('__c'):
            if contact_names is None or n[6:] in contact_names:
                out.add(n)
    return out


def proven_user_permissions(sf, org, license_name, perm_fields, block=100):
    """userPermission names active on at least one profile-owned PermissionSet
    of ``license_name`` (a permission some profile of that license already
    carries is accepted by the platform for it). ``perm_fields`` are the
    ``PermissionsXxx`` field names. Returns (set_or_None, err); any failing
    block makes the whole proof unavailable (None)."""
    lic = str(license_name).replace('\\', '\\\\').replace("'", "\\'")
    proven = set()
    for i in range(0, len(perm_fields), block):
        blk = perm_fields[i:i + block]
        recs, err = soql_query(
            sf, org,
            'SELECT %s FROM PermissionSet WHERE IsOwnedByProfile = true '
            "AND Profile.UserLicense.Name = '%s'" % (', '.join(blk), lic))
        if recs is None:
            return None, err or 'SOQL failed'
        for r in recs:
            for k in blk:
                if r.get(k):
                    proven.add(k[11:])
    return proven, None


def build_universe(sf, org, api_version, logger=None, io_threads=8, info=None,
                   license_name=None):
    """Enumerate the org into a ``{section: [member, ...]}`` grant universe
    for a Profile. Read-only and best-effort per section: a failing oracle
    only skips its own section (logged), it never fails the run. Members are
    sorted for a deterministic output.

    Two conditions raise a ``RuntimeError`` instead of degrading silently:
    the object enumeration (``sf sobject list``) failing, and more than
    ``_MAX_DESCRIBE_FAIL_RATIO`` of the object describes failing - either
    would make the "full access" deliverable materially incomplete. Smaller
    gaps are recorded in ``info['incomplete']`` (reported as INCOMPLETE in the
    WIC).

    ``info`` (optional dict) is filled with: ``object_caps`` (per-object flag
    capabilities from the describe), ``skipped_restrictive`` (restrictive
    userPermissions not granted), ``excluded_objects`` (non-permissionable
    objects dropped) and ``incomplete`` (list of human-readable gaps).
    """
    if info is None:
        info = {}
    info.setdefault('object_caps', {})
    info.setdefault('skipped_restrictive', [])
    info.setdefault('excluded_objects', [])
    info.setdefault('incomplete', [])

    def _log(msg):
        if logger:
            logger.log('ONNISCENT: %s' % msg)

    def _add(section, names):
        clean = {n for n in names if n}
        if clean:
            universe.setdefault(section, set()).update(clean)

    universe = {}

    # ---------- listMetadata types (parallel) ----------
    def _list_type(mdn):
        names, err = list_metadata(sf, org, mdn)
        if names is not None:
            _log('%s: %d component(s)' % (mdn, len(names)))
            return names
        fb = _LIST_FALLBACKS.get(mdn)
        if fb is not None:
            fb_names, fb_err = fb(sf, org)
            if fb_names is not None:
                _log('listMetadata %s failed (%s) - fallback oracle: %d '
                     'component(s)' % (mdn, err or 'unknown error',
                                       len(fb_names)))
                return fb_names
            _log('listMetadata %s failed (%s) - fallback oracle failed '
                 'too: %s' % (mdn, err or 'unknown error',
                              fb_err or 'unknown error'))
        supported = _org_metadata_types(sf, org)
        if supported is None:
            note = 'org describeMetadata unavailable'
        elif mdn in supported:
            note = 'type IS in the org describeMetadata '
            note += '- unexpected listMetadata failure'
        else:
            note = 'type NOT in the org describeMetadata '
            note += '(this org does not support it)'
        _log('listMetadata %s skipped: %s - %s'
             % (mdn, err or 'unknown error', note))
        return None

    jobs = [mdn for mdn in _LIST_UNIVERSE
            if mdn not in MIN_API or version_ge(api_version, MIN_API[mdn])]
    listed = _parallel_map([(lambda m=mdn: _list_type(m)) for mdn in jobs],
                           io_threads)
    for mdn, names in zip(jobs, listed):
        if names:
            _add(_LIST_UNIVERSE[mdn], names)

    # ---------- standard tabs (TabDefinition) ----------
    recs, err = tooling_query(sf, org, 'SELECT Name FROM TabDefinition')
    if recs is None:
        _log('TabDefinition skipped: %s' % (err or 'unknown error'))
    else:
        _add('tabVisibilities',
             [str(r['Name']) for r in recs
              if (r.get('Name') or '').startswith('standard-')])

    # ---------- person-account record types ----------
    # listMetadata lists them under their REAL object (Account.PersonAccount)
    # while the Profile schema refers to the PersonAccount pseudo-entity:
    # rewrite to the file format. The standard RecordType object spells the
    # field `SobjectType` (lowercase 'o') in its API name.
    recs, err = soql_query(
        sf, org,
        "SELECT SObjectType, DeveloperName FROM RecordType "
        "WHERE SObjectType = 'Account' AND IsPersonType = true")
    if recs is None:
        _log('person-account record types skipped: %s' % (err or 'unknown error'))
    else:
        rt_set = universe.get('recordTypeVisibilities')
        for r in recs:
            sobj = r.get('SObjectType') or r.get('SobjectType')
            dev = r.get('DeveloperName')
            if not sobj or not dev:
                continue
            if rt_set is not None:
                rt_set.discard('%s.%s' % (sobj, dev))
            _add('recordTypeVisibilities', ['PersonAccount.%s' % dev])

    # ---------- objects / custom settings / custom metadata types ----------
    objs, err = _sobject_list(sf, org)
    if objs is None:
        # Fatal on purpose: without the object enumeration the deliverable
        # would claim full access while missing every object/field/custom-
        # setting/custom-metadata-type permission.
        raise RuntimeError(
            'could not enumerate the org objects (sf sobject list): %s. '
            'The --onniscent run is aborted because the full-access profile '
            'would be incomplete without it.' % (err or 'unknown error'))
    else:
        objects, custom_settings, mdts = set(), set(), set()
        sharing = {}
        classified, err = _classify_objects(sf, org, objs, io_threads)
        if classified is None:
            _log('EntityDefinition classification skipped: %s'
                 % (err or 'unknown error'))
            info['incomplete'].append(
                'EntityDefinition classification failed (%s): custom '
                'settings and sharing-controlled objects not distinguished'
                % (err or 'unknown error'))
            for q in objs:
                if q.endswith('__mdt'):
                    mdts.add(q)
                elif not q.endswith(_NON_PERMISSIONABLE_SUFFIXES):
                    objects.add(q)
        else:
            for q, is_custom_setting, share_model in classified:
                sharing[q] = share_model
                if q.endswith('__mdt'):
                    mdts.add(q)
                elif is_custom_setting:
                    custom_settings.add(q)
                elif not q.endswith(_NON_PERMISSIONABLE_SUFFIXES):
                    objects.add(q)
        _add('customMetadataTypeAccesses', mdts)
        _add('customSettingAccesses', custom_settings)
        _log('objects: %d, custom settings: %d, custom metadata types: %d'
             % (len(objects), len(custom_settings), len(mdts)))

    # ---------- describe (PRIMARY source of fields / capabilities) ----------
    # One describe per object gives, in a single pass: the permissionable
    # fields (fieldPermissions cannot include REQUIRED fields), the object
    # capabilities (createable / updateable / deletable / queryable) used to
    # lower objectPermissions flags the object cannot carry, and a second
    # oracle for the non-permissionable object exclusion. Composite batches
    # (25 per call) replace ~1 CLI process per object; failures fall back to
    # the single describe and are COUNTED, never ignored.
    scope = sorted(objects)
    descs, dstats = _describe_many(sf, org, api_version, scope, io_threads,
                                   log=_log)
    _log('describe: %d object(s), %d composite batch(es) ok, %d failed, '
         '%d single describe(s)' % (len(scope), dstats['batches_ok'],
                                    dstats['batches_failed'],
                                    dstats['singles']))
    if dstats.get('reason'):
        _log('describe: first composite batch failure: %s'
             % str(dstats['reason']).replace('\n', ' ')[:300])

    excluded = sorted(o for o in scope if _object_excluded(o, descs.get(o)))
    if excluded:
        objects.difference_update(excluded)
        info['excluded_objects'] = excluded
        _log('excluded %d non-permissionable object(s): %s'
             % (len(excluded), ', '.join(excluded[:8])))
    # Object oracle (R12, second signal): ObjectPermissions.SobjectType is a
    # restricted picklist of the objects the platform accepts. It only gates
    # NEW grants (entries already in a profile are never removed).
    op_pick, op_err = _picklist_values(sf, org, 'ObjectPermissions',
                                       'SobjectType')
    if op_pick is None:
        _log('ObjectPermissions picklist unavailable: %s' % op_err)
        info['incomplete'].append(
            'ObjectPermissions picklist unavailable (%s): objects not '
            'cross-checked' % op_err)
    else:
        not_pick = sorted(o for o in objects if o not in op_pick)
        info['skipped_not_picklist_objects'] = not_pick
        objects.difference_update(not_pick)
        _log('ObjectPermissions picklist: %d value(s); %d object(s) not '
             'granted (not in the picklist)' % (len(op_pick), len(not_pick)))
    _add('objectPermissions', objects)
    field_scope = sorted(objects)
    fp_pick, fp_err = _picklist_values(sf, org, 'FieldPermissions',
                                       'SobjectType')
    if fp_pick is None:
        _log('FieldPermissions picklist unavailable: %s' % fp_err)
        info['incomplete'].append(
            'FieldPermissions picklist unavailable (%s): field entities not '
            'cross-checked' % fp_err)
    failed_describe = [o for o in field_scope if descs.get(o) is None]
    if field_scope:
        _log('describe failures: %d/%d' % (len(failed_describe),
                                           len(field_scope)))
    if field_scope and (len(failed_describe) / float(len(field_scope))
                        > _MAX_DESCRIBE_FAIL_RATIO):
        raise RuntimeError(
            'the describe failed for %d of %d objects (limit %d%%): the '
            'full-access profile would be materially incomplete. The '
            '--onniscent run is aborted; retry (check the connection and '
            '--io-threads-number).'
            % (len(failed_describe), len(field_scope),
               int(_MAX_DESCRIBE_FAIL_RATIO * 100)))

    described_fields = {}
    for o in field_scope:
        d = descs.get(o)
        if d is None:
            continue
        flds = d.get('fields') or []
        if any('permissionable' in f for f in flds):
            names = {str(f['name']) for f in flds
                     if f.get('name') and f.get('permissionable')}
        else:
            names = {str(f['name']) for f in flds if f.get('name')}
        described_fields[o] = names - _NON_PERMISSIONABLE_FIELDS
        caps = object_caps_from_describe(d, sharing.get(o))
        if caps:
            info['object_caps'][o] = caps

    # ---------- FieldDefinition: cross-check + fallback ----------
    def _fields_chunk(chunk):
        in_clause = ', '.join("'%s'" % o.replace("'", "\\'") for o in chunk)
        recs, err = tooling_query(
            sf, org,
            'SELECT QualifiedApiName, EntityDefinition.QualifiedApiName '
            'FROM FieldDefinition '
            'WHERE EntityDefinition.QualifiedApiName IN (%s)' % in_clause)
        if recs is None:
            _log('FieldDefinition chunk failed: %s' % (err or 'unknown error'))
            return None
        out = []
        for r in recs:
            entity = r.get('EntityDefinition') or {}
            entity = entity.get('QualifiedApiName') if isinstance(entity, dict) else None
            field = r.get('QualifiedApiName')
            if (entity and field and field not in _NON_PERMISSIONABLE_FIELDS):
                out.append((entity, field))
        return out

    chunks = [field_scope[i:i + _ENTITY_CHUNK]
              for i in range(0, len(field_scope), _ENTITY_CHUNK)]
    field_results = _parallel_map(
        [(lambda c=c: _fields_chunk(c)) for c in chunks], io_threads,
        on_error=lambda i, e: _log('FieldDefinition chunk %d raised: %s'
                                   % (i, e)))
    fd_by_obj = {}
    fd_failed_chunks = 0
    for chunk, res in zip(chunks, field_results):
        if res is None:
            fd_failed_chunks += 1
            continue
        for o in chunk:
            fd_by_obj.setdefault(o, set())
        for entity, field in res:
            fd_by_obj.setdefault(entity, set()).add(field)

    field_names = []
    fd_only = 0
    describe_only = 0
    fallback_objs = []
    no_source = []
    mirrors = set()
    describe_not_fd = {}
    not_fp_pick = []
    acc_d = descs.get('Account')
    if acc_d is not None and 'Account' in described_fields and any(
            f.get('name') == 'PersonContactId'
            for f in acc_d.get('fields') or []):
        con_d = descs.get('Contact')
        con_names = None
        if con_d is not None:
            con_names = {str(f['name']) for f in con_d.get('fields') or []
                         if f.get('name')}
        mirrors = person_mirror_fields(described_fields['Account'],
                                       con_names)
    for o in field_scope:
        if fp_pick is not None and o not in fp_pick:
            if o in described_fields or o in fd_by_obj:
                not_fp_pick.append(o)
            continue
        if o in described_fields:
            # Describe AND FieldDefinition must agree (R12): describe-only
            # fields (e.g. compound address components) are rejected by the
            # deploy.
            names = described_fields[o]
            fd = fd_by_obj.get(o)
            if fd is not None:
                fd_only += len(fd - names)
                describe_only += len(names - fd)
                if names - fd:
                    describe_not_fd[o] = sorted(names - fd)
                names = names & fd
            if o == 'Account' and mirrors:
                names = names - mirrors
        elif o in fd_by_obj:
            names = fd_by_obj[o]
            fallback_objs.append(o)
        else:
            no_source.append(o)
            continue
        field_names.extend('%s.%s' % (o, f) for f in names)
    _log('field sources: describe primary for %d object(s); FieldDefinition '
         'cross-check: %d field(s) only in FieldDefinition (not granted: not '
         'permissionable per describe), %d only in describe (not granted: not in FieldDefinition); '
         'FieldDefinition fallback for %d object(s)'
         % (len(described_fields), fd_only, describe_only,
            len(fallback_objs)))
    info['skipped_unconfirmed_fields'] = sorted(
        '%s.%s' % (o, f) for o, fs in describe_not_fd.items() for f in fs)
    info['skipped_person_mirrors'] = sorted('Account.%s' % f for f in mirrors)
    info['skipped_not_picklist_field_objects'] = sorted(not_fp_pick)
    if mirrors:
        _log('Person Account mirrors not granted on Account: %d field(s)'
             % len(mirrors))
    if not_fp_pick:
        _log('%d object(s) not in the FieldPermissions picklist: no new '
             'fieldPermissions' % len(not_fp_pick))
    if fd_failed_chunks:
        _log('FieldDefinition: %d chunk(s) failed' % fd_failed_chunks)
    if fallback_objs:
        info['incomplete'].append(
            'describe failed for %d object(s): their fields come from '
            'FieldDefinition, unfiltered (%s)'
            % (len(fallback_objs), ', '.join(fallback_objs[:5])))
    if no_source:
        info['incomplete'].append(
            'NO field source (describe and FieldDefinition both failed) for '
            '%d object(s), fieldPermissions NOT granted for: %s'
            % (len(no_source), ', '.join(no_source[:10])))
        _log('INCOMPLETE: no field source for %d object(s)' % len(no_source))
    _add('fieldPermissions', field_names)
    _log('fieldPermissions: %d field(s)' % len(field_names))

    # ---------- userPermissions (PermissionSet schema) ----------
    # readMetadata does not return the standard admin Profile, so the
    # universe is the org's own PermissionSet schema: every `PermissionsXxx`
    # legacy field maps to a userPermission `Xxx`, EXCEPT the restrictive /
    # forcing ones (is_restrictive_permission). The one field the deploy
    # does not accept as a userPermission is dropped by the targeted heal.
    desc, derr = describe_object(sf, org, 'PermissionSet')
    if desc is None:
        _log('userPermissions skipped: %s' % (derr or 'unknown error'))
        info['incomplete'].append(
            'userPermissions skipped (PermissionSet describe failed: %s)'
            % (derr or 'unknown error'))
    else:
        labels = _labels_from_describe(desc)
        if labels:
            _PERM_LABEL_CACHE[(sf, org)] = labels
        perms = [f['name'][11:] for f in desc.get('fields', [])
                 if str(f.get('name', '')).startswith('Permissions')]
        restrictive = sorted(p for p in perms if is_restrictive_permission(p))
        perms = [p for p in perms if not is_restrictive_permission(p)]
        if license_name:
            pfields = ['Permissions' + p for p in perms]
            proven, perr = proven_user_permissions(sf, org, license_name,
                                                   pfields)
            if proven is None:
                _log('userPermission license proof unavailable: %s' % perr)
                info['incomplete'].append(
                    'userPermissions not proven for the license (%s): all '
                    'non-restrictive permissions granted' % perr)
            else:
                unproven = sorted(p for p in perms if p not in proven)
                info['skipped_unproven'] = unproven
                info['license_name'] = license_name
                perms = [p for p in perms if p in proven]
                _log('userPermissions proven for license %s: %d '
                     '(%d not proven, skipped)'
                     % (license_name, len(perms), len(unproven)))
        info['skipped_restrictive'] = sorted(
            set(info['skipped_restrictive']) | set(restrictive))
        _add('userPermissions', perms)
        _log('userPermissions: %d permission(s) from the PermissionSet schema '
             '(%d restrictive skipped)' % (len(perms), len(restrictive)))

    return {section: sorted(names) for section, names in universe.items()}


def _ensure_profile_defaults(root):
    """Post-grant deployability pass, in place:

    * every object whose recordTypeVisibilities have at least one visible
      entry but NO default gets ``default=true`` on the first visible entry
      (sorted by record type) - a Profile deploy rejects visible record
      types without a default;
    * the profile gets ``default=true`` on its first visible standard application (Sales/Service
      first, else alphabetical)
      when no application is the default - a Profile deploy requires one.

    Existing defaults are never touched. Returns ``(rt_defaults, app)`` where
    ``app`` is the synthesized default application (or None).
    """
    rt_defaults = 0
    by_obj = {}
    for el in root:
        if el.tag != M + 'recordTypeVisibilities':
            continue
        rt = (el.findtext(M + 'recordType') or '').strip()
        if '.' not in rt:
            continue
        by_obj.setdefault(rt.split('.', 1)[0], []).append(el)
    for obj, els in by_obj.items():
        if any((e.findtext(M + 'default') or '').strip() == 'true' for e in els):
            continue
        visible = sorted(
            (e for e in els
             if (e.findtext(M + 'visible') or '').strip() == 'true'),
            key=lambda e: (e.findtext(M + 'recordType') or '').strip())
        if not visible:
            continue
        d = visible[0].find(M + 'default')
        if d is None:
            d = etree.SubElement(visible[0], M + 'default')
        d.text = 'true'
        rt_defaults += 1

    app = None
    apps = [el for el in root if el.tag == M + 'applicationVisibilities']
    if apps and not any(
            (e.findtext(M + 'default') or '').strip() == 'true' for e in apps):
        def _app_rank(e):
            name = (e.findtext(M + 'application') or '').strip()
            vis = (e.findtext(M + 'visible') or '').strip() == 'true'
            if name in _PREFERRED_DEFAULT_APPS:
                tier = _PREFERRED_DEFAULT_APPS.index(name)
            elif name.startswith('standard__'):
                tier = len(_PREFERRED_DEFAULT_APPS)
            else:
                tier = len(_PREFERRED_DEFAULT_APPS) + 1
            return (0 if vis else 1, tier, name)

        first = sorted(apps, key=_app_rank)[0]
        d = first.find(M + 'default')
        if d is None:
            d = etree.SubElement(first, M + 'default')
        d.text = 'true'
        app = (first.findtext(M + 'application') or '').strip()
    return rt_defaults, app


def grant_missing(profile_path, universe, ignore=None, object_caps=None,
                  standard_profile=False, info=None):
    """Append a full-access entry for every universe element the profile does
    not declare. Returns ``(xml_bytes, granted_by_section, synthesized,
    defaults)`` where ``synthesized`` is the number of default record types
    created for objects that had no recordTypeVisibilities entry at all, and
    ``defaults`` is ``{'rt_defaults': n, 'default_app': name_or_None}`` from
    the post-grant deployability pass.

    Restrictive userPermissions are never granted
    (``is_restrictive_permission``; recorded in ``info['skipped_restrictive']``)
    and neither is ANY userPermission on a standard profile
    (``standard_profile=True``: the platform locks most of them; the count is
    recorded in ``info['standard_skipped_grants']``). ``object_caps`` lowers
    the objectPermissions flags an object cannot carry."""
    if info is None:
        info = {}
    root = etree.parse(profile_path).getroot()
    existing = {}
    last_index = {}
    for i, el in enumerate(root):
        section = el.tag.split('}')[-1]
        if section not in _ON_VALUES:
            continue
        key_child = MERGE_TABLE[section][0]
        key = (el.findtext(M + key_child) or '').strip()
        existing.setdefault(section, set()).add(key)
        last_index[section] = i

    pending = {}
    synthesized = 0
    synthesized_objs = set()
    skipped_restrictive = set(info.get('skipped_restrictive') or ())
    standard_skipped = 0
    std_objs_skipped = set(info.get('standard_objects_skipped') or ())
    existing_rt_objs = {k.split('.', 1)[0]
                        for k in existing.get('recordTypeVisibilities', ())}
    for section in _SECTION_TAIL_ORDER:
        if section not in universe:
            continue
        adds = []
        for name in universe[section]:
            if name in existing.get(section, ()):
                continue
            if section == 'userPermissions':
                if is_restrictive_permission(name):
                    skipped_restrictive.add(name)
                    continue
                if standard_profile:
                    standard_skipped += 1
                    continue
            elif (section == 'objectPermissions' and standard_profile
                    and '__' not in name):
                std_objs_skipped.add(name)
                continue
            flags = None
            if section == 'objectPermissions' and object_caps:
                flags = object_flags(object_caps.get(name))
            el = _on_element(section, name, flags)
            if ignore and _element_ignored(el, section, ignore):
                continue
            if section == 'recordTypeVisibilities':
                obj = name.split('.', 1)[0]
                if obj not in existing_rt_objs and obj not in synthesized_objs:
                    # First granted record type for an object with no
                    # existing entry: synthesize default=true (a Profile
                    # deploy fails without a default record type). Existing
                    # defaults are never touched.
                    d = etree.Element(M + 'default')
                    d.text = 'true'
                    el.insert(1, d)
                    synthesized += 1
                    synthesized_objs.add(obj)
            adds.append(el)
        if adds:
            pending[section] = adds

    info['skipped_restrictive'] = sorted(skipped_restrictive)
    info['standard_skipped_grants'] = standard_skipped
    info['standard_objects_skipped'] = sorted(std_objs_skipped)

    if not pending:
        rt_defaults, app = _ensure_profile_defaults(root)
        return (tostring_xml(root), {}, 0,
                {'rt_defaults': rt_defaults, 'default_app': app})

    counts = {s: len(v) for s, v in pending.items()}
    new_root = etree.Element(root.tag, nsmap=root.nsmap)
    for i, el in enumerate(root):
        new_root.append(deepcopy(el))
        section = el.tag.split('}')[-1]
        if last_index.get(section) == i and section in pending:
            for on_el in pending.pop(section):
                new_root.append(on_el)
    for section in _SECTION_TAIL_ORDER:
        if section in pending:
            for on_el in pending.pop(section):
                new_root.append(on_el)
    for section in list(pending):  # safety net
        for on_el in pending[section]:
            new_root.append(on_el)
    etree.indent(new_root, space='    ')
    rt_defaults, app = _ensure_profile_defaults(new_root)
    return (tostring_xml(new_root), counts, synthesized,
            {'rt_defaults': rt_defaults, 'default_app': app})


def _parse_error_section(problem, profile_path=None, line=None):
    """Profile section a structural deploy error points at, or None."""
    m = _INVALID_ELEMENT_RE.search(problem)
    if m:
        elem, typ = m.group(1), m.group(2)
        if typ == 'Profile':
            return elem if (elem in _ON_VALUES or elem in MERGE_TABLE
                            or elem in _PROFILE_SINGLETONS) else None
        return _PARSE_TYPE_SECTION.get(typ)
    m = _INVALID_ENUM_RE.search(problem)
    if m:
        value, enum = m.group(1), m.group(2)
        if enum in _PARSE_ENUM_SECTION:
            return _PARSE_ENUM_SECTION[enum]
        if profile_path and line:
            try:
                root = etree.parse(profile_path).getroot()
            except Exception:
                return None
            for el in root:
                if getattr(el, 'sourceline', None) == line:
                    sec = el.tag.split('}')[-1]
                    return sec if sec in _ON_VALUES else None
        if profile_path:
            # unique section holding the offending value, else unknown
            try:
                root = etree.parse(profile_path).getroot()
            except Exception:
                return None
            found = {el.tag.split('}')[-1] for el in root
                     if el.tag.split('}')[-1] in _ON_VALUES
                     and any((c.text or '').strip() == value for c in el)}
            if len(found) == 1:
                return found.pop()
    return None


def revert_sections(path, original_path, sections):
    """Put every entry of the given Profile `sections` back to the state of
    `original_path` (entries added since are removed, original entries are
    restored), in place. Returns the removed ``(section, key)`` list: the
    entries that were NOT in the original."""
    root = etree.parse(path).getroot()
    original = []
    if original_path and os.path.exists(original_path):
        original = list(etree.parse(original_path).getroot())
    orig_keys = {}
    for el in original:
        sec = el.tag.split('}')[-1]
        if sec in sections and sec in MERGE_TABLE:
            orig_keys.setdefault(sec, set()).add(_entry_key(sec, el))
    removed = []
    new_root = etree.Element(root.tag, nsmap=root.nsmap)
    done = set()

    def _restore(sec):
        for oel in original:
            if oel.tag.split('}')[-1] == sec:
                new_root.append(deepcopy(oel))
        done.add(sec)

    for el in root:
        sec = el.tag.split('}')[-1]
        if sec not in sections:
            new_root.append(deepcopy(el))
            continue
        if sec not in done:
            _restore(sec)
        if sec in MERGE_TABLE:
            key = _entry_key(sec, el)
            if key not in orig_keys.get(sec, set()):
                removed.append(key)
    for sec in sorted(sections):
        if sec not in done:
            _restore(sec)
    etree.indent(new_root, space='    ')
    with open(path, 'wb') as f:
        f.write(tostring_xml(new_root))
    return removed


def plan_heal(component_failures, sf=None, org=None, profile_path=None,
              blocked=None, groups=None):
    """Classify raw deploy component failures into a heal plan (dict):

    * ``hard`` - ``(section, child, mode, member)`` removals for entries that
      do not exist / are invalid in the org (always dropped);
    * ``soft`` - same shape, for entries the deploy refuses to MODIFY (standard
      profile locks, unsatisfiable permission dependencies): an entry that was
      in the retrieved profile goes back to its ORIGINAL value, anything else
      is dropped;
    * ``lower`` - ``(section, key, flag)``: set an objectPermissions flag to
      false (dependency on a flag the object cannot carry);
    * ``enable`` - userPermissions names to switch ON (a missing prerequisite
      that exists and is not restrictive);
    * ``fix_default_app`` - bool ("can't remove the only default app");
    * ``parse_errors`` / ``unmapped`` - messages the heal cannot act on.

    ``sf``/``org``/``profile_path`` enable the label -> API-name mapping (the
    deploy names permissions by LABEL) and the reported line number lookup.
    ``blocked`` is the set of userPermissions the heal already dropped, never
    re-added as a prerequisite (prevents add/drop cycles). ``groups`` maps a
    group name to a set of derived / unproven fieldPermissions members
    (``Obj.Field``): when one member is rejected the WHOLE group is dropped
    in the same round (``plan['group_drops']`` lists the group names)."""
    blocked = blocked or set()
    groups = groups or {}
    plan = {'hard': set(), 'soft': set(), 'lower': set(), 'enable': set(),
            'fix_default_app': False, 'parse_errors': [], 'unmapped': [],
            'revert_sections': set(), 'group_drops': []}
    labels = None

    def _labels():
        nonlocal labels
        if labels is None:
            labels = _user_permission_label_map(sf, org) if (sf and org) else {}
        return labels

    for f in component_failures:
        problem = str((f or {}).get('problem', '') or '')
        line = (f or {}).get('lineNumber')
        line = line if isinstance(line, int) and line > 0 else None
        rr = resolve_error(problem)
        if not rr:
            mm = _NO_ELEMENT_RE.search(problem)
            if mm and mm.group(1) in BLOCK_MAP:
                rr = (mm.group(1), mm.group(2))
        if rr:
            typ, member = rr
            if typ in ('CustomField', 'StandardField'):
                plan['hard'].add(('fieldPermissions', 'field', 'exact', member))
                continue
            for section, child, mode in BLOCK_MAP.get(typ, []):
                plan['hard'].add((section, child, mode, member))
            if typ in ('CustomObject', 'StandardObject'):
                # everything else the profile says about a missing object
                plan['hard'].add(('fieldPermissions', 'field', 'prefix', member))
                plan['hard'].add(('recordTypeVisibilities', 'recordType',
                                  'prefix', member))
                plan['hard'].add(('tabVisibilities', 'tab', 'exact', member))
                plan['hard'].add(('tabVisibilities', 'tab', 'exact',
                                  'standard-' + member))
            continue
        m = _STANDARD_PROFILE_RES.search(problem)
        if m:
            label = m.group(1).strip()
            api = _labels().get(label)
            if not api and profile_path and line:
                api = _user_permission_at_line(profile_path, line)
            if api:
                plan['soft'].add(('userPermissions', 'name', 'exact', api))
            else:
                plan['unmapped'].append(problem)
            continue
        m = _INVALID_FIELD_PERM_RE.search(problem)
        if m:
            fld = m.group(2).strip().rstrip('.')
            plan['hard'].add(('fieldPermissions', 'field', 'exact', fld))
            for gname, members in sorted(groups.items()):
                if fld in members:
                    for g in sorted(members):
                        plan['hard'].add(('fieldPermissions', 'field',
                                          'exact', g))
                    plan['group_drops'].append(gname)
            continue
        m = _LICENSE_PERM_RE.search(problem)
        if m:
            plan['hard'].add(('userPermissions', 'name', 'exact',
                              m.group(1)))
            continue
        m = None
        for pat in _EXTRA_PROBLEM_RES:
            m = pat.search(problem)
            if m:
                break
        if m:
            if 'required field' in problem:
                plan['hard'].add(('fieldPermissions', 'field', 'exact',
                                  m.group(1)))
            else:
                plan['hard'].add(('userPermissions', 'name', 'exact',
                                  m.group(1)))
            continue
        if _DEFAULT_APP_RE.search(problem):
            plan['fix_default_app'] = True
            continue
        m = _DEPENDS_RE.search(problem)
        if m:
            if not _plan_dependency(plan, m.group('dep').strip(),
                                    m.group('req'), line, profile_path,
                                    _labels, blocked):
                plan['unmapped'].append(problem)
            continue
        sec = _parse_error_section(problem, profile_path, line)
        if sec:
            plan['revert_sections'].add(sec)
            continue
        if _PARSE_ERROR_RE.search(problem):
            plan['parse_errors'].append(problem)
            continue
        if problem:
            plan['unmapped'].append(problem)
    return plan


def _plan_dependency(plan, dep_label, req_text, line, profile_path, labels,
                     blocked):
    """Resolve one "Permission <dep> depends on <req>" failure into `plan`.
    Returns False when the dependent entry cannot be identified."""
    section = key = None
    if profile_path and line:
        section, key = _element_at_line(profile_path, line)
    if section == 'objectPermissions' and key:
        for prefix, flag in _OBJECT_FLAG_LABELS:
            if dep_label.startswith(prefix):
                plan['lower'].add(('objectPermissions', key, flag))
                return True
        return False
    perm_labels = labels()
    dep_api = key if section == 'userPermissions' else perm_labels.get(dep_label)
    if not dep_api:
        return False
    reqs = [r.strip() for r in re.split(r',|\band\b', req_text) if r.strip()]
    apis = [perm_labels.get(r) for r in reqs]
    can_add = (bool(apis) and all(
        a and not is_restrictive_permission(a) and a not in blocked
        for a in apis))
    if can_add:
        plan['enable'].update(apis)
    else:
        # prerequisite unknown / restrictive / already dropped: lower the
        # dependent (restored to its original value when it had one)
        plan['soft'].add(('userPermissions', 'name', 'exact', dep_api))
    return True


def standard_restore_rules(path, restored):
    """Soft rules covering every userPermissions entry of `path` not yet
    restored (used to give up flipping a standard profile's permissions)."""
    rules = set()
    for el in etree.parse(path).getroot():
        if el.tag == M + 'userPermissions':
            name = (el.findtext(M + 'name') or '').strip()
            if name and ('userPermissions', name) not in restored:
                rules.add(('userPermissions', 'name', 'exact', name))
    return rules


def entry_removals_from_failures(component_failures, sf=None, org=None,
                                 profile_path=None):
    """Map raw deploy component failures to ``(section, child, mode, member)``
    removals (the ``hard`` + ``soft`` parts of ``plan_heal``). Returns a set of
    4-tuples; empty when no failure is entry-level."""
    plan = plan_heal(component_failures, sf, org, profile_path)
    return plan['hard'] | plan['soft']


def _entry_key(section, el):
    return (section, (el.findtext(M + MERGE_TABLE[section][0]) or '').strip())


def apply_heal_actions(path, original_path, plan, restored, blocked):
    """Apply a ``plan_heal`` plan to the profile at `path`, in place.

    * ``hard`` removals drop the entries;
    * ``soft`` removals put an entry that exists in `original_path` back to
      its ORIGINAL value (once - tracked in `restored`; a second rejection
      drops it) and drop everything else;
    * ``lower`` clears objectPermissions flags, ``enable`` switches
      userPermissions ON (appending the entry when missing), the default-app
      fix makes sure the profile has a visible default application.

    `restored` / `blocked` are shared across rounds (mutated). Returns a stats
    dict ``{'removed': [(section, key)], 'restored': n, 'lowered': n,
    'enabled': n, 'defaults': n}``; the file is rewritten only when something
    changed."""
    root = etree.parse(path).getroot()
    original = {}
    if original_path and os.path.exists(original_path):
        for el in etree.parse(original_path).getroot():
            section = el.tag.split('}')[-1]
            if section in _ON_VALUES:
                original[_entry_key(section, el)] = el

    def _hit(el, section, rules):
        for sec, child, mode, member in rules:
            if sec != section:
                continue
            ce = el.find(M + child)
            val = (ce.text or '').strip() if ce is not None else ''
            if ((mode == 'exact' and val == member)
                    or (mode == 'prefix' and val.startswith(member + '.'))):
                return True
        return False

    stats = {'removed': [], 'restored': 0, 'lowered': 0, 'enabled': 0,
             'defaults': 0}
    new_root = etree.Element(root.tag, nsmap=root.nsmap)
    for el in root:
        section = el.tag.split('}')[-1]
        if section in _ON_VALUES and _hit(el, section, plan['hard']):
            key = _entry_key(section, el)
            stats['removed'].append(key)
            if section == 'userPermissions':
                blocked.add(key[1])
            continue
        if section in _ON_VALUES and _hit(el, section, plan['soft']):
            key = _entry_key(section, el)
            orig = original.get(key)
            if orig is not None and key not in restored:
                restored.add(key)
                new_root.append(deepcopy(orig))
                stats['restored'] += 1
            else:
                stats['removed'].append(key)
                if section == 'userPermissions':
                    blocked.add(key[1])
            continue
        new_root.append(deepcopy(el))

    for section, key, flag in sorted(plan['lower']):
        for el in new_root:
            if el.tag.split('}')[-1] != section \
                    or _entry_key(section, el)[1] != key:
                continue
            ce = el.find(M + flag)
            if ce is None:
                ce = etree.SubElement(el, M + flag)
            if (ce.text or '').strip() != 'false':
                ce.text = 'false'
                stats['lowered'] += 1

    for name in sorted(plan['enable']):
        found = None
        for el in new_root:
            if el.tag == M + 'userPermissions' \
                    and (el.findtext(M + 'name') or '').strip() == name:
                found = el
                break
        if found is None:
            new_root.append(_on_element('userPermissions', name))
            stats['enabled'] += 1
        else:
            ce = found.find(M + 'enabled')
            if ce is None:
                ce = etree.SubElement(found, M + 'enabled')
            if (ce.text or '').strip() != 'true':
                ce.text = 'true'
                stats['enabled'] += 1

    if plan['fix_default_app'] or stats['removed'] or stats['restored']:
        apps = [e for e in new_root if e.tag == M + 'applicationVisibilities']
        before = [(e.findtext(M + 'default'), e.findtext(M + 'visible'))
                  for e in apps]
        for e in apps:
            if (e.findtext(M + 'default') or '').strip() == 'true':
                v = e.find(M + 'visible')
                if v is None:
                    v = etree.SubElement(e, M + 'visible')
                v.text = 'true'
        rt_def, app = _ensure_profile_defaults(new_root)
        after = [(e.findtext(M + 'default'), e.findtext(M + 'visible'))
                 for e in apps]
        if before != after or rt_def:
            stats['defaults'] += 1

    changed = (stats['removed'] or stats['restored'] or stats['lowered']
               or stats['enabled'] or stats['defaults'])
    if changed:
        etree.indent(new_root, space='    ')
        with open(path, 'wb') as f:
            f.write(tostring_xml(new_root))
    return stats


def strip_flagged_entries(path, removals):
    """Remove the dry-run-flagged entries from a profile, in place (single
    rewrite). ``removals`` is a set of ``(section, child, mode, member)``
    tuples. Returns the removed count."""
    root = etree.parse(path).getroot()
    by_section = {}
    for section, child, mode, member in removals:
        by_section.setdefault((section, child), []).append((mode, member))
    kept = []
    removed = 0
    for el in root:
        section = el.tag.split('}')[-1]
        drop_el = False
        for (sec, child), pairs in by_section.items():
            if sec != section:
                continue
            ce = el.find(M + child)
            val = (ce.text or '').strip() if ce is not None else ''
            for mode, member in pairs:
                if ((mode == 'exact' and val == member)
                        or (mode == 'prefix' and val.startswith(member + '.'))):
                    drop_el = True
                    break
            if drop_el:
                break
        if drop_el:
            removed += 1
        else:
            kept.append(el)
    if not removed:
        return 0
    new_root = etree.Element(root.tag, nsmap=root.nsmap)
    for el in kept:
        new_root.append(deepcopy(el))
    etree.indent(new_root, space='    ')
    with open(path, 'wb') as f:
        f.write(tostring_xml(new_root))
    return removed


def write_onniscent_wic(path, flipped, granted, dropped, normalized,
                        already_on, synthesized, dest_env,
                        created_from_scratch=False, rt_defaults=0,
                        default_app=None, extra=None):
    """Write the onniscent what-is-changed report: FLIPPED (turned ON),
    GRANTED (added ON), DROPPED (rejected by the deploy, removed),
    NORMALIZED (read-only fields rewritten to editable=false), ALREADY ON
    and SYNTHESIZED DEFAULTS. Per-section counts for the first two, full
    member list for the dropped ones. ``created_from_scratch`` marks a run
    whose destination profile did not exist (the deploy creates it).
    ``rt_defaults``/``default_app`` record the deployability defaults added
    by the grant pass. Returns the path."""
    total_flipped = sum(flipped.values())
    total_granted = sum(granted.values())
    lines = [
        'WHAT IS CHANGED - onniscent (destination: %s)' % dest_env,
        '=' * 78,
        '',
    ]
    if created_from_scratch:
        lines += [
            'The destination profile did not exist: it was CREATED FROM',
            'SCRATCH (empty profile + full-access grants).',
            '',
        ]
    lines += [
        'The profile was brought to FULL access. Every permission entry',
        'already present was turned ON (FLIPPED); every org element missing',
        'from the profile was added ON (GRANTED); entries the deploy rejected',
        'were removed (DROPPED). Entries already at full access are untouched.',
        'The org was NOT modified unless --deploy-on-success was given.',
        '',
        'FLIPPED (turned ON): %d' % total_flipped,
        '',
    ]
    for section in sorted(flipped):
        lines.append('  %s: %d' % (section, flipped[section]))
    lines.append('')
    lines.append('GRANTED (added ON): %d' % total_granted)
    if granted:
        lines.append('')
        for section in sorted(granted):
            lines.append('  %s: %d' % (section, granted[section]))
    lines.append('')
    lines.append('DROPPED (rejected by the deploy, removed): %d' % len(dropped))
    if dropped:
        lines.append('')
        for section, member in dropped:
            lines.append('  %s: %s' % (section, member))
    lines.append('')
    lines.append('NORMALIZED (read-only fields rewritten to editable=false): %d'
                 % normalized)
    lines.append('')
    lines.append('ALREADY ON: %d' % already_on)
    if synthesized:
        lines.append('')
        lines.append('SYNTHESIZED DEFAULTS: %d' % synthesized)
        lines.append('  (first granted record type per object with no existing')
        lines.append('  entry, so the Profile stays deployable)')
    if rt_defaults:
        lines.append('')
        lines.append('DEFAULT RECORD TYPES ADDED: %d' % rt_defaults)
        lines.append('  (objects whose record types became visible with no')
        lines.append('  default; the first visible record type was chosen)')
    if default_app:
        lines.append('')
        lines.append('DEFAULT APP SET: %s' % default_app)
        lines.append('  (the profile had no default application)')
    extra = extra or {}
    if extra.get('standard_profile'):
        lines += ['', 'STANDARD PROFILE: userPermissions were NOT granted',
                  '  (only already-present ones were flipped); skipped '
                  'grants: %d' % extra.get('standard_skipped_grants', 0)]
    if extra.get('skipped_restrictive'):
        lines += ['', 'SKIPPED (restrictive): %d'
                  % len(extra['skipped_restrictive']),
                  '  (permissions that restrict or force; never turned ON, '
                  'existing value untouched)']
        lines += ['  %s' % n for n in extra['skipped_restrictive']]
    for key, title, note in (
            ('standard_objects_skipped',
             'SKIPPED (standard objects on a standard profile)',
             'Metadata API: editing standard objects on standard profiles is '
             'disabled (API 50.0+)'),
            ('skipped_not_picklist_objects',
             'SKIPPED (object not in the ObjectPermissions picklist)',
             'not granted: the platform does not accept them'),
            ('skipped_not_picklist_field_objects',
             'SKIPPED (object not in the FieldPermissions picklist)',
             'no new fieldPermissions granted'),
            ('skipped_unconfirmed_fields',
             'SKIPPED (field not confirmed by FieldDefinition)',
             'permissionable per describe only (e.g. compound components)'),
            ('skipped_person_mirrors',
             'SKIPPED (Person Account mirror on Account)',
             'field-level security lives on the Contact field'),
            ('skipped_unproven',
             'SKIPPED (not proven for the license)',
             'userPermissions no profile of license %s carries'
             % extra.get('license_name'))):
        vals = extra.get(key) or []
        if vals:
            lines += ['', '%s: %d' % (title, len(vals)), '  (%s)' % note]
            lines += ['  %s' % n for n in vals[:200]]
            if len(vals) > 200:
                lines.append('  ... (%d more)' % (len(vals) - 200))
    if extra.get('reverted'):
        lines += ['', 'REVERTED (parse error): %d section(s) put back to the '
                  'original state' % len(extra['reverted'])]
        lines += ['  %s' % n for n in extra['reverted']]
    if extra.get('restored'):
        lines += ['', 'RESTORED (rejected after the flip, back to the '
                  'original value): %d' % len(extra['restored'])]
        lines += ['  %s: %s' % k for k in sorted(extra['restored'])]
    if extra.get('lowered'):
        lines += ['', 'LOWERED (flags the object cannot carry): %d'
                  % extra['lowered']]
    if extra.get('excluded_objects'):
        lines += ['', 'EXCLUDED OBJECTS (not permissionable): %d'
                  % len(extra['excluded_objects'])]
        lines += ['  %s' % n for n in extra['excluded_objects']]
    if extra.get('incomplete'):
        lines += ['', 'INCOMPLETE:']
        lines += ['  %s' % n for n in extra['incomplete']]
    lines.append('')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines).rstrip() + '\n')
    return path
