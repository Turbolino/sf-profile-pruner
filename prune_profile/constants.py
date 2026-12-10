# -*- coding: utf-8 -*-
"""Package-level constants for Profile Pruner.

Identity/version, the ASCII banner, the Salesforce metadata namespace and the
error-type -> (block, child, mode) mapping that drives the pruning. Kept free
of I/O so every other module can import it without side effects.
"""

__version__ = '2.24.10'
__author__ = "Lorenzo D'Aleo"
__email__ = 'turbolino.dev@proton.me'
AUTHOR_NOTE = "Made with <3 by %s (%s)" % (__author__, __email__)

DISCLAIMER = ("This software is unofficial and is written under the AGPL-3.0 "
              "license; use at your own risk.")
COPYLEFT = "(ɔ) All Right Reversed!"

# The `--tell-me-a-story` easter egg. Intentionally undocumented (it never
# appears in CHANGELOG.md): a love letter to free software. Algorithms belong
# to everyone, so the code that expresses them should never be fenced off.
STORY = (
    "When you were little, you probably found yourself unable to open a jar of "
    "jam. Then your mum came along and taught you that if you hold it under hot "
    "water, the lid expands and the jar becomes easier to open. Your mother had "
    "just shared an algorithm with you: a sequence of steps that takes you from "
    "state A to state B — or, more simply, that helps you reach a goal. Now "
    "imagine someone claiming rights over that algorithm, making it usable only "
    "for a fee or, worse, keeping it all to themselves. That is intellectual "
    "property: a concept that, applied to code, makes no sense at all. Code is "
    "the language through which the computer understands and runs algorithms, "
    "and for that very reason it should never be subject to copyright. Let that "
    "sink in."
)

APP_NAME = 'Profile Pruner'

BANNER = '''
 █████████  ███████████    ███████████                        ██████   ███  ████
 ███░░░░░███░░███░░░░░░█   ░░███░░░░░███                      ███░░███ ░░░  ░░███
░███    ░░░  ░███   █ ░     ░███    ░███ ████████   ██████   ░███ ░░░  ████  ░███   ██████
░░█████████  ░███████       ░██████████ ░░███░░███ ███░░███ ███████   ░░███  ░███  ███░░███
 ░░░░░░░░███ ░███░░░█       ░███░░░░░░   ░███ ░░░ ░███ ░███░░░███░     ░███  ░███ ░███████
 ███    ░███ ░███  ░        ░███         ░███     ░███ ░███  ░███      ░███  ░███ ░███░░░
░░█████████  █████          █████        █████    ░░██████   █████     █████ █████░░██████
 ░░░░░░░░░  ░░░░░          ░░░░░        ░░░░░      ░░░░░░   ░░░░░     ░░░░░ ░░░░░  ░░░░░░


               ███████████
              ░░███░░░░░███
               ░███    ░███ ████████  █████ ████ ████████    ██████  ████████
               ░██████████ ░░███░░███░░███ ░███ ░░███░░███  ███░░███░░███░░███
               ░███░░░░░░   ░███ ░░░  ░███ ░███  ░███ ░███ ░███████  ░███ ░░░
               ░███         ░███      ░███ ░███  ░███ ░███ ░███░░░   ░███
               █████        █████     ░░████████ ████ █████░░██████  █████
              ░░░░░        ░░░░░       ░░░░░░░░ ░░░░ ░░░░░  ░░░░░░  ░░░░░
'''

NS = 'http://soap.sforce.com/2006/04/metadata'
M = '{%s}' % NS

TERMINAL_STATUSES = {'Succeeded', 'SucceededPartial', 'Failed', 'Canceled'}

# Error-type -> list of (block, child, mode)
# mode: 'exact' | 'prefix' (X__c.*) | 'suffix' (-X)
#
# The tab-related entries list BOTH ``tabVisibilities`` (Profile) and
# ``tabSettings`` (PermissionSet): the two metadata types name the same
# logical tab section differently, and only the section actually present in the
# XML ever matches (a Profile never has tabSettings, a PermissionSet never has
# tabVisibilities). This keeps the removal engine metadata-type agnostic.
BLOCK_MAP = {
    'CustomField':        [('fieldPermissions', 'field', 'exact')],
    'StandardField':      [('fieldPermissions', 'field', 'exact')],
    'CustomTab':          [
        ('tabVisibilities', 'tab', 'exact'),
        ('tabVisibilities', 'tab', 'prefix'),
        ('tabVisibilities', 'tab', 'suffix'),
        ('tabSettings', 'tab', 'exact'),
        ('tabSettings', 'tab', 'prefix'),
        ('tabSettings', 'tab', 'suffix'),
    ],
    'ApexClass':          [('classAccesses', 'apexClass', 'exact')],
    'ApexPage':           [
        ('pageAccesses', 'apexPage', 'exact'),
        # Visualforce-type login flows also reference an ApexPage.
        ('loginFlows', 'visualForcePage', 'exact'),
    ],
    'CustomApplication':  [('applicationVisibilities', 'application', 'exact')],
    'Flow':               [
        ('flowAccesses', 'flow', 'exact'),
        # VisualWorkflow-type login flows reference the flow by name too.
        ('loginFlows', 'flow', 'exact'),
    ],
    'FlowDefinition':     [
        ('flowAccesses', 'flow', 'exact'),
        # "no FlowDefinition named X found" can come from a login flow whose
        # flow doesn't exist in the target org.
        ('loginFlows', 'flow', 'exact'),
    ],
    'Layout':             [('layoutAssignments', 'layout', 'exact')],
    'RecordType':         [
        ('recordTypeVisibilities', 'recordType', 'exact'),
        ('layoutAssignments', 'recordType', 'exact'),
    ],
    'CustomPermission':   [('customPermissions', 'name', 'exact')],
    'UserPermission':     [('userPermissions', 'name', 'exact')],
    'CustomMetadataType': [('customMetadataTypeAccesses', 'name', 'exact')],
    'StandardTab':        [('tabVisibilities', 'tab', 'exact'),
                           ('tabSettings', 'tab', 'exact')],
    'ExternalDataSource': [('externalDataSourceAccesses', 'externalDataSource', 'exact')],
    'CustomObject':       [
        ('objectPermissions', 'object', 'exact'),
        ('fieldPermissions', 'field', 'prefix'),
        ('customSettingAccesses', 'name', 'exact'),
    ],
    'StandardObject':     [('objectPermissions', 'object', 'exact')],
    'ServicePresenceStatus': [('servicePresenceStatusAccesses', 'servicePresenceStatus', 'exact')],
    'DataCategoryGroup':  [('categoryGroupVisibilities', 'dataCategoryGroup', 'exact')],
    # Newer Profile sections (introduced in API 63.0 / 66.0). The child element
    # name is not yet pinned down by the WSDL, so both variants are listed; a
    # non-matching name is simply never hit.
    'AgentDefinition':    [
        ('agentAccesses', 'agentName', 'exact'),
        ('agentAccesses', 'agent', 'exact'),
    ],
    'GenComputingSummaryDefinition': [
        ('genComputingSummaryDefAccesses', 'configName', 'exact'),
        ('genComputingSummaryDefAccesses', 'name', 'exact'),
        ('genComputingSummaryDefAccesses', 'genComputingSummaryDef', 'exact'),
    ],
}

# ---------------------------------------------------------------------------
# Pre-fetch: enumerate existing org metadata via `sf org list metadata` and
# prune dangling references BEFORE the dry-run loop. Only types whose
# listMetadata enumeration is complete are here.
#
# CustomField / CustomObject / StandardObject are deliberately absent:
# listMetadata does NOT return standard fields/objects (only custom ones), so
# enumerating them would prune every valid standard reference. Those stay
# handled by the per-section dry-run, which is authoritative.
# ---------------------------------------------------------------------------

# metadata-type name (for `sf org list metadata`) -> [(block, child)]
#
# Layout and CustomMetadataType are deliberately NOT here: `list metadata`
# Layout does not enumerate every layout (managed-package layouts are listed
# WITHOUT the namespace prefix and __hd/analytics layouts may be missing
# entirely) and does not enumerate custom metadata types at all. Both are
# checked by engine.prefetch_dangling with dedicated, conservative logic
# (layout-name normalization + EntityDefinition as the existence oracle).
LISTABLE = {
    'ApexClass':          [('classAccesses', 'apexClass')],
    'ApexPage':           [('pageAccesses', 'apexPage'),
                           ('loginFlows', 'visualForcePage')],
    'CustomApplication':  [('applicationVisibilities', 'application')],
    'CustomTab':          [('tabVisibilities', 'tab'),
                           ('tabSettings', 'tab')],
    'CustomPermission':   [('customPermissions', 'name')],
    'ExternalDataSource': [('externalDataSourceAccesses', 'externalDataSource')],
    'Flow':               [('flowAccesses', 'flow'),
                           ('loginFlows', 'flow')],
    'RecordType':         [('recordTypeVisibilities', 'recordType'),
                           ('layoutAssignments', 'recordType')],
    'ServicePresenceStatus': [('servicePresenceStatusAccesses', 'servicePresenceStatus')],
    'DataCategoryGroup':  [('categoryGroupVisibilities', 'dataCategoryGroup')],
    'AgentDefinition':    [('agentAccesses', 'agentName'),
                           ('agentAccesses', 'agent')],
    'GenComputingSummaryDefinition': [('genComputingSummaryDefAccesses', 'configName'),
                                      ('genComputingSummaryDefAccesses', 'name'),
                                      ('genComputingSummaryDefAccesses', 'genComputingSummaryDef')],
}

# The `--metadata-type` name passed to `sf org list metadata` for a LISTABLE
# key. Defaults to the key itself; differs where the Profile section name is
# not the Metadata API type name.
LIST_METADATA_NAME = {
}

# Minimum API version that introduced the corresponding Profile section; the
# type is not fetched below it.
MIN_API = {
    'AgentDefinition': '63.0',
    'GenComputingSummaryDefinition': '66.0',
}

# Types whose members are standard (not custom) metadata. They are removed from
# the profile and recorded in missing_log.txt / report.txt, but are excluded
# from MISSING/package.xml because standard metadata cannot be packaged.
STANDARD_TYPES = frozenset({'StandardObject', 'StandardField', 'StandardTab'})

# Minimum/maximum/default number of entries per chunk. `--batch-size` is clamped
# into [MIN, MAX] (0 = one worker per section, never split): tiny chunks make
# workers restart deploy jobs too often, which trips the Salesforce CLI's per-org
# deploy lock ("Lock file is already being held"); huge chunks make the final
# full-package validation redo too much work at once.
MIN_CHUNK_SIZE = 100
MAX_CHUNK_SIZE = 10000
DEFAULT_BATCH_SIZE = 200

# Concurrency ceiling for the independent, read-only ``sf`` calls that feed the
# run (list metadata, Tooling queries, sobject describe). Kept deliberately low:
# the org rate limit and the per-call ``node`` subprocess cost both blow up past
# a handful of concurrent calls, while the per-org deploy lock is NOT involved
# here (those calls never touch deploy start). 0 or 1 means sequential.
DEFAULT_IO_THREADS = 8
MAX_IO_THREADS = 16

# ---------------------------------------------------------------------------
# Metadata type model (Profile / PermissionSet).
#
# The tool treats Profile and PermissionSet as two concrete shapes of the same
# "permission container": identical permission sections (fieldPermissions,
# objectPermissions, classAccesses, pageAccesses, flowAccesses,
# applicationVisibilities, recordTypeVisibilities, customPermissions, …) plus
# one schema difference — the tab section is ``tabVisibilities`` in a Profile
# and ``tabSettings`` in a PermissionSet (with different visibility values).
# ---------------------------------------------------------------------------
METADATA_TYPES = {
    'Profile': {
        'root': 'Profile',
        'folder': 'profiles',
        'suffix': '.profile-meta.xml',
        'manifest': 'Profile',
    },
    'PermissionSet': {
        'root': 'PermissionSet',
        'folder': 'permissionsets',
        'suffix': '.permissionset-meta.xml',
        'manifest': 'PermissionSet',
    },
}


def meta_root(mdtype):
    """XML root element name for a metadata type."""
    return METADATA_TYPES[mdtype]['root']


def meta_folder(mdtype):
    """Source directory name for a metadata type."""
    return METADATA_TYPES[mdtype]['folder']


def meta_filename(mdtype, name):
    """Source filename for `name` of a metadata type (e.g. ``Admin.profile-meta.xml``)."""
    return name + METADATA_TYPES[mdtype]['suffix']


def meta_manifest(mdtype):
    """Metadata API type name for a package.xml / manifest entry."""
    return METADATA_TYPES[mdtype]['manifest']


def tab_section(mdtype):
    """Tab section name for a metadata type: Profile -> tabVisibilities,
    PermissionSet -> tabSettings."""
    return 'tabSettings' if mdtype == 'PermissionSet' else 'tabVisibilities'


def version_ge(a, b):
    """Compare dotted numeric versions: True if a >= b (missing parts = 0)."""
    def _tup(v):
        out = []
        for part in str(v).split('.'):
            digits = ''.join(ch for ch in part if ch.isdigit())
            out.append(int(digits) if digits else 0)
        return out
    ta, tb = _tup(a), _tup(b)
    while len(ta) < len(tb):
        ta.append(0)
    while len(tb) < len(ta):
        tb.append(0)
    return ta >= tb


def is_standard_api_name(name):
    """True when `name` is a standard (non-custom) Salesforce API name.

    Salesforce convention: custom metadata API names always contain a double
    underscore (`__` — from the namespace and/or a custom suffix like `__c`,
    `__mdt`, `__kav`, `__x`, `__b`, `__e`, `__p`, `__Share`, `__History`), while
    standard names never do. This is the complete criterion, unlike checking
    only `endswith('__c')`, which misses custom metadata types, big/external
    objects, knowledge articles, etc.
    """
    return '__' not in name


# Standard (localized) names of the System Administrator profile, the profile
# every org's admin user carries. The admin check in cli._warn_if_not_admin
# compares case-insensitively against this list and, as a fallback, accepts any
# name containing one of _ADMIN_NAME_TOKENS (custom admin profiles are
# conventionally named after the admin role).
ADMIN_PROFILE_NAMES = (
    'System Administrator',
    'Amministratore di sistema',
    'Administrateur système',
    'Administrateur systeme',
    'Systemadministrator',
    'Administrador del sistema',
    'Administrador do sistema',
    'Administrator systemu',
    'Sistem Yöneticisi',
    'Systeembeheerder',
    'Systemadministratör',
    'Järjestelmänvalvoja',
    'Správce systému',
    'Rendszergazda',
    'Administrator sistem',
    'Διαχειριστής συστήματος',
    'Quản trị viên hệ thống',
    'システム管理者',
    '시스템 관리자',
    '系统管理员',
    '系統管理員',
    'ผู้ดูแลระบบ',
    'מנהל מערכת',
    'مدير النظام',
    'Системный администратор',
)

_ADMIN_NAME_TOKENS = ('admin', 'amministratore', 'administrador', 'administrateur',
                      'администратор', 'админ')


def is_admin_profile(name):
    """True when `name` is (or is conventionally) an administrator profile.

    Exact case-insensitive match against the standard/localized System
    Administrator names first; then a substring fallback for custom admin
    profiles (e.g. "Amministratore LI", "Sales Administrator").
    """
    n = (name or '').strip()
    if not n:
        return False
    low = n.casefold()
    if low in {x.casefold() for x in ADMIN_PROFILE_NAMES}:
        return True
    return any(tok in low for tok in _ADMIN_NAME_TOKENS)


def decode_bytes(data):
    """Decode bytes as UTF-8, falling back to Windows-1252 (ANSI) when the
    bytes are not valid UTF-8.

    The Salesforce CLI (Node.js) writes UTF-8 to its stdout, but on some
    Windows setups a subprocess can emit in the console's ANSI code page
    instead. A lone ``0xE0`` (the byte for ``à`` in cp1252) decoded as UTF-8
    with ``errors='replace'`` becomes the Unicode REPLACEMENT CHARACTER ``�``
    (U+FFFD), silently corrupting accented metadata names (e.g. layout names
    such as "specialità" / "attività"). Strict UTF-8 first, then ANSI fallback,
    keeps ``à`` intact in both cases. Pure function, no I/O.
    """
    if isinstance(data, str):
        return data
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return data.decode('cp1252', 'replace')

