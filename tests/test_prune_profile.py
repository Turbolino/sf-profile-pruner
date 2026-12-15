# -*- coding: utf-8 -*-
"""Unit tests for Profile Pruner (pure functions, no network/org required)."""
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

from lxml import etree

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prune_profile as pp  # noqa: E402
from prune_profile.cli import (_check_for_update, _clamp_batch_size,
                              _connecting_user_license, _empty_profile_xml,
                              _extract_deploy_problems,
                              _heal_from_deploy_failures, _load_align_state,
                              _repair_mangled_argv,
                              _reconfigure_output_encoding,
                              _resume_alignment,
                              _validate_profile_dry_run,
                              _want_banner)  # noqa: E402
from prune_profile.retrieve import profile_json_to_xml  # noqa: E402
from prune_profile.merge import (strip_false_entries,  # noqa: E402
                                 write_prune_what_is_changed)
from prune_profile.repair import _sobject_list, build_universe  # noqa: E402
from prune_profile.sfcli import (is_transient_row_lock,  # noqa: E402
                                 parse_sf_version)
from prune_profile.xmlio import sort_canonical  # noqa: E402

SYNTH = ('<?xml version="1.0" encoding="UTF-8"?>\n'
         '<Profile xmlns="http://soap.sforce.com/2006/04/metadata">\n'
         '    <tabVisibilities><tab>standard-NotARealTab</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
         '    <fieldPermissions><field>Missing__c.Foo__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
         '    <classAccesses><apexClass>NoSuchClass</apexClass><enabled>true</enabled></classAccesses>\n'
         '    <objectPermissions><object>KeepMe__c</object><allowRead>true</allowRead></objectPermissions>\n'
         '</Profile>\n')


def write_text(path, text):
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def read_text(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def tag_names(path):
    tree = pp.etree.parse(path)
    return [c.tag.split('}')[1] for c in tree.getroot()]


class TestSfdxProject(unittest.TestCase):
    def test_minimal_project(self):
        d = tempfile.mkdtemp()
        try:
            pp.write_sfdx_project(d, '68.0')
            self.assertTrue(os.path.isfile(os.path.join(d, 'sfdx-project.json')))
            data = json.loads(read_text(os.path.join(d, 'sfdx-project.json')))
            self.assertEqual(data['packageDirectories'], [{'path': 'force-app', 'default': True}])
            self.assertEqual(data['sourceApiVersion'], '68.0')
            self.assertEqual(sorted(os.listdir(d)), ['sfdx-project.json'])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestBatchRemoval(unittest.TestCase):
    def test_apply_removals_batch(self):
        d = tempfile.mkdtemp()
        try:
            syn = os.path.join(d, 'Synth.profile-meta.xml')
            write_text(syn, SYNTH)
            removals = [
                ('NotARealTab', pp.BLOCK_MAP['CustomTab']),
                ('Missing__c.Foo__c', pp.BLOCK_MAP['CustomField']),
                ('NoSuchClass', pp.BLOCK_MAP['ApexClass']),
            ]
            n = pp.apply_removals_batch(syn, removals)
            self.assertEqual(n, 3)
            names = tag_names(syn)
            for gone in ('tabVisibilities', 'fieldPermissions', 'classAccesses'):
                self.assertNotIn(gone, names)
            self.assertIn('objectPermissions', names)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestReconstruction(unittest.TestCase):
    def test_prepare_work_copy_reapplies_log(self):
        d = tempfile.mkdtemp()
        try:
            errlog = os.path.join(d, 'missing_log.txt')
            write_text(errlog,
                       "1|CustomTab|NotARealTab|You can't edit tab settings for NotARealTab, as it's not a valid tab.\n"
                       '1|CustomField|Missing__c.Foo__c|In field: field - no CustomField named Missing__c.Foo__c found\n'
                       '1|ApexClass|NoSuchClass|In field: apexClass - no ApexClass named NoSuchClass found\n')
            src = os.path.join(d, 'Synth.profile-meta.xml')
            write_text(src, SYNTH)
            work = os.path.join(d, 'force-app', 'main', 'default', 'profiles', 'Synth.profile-meta.xml')
            pp.prepare_work_copy(work, src, errlog, fresh=False)
            names = tag_names(work)
            for gone in ('tabVisibilities', 'fieldPermissions', 'classAccesses'):
                self.assertNotIn(gone, names)
            self.assertIn('objectPermissions', names)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestLogEntries(unittest.TestCase):
    def test_order_and_dedup(self):
        d = tempfile.mkdtemp()
        try:
            errlog = os.path.join(d, 'missing_log.txt')
            write_text(errlog,
                       '1|CustomTab|A|p\n'
                       '2|CustomField|B|p\n'
                       '3|CustomTab|A|p\n'
                       '4|ApexClass|C|p\n')
            self.assertEqual(pp.load_log_entries(errlog),
                             [('CustomTab', 'A'), ('CustomField', 'B'), ('ApexClass', 'C')])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_read_report_summary(self):
        d = tempfile.mkdtemp()
        try:
            report = os.path.join(d, 'report.txt')
            write_text(report,
                       'OUTCOME: SUCCESS\n'
                       'METADATA REMOVED (total): 2261\n'
                       'TIME: 385.2s\n')
            s = pp.read_report_summary(report)
            self.assertEqual(s['outcome'], 'SUCCESS')
            self.assertEqual(s['removed'], 2261)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_read_report_summary_missing(self):
        s = pp.read_report_summary(os.path.join(tempfile.mkdtemp(), 'nope.txt'))
        self.assertIsNone(s['outcome'])
        self.assertIsNone(s['removed'])


class TestAlignResumeSummary(unittest.TestCase):
    def test_summary_lists_completed_phases(self):
        from prune_profile import cli as cli
        d = tempfile.mkdtemp()
        try:
            for sub, outcome, removed in (('1-source-pruned', 'SUCCESS', 0),
                                          ('3-destination-pruned', 'SUCCESS', 116)):
                os.makedirs(os.path.join(d, sub))
                write_text(os.path.join(d, sub, 'report.txt'),
                           'OUTCOME: %s\nMETADATA REMOVED (total): %d\n' % (outcome, removed))
            state = {'granted': 0, 'revoked': 14, 'layout_changed': 2,
                     'manual': 16, 'validation': 'clean'}
            lines = cli._align_resume_summary(d, state)
            text = '\n'.join(lines)
            self.assertIn('PHASE 1/4 / PRUNE SOURCE: SUCCESS (0 reference(s) removed)', text)
            self.assertIn('PHASE 2/4 / PRUNE DESTINATION: SUCCESS (116 reference(s) removed)', text)
            self.assertIn('PHASE 3/4 / MERGE: 0 granted, 14 revoked, 2 layout changed, 16 manual', text)
            self.assertIn('PHASE 4/4 / VALIDATE: clean', text)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestRunParallel(unittest.TestCase):
    def test_preserves_input_order_and_captures_errors(self):
        from prune_profile.parallel import run_parallel

        def fn(x):
            if x == 'boom':
                raise ValueError('bad')
            return x * 2

        results, errors = run_parallel(['a', 'boom', 'c'], fn, max_workers=4)
        self.assertEqual(results, ['aa', None, 'cc'])
        self.assertEqual(errors, [None, 'bad', None])

    def test_sequential_when_one_or_zero_threads(self):
        from prune_profile.parallel import run_parallel
        seen = []

        def fn(x):
            seen.append(x)
            return x

        # max_workers=1 (and 0) must run strictly in order, no threads.
        results, errors = run_parallel([3, 1, 2], fn, max_workers=1)
        self.assertEqual(seen, [3, 1, 2])
        self.assertEqual(results, [3, 1, 2])
        self.assertEqual(errors, [None, None, None])

    def test_single_item_runs_inline(self):
        from prune_profile.parallel import run_parallel
        results, errors = run_parallel([42], lambda x: x + 1, max_workers=8)
        self.assertEqual(results, [43])
        self.assertEqual(errors, [None])


class TestMetadataExists(unittest.TestCase):
    def test_metadata_exists_queries_by_type_and_name(self):
        from prune_profile import cli as _cli
        with mock.patch.object(_cli, 'soql_query') as q:
            q.return_value = ([{'Id': '0PS...'}], None)
            self.assertTrue(_cli._metadata_exists('sf', 'org', 'PermissionSet', 'MyPS'))
            self.assertIn('FROM PermissionSet', q.call_args[0][2])
            self.assertIn("Name = 'MyPS'", q.call_args[0][2])

    def test_metadata_exists_profile_uses_profile_object(self):
        from prune_profile import cli as _cli
        with mock.patch.object(_cli, 'soql_query') as q:
            q.return_value = ([], None)
            self.assertFalse(_cli._metadata_exists('sf', 'org', 'Profile', 'Admin'))
            self.assertIn('FROM Profile', q.call_args[0][2])

    def test_metadata_exists_fails_open_on_query_error(self):
        from prune_profile import cli as _cli
        with mock.patch.object(_cli, 'soql_query', return_value=(None, 'boom')):
            self.assertFalse(_cli._metadata_exists('sf', 'org', 'Profile', 'Admin'))

    def test_empty_metadata_xml_permissionset_has_label(self):
        from prune_profile import cli as _cli
        xml = _cli._empty_metadata_xml('PermissionSet', 'MyPS')
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}PermissionSet' % pp.NS)
        self.assertEqual(r.find('{%s}label' % pp.NS).text, 'MyPS')

    def test_empty_metadata_xml_profile_no_label(self):
        from prune_profile import cli as _cli
        xml = _cli._empty_metadata_xml('Profile')
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}Profile' % pp.NS)
        self.assertIsNone(r.find('{%s}label' % pp.NS))


class TestValidateAndHealDeliverable(unittest.TestCase):
    def _args(self):
        return types.SimpleNamespace(
            api_version='68.0', poll_interval=3.0, job_timeout=0,
            thread_number=16, batch_size=200, max_iter=5000,
            quiet=True, io_threads_number=8)

    def test_clean_deliverable_returns_same_path(self):
        from prune_profile import cli as _cli
        args = self._args()
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'x.permissionset-meta.xml')
            write_text(src, '<PermissionSet xmlns="%s"><label>x</label></PermissionSet>' % pp.NS)
            with mock.patch.object(_cli, '_validate_profile_dry_run',
                                   return_value=('clean', [])) as v,\
                    mock.patch.object(_cli, 'prune_stage') as ps:
                out = _cli._validate_and_heal_deliverable(
                    'sf', args, src, 'X', 'PermissionSet', 'org', d, pp.Logger(True))
            self.assertEqual(out, src)
            ps.assert_not_called()

    def test_dirty_deliverable_self_heals(self):
        from prune_profile import cli as _cli
        args = self._args()
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'x.permissionset-meta.xml')
            write_text(src, '<PermissionSet xmlns="%s"><label>x</label></PermissionSet>' % pp.NS)
            healed_common = os.path.join(d, '.work', 'deliverable-heal', 'COMMON', 'X.permissionset-meta.xml')
            os.makedirs(os.path.dirname(healed_common), exist_ok=True)
            write_text(healed_common, '<PermissionSet xmlns="%s"><label>X</label></PermissionSet>' % pp.NS)
            heal_res = {'outcome': 'SUCCESS', 'common_profile_path': healed_common, 'total_removed': 2}
            with mock.patch.object(_cli, '_validate_profile_dry_run',
                                   return_value=('FAILED (1 failure(s)): x', [{'problem': 'x'}])) as v,\
                    mock.patch.object(_cli, 'prune_stage', return_value=heal_res) as ps:
                out = _cli._validate_and_heal_deliverable(
                    'sf', args, src, 'X', 'PermissionSet', 'org', d, pp.Logger(True))
            self.assertNotEqual(out, src)
            self.assertTrue(ps.called)
            # final path is under .work, named with the destination type suffix
            self.assertIn('deliverable-final-X.permissionset-meta.xml', out)
            self.assertTrue(os.path.isfile(out))


class TestResolveError(unittest.TestCase):
    def test_tab_error(self):
        self.assertEqual(pp.resolve_error("You can't edit tab settings for JobProfile, as it's not a valid tab."),
                         ('CustomTab', 'JobProfile'))

    def test_license_mandated_permission_error(self):
        # license-mandated permission -> stop turning it off (drop the OFF entry)
        self.assertEqual(
            pp.resolve_error('You may not turn off permission Chatter Internal User for this License Type'),
            ('UserPermission', 'ChatterInternalUser'))

    def test_field_error(self):
        self.assertEqual(pp.resolve_error('In field: field - no CustomField named Missing__c.Foo__c found'),
                         ('CustomField', 'Missing__c.Foo__c'))

    def test_custom_setting_error(self):
        self.assertEqual(
            pp.resolve_error('In field: customSetting - no CustomObject named genui__GenCanvas_Input_Settings__c found'),
            ('CustomObject', 'genui__GenCanvas_Input_Settings__c'))

    def test_service_presence_error(self):
        self.assertEqual(
            pp.resolve_error('In field: servicePresenceStatus - no ServicePresenceStatus named Available_Phone found'),
            ('ServicePresenceStatus', 'Available_Phone'))

    def test_login_flow_error(self):
        # Post-login flow referenced from <loginFlows>, not <flowAccesses>.
        self.assertEqual(
            pp.resolve_error('In field: Flow - no FlowDefinition named PostLoginClearUserAppInfo found'),
            ('FlowDefinition', 'PostLoginClearUserAppInfo'))

    def test_unknown(self):
        self.assertIsNone(pp.resolve_error('totally different error text'))


class TestRepairMangledArgv(unittest.TestCase):
    def test_swallowed_trailing_flags_recovered(self):
        # Case A: --out-dir ends in backslash+quote, so the closing quote became
        # a literal `"` and swallowed `--dest-org Test` + `Org`.
        argv = ['--profile-path', r'C:\p\X.profile-meta.xml',
                '--out-dir', r'.\salesforce\src Test\dest Test" --dest-org Test', 'Org']
        out, note = _repair_mangled_argv(argv)
        self.assertTrue(note)
        self.assertNotIn('"', ' '.join(out))
        self.assertEqual(out, ['--profile-path', r'C:\p\X.profile-meta.xml',
                               '--out-dir', r'.\salesforce\src Test\dest Test',
                               '--dest-org', 'Test Org'])

    def test_trailing_quote_stripped(self):
        # Case B: --dest-org first; --out-dir kept a literal trailing `"`.
        argv = ['--dest-org', 'Test Org', '--profile-path', r'C:\p\X.profile-meta.xml',
                '--out-dir', r'.\salesforce\src Test\dest Test"']
        out, note = _repair_mangled_argv(argv)
        self.assertTrue(note)
        self.assertEqual(out, ['--dest-org', 'Test Org', '--profile-path',
                               r'C:\p\X.profile-meta.xml',
                               '--out-dir', r'.\salesforce\src Test\dest Test'])

    def test_no_quote_is_untouched(self):
        argv = ['--dest-org', 'Test Org', '--out-dir', r'.\dest']
        out, note = _repair_mangled_argv(argv)
        self.assertEqual(note, '')
        self.assertEqual(out, argv)

    def test_repair_never_leaves_literal_quote(self):
        argv = ['--out-dir', 'a" --dest-org X', 'Y']
        out, _ = _repair_mangled_argv(argv)
        self.assertFalse(any('"' in t for t in out))


class TestOrgApiVersion(unittest.TestCase):
    def test_field_data_types_batches_entities(self):
        calls = []
        def fake_tooling(sf, org, soql, cwd=None, control=None):
            calls.append(soql)
            # echo back the entity names as fake records (standard-object shape:
            # EntityDefinitionId is the name; the relationship is also present).
            import re
            ids = re.findall(r"'([^']+)'", soql)
            return [{'EntityDefinitionId': i,
                     'EntityDefinition': {'QualifiedApiName': i},
                     'QualifiedApiName': 'F__c',
                     'DataType': 'Text(80)'} for i in ids], None
        orig = pp.sfcli.tooling_query
        pp.sfcli.tooling_query = fake_tooling
        progress = []
        try:
            entities = ['Obj%02d' % i for i in range(85)]
            out, err = pp.sfcli.field_data_types(
                'sf', 'devorg', entities, batch=40,
                on_progress=lambda d, t: progress.append((d, t)))
        finally:
            pp.sfcli.tooling_query = orig
        self.assertIsNone(err)
        self.assertEqual(len(out), 85)
        self.assertTrue(all(k.startswith('Obj') and k.endswith('.F__c') for k in out))
        # 85 entities at batch 40 -> 3 queries
        self.assertEqual(len(calls), 3)
        self.assertTrue(all('EntityDefinitionId IN (' in c for c in calls))
        # progress: (40, 85), (80, 85), (85, 85)
        self.assertEqual(progress, [(40, 85), (80, 85), (85, 85)])

    def test_field_data_types_reconstructs_custom_object_names(self):
        # Custom objects: EntityDefinitionId resolves to a DurableId (01I...),
        # NOT the object API name. The full field name must come from
        # EntityDefinition.QualifiedApiName or it never matches the Profile XML.
        def fake_tooling(sf, org, soql, cwd=None, control=None):
            return [{'EntityDefinitionId': '01Icz00000Fa2Z0',
                     'EntityDefinition': {'QualifiedApiName': 'et4ae5__Automated_Send__c'},
                     'QualifiedApiName': 'et4ae5__Bounce_Rate_del__c',
                     'DataType': 'Formula (Percent)'}], None
        orig = pp.sfcli.tooling_query
        pp.sfcli.tooling_query = fake_tooling
        try:
            out, err = pp.sfcli.field_data_types('sf', 'devorg',
                                                 ['et4ae5__Automated_Send__c'])
        finally:
            pp.sfcli.tooling_query = orig
        self.assertIsNone(err)
        self.assertEqual(
            out.get('et4ae5__Automated_Send__c.et4ae5__Bounce_Rate_del__c'),
            'Formula (Percent)')
        self.assertNotIn('01Icz00000Fa2Z0', next(iter(out)))

    def test_extracts_api_version(self):
        calls = []
        def fake_run(cmd, sf, what, cwd=None, control=None):
            calls.append((cmd, what))
            return {'status': 0, 'result': {'apiVersion': '68.0'}}, None
        orig = pp.sfcli._run_sf
        pp.sfcli._run_sf = fake_run
        try:
            v, err = pp.org_api_version('sf', 'devorg')
        finally:
            pp.sfcli._run_sf = orig
        self.assertIsNone(err)
        self.assertEqual(v, '68.0')
        self.assertIn('org', calls[0][0])
        self.assertIn('display', calls[0][0])

    def test_no_api_version_is_error(self):
        def fake_run(cmd, sf, what, cwd=None, control=None):
            return {'status': 0, 'result': {}}, None
        orig = pp.sfcli._run_sf
        pp.sfcli._run_sf = fake_run
        try:
            v, err = pp.org_api_version('sf', 'devorg')
        finally:
            pp.sfcli._run_sf = orig
        self.assertIsNone(v)
        self.assertIsNotNone(err)


class TestAlignResume(unittest.TestCase):
    def _write_state(self, d, merged='4-merged/Sales Rep.profile-meta.xml', **over):
        state = {
            'version': 1,
            'src_org': 'mysandbox',
            'dest_org': 'devorg',
            'src_profile': 'Sales Rep',
            'dest_profile': 'Sales Rep',
            'api_version': '68.0',
            'merged_profile': merged,
            'validation': 'clean',
        }
        state.update(over)
        with open(os.path.join(d, 'align-state.json'), 'w', encoding='utf-8') as f:
            json.dump(state, f)

    def _args(self, fresh=False):
        return types.SimpleNamespace(
            fresh=fresh, api_version='68.0', poll_interval=3.0, job_timeout=0)

    def test_resume_matching_params_deploys_cached_merge(self):
        with tempfile.TemporaryDirectory() as d:
            merged = os.path.join(d, '4-merged', 'Sales Rep.profile-meta.xml')
            os.makedirs(os.path.dirname(merged), exist_ok=True)
            write_text(merged, '<Profile/>')
            self._write_state(d)
            with mock.patch.object(pp.cli, '_deploy_profile',
                                   return_value=(True, 'deployed')) as dp:
                code = _resume_alignment(
                    self._args(), 'mysandbox', 'Sales Rep', 'Sales Rep', 'devorg',
                    True, d, pp.Logger(True), 'sf')
            self.assertEqual(code, 0)
            dp.assert_called_once()
            self.assertEqual(dp.call_args[0][2], merged)

    def test_resume_matching_params_without_deploy_reports_done(self):
        with tempfile.TemporaryDirectory() as d:
            merged = os.path.join(d, '4-merged', 'Sales Rep.profile-meta.xml')
            os.makedirs(os.path.dirname(merged), exist_ok=True)
            write_text(merged, '<Profile/>')
            self._write_state(d)
            code = _resume_alignment(
                self._args(), 'mysandbox', 'Sales Rep', 'Sales Rep', 'devorg',
                False, d, pp.Logger(True), 'sf')
            self.assertEqual(code, 0)

    def test_resume_mismatched_params_errors(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_state(d)
            code = _resume_alignment(
                self._args(), 'OTHER_ORG', 'Sales Rep', 'Sales Rep', 'devorg',
                True, d, pp.Logger(True), 'sf')
            self.assertEqual(code, 2)

    def test_resume_fresh_skips_to_full_run(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_state(d)
            code = _resume_alignment(
                self._args(fresh=True), 'mysandbox', 'Sales Rep', 'Sales Rep',
                'devorg', True, d, pp.Logger(True), 'sf')
            self.assertIsNone(code)

    def test_resume_no_state_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            code = _resume_alignment(
                self._args(), 'mysandbox', 'Sales Rep', 'Sales Rep', 'devorg',
                True, d, pp.Logger(True), 'sf')
            self.assertIsNone(code)

    def test_load_align_state_missing_file_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(_load_align_state(d))


class TestRunSfInterrupt(unittest.TestCase):
    def test_validate_profile_dry_run_clean(self):
        with tempfile.TemporaryDirectory() as d:
            profile = os.path.join(d, 'X.profile-meta.xml')
            write_text(profile, '<Profile/>')
            with mock.patch.object(pp.cli, 'dry_run',
                                   return_value=({'result': {'success': True}}, None)):
                val, cf = _validate_profile_dry_run(
                    'sf', 'org', profile, 'X', '68.0', 3.0, 0, pp.Logger(True), d)
        self.assertEqual(val, 'clean')
        self.assertEqual(cf, [])

    def test_validate_profile_dry_run_failure_lists_problems(self):
        with tempfile.TemporaryDirectory() as d:
            profile = os.path.join(d, 'X.profile-meta.xml')
            write_text(profile, '<Profile/>')
            res = {'result': {'success': False,
                              'details': {'componentFailures': [
                                  {'problem': 'field not found: X'}]}}}
            with mock.patch.object(pp.cli, 'dry_run', return_value=(res, None)):
                val, cf = _validate_profile_dry_run(
                    'sf', 'org', profile, 'X', '68.0', 3.0, 0, pp.Logger(True), d)
        self.assertIn('FAILED', val)
        self.assertEqual(len(cf), 1)

    def test_validate_profile_dry_run_error(self):
        with tempfile.TemporaryDirectory() as d:
            profile = os.path.join(d, 'X.profile-meta.xml')
            write_text(profile, '<Profile/>')
            with mock.patch.object(pp.cli, 'dry_run', return_value=(None, 'boom')):
                val, cf = _validate_profile_dry_run(
                    'sf', 'org', profile, 'X', '68.0', 3.0, 0, pp.Logger(True), d)
        self.assertIn('FAILED', val)
        self.assertIn('boom', val)

    def test_ctrl_c_terminates_child_and_reraises(self):
        # A Ctrl-C during a blocking sf call (control=None, e.g. `sf org
        # display`) must kill the child tree and re-raise the interrupt so the
        # top-level handler can stop cleanly instead of leaking the process.
        terminated = []

        class FakeProc:
            def __init__(self, *a, **k):
                pass

            def communicate(self, timeout=None):
                raise KeyboardInterrupt()

        def fake_terminate(proc):
            terminated.append(proc)

        with mock.patch.object(pp.sfcli.subprocess, 'Popen', FakeProc), \
                mock.patch.object(pp.sfcli, '_terminate_proc',
                                  side_effect=fake_terminate):
            with self.assertRaises(KeyboardInterrupt):
                pp.sfcli._run_sf(['sf', 'org', 'display'], 'sf', 'org display',
                                 control=None)
        self.assertEqual(len(terminated), 1)
        self.assertIsInstance(terminated[0], FakeProc)


class TestNetworkRetry(unittest.TestCase):
    def test_is_network_error_detection(self):
        self.assertTrue(pp.sfcli._is_network_error({'message': 'fetch failed'}, None))
        self.assertTrue(pp.sfcli._is_network_error(
            {'name': 'TypeError', 'message': 'fetch failed', 'exitCode': 10}, None))
        self.assertTrue(pp.sfcli._is_network_error(None, 'connection reset by peer'))
        self.assertTrue(pp.sfcli._is_network_error(None, 'getaddrinfo ENOTFOUND login.salesforce.com'))
        # org rate limits are transient and must be retried
        self.assertTrue(pp.sfcli._is_network_error(
            {'message': 'REQUEST_LIMIT_EXCEEDED: TotalRequests Limit exceeded'}, None))
        self.assertTrue(pp.sfcli._is_network_error(None, 'too many requests'))
        # EXCEEDED_ID_LIMIT (Tooling single-batch ceiling) is NOT a rate limit:
        # it must not be caught here (the caller splits the batch instead).
        self.assertFalse(pp.sfcli._is_network_error(
            {'message': 'EXCEEDED_ID_LIMIT: EntityDefinition does not support queryMore'}, None))
        self.assertFalse(pp.sfcli._is_network_error({'message': 'No such column'}, None))
        self.assertFalse(pp.sfcli._is_network_error(None, 'profile not found'))

    def test_network_retry_recovers(self):
        with mock.patch.object(pp.sfcli, 'find_node', return_value=r'C:\node.exe'), \
                mock.patch.object(pp.sfcli.time, 'sleep'), \
                mock.patch.object(pp.sfcli, '_run_sf_once',
                                  side_effect=[(None, 'fetch failed'),
                                               (None, 'connection reset'),
                                               ({'result': {'id': 'j1'}}, None)]) as once:
            res, err = pp.sfcli._run_sf(['sf', 'x'], 'sf', 'deploy start')
        self.assertEqual(res, {'result': {'id': 'j1'}})
        self.assertIsNone(err)
        self.assertEqual(once.call_count, 3)

    def test_network_retry_gives_up_with_message(self):
        with mock.patch.object(pp.sfcli, 'find_node', return_value=r'C:\node.exe'), \
                mock.patch.object(pp.sfcli.time, 'sleep'), \
                mock.patch.object(pp.sfcli, '_run_sf_once',
                                  return_value=(None, 'fetch failed')) as once:
            res, err = pp.sfcli._run_sf(['sf', 'x'], 'sf', 'deploy start')
        self.assertIsNone(res)
        self.assertIn('NETWORK ERROR', err)
        self.assertIn('5 attempts', err)
        self.assertEqual(once.call_count, pp.sfcli.NETWORK_RETRIES)

    def test_non_network_error_not_retried(self):
        with mock.patch.object(pp.sfcli, 'find_node', return_value=r'C:\node.exe'), \
                mock.patch.object(pp.sfcli.time, 'sleep'), \
                mock.patch.object(pp.sfcli, '_run_sf_once',
                                  return_value=(None, 'No such column on entity')) as once:
            res, err = pp.sfcli._run_sf(['sf', 'x'], 'sf', 'deploy start')
        self.assertIsNone(res)
        self.assertEqual(err, 'No such column on entity')
        self.assertEqual(once.call_count, 1)

    def test_is_lock_error_detection(self):
        self.assertTrue(pp.sfcli._is_lock_error(
            {'message': 'Lock file is already being held. This likely means '
                        'another sf command is in progress.'}, None))
        self.assertTrue(pp.sfcli._is_lock_error(
            None, 'Lock file is already being held'))
        # lock is NOT a network error (and vice versa)
        self.assertFalse(pp.sfcli._is_lock_error({'message': 'fetch failed'}, None))
        self.assertFalse(pp.sfcli._is_network_error(
            {'message': 'Lock file is already being held'}, None))

    def test_lock_retry_recovers(self):
        with mock.patch.object(pp.sfcli, 'find_node', return_value=r'C:\node.exe'), \
                mock.patch.object(pp.sfcli.time, 'sleep'), \
                mock.patch.object(pp.sfcli, '_run_sf_once',
                                  side_effect=[(None, 'Lock file is already being held'),
                                               ({'result': {'id': 'j1'}}, None)]) as once:
            res, err = pp.sfcli._run_sf(['sf', 'x'], 'sf', 'deploy start')
        self.assertEqual(res, {'result': {'id': 'j1'}})
        self.assertIsNone(err)
        self.assertEqual(once.call_count, 2)

    def test_lock_retry_gives_up_with_message(self):
        with mock.patch.object(pp.sfcli, 'find_node', return_value=r'C:\node.exe'), \
                mock.patch.object(pp.sfcli.time, 'sleep'), \
                mock.patch.object(pp.sfcli, '_run_sf_once',
                                  return_value=(None, 'Lock file is already being held')) as once:
            res, err = pp.sfcli._run_sf(['sf', 'x'], 'sf', 'deploy start')
        self.assertIsNone(res)
        self.assertIn('LOCK ERROR', err)
        self.assertIn('%d attempts' % pp.sfcli.LOCK_RETRIES, err)
        self.assertEqual(once.call_count, pp.sfcli.LOCK_RETRIES)

    def test_lock_retry_recovers(self):
        with mock.patch.object(pp.sfcli, 'find_node', return_value=r'C:\node.exe'), \
                mock.patch.object(pp.sfcli.time, 'sleep'), \
                mock.patch.object(pp.sfcli, '_run_sf_once',
                                  side_effect=[(None, 'Lock file is already being held'),
                                               (None, 'Lock file is already being held'),
                                               ({'result': {'id': 'j1'}}, None)]) as once:
            res, err = pp.sfcli._run_sf(['sf', 'x'], 'sf', 'deploy start')
        self.assertEqual(res, {'result': {'id': 'j1'}})
        self.assertIsNone(err)
        self.assertEqual(once.call_count, 3)

    def test_start_deploy_uses_serialization_slot(self):
        """start_deploy acquires the deploy slot before the sf call and always
        releases it afterwards (so two workers never submit a deploy start at
        the same time)."""
        from prune_profile import sfcli as s
        order = []
        def fake_slot(control):
            s._deploy_mutex.acquire()  # take the real mutex, like the real helper
            order.append('acquire')
            return True
        def fake_run(*a, **k):
            order.append('sf')
            return ({'result': {'id': 'j1'}}, None)
        with mock.patch.object(s, '_acquire_deploy_slot', side_effect=fake_slot), \
                mock.patch.object(s, '_run_sf', side_effect=fake_run), \
                mock.patch.object(s, '_throttle_deploy_start'):
            job_id, err = s.start_deploy('sf', 'manifest.xml', 'org', dry_run=True)
        self.assertEqual(job_id, 'j1')
        self.assertIsNone(err)
        self.assertEqual(order, ['acquire', 'sf'])
        # the real mutex must have been released after the call
        self.assertTrue(s._deploy_mutex.acquire(blocking=False))
        s._deploy_mutex.release()

    def test_acquire_deploy_slot_releases_on_stop(self):
        """The deploy slot wait is interruptible: a stop request makes it
        return False instead of blocking forever on a busy mutex."""
        from prune_profile import sfcli as s
        control = types.SimpleNamespace(stop=types.SimpleNamespace(is_set=lambda: True))
        self.assertFalse(s._acquire_deploy_slot(control))


class TestUpdateCheck(unittest.TestCase):
    def _patch_pypi(self, payload):
        class FakeResp:
            def __init__(self, data):
                self._data = data

            def read(self):
                return self._data

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        import urllib.request
        return mock.patch.object(
            urllib.request, 'urlopen',
            return_value=FakeResp(payload.encode('utf-8')))

    def test_newer_version_warns(self):
        import urllib.request
        with self._patch_pypi('{"info": {"version": "99.0.0"}}'):
            lines = _check_for_update()
        self.assertTrue(lines)
        self.assertIn('99.0.0', lines[0])
        self.assertIn('pip install --upgrade --upgrade-strategy eager', ' '.join(lines))

    def test_same_version_is_silent(self):
        with self._patch_pypi('{"info": {"version": "%s"}}' % pp.__version__):
            self.assertEqual(_check_for_update(), [])

    def test_network_failure_is_silent(self):
        import urllib.request
        with mock.patch.object(urllib.request, 'urlopen',
                               side_effect=OSError('no network')):
            self.assertEqual(_check_for_update(), [])


class TestPackageXml(unittest.TestCase):
    def test_no_blank_lines(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, 'package.xml')
            pp.write_package_xml(p, {'Profile': ['My Profile']}, '68.0')
            lines = read_text(p).splitlines()
            self.assertNotIn('', lines)
            self.assertEqual(lines[0], '<?xml version="1.0" encoding="UTF-8"?>')
            # exactly one <name>Profile</name>
            self.assertEqual(lines.count('        <name>Profile</name>'), 1)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestFindSf(unittest.TestCase):
    def test_returns_path_or_fallback(self):
        r = pp.find_sf('sf')
        # either a real file, or the fallback string
        self.assertTrue(os.path.isfile(r) or r == 'sf', r)


@unittest.skipUnless(os.name == 'nt', 'Windows-specific batch shim resolution')
class TestSfInvocation(unittest.TestCase):
    def test_batch_shim_resolves_to_node_runjs(self):
        d = tempfile.mkdtemp()
        runjs = os.path.join(d, 'node_modules', '@salesforce', 'cli', 'bin', 'run.js')
        os.makedirs(os.path.dirname(runjs), exist_ok=True)
        open(runjs, 'w').close()
        sf_cmd = os.path.join(d, 'sf.cmd')
        open(sf_cmd, 'w').close()
        node = r'C:\node.exe'
        out = pp._sf_invocation([sf_cmd, 'project', 'deploy', 'report'], node)
        self.assertEqual(out[0], node)
        self.assertIn('run.js', out[2])
        self.assertEqual(out[3:], ['project', 'deploy', 'report'])

    def test_batch_shim_without_runjs_falls_back(self):
        d = tempfile.mkdtemp()
        sf_cmd = os.path.join(d, 'sf.cmd')
        open(sf_cmd, 'w').close()
        cmd = [sf_cmd, 'x']
        self.assertEqual(pp._sf_invocation(cmd, r'C:\node.exe'), cmd)

    def test_non_cmd_untouched(self):
        cmd = [r'C:\sf\sf.exe', 'x']
        self.assertEqual(pp._sf_invocation(cmd, r'C:\node.exe'), cmd)


class TestFindNode(unittest.TestCase):
    def test_version_none_for_missing(self):
        self.assertIsNone(pp._node_version(r'C:\__missing__\node.exe'))

    def test_find_node_compatible_or_none(self):
        n = pp.find_node()
        if n is None:
            return
        self.assertTrue(os.path.isfile(n), n)
        v = pp._node_version(n)
        self.assertIsNotNone(v)
        self.assertGreaterEqual(v, (18, 11))


class TestStatusBoard(unittest.TestCase):
    def test_rows_update_per_thread(self):
        b = pp.StatusBoard(3, quiet=True)  # quiet -> inactive render, rows still update
        b.set(1, 'dry-run', 'tabVisibilities', 'polling', 10, 5)
        b.set(0, 'removing', 'classAccesses', '2 errors', 20, 18)
        self.assertIn('[T1', b.rows[1])
        self.assertIn('dry-run', b.rows[1])
        self.assertIn('tabVisibilities', b.rows[1])
        # cell shows the [deleted/initial] ratio only (remaining dropped for 2 cols)
        self.assertIn('[5/10]', b.rows[1])
        self.assertIn('removing', b.rows[0])
        self.assertIn('classAccesses', b.rows[0])
        self.assertIn('[18/20]', b.rows[0])
        # thread 2 still idle
        self.assertIn('idle', b.rows[2])

    def test_mark_stopped_only_active(self):
        b = pp.StatusBoard(3, quiet=True)
        b.set(0, 'dry-run', 'tabVisibilities', 'polling', 10, 5)
        b.set(1, 'idle')
        b.mark_stopped()
        self.assertIn('stopped', b.rows[0])
        self.assertIn('stopped by user', b.rows[0])
        self.assertIn('idle', b.rows[1])
        self.assertIn('idle', b.rows[2])

    def test_finish_idempotent(self):
        b = pp.StatusBoard(2, quiet=True)
        b.finish()
        b.finish()

    def test_summary_uses_progress(self):
        p = pp.Progress(total=10)
        p.start()
        p.start()
        p.finish(True)
        b = pp.StatusBoard(2, quiet=True, progress=p)
        self.assertIn('done: 1', b._summary())
        self.assertIn('running: 1', b._summary())
        self.assertIn('todo: 8', b._summary())

    def test_tick_and_finish_are_safe_when_inactive(self):
        b = pp.StatusBoard(2, quiet=True)
        b.tick()
        b.finish()
        b.freeze()
        b.finalize_stopped()

    def test_clip_to_terminal_width(self):
        b = pp.StatusBoard(1, quiet=True)
        self.assertEqual(b._clip('hello'), 'hello')
        b.width = 10
        self.assertEqual(b._clip('1234567890'), '123456789')
        b.width = 0
        self.assertEqual(b._clip('hello world'), 'hello world')

    def test_ratio_column_grows_with_large_counters(self):
        b = pp.StatusBoard(2, quiet=True)
        b.set(0, 'dry-run', 'fieldPermissions', 'polling', initial=100, deleted=0)
        b.set(1, 'dry-run', 'tabVisibilities', 'polling', initial=10000, deleted=5000)
        self.assertEqual(len(b.rows[0]), len(b.rows[1]))
        self.assertTrue(b.rows[0].endswith('[0/100]     '))
        self.assertTrue(b.rows[1].endswith('[5000/10000]'))

    def test_visible_rows_capped_by_terminal_height(self):
        b = pp.StatusBoard(40, quiet=True)
        b.height = 20
        self.assertEqual(b._visible_rows(), 16)  # height - 4 (2 blank bottom rows)
        b.height = 4
        self.assertEqual(b._visible_rows(), 1)
        b.height = 0  # unknown terminal height -> no cap (pairs = ceil(n/2))
        self.assertEqual(b._visible_rows(), 20)

    def test_mark_completed_only_idle_and_running(self):
        b = pp.StatusBoard(3, quiet=True)
        b.set(0, 'ok', 'tabVisibilities', 'clean', 10, 0)
        b.set(1, 'idle')
        b.set(2, 'fail', 'classAccesses', 'no progress', 5, 5)
        b._mark_completed_locked()
        self.assertIn('completed', b.rows[1])
        self.assertIn('no more work', b.rows[1])
        # already-finished rows keep their terminal state
        self.assertIn('ok', b.rows[0])
        self.assertIn('fail', b.rows[2])

    def test_finalize_finished_is_safe_when_inactive(self):
        b = pp.StatusBoard(2, quiet=True)
        b.set(1, 'idle')
        b.finalize_finished()
        self.assertIn('completed', b.rows[1])


class TestControl(unittest.TestCase):
    def test_initial_state(self):
        c = pp.Control()
        self.assertFalse(c.stop.is_set())


class TestHumanizeStatus(unittest.TestCase):
    def test_camel_case(self):
        self.assertEqual(pp.humanize_status('InProgress'), 'in progress')
        self.assertEqual(pp.humanize_status('SucceededPartial'), 'succeeded partial')

    def test_plain_lowercase(self):
        self.assertEqual(pp.humanize_status('Pending'), 'pending')
        self.assertEqual(pp.humanize_status('Queued'), 'queued')

    def test_already_spaced(self):
        self.assertEqual(pp.humanize_status('In Progress'), 'in progress')

    def test_empty(self):
        self.assertEqual(pp.humanize_status(''), '')
        self.assertEqual(pp.humanize_status(None), '')


class TestProgress(unittest.TestCase):
    def test_counters(self):
        p = pp.Progress(total=5)
        self.assertEqual(p.snapshot(), (0, 0, 5, 0))
        p.start()
        self.assertEqual(p.snapshot(), (0, 1, 4, 0))
        p.finish(True)
        self.assertEqual(p.snapshot(), (1, 0, 4, 0))
        p.start()
        p.finish(False)
        self.assertEqual(p.snapshot(), (1, 0, 3, 1))


class TestSectionHelpers(unittest.TestCase):
    def test_prunable_blocks(self):
        blocks = pp.prunable_blocks()
        for b in ('classAccesses', 'fieldPermissions', 'tabVisibilities', 'objectPermissions',
                  'customSettingAccesses', 'servicePresenceStatusAccesses'):
            self.assertIn(b, blocks)

    def test_custom_setting_mapping(self):
        cands = pp.BLOCK_MAP['CustomObject']
        self.assertIn(('customSettingAccesses', 'name', 'exact'), cands)

    def test_login_flow_mapping(self):
        # Login flows reference a Flow (VisualWorkflow) or an ApexPage
        # (VisualForce); both must be prunable, not just flowAccesses.
        self.assertIn(('loginFlows', 'flow', 'exact'), pp.BLOCK_MAP['Flow'])
        self.assertIn(('loginFlows', 'flow', 'exact'), pp.BLOCK_MAP['FlowDefinition'])
        self.assertIn(('loginFlows', 'visualForcePage', 'exact'), pp.BLOCK_MAP['ApexPage'])
        # and loginFlows must now be a prunable section
        self.assertIn('loginFlows', pp.prunable_blocks())


    def test_remove_from_list(self):
        tree = pp.etree.fromstring(SYNTH.encode('utf-8'))
        els = [c for c in tree if c.tag == pp.M + 'tabVisibilities']
        kept, removed = pp.remove_from_list(els, 'tabVisibilities', 'NotARealTab')
        self.assertEqual(removed, 1)
        self.assertEqual(kept, [])

    def test_build_subprofile(self):
        tree = pp.etree.fromstring(SYNTH.encode('utf-8'))
        els = [c for c in tree if c.tag == pp.M + 'classAccesses']
        xml = pp.build_subprofile(els)
        root = pp.etree.fromstring(xml)
        self.assertEqual(root.tag, pp.M + 'Profile')
        self.assertEqual([c.tag for c in root], [pp.M + 'classAccesses'])


class TestSharedState(unittest.TestCase):
    def test_write_outputs_preserves_order_and_drops_removed(self):
        d = tempfile.mkdtemp()
        try:
            tree = pp.etree.fromstring(SYNTH.encode('utf-8'))
            seq = [c for c in tree]
            from collections import OrderedDict
            groups = OrderedDict()
            for el in seq:
                groups.setdefault(el.tag.split('}')[-1], []).append(el)
            # drop the tabVisibilities entry
            tab = groups['tabVisibilities']
            groups['tabVisibilities'] = []
            common = os.path.join(d, 'COMMON', 'X.profile-meta.xml')
            errpkg = os.path.join(d, 'MISSING', 'package.xml')
            todeploy = os.path.join(d, 'COMMON', 'toDeploy.xml')
            st = pp.SharedState(groups, seq, pp.Logger(True), os.path.join(d, 'e.txt'),
                                common, errpkg, todeploy, 'X', '68.0')
            st._write_outputs_locked()
            tags = [c.tag.split('}')[1] for c in pp.etree.parse(common).getroot()]
            self.assertEqual(tags, ['fieldPermissions', 'classAccesses', 'objectPermissions'])
            # no package.xml in COMMON
            self.assertFalse(os.path.isfile(os.path.join(d, 'COMMON', 'package.xml')))
            # toDeploy.xml lists the kept (COMMON) members
            self.assertTrue(os.path.isfile(todeploy))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_apply_global_removals_removes_login_flow(self):
        d = tempfile.mkdtemp()
        try:
            xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                   '<Profile xmlns="http://soap.sforce.com/2006/04/metadata">\n'
                   '  <loginFlows><flow>PostLoginClearUserAppInfo</flow>'
                   '<friendlyName>x</friendlyName><type>UI</type>'
                   '<uiLoginFlowType>VisualWorkflow</uiLoginFlowType></loginFlows>\n'
                   '  <classAccesses><apexClass>Keep</apexClass><enabled>true</enabled></classAccesses>\n'
                   '</Profile>\n')
            tree = pp.etree.fromstring(xml.encode('utf-8'))
            seq = [c for c in tree]
            from collections import OrderedDict
            groups = OrderedDict()
            for el in seq:
                groups.setdefault(el.tag.split('}')[-1], []).append(el)
            good = os.path.join(d, 'COMMON', 'X.profile-meta.xml')
            errpkg = os.path.join(d, 'MISSING', 'package.xml')
            todeploy = os.path.join(d, 'COMMON', 'toDeploy.xml')
            errlog = os.path.join(d, 'missing_log.txt')
            st = pp.SharedState(groups, seq, pp.Logger(True), errlog, good, errpkg,
                                todeploy, 'X', '68.0')
            n = st.apply_global_removals([('FlowDefinition', 'PostLoginClearUserAppInfo')])
            self.assertEqual(n, 1)
            tags = [c.tag.split('}')[1] for c in pp.etree.parse(good).getroot()]
            self.assertEqual(tags, ['classAccesses'])
            self.assertIn('FlowDefinition|PostLoginClearUserAppInfo', read_text(errlog))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_apply_global_removals_generic_fallback_unknown_type(self):
        d = tempfile.mkdtemp()
        try:
            # A brand-new Profile section whose metadata type is NOT in BLOCK_MAP
            # must still be removable by exact member name.
            xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
                   '<someNewAccesses><someThing>BrandNewMember</someThing>'
                   '<enabled>true</enabled></someNewAccesses>'
                   '<classAccesses><apexClass>Keep</apexClass><enabled>true</enabled></classAccesses>'
                   '</Profile>')
            tree = pp.etree.fromstring(xml.encode('utf-8'))
            seq = [c for c in tree]
            from collections import OrderedDict
            groups = OrderedDict()
            for el in seq:
                groups.setdefault(el.tag.split('}')[-1], []).append(el)
            good = os.path.join(d, 'COMMON', 'X.profile-meta.xml')
            errpkg = os.path.join(d, 'MISSING', 'package.xml')
            todeploy = os.path.join(d, 'COMMON', 'toDeploy.xml')
            errlog = os.path.join(d, 'missing_log.txt')
            st = pp.SharedState(groups, seq, pp.Logger(True), errlog, good, errpkg,
                                todeploy, 'X', '68.0')
            n = st.apply_global_removals([('BrandNewType', 'BrandNewMember')])
            self.assertEqual(n, 1)
            tags = [c.tag.split('}')[1] for c in pp.etree.parse(good).getroot()]
            self.assertEqual(tags, ['classAccesses'])
            self.assertIn('BrandNewType|BrandNewMember', read_text(errlog))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestPrefetch(unittest.TestCase):
    def test_dangling_members(self):
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<flowAccesses><flow>Exists</flow></flowAccesses>'
               '<flowAccesses><flow>MissingFlow</flow></flowAccesses>'
               '<recordTypeVisibilities><recordType>*</recordType></recordTypeVisibilities>'
               '<layoutAssignments><layout>X</layout></layoutAssignments>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        flows = [c for c in root if c.tag == pp.M + 'flowAccesses']
        self.assertEqual(pp.dangling_members(flows, 'flow', {'Exists'}), {'MissingFlow'})
        self.assertEqual(pp.dangling_members(flows, 'flow', {'Exists', 'MissingFlow'}), set())
        rts = [c for c in root if c.tag == pp.M + 'recordTypeVisibilities']
        # '*' is the master record type and is never dangling
        self.assertEqual(pp.dangling_members(rts, 'recordType', set()), set())
        # an element without the requested child is never dangling
        self.assertEqual(pp.dangling_members(flows, 'visualForcePage', set()), set())

    def test_listable_keys_are_block_map_keys(self):
        for mdtype in pp.LISTABLE:
            self.assertIn(mdtype, pp.BLOCK_MAP,
                          'LISTABLE key %r must be a BLOCK_MAP key' % mdtype)
        # every LISTABLE block is prunable
        prunable = pp.prunable_blocks()
        for mdtype, mappings in pp.LISTABLE.items():
            for block, _child in mappings:
                self.assertIn(block, prunable)
        # Layout and CustomMetadataType are special-cased in
        # engine.prefetch_dangling (listMetadata is an unreliable oracle for
        # them), so they must NOT go through the generic LISTABLE loop.
        self.assertNotIn('Layout', pp.LISTABLE)
        self.assertNotIn('CustomMetadataType', pp.LISTABLE)

    def test_list_metadata_name_maps_profile_section_to_api_type(self):
        # Every LISTABLE key lists under its own name (the only mapping that
        # ever existed - CustomMetadataType -> CustomMetadata - was removed
        # together with the listMetadata-based custom-metadata prefetch).
        for mdtype in pp.LISTABLE:
            if mdtype not in pp.LIST_METADATA_NAME:
                self.assertEqual(pp.LIST_METADATA_NAME.get(mdtype, mdtype), mdtype)

    def test_version_ge(self):
        self.assertTrue(pp.version_ge('68.0', '63.0'))
        self.assertTrue(pp.version_ge('66.0', '66.0'))
        self.assertFalse(pp.version_ge('62.0', '63.0'))
        self.assertTrue(pp.version_ge('68', '63.0'))

    def test_is_standard_api_name(self):
        self.assertTrue(pp.is_standard_api_name('Account'))
        self.assertTrue(pp.is_standard_api_name('Case'))
        self.assertTrue(pp.is_standard_api_name('AccountBrand'))
        # any double underscore marks custom metadata
        self.assertFalse(pp.is_standard_api_name('MyObj__c'))
        self.assertFalse(pp.is_standard_api_name('MyMeta__mdt'))
        self.assertFalse(pp.is_standard_api_name('ns__Thing__c'))
        self.assertFalse(pp.is_standard_api_name('Knowledge__kav'))
        self.assertFalse(pp.is_standard_api_name('BigObj__b'))

    def test_decode_bytes_utf8_first(self):
        # Valid UTF-8 'à' (U+00E0 = C3 A0) stays 'à'.
        self.assertEqual(pp.decode_bytes('specialità'.encode('utf-8')),
                         'specialità')
        # A str passes through unchanged.
        self.assertEqual(pp.decode_bytes('x'), 'x')

    def test_decode_bytes_ansi_fallback(self):
        # Windows-1252 'à' is a lone 0xE0 byte; strict UTF-8 would fail and
        # errors='replace' would turn it into U+FFFD. The fallback keeps 'à'.
        self.assertEqual(pp.decode_bytes(b'specialit\xe0'), 'specialit\xe0'.encode('cp1252').decode('cp1252'))
        self.assertEqual(pp.decode_bytes(b'specialit\xe0'), 'specialità')
        # 'attività' in cp1252
        self.assertEqual(pp.decode_bytes('attivit\xe0'.encode('cp1252')), 'attività')

    def test_prefetch_preserves_standard_tabs(self):
        # `standard-*` are standard tabs; listMetadata CustomTab cannot see them,
        # so the pre-fetch must never report them as dangling.
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<tabVisibilities><tab>standard-Account</tab><visibility>DefaultOn</visibility></tabVisibilities>'
               '<tabVisibilities><tab>MissingCustomTab</tab><visibility>DefaultOn</visibility></tabVisibilities>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {'tabVisibilities': [c for c in root if c.tag == pp.M + 'tabVisibilities']}

        def fake_list(sf, org, mdtype):
            if mdtype == 'CustomTab':
                return (['RealCustomTab'], None)
            return ([], None)  # empty -> skipped for every other type

        with mock.patch.object(pp.engine, 'list_metadata', side_effect=fake_list):
            removals = pp.prefetch_dangling('sf', 'org', groups, '68.0', pp.Logger(True))
        self.assertEqual(removals, [('CustomTab', 'MissingCustomTab')])

    def test_prefetch_reports_status_per_type(self):
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<flowAccesses><flow>Existing</flow></flowAccesses>'
               '<flowAccesses><flow>MissingFlow</flow></flowAccesses>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {'flowAccesses': [c for c in root if c.tag == pp.M + 'flowAccesses']}

        def fake_list(sf, org, mdtype):
            return (['Existing'], None)

        messages = []
        with mock.patch.object(pp.engine, 'list_metadata', side_effect=fake_list):
            removals = pp.prefetch_dangling('sf', 'org', groups, '68.0',
                                            pp.Logger(True), status=messages.append)
        self.assertEqual(removals, [('Flow', 'MissingFlow')])
        self.assertTrue(any('Flow: 1 existing, 1 dangling' in m for m in messages))
        self.assertTrue(any('1 existing, 1 dangling' in m for m in messages))

    def test_prefetch_skip_reports_status(self):
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<flowAccesses><flow>X</flow></flowAccesses>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {'flowAccesses': [c for c in root if c.tag == pp.M + 'flowAccesses']}

        def fake_list(sf, org, mdtype):
            return (None, 'no permission')

        messages = []
        with mock.patch.object(pp.engine, 'list_metadata', side_effect=fake_list):
            removals = pp.prefetch_dangling('sf', 'org', groups, '68.0',
                                            pp.Logger(True), status=messages.append)
        self.assertEqual(removals, [])
        self.assertTrue(any('skipped' in m for m in messages))


    def test_prefetch_layout_normalizes_namespace(self):
        # Managed-package layouts are stored WITH the namespace on the layout
        # part but listed WITHOUT it; the namespace difference must never be
        # treated as dangling. A layout whose object genuinely does not exist
        # is still pruned.
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<layoutAssignments><layout>et4ae5__Automated_Send__c-et4ae5__Active Send Layout</layout></layoutAssignments>'
               '<layoutAssignments><layout>MissingObj__c-Missing Layout</layout></layoutAssignments>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {'layoutAssignments': [c for c in root if c.tag == pp.M + 'layoutAssignments']}

        def fake_list(sf, org, mdtype):
            if mdtype == 'Layout':
                return (['et4ae5__Automated_Send__c-Active Send Layout'], None)
            return ([], None)

        def fake_query(sf, org, soql):
            # MissingObj__c does not exist in EntityDefinition -> dangling
            return ([], None)

        with mock.patch.object(pp.engine, 'list_metadata', side_effect=fake_list), \
             mock.patch.object(pp.engine, 'tooling_query', side_effect=fake_query):
            removals = pp.prefetch_dangling('sf', 'org', groups, '68.0', pp.Logger(True))
        self.assertEqual(removals, [('Layout', 'MissingObj__c-Missing Layout')])

    def test_prefetch_layout_hd_object_not_pruned(self):
        # __hd (analytics) layouts are not enumerated by listMetadata, but their
        # OBJECT exists: absence from the listing is NOT proof of dangling, so
        # the reference is left to the authoritative dry-run.
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<layoutAssignments><layout>ForecastingItem__hd-Forecasting Item Layout</layout></layoutAssignments>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {'layoutAssignments': [c for c in root if c.tag == pp.M + 'layoutAssignments']}

        def fake_list(sf, org, mdtype):
            if mdtype == 'Layout':
                return (['SomeObj-Some Layout'], None)
            return ([], None)

        def fake_query(sf, org, soql):
            if 'EntityDefinition' in soql:
                return ([{'QualifiedApiName': 'ForecastingItem__hd'}], None)
            return ([], None)

        with mock.patch.object(pp.engine, 'list_metadata', side_effect=fake_list), \
             mock.patch.object(pp.engine, 'tooling_query', side_effect=fake_query):
            removals = pp.prefetch_dangling('sf', 'org', groups, '68.0', pp.Logger(True))
        self.assertEqual(removals, [])

    def test_prefetch_mdt_uses_entity_definition(self):
        # Custom metadata TYPES exist in EntityDefinition but are NOT enumerated
        # by `list metadata --metadata-type CustomMetadata`: EntityDefinition is
        # the existence oracle, and list_metadata must not be called for them.
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<customMetadataTypeAccesses><name>Config__mdt</name></customMetadataTypeAccesses>'
               '<customMetadataTypeAccesses><name>Missing__mdt</name></customMetadataTypeAccesses>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {'customMetadataTypeAccesses': [c for c in root
                                                 if c.tag == pp.M + 'customMetadataTypeAccesses']}

        def fake_query(sf, org, soql):
            if 'EntityDefinition' in soql:
                return ([{'QualifiedApiName': 'Config__mdt'}], None)
            return ([], None)

        with mock.patch.object(pp.engine, 'tooling_query', side_effect=fake_query), \
             mock.patch.object(pp.engine, 'list_metadata') as lm:
            removals = pp.prefetch_dangling('sf', 'org', groups, '68.0', pp.Logger(True))
        lm.assert_not_called()
        self.assertEqual(removals, [('CustomMetadataType', 'Missing__mdt')])

    def test_prefetch_recordtype_preserves_person_account(self):
        # The person-account pseudo-object's record types live on Account
        # (IsPersonType=true) and are NOT enumerated by listMetadata: they must
        # never be treated as dangling. A genuinely absent record type still is.
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<recordTypeVisibilities><recordType>PersonAccount.PersonAccount</recordType></recordTypeVisibilities>'
               '<recordTypeVisibilities><recordType>Idea.InternalIdeasIdeaRecordType</recordType></recordTypeVisibilities>'
               '</Profile>')
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {'recordTypeVisibilities': [c for c in root
                                             if c.tag == pp.M + 'recordTypeVisibilities']}

        def fake_list(sf, org, mdtype):
            if mdtype == 'RecordType':
                return (['Account.Business'], None)
            return ([], None)

        with mock.patch.object(pp.engine, 'list_metadata', side_effect=fake_list):
            removals = pp.prefetch_dangling('sf', 'org', groups, '68.0', pp.Logger(True))
        self.assertEqual(removals, [('RecordType', 'Idea.InternalIdeasIdeaRecordType')])


class TestPrefetchStandards(unittest.TestCase):
    def _groups(self, xml):
        root = pp.etree.fromstring(xml.encode('utf-8'))
        groups = {}
        for el in root:
            groups.setdefault(el.tag.split('}')[-1], []).append(el)
        return groups

    def test_removes_dangling_standard_tabs_only(self):
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<tabVisibilities><tab>standard-Account</tab></tabVisibilities>'
               '<tabVisibilities><tab>standard-DataMaskJobSession</tab></tabVisibilities>'
               '<objectPermissions><object>Account</object></objectPermissions>'
               '<objectPermissions><object>GhostObject</object></objectPermissions>'
               '<objectPermissions><object>MyCustom__c</object></objectPermissions>'
               '<objectPermissions><object>MyMeta__mdt</object></objectPermissions>'
               '<fieldPermissions><field>Account.Name</field></fieldPermissions>'
               '<fieldPermissions><field>Account.GhostField__c</field></fieldPermissions>'
               '<fieldPermissions><field>MyCustom__c.AnyField__c</field></fieldPermissions>'
               '<fieldPermissions><field>MyMeta__mdt.AnyField__c</field></fieldPermissions>'
               '</Profile>')
        groups = self._groups(xml)

        def fake_query(sf, org, soql):
            if 'TabDefinition' in soql:
                return ([{'Name': 'standard-Account'}], None)
            if 'FieldDefinition' in soql:
                # per-object enumeration: only Account.Name exists
                return ([{'EntityDefinition': {'QualifiedApiName': 'Account'},
                         'QualifiedApiName': 'Name'}], None)
            if 'EntityDefinition' in soql:
                return ([{'QualifiedApiName': 'Account'}], None)
            return ([], None)

        with mock.patch.object(pp.engine, 'tooling_query', side_effect=fake_query):
            removals = pp.prefetch_standard_dangling('sf', 'org', groups,
                                                     pp.Logger(True))

        by_type = {}
        for typ, member, source in removals:
            by_type.setdefault(typ, []).append((member, source))

        self.assertEqual(by_type['StandardTab'],
                         [('standard-DataMaskJobSession', 'TabDefinition')])
        # Standard OBJECTS are not removed via EntityDefinition (it does not
        # enumerate external-data / Data Cloud objects): GhostObject is left to
        # the authoritative dry-run, not removed here.
        self.assertNotIn('StandardObject', by_type)
        # Standard FIELDS are NOT removed via FieldDefinition either: it does
        # not enumerate feature-gated fields (Milestones, Live Chat, ...) that
        # the Profile schema still accepts. GhostField__c stays for the dry-run.
        self.assertNotIn('StandardField', by_type)

    def test_source_failure_skips_only_that_source(self):
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<tabVisibilities><tab>standard-Account</tab></tabVisibilities>'
               '<objectPermissions><object>GhostObject</object></objectPermissions>'
               '</Profile>')
        groups = self._groups(xml)

        def fake_query(sf, org, soql):
            if 'TabDefinition' in soql:
                return ([{'Name': 'standard-Account'}], None)
            # EntityDefinition fails
            return (None, 'EXCEEDED_ID_LIMIT')

        with mock.patch.object(pp.engine, 'tooling_query', side_effect=fake_query):
            removals = pp.prefetch_standard_dangling('sf', 'org', groups,
                                                     pp.Logger(True))

        # TabDefinition still produced nothing (Account is valid); EntityDefinition
        # failed so GhostObject must NOT be reported as dangling.
        self.assertEqual(removals, [])

    def test_standard_types_excluded_from_missing_package(self):
        d = tempfile.mkdtemp()
        try:
            xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
                   '<objectPermissions><object>Account</object></objectPermissions>'
                   '</Profile>')
            tree = pp.etree.fromstring(xml.encode('utf-8'))
            seq = [c for c in tree]
            from collections import OrderedDict
            groups = OrderedDict()
            for el in seq:
                groups.setdefault(el.tag.split('}')[-1], []).append(el)
            good = os.path.join(d, 'COMMON', 'X.profile-meta.xml')
            errpkg = os.path.join(d, 'MISSING', 'package.xml')
            todeploy = os.path.join(d, 'COMMON', 'toDeploy.xml')
            errlog = os.path.join(d, 'missing_log.txt')
            st = pp.SharedState(groups, seq, pp.Logger(True), errlog, good, errpkg,
                                todeploy, 'X', '68.0')
            st.removed_by_type = {'StandardObject': {'Account'},
                                  'ApexClass': {'Foo'}}
            st._write_outputs_locked()
            pkg = read_text(errpkg)
            self.assertNotIn('StandardObject', pkg)
            self.assertIn('ApexClass', pkg)
            self.assertIn('Foo', pkg)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestChunking(unittest.TestCase):
    def _state(self, d, n_class=6):
        parts = ['<Profile xmlns="http://soap.sforce.com/2006/04/metadata">']
        for i in range(n_class):
            parts.append('<classAccesses><apexClass>K%d</apexClass><enabled>true</enabled></classAccesses>' % i)
        parts.append('</Profile>')
        tree = pp.etree.fromstring(''.join(parts).encode('utf-8'))
        seq = [c for c in tree]
        from collections import OrderedDict
        groups = OrderedDict()
        for el in seq:
            groups.setdefault(el.tag.split('}')[-1], []).append(el)
        good = os.path.join(d, 'COMMON', 'X.profile-meta.xml')
        errpkg = os.path.join(d, 'MISSING', 'package.xml')
        todeploy = os.path.join(d, 'COMMON', 'toDeploy.xml')
        errlog = os.path.join(d, 'missing_log.txt')
        return pp.SharedState(groups, seq, pp.Logger(True), errlog, good, errpkg,
                              todeploy, 'X', '68.0')

    def test_split_chunks(self):
        d = tempfile.mkdtemp()
        try:
            st = self._state(d, n_class=7)
            n = st.split_chunks('classAccesses', 3)
            self.assertEqual(n, 3)
            self.assertEqual([len(c) for c in st.chunks['classAccesses']], [3, 3, 1])
            self.assertEqual(st.chunk_initials['classAccesses'], [3, 3, 1])
            # the flat block list is untouched by splitting
            self.assertEqual(len(st.groups['classAccesses']), 7)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_split_chunks_zero_means_single(self):
        d = tempfile.mkdtemp()
        try:
            st = self._state(d, n_class=7)
            self.assertEqual(st.split_chunks('classAccesses', 0), 1)
            self.assertEqual([len(c) for c in st.chunks['classAccesses']], [7])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_split_chunks_small_block_single(self):
        d = tempfile.mkdtemp()
        try:
            st = self._state(d, n_class=2)
            self.assertEqual(st.split_chunks('classAccesses', 500), 1)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_clamp_batch_size(self):
        self.assertEqual(_clamp_batch_size(75), pp.MIN_CHUNK_SIZE)
        self.assertEqual(_clamp_batch_size(100), 100)
        self.assertEqual(_clamp_batch_size(200), 200)
        self.assertEqual(_clamp_batch_size(4000), 4000)
        self.assertEqual(_clamp_batch_size(10000), 10000)
        self.assertEqual(_clamp_batch_size(15000), pp.MAX_CHUNK_SIZE)
        self.assertEqual(_clamp_batch_size(0), 0)  # 0 = no chunking, kept
        self.assertEqual(_clamp_batch_size(1), pp.MIN_CHUNK_SIZE)

    def test_apply_chunk_removals_rebuilds_flat(self):
        d = tempfile.mkdtemp()
        try:
            st = self._state(d, n_class=5)
            st.split_chunks('classAccesses', 3)  # chunks [K0,K1,K2] + [K3,K4]
            chunk1 = list(st.chunks['classAccesses'][1])
            new1 = [chunk1[1]]  # keep K4, drop K3
            st.apply_chunk_removals('classAccesses', 1, new1,
                                    [('ApexClass', 'K3', 'no ApexClass named K3 found')], 0)
            self.assertEqual(len(st.groups['classAccesses']), 4)
            self.assertEqual(len(st.chunks['classAccesses'][1]), 1)
            self.assertIn('ApexClass|K3', read_text(os.path.join(d, 'missing_log.txt')))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_record_chunk_aggregates(self):
        d = tempfile.mkdtemp()
        try:
            st = self._state(d, n_class=4)
            st.split_chunks('classAccesses', 2)  # two chunks
            st.record_chunk('classAccesses', 0, True, 'clean')
            st.record_chunk('classAccesses', 1, False, 'no progress')
            ok, reason = st.section_status['classAccesses']
            self.assertFalse(ok)
            self.assertEqual(reason, 'no progress')
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestExtractCommonMembers(unittest.TestCase):
    def _groups(self, xml):
        tree = pp.etree.fromstring(xml.encode('utf-8'))
        from collections import OrderedDict
        groups = OrderedDict()
        for el in tree:
            groups.setdefault(el.tag.split('}')[-1], []).append(el)
        return groups

    def test_extract_common_members(self):
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<classAccesses><apexClass>Foo</apexClass></classAccesses>'
               '<flowAccesses><flow>MyFlow</flow></flowAccesses>'
               '<fieldPermissions><field>Account.Name</field></fieldPermissions>'
               '<fieldPermissions><field>MyObj__c.MyField__c</field></fieldPermissions>'
               '<objectPermissions><object>MyObj__c</object></objectPermissions>'
               '<tabVisibilities><tab>standard-Account</tab></tabVisibilities>'
               '<tabVisibilities><tab>MyTab</tab></tabVisibilities>'
               '<loginFlows><flow>LoginFlow1</flow></loginFlows>'
               '</Profile>')
        out = pp.extract_common_members(self._groups(xml))
        self.assertEqual(out['ApexClass'], {'Foo'})
        self.assertEqual(out['Flow'], {'MyFlow', 'LoginFlow1'})
        self.assertEqual(out['CustomField'], {'MyObj__c.MyField__c'})
        self.assertEqual(out['CustomObject'], {'MyObj__c'})
        self.assertEqual(out['CustomTab'], {'MyTab'})
        # standard field and standard tab are excluded
        self.assertNotIn('StandardField', out)
        self.assertNotIn('StandardTab', out)
        self.assertNotIn('StandardObject', out)

    def test_extract_common_members_custom_vs_standard(self):
        """Regression: manifest classification must treat any `__` API name as
        custom (big/external objects, platform events) and a standard field on a
        custom object as standard — not the old `endswith('__c')` / `'__c' in`
        substring heuristics."""
        xml = ('<Profile xmlns="http://soap.sforce.com/2006/04/metadata">'
               '<fieldPermissions><field>Account.MyField__c</field></fieldPermissions>'
               '<fieldPermissions><field>MyObj__c.CreatedDate</field></fieldPermissions>'
               '<fieldPermissions><field>ns__Obj__c.ns__F__c</field></fieldPermissions>'
               '<objectPermissions><object>Account</object></objectPermissions>'
               '<objectPermissions><object>MyObj__c</object></objectPermissions>'
               '<objectPermissions><object>BigObj__b</object></objectPermissions>'
               '<objectPermissions><object>Event__e</object></objectPermissions>'
               '<objectPermissions><object>ExtObj__x</object></objectPermissions>'
               '</Profile>')
        out = pp.extract_common_members(self._groups(xml))
        # custom fields (field component carries `__`)
        self.assertEqual(out['CustomField'], {'Account.MyField__c', 'ns__Obj__c.ns__F__c'})
        # a standard field on a custom object stays STANDARD (was CustomField)
        self.assertNotIn('MyObj__c.CreatedDate', out.get('CustomField', set()))
        # custom objects with any custom suffix, not just `__c`
        self.assertEqual(out['CustomObject'],
                         {'MyObj__c', 'BigObj__b', 'Event__e', 'ExtObj__x'})
        self.assertNotIn('StandardObject', out)


class TestProfileJsonToXml(unittest.TestCase):
    """Serializer for readMetadata Profile objects (no network required)."""

    NS = 'http://soap.sforce.com/2006/04/metadata'

    def _sections(self, xml):
        root = pp.etree.fromstring(xml)
        out = {}
        for el in root:
            if isinstance(el.tag, str):
                k = el.tag.split('}')[-1]
                out[k] = out.get(k, 0) + 1
        return out

    def test_scalar_and_list_sections(self):
        data = {
            'fullName': 'Admin',
            'custom': True,
            'userLicense': 'Salesforce',
            'fieldPermissions': [
                {'editable': False, 'field': 'Account.Name', 'readable': True},
                {'editable': True, 'field': 'MyObj__c.MyField__c', 'readable': False},
            ],
            'tabVisibilities': [{'tab': 'standard-Account', 'visibility': 'Hidden'}],
        }
        xml = profile_json_to_xml(data, clean=False)
        root = pp.etree.fromstring(xml)
        self.assertEqual(root.tag, '{%s}Profile' % self.NS)
        secs = self._sections(xml)
        self.assertEqual(secs['fieldPermissions'], 2)
        self.assertEqual(secs['tabVisibilities'], 1)
        self.assertEqual(secs['userLicense'], 1)
        self.assertEqual(secs['custom'], 1)
        # fullName must never leak into the XML
        self.assertNotIn('fullName', secs)
        # custom scalar renders as lowercase boolean text
        custom = root.find('{%s}custom' % self.NS)
        self.assertEqual(custom.text, 'true')

    def test_clean_strips_non_portable_sections(self):
        data = {
            'fullName': 'Admin',
            'custom': False,
            'userLicense': 'Salesforce',
            'loginIpRanges': [],
            'loginHours': [],
            'userPermissions': [{'enabled': True, 'name': 'ViewSetup'}],
        }
        xml = profile_json_to_xml(data, clean=True)
        secs = self._sections(xml)
        self.assertNotIn('userLicense', secs)
        self.assertNotIn('loginIpRanges', secs)
        self.assertNotIn('loginHours', secs)
        self.assertEqual(secs['userPermissions'], 1)

    def test_boolean_and_string_scalars(self):
        # jsforce types some flags inconsistently (e.g. viewAllFields as "false"
        # string); both must serialize to lowercase text.
        data = {
            'objectPermissions': [
                {'object': 'Account', 'allowRead': True, 'viewAllFields': 'false'},
            ],
        }
        xml = profile_json_to_xml(data, clean=True)
        root = pp.etree.fromstring(xml)
        op = root.find('{%s}objectPermissions' % self.NS)
        self.assertEqual(op.find('{%s}allowRead' % self.NS).text, 'true')
        self.assertEqual(op.find('{%s}viewAllFields' % self.NS).text, 'false')


class TestMerge(unittest.TestCase):
    """Tests for the alignment merge module (pure functions)."""

    NS = 'http://soap.sforce.com/2006/04/metadata'

    @classmethod
    def _profile(cls, sections_xml):
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<Profile xmlns="%s">\n%s\n</Profile>\n'
                % (cls.NS, sections_xml))

    @classmethod
    def _permissionset(cls, sections_xml):
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<PermissionSet xmlns="%s">\n%s\n</PermissionSet>\n'
                % (cls.NS, sections_xml))

    @staticmethod
    def _merge(src_sections, dst_sections):
        return TestMerge._merge_with_read_only(src_sections, dst_sections, None)

    @staticmethod
    def _merge_with_read_only(src_sections, dst_sections, read_only):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._profile(src_sections))
            write_text(dst, TestMerge._profile(dst_sections))
            return pp.merge_profiles(src, dst, read_only_fields=read_only)

    def test_dest_only_tab_is_turned_off(self):
        xml, manual_ops, changes = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>'),
        )
        root = pp.etree.fromstring(xml)
        tabs = {el.find('{%s}tab' % self.NS).text: el.find('{%s}visibility' % self.NS).text
                for el in root.findall('{%s}tabVisibilities' % self.NS)}
        self.assertEqual(tabs['TabA__c'], 'DefaultOn')   # source value wins
        self.assertEqual(tabs['TabB__c'], 'Hidden')      # dest-only -> off
        self.assertEqual(manual_ops, [])
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'revoke')
        self.assertEqual(changes[0]['old_values'], {'visibility': 'DefaultOn'})

    def test_dest_only_entry_already_off_is_kept_off(self):
        xml, manual_ops, changes = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<tabVisibilities><tab>TabB__c</tab><visibility>Hidden</visibility></tabVisibilities>'),
        )
        # TabB is destination-only and already Hidden: the align deliverable
        # still states it (explicit OFF, an explicit no-op) - every destination
        # entry is in the file, but nothing is reported as a change.
        root = pp.etree.fromstring(xml)
        tabs = {el.find('{%s}tab' % self.NS).text:
                el.find('{%s}visibility' % self.NS).text
                for el in root.findall('{%s}tabVisibilities' % self.NS)}
        self.assertEqual(tabs['TabA__c'], 'DefaultOn')
        self.assertEqual(tabs['TabB__c'], 'Hidden')
        self.assertEqual(changes, [])
        self.assertEqual(manual_ops, [])

    def test_plain_preserve_keeps_dest_only_on_tab_verbatim(self):
        # Plain prune (preserve_dest_only=True): a destination-only ON tab is
        # kept VERBATIM, never turned off.
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._profile(
                '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>'))
            write_text(dst, TestMerge._profile(
                ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
                 '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>')))
            xml, manual_ops, changes = pp.merge_profiles(
                src, dst, preserve_dest_only=True)
        root = pp.etree.fromstring(xml)
        tabs = {el.find('{%s}tab' % self.NS).text:
                el.find('{%s}visibility' % self.NS).text
                for el in root.findall('{%s}tabVisibilities' % self.NS)}
        self.assertEqual(tabs['TabB__c'], 'DefaultOn')  # verbatim, NOT Hidden
        self.assertEqual(changes, [])
        self.assertEqual(manual_ops, [])

    def test_align_materializes_dest_only_already_off_generic_entry(self):
        # Align: a destination-only entry that is already fully off is
        # materialized OFF anyway (every destination entry is in the file),
        # and reported as NO change (its values do not move).
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._profile(
                '<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>'))
            write_text(dst, TestMerge._profile(
                ('<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>\n'
                 '<classAccesses><apexClass>B_cls</apexClass><enabled>false</enabled></classAccesses>')))
            xml, manual_ops, changes = pp.merge_profiles(src, dst)
        root = pp.etree.fromstring(xml)
        classes = {el.find('{%s}apexClass' % self.NS).text:
                   el.find('{%s}enabled' % self.NS).text
                   for el in root.findall('{%s}classAccesses' % self.NS)}
        self.assertEqual(classes['B_cls'], 'false')  # present, off
        self.assertEqual(changes, [])
        self.assertEqual(manual_ops, [])

    def test_align_object_permissions_off_includes_view_all_fields(self):
        # objectPermissions OFF entries must state viewAllFields=false too:
        # omitting it from a PermissionSet deploy would revoke it, from a
        # Profile deploy would leave the destination value untouched.
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._profile(
                '<objectPermissions><object>Acc</object><allowRead>true</allowRead></objectPermissions>'))
            write_text(dst, TestMerge._profile(
                ('<objectPermissions><object>Acc</object><allowRead>true</allowRead></objectPermissions>\n'
                 '<objectPermissions><object>Other</object><allowRead>false</allowRead>'
                 '<allowCreate>false</allowCreate><allowEdit>false</allowEdit>'
                 '<allowDelete>false</allowDelete><viewAllRecords>false</viewAllRecords>'
                 '<modifyAllRecords>false</modifyAllRecords>'
                 '<viewAllFields>true</viewAllFields></objectPermissions>')))
            xml, manual_ops, changes = pp.merge_profiles(src, dst)
        root = pp.etree.fromstring(xml)
        offs = {el.find('{%s}object' % self.NS).text: el
                for el in root.findall('{%s}objectPermissions' % self.NS)}
        other = offs['Other']
        self.assertEqual(other.find('{%s}viewAllFields' % self.NS).text, 'false')
        # the destination had viewAllFields=true -> this IS a reported revoke
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['old_values']['viewAllFields'], 'true')

    def test_source_only_entry_already_off_is_skipped(self):
        xml, manual_ops, changes = self._merge(
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<tabVisibilities><tab>TabB__c</tab><visibility>Hidden</visibility></tabVisibilities>'),
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
        )
        # TabB exists only in the source and is already Hidden (off): the
        # destination already denies it implicitly, so there is nothing to
        # change and it must not be reported as a revoke.
        root = pp.etree.fromstring(xml)
        tabs = [el.find('{%s}tab' % self.NS).text
                for el in root.findall('{%s}tabVisibilities' % self.NS)]
        self.assertEqual(tabs, ['TabA__c'])
        self.assertEqual(changes, [])
        self.assertEqual(manual_ops, [])

    def test_merge_preserves_document_order_with_tabs_in_place(self):
        # Regression: the tab section must keep its original document position.
        # It used to be hoisted to the top of the merged file, which reordered
        # the output and produced spurious git adds/removes for entries that
        # were not touched at all.
        sections = ('<classAccesses><apexClass>A</apexClass><enabled>true</enabled></classAccesses>\n'
                    '<fieldPermissions><field>Acc.F__c</field><readable>true</readable><editable>true</editable></fieldPermissions>\n'
                    '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
                    '<userPermissions><enabled>true</enabled><name>ViewSetup</name></userPermissions>')
        xml, _, _ = self._merge(sections, sections)
        root = pp.etree.fromstring(xml)
        order = [c.tag.split('}')[-1] for c in root]
        self.assertEqual(order, ['classAccesses', 'fieldPermissions',
                                 'tabVisibilities', 'userPermissions'])

    def test_ps_plain_preserve_keeps_tab_settings_position(self):
        # PermissionSet plain prune (preserve_dest_only=True): tabSettings sits
        # in the middle of the document and must stay there in the merged file.
        body = ('<classAccesses><apexClass>A</apexClass><enabled>true</enabled></classAccesses>\n'
                '<tabSettings><tab>standard-Account</tab><visibility>Available</visibility></tabSettings>\n'
                '<userPermissions><enabled>true</enabled><name>ViewSetup</name></userPermissions>')
        src = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<PermissionSet xmlns="%s">\n%s\n</PermissionSet>\n' % (self.NS, body))
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, 's.xml'); dp = os.path.join(d, 'd.xml')
            write_text(sp, src); write_text(dp, src)
            xml, _, _ = pp.merge_profiles(sp, dp, preserve_dest_only=True)
        root = pp.etree.fromstring(xml)
        order = [c.tag.split('}')[-1] for c in root]
        self.assertEqual(order, ['classAccesses', 'tabSettings', 'userPermissions'])

    def test_read_only_field_editable_not_diffed(self):
        # A read-only field (e.g. compound address) with editable=true on BOTH
        # sides: normalization forces false in the merged, but the editable
        # flag must NOT be diffed against the destination's dead true value
        # (it would surface a phantom revoke).
        xml, manual_ops, changes = TestMerge._merge_with_read_only(
            '<fieldPermissions><field>Account.BillingAddress</field>'
            '<readable>true</readable><editable>true</editable></fieldPermissions>',
            '<fieldPermissions><field>Account.BillingAddress</field>'
            '<readable>true</readable><editable>true</editable></fieldPermissions>',
            {'Account.BillingAddress'},
        )
        self.assertEqual(changes, [])
        self.assertEqual(manual_ops, [])
        # The merged still normalizes editable to false (correct effective value).
        root = pp.etree.fromstring(xml)
        fp = root.findall('{%s}fieldPermissions' % self.NS)[0]
        self.assertEqual(fp.find('{%s}editable' % self.NS).text, 'false')

    def test_read_only_field_readable_still_diffed(self):
        # `readable` remains meaningful for read-only fields: a readable
        # difference must still be reported (as a grant, here).
        xml, manual_ops, changes = TestMerge._merge_with_read_only(
            '<fieldPermissions><field>Account.BillingAddress</field>'
            '<readable>true</readable><editable>false</editable></fieldPermissions>',
            '<fieldPermissions><field>Account.BillingAddress</field>'
            '<readable>false</readable><editable>true</editable></fieldPermissions>',
            {'Account.BillingAddress'},
        )
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'grant')
        self.assertEqual(changes[0]['old_values'], {'readable': 'false'})

    def test_diff_profiles(self):
        src = TestMerge._profile(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
            '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
            '<fieldPermissions><field>Acc.F__c</field><readable>true</readable><editable>true</editable></fieldPermissions>\n'
            '<fieldPermissions><field>Acc.E__c</field><readable>false</readable><editable>false</editable></fieldPermissions>')
        dst = TestMerge._profile(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
            '<tabVisibilities><tab>TabC__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
            '<fieldPermissions><field>Acc.F__c</field><readable>true</readable><editable>false</editable></fieldPermissions>')
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, 's.xml'); dp = os.path.join(d, 'd.xml')
            write_text(sp, src); write_text(dp, dst)
            res = pp.diff_profiles(sp, dp)
        tv = res['tabVisibilities']
        self.assertEqual(tv['source_count'], 2)
        self.assertEqual(tv['dest_count'], 2)
        self.assertEqual([x['key'] for x in tv['only_source']], [('TabB__c',)])
        self.assertEqual([x['key'] for x in tv['only_dest']], [('TabC__c',)])
        self.assertEqual(tv['different'], [])
        self.assertEqual([x['key'] for x in tv['common']], [('TabA__c',)])
        fp = res['fieldPermissions']
        self.assertEqual([x['key'] for x in fp['only_source']], [('Acc.E__c',)])
        self.assertEqual(len(fp['common']), 0)
        self.assertEqual(len(fp['different']), 1)
        self.assertEqual(fp['different'][0]['key'], ('Acc.F__c',))
        self.assertEqual(fp['different'][0]['diffs'], [('editable', 'true', 'false')])
        self.assertEqual(fp['different'][0]['source']['readable'], 'true')
        self.assertEqual(fp['different'][0]['dest']['editable'], 'false')

    def test_diff_profiles_common_entries_with_values(self):
        src = TestMerge._profile(
            '<fieldPermissions><field>Acc.F__c</field><readable>true</readable><editable>true</editable></fieldPermissions>\n'
            '<fieldPermissions><field>Acc.G__c</field><readable>false</readable><editable>false</editable></fieldPermissions>')
        dst = TestMerge._profile(
            '<fieldPermissions><field>Acc.F__c</field><readable>true</readable><editable>true</editable></fieldPermissions>\n'
            '<fieldPermissions><field>Acc.G__c</field><readable>false</readable><editable>false</editable></fieldPermissions>')
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, 's.xml'); dp = os.path.join(d, 'd.xml')
            write_text(sp, src); write_text(dp, dst)
            res = pp.diff_profiles(sp, dp)
        fp = res['fieldPermissions']
        self.assertEqual(fp['different'], [])
        self.assertEqual(len(fp['common']), 2)
        common_by_key = {x['key']: x['values'] for x in fp['common']}
        self.assertEqual(common_by_key[('Acc.F__c',)],
                         {'field': 'Acc.F__c', 'readable': 'true', 'editable': 'true'})
        self.assertEqual(common_by_key[('Acc.G__c',)],
                         {'field': 'Acc.G__c', 'readable': 'false', 'editable': 'false'})

    def test_diff_json_and_xml_written(self):
        sections = {
            'fieldPermissions': {
                'source_count': 3, 'dest_count': 2,
                'only_source': [{'key': ('Acc.X__c',), 'values': {'field': 'Acc.X__c', 'readable': 'true', 'editable': 'true'}}],
                'only_dest': [{'key': ('Acc.Y__c',), 'values': {'field': 'Acc.Y__c', 'readable': 'true', 'editable': 'true'}}],
                'common': [{'key': ('Acc.Z__c',), 'values': {'field': 'Acc.Z__c', 'readable': 'false', 'editable': 'false'}}],
                'different': [{'key': ('Acc.W__c',),
                               'source': {'field': 'Acc.W__c', 'editable': 'true'},
                               'dest': {'field': 'Acc.W__c', 'editable': 'false'},
                               'diffs': [('editable', 'true', 'false')]}],
                'key_spec': ['field'],
            },
        }
        with tempfile.TemporaryDirectory() as d:
            jp = pp.write_diff_json(sections, 'a', 'b', d)
            xp = pp.write_diff_xml(sections, 'a', 'b', d)
            import json as _json
            data = _json.load(open(jp, encoding='utf-8'))
            self.assertEqual(data['sections']['fieldPermissions']['common_count'], 1)
            self.assertEqual(
                data['sections']['fieldPermissions']['common'][0]['values']['editable'],
                'false')
            xml_text = open(xp, encoding='utf-8').read()
            self.assertIn('Acc.Z__c', xml_text)
            self.assertIn('common', xml_text)

    def test_diff_report_renders_summary_and_details(self):
        sections = {
            'fieldPermissions': {
                'source_count': 3, 'dest_count': 2,
                'only_source': [{'key': ('Acc.X__c',), 'values': {}}],
                'only_dest': [{'key': ('Acc.Y__c',), 'values': {}}],
                'common': [{'key': ('Acc.C__c',), 'values': {}}],
                'different': [{'key': ('Acc.Z__c',), 'source': {}, 'dest': {},
                               'diffs': [('editable', 'true', 'false')]}],
                'key_spec': ['field'],
            },
        }
        text = pp.render_diff_report(sections, 'mysandbox "Admin"', 'devsandbox "Admin"')
        self.assertIn('PROFILE DIFF', text)
        self.assertIn('fieldPermissions', text)
        self.assertIn('only in source (1)', text)
        self.assertIn('Acc.Z__c', text)
        self.assertIn("source='true' dest='false'", text)

    def test_diff_report_only_entries_show_their_values(self):
        """The report must explain HOW an only-source / only-dest entry is
        valued (readable/editable, CRUD flags...), not just list its name.
        The key child is NOT repeated (already in the label)."""
        sections = {
            'fieldPermissions': {
                'source_count': 1, 'dest_count': 0,
                'only_source': [{'key': ('User.Email',),
                                 'values': {'field': 'User.Email',
                                            'readable': 'true',
                                            'editable': 'false'}}],
                'only_dest': [], 'common': [], 'different': [],
                'key_spec': ['field'],
            },
            'objectPermissions': {
                'source_count': 0, 'dest_count': 1,
                'only_source': [],
                'only_dest': [{'key': ('Account',),
                               'values': {'object': 'Account',
                                          'allowRead': 'true',
                                          'allowCreate': 'true',
                                          'allowEdit': 'true',
                                          'allowDelete': 'false',
                                          'viewAllRecords': 'false',
                                          'modifyAllRecords': 'false'}}],
                'common': [], 'different': [],
                'key_spec': ['object'],
            },
        }
        text = pp.render_diff_report(sections, 'src', 'dst')
        self.assertIn('readable=true, editable=false', text)
        self.assertIn('allowRead=true', text)
        self.assertIn('allowDelete=false', text)
        self.assertIn('modifyAllRecords=false', text)
        # the key child is shown in the label only, not repeated in the values
        self.assertNotIn('object=Account', text)
        self.assertNotIn('field=User.Email', text)

    def test_source_only_entry_is_granted(self):
        xml, manual_ops, changes = self._merge(
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>'),
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
        )
        # TabB exists only in the source and is ON: deploying the merged
        # profile turns it ON in the destination -> grant.
        root = pp.etree.fromstring(xml)
        tabs = {el.find('{%s}tab' % self.NS).text: el.find('{%s}visibility' % self.NS).text
                for el in root.findall('{%s}tabVisibilities' % self.NS)}
        self.assertEqual(tabs['TabB__c'], 'DefaultOn')
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'grant')
        self.assertEqual(changes[0]['old_values'], {'visibility': None})

    def test_shared_entry_source_off_dest_on_is_revoked(self):
        xml, manual_ops, changes = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>Hidden</visibility></tabVisibilities>',
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
        )
        # Same tab in both, source OFF (Hidden), dest ON: merged keeps the
        # source OFF value -> revoke.
        root = pp.etree.fromstring(xml)
        tab = root.findall('{%s}tabVisibilities' % self.NS)[0]
        self.assertEqual(tab.find('{%s}visibility' % self.NS).text, 'Hidden')
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'revoke')
        self.assertEqual(changes[0]['old_values'], {'visibility': 'DefaultOn'})

    def test_shared_entry_source_on_dest_off_is_granted(self):
        xml, manual_ops, changes = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
            '<tabVisibilities><tab>TabA__c</tab><visibility>Hidden</visibility></tabVisibilities>',
        )
        # Same tab in both, source ON, dest OFF (Hidden): merged keeps the
        # source ON value -> grant.
        root = pp.etree.fromstring(xml)
        tab = root.findall('{%s}tabVisibilities' % self.NS)[0]
        self.assertEqual(tab.find('{%s}visibility' % self.NS).text, 'DefaultOn')
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'grant')
        self.assertEqual(changes[0]['old_values'], {'visibility': 'Hidden'})

    def test_dest_only_layout_assignment_is_manual(self):
        xml, manual_ops, changes = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<layoutAssignments><layout>Account-Account Layout</layout></layoutAssignments>'),
        )
        self.assertEqual(len(manual_ops), 1)
        self.assertEqual(manual_ops[0]['section'], 'layoutAssignments')
        self.assertIn('Account-Account Layout', manual_ops[0]['item'])
        self.assertIn('page layout assignment', manual_ops[0]['operation'])
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'removed')

    def test_plain_preserve_keeps_dest_only_layout_assignment_verbatim(self):
        # Plain prune (preserve_dest_only=True): a destination-only layout
        # assignment cannot be turned off, so it is KEPT VERBATIM (the plain
        # deliverable states every destination-valued entry; nothing to do
        # manually because nothing changes in the destination).
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._profile(
                '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>'))
            write_text(dst, TestMerge._profile(
                ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
                 '<layoutAssignments><layout>Account-Account Layout</layout>'
                 '<recordType>Account.Partner</recordType></layoutAssignments>\n'
                 '<loginFlows><flow>MyLoginFlow</flow>'
                 '<friendlyName>L</friendlyName><flowType>Flow</flowType></loginFlows>')))
            xml, manual_ops, changes = pp.merge_profiles(
                src, dst, preserve_dest_only=True)
        root = pp.etree.fromstring(xml)
        lays = [el for el in root
                if el.tag == '{%s}layoutAssignments' % self.NS]
        self.assertEqual(len(lays), 1)
        self.assertEqual(lays[0].find('{%s}layout' % self.NS).text,
                         'Account-Account Layout')
        self.assertEqual(lays[0].find('{%s}recordType' % self.NS).text,
                         'Account.Partner')
        flows = [el for el in root if el.tag == '{%s}loginFlows' % self.NS]
        self.assertEqual(len(flows), 1)
        self.assertEqual(flows[0].find('{%s}flow' % self.NS).text,
                         'MyLoginFlow')
        self.assertEqual(manual_ops, [])
        self.assertEqual(changes, [])

    def test_cross_type_align_ps_to_profile_dest_only_non_alignable_is_manual(self):
        # Cross-type PS -> Profile align must behave EXACTLY like a
        # Profile -> Profile align: destination-only non-alignable sections
        # (layoutAssignments) are manual operations, NOT kept verbatim.
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._permissionset(
                '<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>'))
            write_text(dst, TestMerge._profile(
                ('<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>\n'
                 '<layoutAssignments><layout>Account-Account Layout</layout>'
                 '<recordType>Account.Partner</recordType></layoutAssignments>')))
            xml, manual_ops, changes = pp.merge_profiles(src, dst)
        self.assertEqual(len(manual_ops), 1)
        self.assertEqual(manual_ops[0]['section'], 'layoutAssignments')
        root = pp.etree.fromstring(xml)
        self.assertEqual([e for e in root
                          if e.tag == '{%s}layoutAssignments' % self.NS], [])

    def test_cross_type_plain_ps_to_profile_preserves_dest_only_non_alignable(self):
        # Cross-type PS -> Profile plain (preserve_dest_only=True) keeps the
        # destination-only layoutAssignments VERBATIM - exactly like a
        # Profile -> Profile plain.
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._permissionset(
                '<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>'))
            write_text(dst, TestMerge._profile(
                ('<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>\n'
                 '<layoutAssignments><layout>Account-Account Layout</layout>'
                 '<recordType>Account.Partner</recordType></layoutAssignments>')))
            xml, manual_ops, changes = pp.merge_profiles(src, dst, preserve_dest_only=True)
        root = pp.etree.fromstring(xml)
        lays = [e for e in root if e.tag == '{%s}layoutAssignments' % self.NS]
        self.assertEqual(len(lays), 1)
        self.assertEqual(lays[0].find('{%s}layout' % self.NS).text,
                         'Account-Account Layout')
        self.assertEqual(lays[0].find('{%s}recordType' % self.NS).text,
                         'Account.Partner')
        self.assertEqual(manual_ops, [])
        self.assertEqual(changes, [])

    def test_align_still_reports_dest_only_non_alignable_as_manual(self):
        # Align (preserve_dest_only=False, the default): destination-only
        # loginFlows remain a MANUAL operation (no deploy-able off value).
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, TestMerge._profile(
                '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>'))
            write_text(dst, TestMerge._profile(
                ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
                 '<loginFlows><flow>MyLoginFlow</flow>'
                 '<friendlyName>L</friendlyName><flowType>Flow</flowType></loginFlows>')))
            xml, manual_ops, changes = pp.merge_profiles(src, dst)
        self.assertEqual(len(manual_ops), 1)
        self.assertEqual(manual_ops[0]['section'], 'loginFlows')
        self.assertEqual(changes[0]['kind'], 'removed')
        root = pp.etree.fromstring(xml)
        self.assertEqual([el for el in root if el.tag == '{%s}loginFlows' % self.NS], [])

    def test_layout_change_same_slot_is_deploy_change_not_manual(self):
        """Same object+recordType, DIFFERENT layout: this is a CHANGE the deploy
        applies (source-authoritative), not a destination-only manual removal."""
        xml, manual_ops, changes = self._merge(
            '<layoutAssignments><layout>Account-Account Layout</layout></layoutAssignments>',
            '<layoutAssignments><layout>Account-Other Layout</layout></layoutAssignments>',
        )
        # no manual operation: the deploy resolves it
        self.assertEqual(manual_ops, [])
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'layout_change')
        self.assertEqual(changes[0]['object'], 'Account')
        self.assertEqual(changes[0]['key'], 'Account-Account Layout')
        self.assertEqual(changes[0]['old_values']['layout'], 'Account-Other Layout')
        # merged profile carries the SOURCE layout
        root = pp.etree.fromstring(xml)
        layouts = [el.find('{%s}layout' % self.NS).text
                   for el in root.findall('{%s}layoutAssignments' % self.NS)]
        self.assertEqual(layouts, ['Account-Account Layout'])

    def test_layout_change_record_type_scopes_slots(self):
        """Same object but different recordType = separate slots: one is a
        change, the other is a destination-only removal."""
        xml, manual_ops, changes = self._merge(
            '<layoutAssignments><layout>Account-Account Layout</layout><recordType>Foo.Bar</recordType></layoutAssignments>',
            ('<layoutAssignments><layout>Account-Other Layout</layout><recordType>Foo.Bar</recordType></layoutAssignments>\n'
             '<layoutAssignments><layout>Account-Account Layout</layout><recordType>Foo.Baz</recordType></layoutAssignments>'),
        )
        kinds = sorted(c['kind'] for c in changes)
        self.assertEqual(kinds, ['layout_change', 'removed'])
        # the removal is the destination-only recordType slot
        removed = next(c for c in changes if c['kind'] == 'removed')
        self.assertEqual(removed['object'], 'Account')
        self.assertEqual(len(manual_ops), 1)

    def test_what_is_changed_reports_layout_change(self):
        xml, _, changes = self._merge(
            '<layoutAssignments><layout>Account-Account Layout</layout></layoutAssignments>',
            '<layoutAssignments><layout>Account-Other Layout</layout></layoutAssignments>',
        )
        with tempfile.TemporaryDirectory() as d:
            path = pp.write_what_is_changed(os.path.join(d, 'w.txt'), changes, 'devorg')
            s = read_text(path)
        self.assertIn('LAYOUT CHANGED (applied by the deploy)', s)
        self.assertIn('LAYOUT CHANGED: 1', s)
        self.assertIn('<layout>Account-Account Layout</layout>', s)
        self.assertIn('old layout from devorg: Account-Other Layout', s)

    def test_named_layout_and_default_coexist_not_a_change(self):
        """The User object's default layout (`User-User Layout`) and its named
        layout (`UserAlt-User Profile Layout`) are TWO independent assignment
        slots that coexist in a profile. A destination-only named layout is a
        removal (manual op), not a change of the default layout."""
        xml, manual_ops, changes = self._merge(
            '<layoutAssignments><layout>User-User Layout</layout></layoutAssignments>',
            ('<layoutAssignments><layout>User-User Layout</layout></layoutAssignments>\n'
             '<layoutAssignments><layout>UserAlt-User Profile Layout</layout></layoutAssignments>'),
        )
        # source keeps its default layout; the dest-only named layout is removed.
        root = pp.etree.fromstring(xml)
        layouts = sorted(el.find('{%s}layout' % self.NS).text
                         for el in root.findall('{%s}layoutAssignments' % self.NS))
        self.assertEqual(layouts, ['User-User Layout'])
        kinds = [c['kind'] for c in changes]
        self.assertEqual(kinds, ['removed'])
        self.assertEqual(len(manual_ops), 1)
        self.assertIn('UserAlt-User Profile Layout', manual_ops[0]['item'])


    def test_removed_non_alignable_detects_dropped_layout(self):
        with tempfile.TemporaryDirectory() as d:
            orig = os.path.join(d, 'orig.xml')
            clean = os.path.join(d, 'clean.xml')
            write_text(orig, self._profile(
                '<layoutAssignments><layout>Lead-Lead Layout</layout></layoutAssignments>'))
            write_text(clean, self._profile(''))
            ops = pp.removed_non_alignable(orig, clean)
            self.assertEqual(len(ops), 1)
            self.assertEqual(ops[0]['section'], 'layoutAssignments')
            self.assertIn('Lead-Lead Layout', ops[0]['item'])

    def test_format_ops_table_is_aligned(self):
        ops = [{'section': 'layoutAssignments', 'item': 'X-Y Layout',
                'operation': 'Remove the page layout assignment',
                'where': 'Setup > Object Manager'}]
        table = pp.format_ops_table(ops)
        self.assertIn('SECTION', table)
        self.assertIn('X-Y Layout', table)
        self.assertIn('Remove the page layout assignment', table)

    def test_classify_layout_ops_redundant_vs_check(self):
        ops = [
            {'section': 'layoutAssignments', 'object': 'SingleObj',
             'item': 'SingleObj-One Layout', 'operation': 'x', 'where': 'y'},
            {'section': 'layoutAssignments', 'object': 'MultiObj',
             'item': 'MultiObj-Picked Layout', 'operation': 'x', 'where': 'y'},
        ]
        changes = [
            {'kind': 'removed', 'section': 'layoutAssignments', 'object': 'SingleObj'},
            {'kind': 'removed', 'section': 'layoutAssignments', 'object': 'MultiObj'},
            {'kind': 'removed', 'section': 'loginFlows'},  # untouched
        ]
        pp.classify_layout_ops(ops, changes, {'SingleObj': 1, 'MultiObj': 4})
        self.assertEqual(ops[0]['verdict'], 'REDUNDANT (ignorable)')
        self.assertEqual(ops[1]['verdict'], 'NEEDS CHECK')
        self.assertEqual(changes[0]['verdict'], 'redundant')
        self.assertEqual(changes[1]['verdict'], 'check')
        self.assertNotIn('verdict', changes[2])

    def test_format_ops_table_adds_verdict_column(self):
        ops = [{'section': 'layoutAssignments', 'object': 'A', 'item': 'A-Layout',
                'operation': 'Explicit assignment is the only layout',
                'verdict': 'REDUNDANT (ignorable)',
                'where': 'Setup > Object Manager'}]
        table = pp.format_ops_table(ops)
        self.assertIn('VERDICT', table)
        self.assertIn('REDUNDANT (ignorable)', table)
        # the WHERE column is intentionally not rendered
        self.assertNotIn('WHERE', table)
        self.assertNotIn('Setup > Object Manager', table)
        # explicit show_verdict=False drops the column
        table2 = pp.format_ops_table(ops, show_verdict=False)
        self.assertNotIn('VERDICT', table2)

    def test_format_ops_table_sorts_by_verdict(self):
        """Rows are ordered by verdict: REDUNDANT first, then NEEDS CHECK,
        then unclassified."""
        ops = [
            {'section': 'loginFlows', 'item': 'ZFlow', 'operation': 'x', 'verdict': ''},
            {'section': 'layoutAssignments', 'item': 'NeedCheck', 'operation': 'x',
             'verdict': 'NEEDS CHECK'},
            {'section': 'layoutAssignments', 'item': 'Redundant', 'operation': 'x',
             'verdict': 'REDUNDANT (ignorable)'},
        ]
        table = pp.format_ops_table(ops)
        i_red = table.index('Redundant')
        i_chk = table.index('NeedCheck')
        i_oth = table.index('ZFlow')
        self.assertLess(i_red, i_chk)
        self.assertLess(i_chk, i_oth)

    def test_write_manual_ops_splits_redundant_vs_check(self):
        ops = [
            {'section': 'layoutAssignments', 'object': 'Single',
             'item': 'Single-One Layout', 'operation': 'only layout',
             'verdict': 'REDUNDANT (ignorable)', 'where': 'a'},
            {'section': 'layoutAssignments', 'object': 'Multi',
             'item': 'Multi-Picked Layout', 'operation': 'check default',
             'verdict': 'NEEDS CHECK', 'where': 'b'},
        ]
        with tempfile.TemporaryDirectory() as d:
            p = pp.write_manual_ops(os.path.join(d, 'm.txt'), ops, 'X')
            s = read_text(p)
        self.assertIn('REDUNDANT (ignorable) (1)', s)
        self.assertIn('NEEDS CHECK (1)', s)
        # the redundant row is under the redundant section, not the check one
        red_pos = s.index('REDUNDANT (ignorable) (1)')
        check_pos = s.index('NEEDS CHECK (1)')
        self.assertLess(red_pos, check_pos)
        self.assertIn('Single-One Layout', s)
        self.assertIn('Multi-Picked Layout', s)

    def test_write_manual_ops_layout_note_not_repeated_per_row(self):
        ops = [
            {'section': 'layoutAssignments', 'object': 'Single',
             'item': 'Single-One Layout',
             'operation': "Explicit assignment is the object's ONLY layout (= its default); source inherits the same default",
             'verdict': 'REDUNDANT (ignorable)', 'where': 'a'},
            {'section': 'layoutAssignments', 'object': 'Multi',
             'item': 'Multi-Picked Layout',
             'operation': 'Object has 2 layouts; verify this assignment matches the default and change it if it does not',
             'verdict': 'NEEDS CHECK', 'where': 'b'},
        ]
        with tempfile.TemporaryDirectory() as d:
            p = pp.write_manual_ops(os.path.join(d, 'm.txt'), ops, 'X')
            s = read_text(p)
        # The explanation lives once in each section header, not on every row.
        self.assertIn("Explicit assignment is the object's ONLY layout", s)
        self.assertIn('Align the page layout assignment with the source', s)
        # The MANUAL OPERATION table column is dropped (header text keeps
        # "MANUAL OPERATIONS REQUIRED", so assert on the column separator).
        self.assertNotIn('MANUAL OPERATION |', s)
        # Rows no longer carry the repeated operation text.
        self.assertNotIn('only layout', s)
        self.assertNotIn('verify this assignment matches the default and change', s)

    def test_write_prune_what_is_changed(self):
        removed = {'ApexClass': {'Foo', 'Bar'}, 'CustomTab': {'MyTab__c'}}
        ops = [{'section': 'layoutAssignments', 'object': 'A',
                'item': 'A-Layout', 'operation': 'x', 'where': 'Setup > X'}]
        with tempfile.TemporaryDirectory() as d:
            p = pp.write_prune_what_is_changed(
                os.path.join(d, 'wic.txt'), removed, ops, 'devorg')
            s = read_text(p)
        self.assertIn('WHAT IS CHANGED - prune (destination: devorg)', s)
        self.assertIn('REMOVED (dangling references): 3', s)
        self.assertIn('ApexClass: 2', s)
        self.assertIn('- Foo', s)
        self.assertIn('MANUAL (non-alignable sections): 1', s)
        self.assertIn('A-Layout', s)

    def test_normalize_profile_read_only(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<fieldPermissions><field>Obj.Formula__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Account.BillingAddress</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Case.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            n = pp.normalize_profile_read_only(
                p, {'Obj.Formula__c', 'Account.BillingAddress'})
            self.assertEqual(n, 2)
            root = pp.etree.parse(p).getroot()
            def editable(field):
                for el in root:
                    if el.find('{%s}field' % pp.NS).text == field:
                        return el.find('{%s}editable' % pp.NS).text
                return None
            self.assertEqual(editable('Obj.Formula__c'), 'false')
            self.assertEqual(editable('Account.BillingAddress'), 'false')
            # untouched: not in the read-only set
            self.assertEqual(editable('Case.Status'), 'true')
            # idempotent: no further change
            self.assertEqual(pp.normalize_profile_read_only(
                p, {'Obj.Formula__c', 'Account.BillingAddress'}), 0)

    def test_normalize_profile_read_only_empty_set(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<fieldPermissions><field>Obj.Formula__c</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            self.assertEqual(pp.normalize_profile_read_only(p, set()), 0)

    def test_tostring_xml_double_quoted_declaration(self):
        """tostring_xml must emit a DOUBLE-quoted XML declaration, unlike
        lxml's built-in single-quoted one."""
        root = pp.etree.Element(pp.M + 'Profile', nsmap={None: pp.NS})
        data = pp.tostring_xml(root)
        first = data.decode('utf-8').splitlines()[0]
        self.assertEqual(first, '<?xml version="1.0" encoding="UTF-8"?>')
        self.assertNotIn("version='1.0'", first)

    def test_normalized_field_changes(self):
        """normalized_field_changes lists the editable true->false rewrites the
        prune normalization introduced between the original and the clean file."""
        orig = self._profile(
            '<fieldPermissions><field>Account.BillingAddress</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
            '<fieldPermissions><field>Case.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>')
        clean = self._profile(
            '<fieldPermissions><field>Account.BillingAddress</field><editable>false</editable><readable>true</readable></fieldPermissions>\n'
            '<fieldPermissions><field>Case.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>')
        with tempfile.TemporaryDirectory() as d:
            write_text(os.path.join(d, 'o.xml'), orig)
            write_text(os.path.join(d, 'c.xml'), clean)
            changes = pp.normalized_field_changes(
                os.path.join(d, 'o.xml'), os.path.join(d, 'c.xml'))
        self.assertEqual(changes, [{'field': 'Account.BillingAddress',
                                    'old': 'true', 'new': 'false'}])

    def test_write_prune_what_is_changed_normalized_section(self):
        """The plain-prune WIC must include a NORMALIZED section (not only the
        REMOVED references)."""
        removed = {'ApexClass': {'Foo'}}
        normalized = [{'field': 'Account.BillingAddress', 'old': 'true', 'new': 'false'}]
        with tempfile.TemporaryDirectory() as d:
            p = pp.write_prune_what_is_changed(
                os.path.join(d, 'wic.txt'), removed, [], 'devorg', normalized)
            s = read_text(p)
        self.assertIn('NORMALIZED (read-only fields rewritten to editable=false): 1', s)
        self.assertIn('Account.BillingAddress', s)
        self.assertIn('true -> false', s)

    def test_merged_output_indented_one_entry_per_line(self):
        xml, _, _ = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>'),
        )
        s = xml.decode('utf-8')
        # every section tag sits on its own line (no concatenation)
        lines = [ln for ln in s.split('\n') if '<tabVisibilities>' in ln]
        self.assertEqual(len(lines), 2)
        for ln in lines:
            self.assertEqual(ln.count('<tabVisibilities>'), 1)
        # 4-space indentation for sections, 8 for their children
        self.assertIn('\n    <tabVisibilities>', s)
        self.assertIn('\n        <tab>TabB__c</tab>', s)

    def test_field_permissions_names_extraction(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<fieldPermissions><field>User.F__c</field></fieldPermissions>\n'
                '<fieldPermissions><field>et4ae5__O__c.et4ae5__F__c</field></fieldPermissions>\n'
                '<tabVisibilities><tab>T__c</tab></tabVisibilities>'))
            self.assertEqual(pp.field_permissions_names(p),
                             ['User.F__c', 'et4ae5__O__c.et4ae5__F__c'])

    def test_field_permissions_editable_extraction(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<fieldPermissions><field>User.F__c</field><editable>true</editable></fieldPermissions>\n'
                '<fieldPermissions><field>O__c.G__c</field><editable>false</editable></fieldPermissions>\n'
                '<fieldPermissions><field>O__c.H__c</field></fieldPermissions>'))
            self.assertEqual(pp.field_permissions_editable(p),
                             {'User.F__c': 'true', 'O__c.G__c': 'false',
                              'O__c.H__c': ''})

    def test_read_only_field_set_describe_layer_marks_system_fields(self):
        from prune_profile import cli as cli
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, self._profile(
                '<fieldPermissions><field>LiveChatTranscript.ChatKey</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Campaign.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Obj.Formula__c</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            write_text(dst, self._profile(
                '<fieldPermissions><field>LiveChatTranscript.ChatKey</field><editable>false</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Campaign.Status</field><editable>false</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Obj.Formula__c</field><editable>false</editable><readable>true</readable></fieldPermissions>'))
            dt_map = {
                'LiveChatTranscript.ChatKey': 'Text(200)',
                'Campaign.Status': 'Picklist',
                'Obj.Formula__c': 'Formula (Text)',
            }

            def describe(_sf, org, entity):
                if entity == 'LiveChatTranscript':
                    return {'updateable': True,
                            'fields': [{'name': 'ChatKey', 'updateable': False}]}, None
                if entity == 'Campaign':
                    # devorg: whole object locked -> Status looks read-only there;
                    # mysandbox: editable -> must NOT be classified read-only.
                    if org == 'devorg':
                        return {'updateable': False,
                                'fields': [{'name': 'Status', 'updateable': False}]}, None
                    return {'updateable': True,
                            'fields': [{'name': 'Status', 'updateable': True}]}, None
                return {'updateable': True, 'fields': []}, None

            logger = types.SimpleNamespace(log=lambda *a: None)
            with mock.patch.object(cli, 'field_data_types',
                                   return_value=(dt_map, None)), \
                    mock.patch.object(cli, 'standard_entities',
                                      return_value=({'LiveChatTranscript', 'Campaign', 'Obj'}, None)), \
                    mock.patch.object(cli, 'describe_object', side_effect=describe):
                ro = cli._read_only_field_set(
                    'sf', 'mysandbox', 'devorg', src, dst, logger)

        # Formula -> DataType layer; ChatKey -> describe layer (false on both).
        self.assertIn('Obj.Formula__c', ro)
        self.assertIn('LiveChatTranscript.ChatKey', ro)
        # Campaign.Status is editable on mysandbox -> NOT read-only.
        self.assertNotIn('Campaign.Status', ro)

    def test_read_only_field_set_file_source_uses_object_guard(self):
        from prune_profile import cli as cli
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            dst = os.path.join(d, 'dst.xml')
            write_text(src, self._profile(
                '<fieldPermissions><field>LiveChatTranscript.ChatKey</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Campaign.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            write_text(dst, self._profile(
                '<fieldPermissions><field>LiveChatTranscript.ChatKey</field><editable>false</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Campaign.Status</field><editable>false</editable><readable>true</readable></fieldPermissions>'))
            dt_map = {'LiveChatTranscript.ChatKey': 'Text(200)',
                      'Campaign.Status': 'Picklist'}

            def describe(_sf, org, entity):
                if entity == 'LiveChatTranscript':
                    return {'updateable': True,
                            'fields': [{'name': 'ChatKey', 'updateable': False}]}, None
                # Campaign locked at object level on devorg -> guard must reject it.
                return {'updateable': False,
                        'fields': [{'name': 'Status', 'updateable': False}]}, None

            logger = types.SimpleNamespace(log=lambda *a: None)
            with mock.patch.object(cli, 'field_data_types',
                                   return_value=(dt_map, None)), \
                    mock.patch.object(cli, 'standard_entities',
                                      return_value=({'LiveChatTranscript', 'Campaign'}, None)), \
                    mock.patch.object(cli, 'describe_object', side_effect=describe):
                ro = cli._read_only_field_set(
                    'sf', None, 'devorg', src, dst, logger)

        # ChatKey: object updateable + field updateable=False -> read-only.
        self.assertIn('LiveChatTranscript.ChatKey', ro)
        # Campaign.Status: object locked -> rejected despite field False.
        self.assertNotIn('Campaign.Status', ro)

    def test_read_only_field_set_plain_prune_describes_system_fields(self):
        """Plain prune (no destination profile) must ALSO normalize system
        read-only fields via describe, not just DataType. Custom fields are not
        candidates; a field editable in the source org is never normalized even
        when the destination is FLS-locked."""
        from prune_profile import cli as cli
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            write_text(src, self._profile(
                '<fieldPermissions><field>WorkOrder.IsClosed</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>WorkOrder.Subject</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Case.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>Account.MyField__c</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            dt_map = {
                'WorkOrder.IsClosed': 'Checkbox',
                'WorkOrder.Subject': 'Text(80)',
                'Case.Status': 'Picklist',
                'Account.MyField__c': 'Text(200)',
            }
            described = []

            def describe(_sf, org, entity):
                described.append((org, entity))
                if entity == 'WorkOrder':
                    return {'updateable': True,
                            'fields': [{'name': 'IsClosed', 'updateable': False},
                                       {'name': 'Subject', 'updateable': True}]}, None
                if entity == 'Case':
                    # source: editable; dest: object FLS-locked -> must NOT be
                    # classified read-only.
                    if org == 'src':
                        return {'updateable': True,
                                'fields': [{'name': 'Status', 'updateable': True}]}, None
                    return {'updateable': False,
                            'fields': [{'name': 'Status', 'updateable': False}]}, None
                return {'updateable': True, 'fields': []}, None

            logger = types.SimpleNamespace(log=lambda *a: None)
            with mock.patch.object(cli, 'field_data_types',
                                   return_value=(dt_map, None)), \
                    mock.patch.object(cli, 'standard_entities',
                                      return_value=({'WorkOrder', 'Case', 'Account'}, None)), \
                    mock.patch.object(cli, 'describe_object', side_effect=describe):
                ro = cli._read_only_field_set('sf', 'src', 'dst', src, None, logger)

        # system read-only: updateable=False on both orgs -> normalized
        self.assertIn('WorkOrder.IsClosed', ro)
        # editable in source -> kept
        self.assertNotIn('WorkOrder.Subject', ro)
        # FLS-locked on destination only -> kept (not a system read-only field)
        self.assertNotIn('Case.Status', ro)
        # custom field -> not a describe candidate at all
        self.assertNotIn('Account.MyField__c', ro)
        # source-first: Case is never described on dest (source said editable),
        # and the custom field's object is never described.
        self.assertNotIn(('dst', 'Case'), described)
        self.assertNotIn(('src', 'Account'), described)

    def test_read_only_field_set_skips_custom_and_absent_objects(self):
        """Custom objects (BenefitAssignment is custom=True in both orgs) must
        not be described for the system-read-only pass — the describe would
        answer NOT_FOUND. The standard_entities filter keeps only standard
        destination objects, dropping both custom and one-org-only objects."""
        from prune_profile import cli as cli
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'src.xml')
            write_text(src, self._profile(
                '<fieldPermissions><field>WorkOrder.IsClosed</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                '<fieldPermissions><field>BenefitAssignment.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            dt_map = {
                'WorkOrder.IsClosed': 'Checkbox',
                'BenefitAssignment.Status': 'Picklist',
            }
            described = []

            def describe(_sf, org, entity):
                described.append((org, entity))
                return {'updateable': True,
                        'fields': [{'name': 'IsClosed', 'updateable': False},
                                   {'name': 'Status', 'updateable': False}]}, None

            logger = types.SimpleNamespace(log=lambda *a: None)
            with mock.patch.object(cli, 'field_data_types',
                                   return_value=(dt_map, None)), \
                    mock.patch.object(cli, 'standard_entities',
                                      # only WorkOrder is a standard object
                                      return_value=({'WorkOrder'}, None)), \
                    mock.patch.object(cli, 'describe_object', side_effect=describe):
                ro = cli._read_only_field_set('sf', 'src', 'dst', src, None, logger)

        self.assertIn('WorkOrder.IsClosed', ro)
        # custom/absent object: not described, not normalized
        self.assertNotIn('BenefitAssignment.Status', ro)
        self.assertNotIn(('dst', 'BenefitAssignment'), described)
        self.assertNotIn(('src', 'BenefitAssignment'), described)


    # --- the 4 --avoid-normalize-ro scenarios (align/prune x on/off) ---

    def test_align_default_normalizes_read_only(self):
        """Scenario 1: --align-from-source WITHOUT the flag -> normalization runs."""
        from prune_profile import cli as cli
        args = types.SimpleNamespace(avoid_normalize_ro=False, io_threads_number=8)
        logger = types.SimpleNamespace(log=lambda *a: None)
        with mock.patch.object(cli, '_read_only_field_set',
                               return_value={'Obj.Formula__c'}) as det:
            ro = cli._align_read_only_fields(
                args, 'sf', 'src', 'dst', 's.xml', 'd.xml', logger)
        self.assertEqual(ro, {'Obj.Formula__c'})
        self.assertEqual(det.call_count, 1)

    def test_align_avoid_normalize_ro_skips(self):
        """Scenario 2: --align-from-source WITH --avoid-normalize-ro -> empty set."""
        from prune_profile import cli as cli
        args = types.SimpleNamespace(avoid_normalize_ro=True, io_threads_number=8)
        logger = types.SimpleNamespace(log=lambda *a: None)
        with mock.patch.object(cli, '_read_only_field_set') as det:
            ro = cli._align_read_only_fields(
                args, 'sf', 'src', 'dst', 's.xml', 'd.xml', logger)
        self.assertEqual(ro, set())
        det.assert_not_called()

    def test_prune_default_normalizes_read_only(self):
        """Scenario 3: plain prune WITHOUT the flag -> normalize in place."""
        from prune_profile import cli as cli
        args = types.SimpleNamespace(avoid_normalize_ro=False, io_threads_number=8)
        logger = types.SimpleNamespace(log=lambda *a: None)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<fieldPermissions><field>Obj.Formula__c</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            with mock.patch.object(cli, '_read_only_field_set',
                                   return_value={'Obj.Formula__c'}):
                n = cli._normalize_prune_read_only(
                    'sf', args, 'src', 'dst', p, logger)
            self.assertEqual(n, 1)
            root = pp.etree.parse(p).getroot()
            el = root[0]
            self.assertEqual(el.find('{%s}editable' % pp.NS).text, 'false')

    def test_prune_avoid_normalize_ro_skips(self):
        """Scenario 4: plain prune WITH --avoid-normalize-ro -> no change, no detect."""
        from prune_profile import cli as cli
        args = types.SimpleNamespace(avoid_normalize_ro=True, io_threads_number=8)
        logger = types.SimpleNamespace(log=lambda *a: None)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<fieldPermissions><field>Obj.Formula__c</field><editable>true</editable><readable>true</readable></fieldPermissions>'))
            with mock.patch.object(cli, '_read_only_field_set') as det:
                n = cli._normalize_prune_read_only(
                    'sf', args, 'src', 'dst', p, logger)
            self.assertEqual(n, 0)
            det.assert_not_called()
            # flag left exactly as retrieved
            root = pp.etree.parse(p).getroot()
            self.assertEqual(root[0].find('{%s}editable' % pp.NS).text, 'true')

    # --- stdout encoding robustness (legacy Windows code pages) ---

    def test_reconfigure_output_encoding_forces_utf8(self):
        """cp1252/cp850 consoles must not crash the banner: reconfigure to UTF-8."""
        import io
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
        sys.stderr = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
        try:
            _reconfigure_output_encoding()
            self.assertEqual(sys.stdout.encoding.lower(), 'utf-8')
            self.assertEqual(sys.stderr.encoding.lower(), 'utf-8')
        finally:
            sys.stdout, sys.stderr = old_out, old_err

    def test_banner_survives_cp1252_console(self):
        """Regression: print(BANNER) raised UnicodeEncodeError on cp1252 stdout."""
        import io
        from prune_profile.cli import BANNER
        old_out = sys.stdout
        buf = io.BytesIO()
        sys.stdout = io.TextIOWrapper(buf, encoding='cp1252')
        try:
            _reconfigure_output_encoding()
            print(BANNER, flush=True)  # must not raise UnicodeEncodeError
            sys.stdout.flush()
        finally:
            sys.stdout = old_out

    def test_read_only_fields_normalized_to_false(self):
        xml, _, changes = self._merge_with_read_only(
            '<fieldPermissions><field>Obj.F__c</field><editable>true</editable><readable>true</readable></fieldPermissions>',
            '<fieldPermissions><field>Obj.F__c</field><editable>false</editable><readable>true</readable></fieldPermissions>',
            read_only={'Obj.F__c'},
        )
        root = pp.etree.fromstring(xml)
        fp = root.findall('{%s}fieldPermissions' % self.NS)[0]
        self.assertEqual(fp.find('{%s}editable' % self.NS).text, 'false')
        # editable now matches the destination -> no fake grant reported
        self.assertEqual(changes, [])

    def test_editable_fields_unchanged_when_not_read_only(self):
        xml, _, changes = self._merge_with_read_only(
            '<fieldPermissions><field>Obj.F__c</field><editable>true</editable><readable>true</readable></fieldPermissions>',
            '<fieldPermissions><field>Obj.F__c</field><editable>false</editable><readable>true</readable></fieldPermissions>',
            read_only=set(),
        )
        root = pp.etree.fromstring(xml)
        fp = root.findall('{%s}fieldPermissions' % self.NS)[0]
        self.assertEqual(fp.find('{%s}editable' % self.NS).text, 'true')
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['kind'], 'grant')

    def test_what_is_changed_annotates_old_values(self):
        xml, _, changes = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<layoutAssignments><layout>Lead-Lead Layout</layout></layoutAssignments>'),
        )
        with tempfile.TemporaryDirectory() as d:
            path = pp.write_what_is_changed(os.path.join(d, 'w.txt'), changes, 'devorg')
            s = read_text(path)
        # revoked: comment inline on the changed field line
        self.assertIn('<visibility>Hidden</visibility> <!-- old value from devorg: DefaultOn -->', s)
        self.assertIn('REVOKED (turned OFF in the destination)', s)
        # removed: grouped list with an enumerating comment
        self.assertIn('<layout>Lead-Lead Layout</layout>', s)
        self.assertIn('Lead-Lead Layout removed in destination org because not present in source org', s)
        self.assertIn('REVOKED: 1', s)
        self.assertIn('MANUAL: 1', s)

    def test_what_is_changed_reports_grants(self):
        xml, _, changes = self._merge(
            '<fieldPermissions><field>Acc.Skill__c</field><editable>true</editable><readable>true</readable></fieldPermissions>',
            '',
        )
        with tempfile.TemporaryDirectory() as d:
            path = pp.write_what_is_changed(os.path.join(d, 'w.txt'), changes, 'devorg')
            s = read_text(path)
        self.assertIn('GRANTED (turned ON in the destination)', s)
        self.assertIn('<editable>true</editable> <!-- old value from devorg: not present -->', s)
        self.assertIn('GRANTED: 1', s)

    def test_what_is_changed_splits_layout_verdicts(self):
        xml, _, changes = self._merge(
            '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>',
            ('<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
             '<layoutAssignments><layout>Single-One Layout</layout></layoutAssignments>\n'
             '<layoutAssignments><layout>Multi-Picked Layout</layout></layoutAssignments>'),
        )
        ops = [c for c in changes if c.get('section') == 'layoutAssignments']
        # set objects + verdicts as classify_layout_ops would in the real flow
        for c, obj in zip(ops, ['Single', 'Multi']):
            c['object'] = obj
        pp.classify_layout_ops([], changes, {'Single': 1, 'Multi': 3})
        with tempfile.TemporaryDirectory() as d:
            path = pp.write_what_is_changed(os.path.join(d, 'w.txt'), changes, 'devorg')
            s = read_text(path)
        self.assertIn('REDUNDANT (ignorable)', s)
        self.assertIn('NEEDS CHECK', s)
        self.assertIn('Single-One Layout explicit assignment = the object\'s only layout', s)
        self.assertIn('Multi-Picked Layout object has several layouts - verify it matches the default', s)


class TestPermissionSet(unittest.TestCase):
    """Metadata-type model + PermissionSet / cross-type (Profile <-> PermissionSet)."""

    NS = 'http://soap.sforce.com/2006/04/metadata'

    @classmethod
    def _ps(cls, sections_xml):
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<PermissionSet xmlns="%s">\n%s\n</PermissionSet>\n'
                % (cls.NS, sections_xml))

    @staticmethod
    def _write(d, name, text):
        write_text(os.path.join(d, name), text)

    def test_meta_type_helpers(self):
        self.assertEqual(pp.constants.meta_root('PermissionSet'), 'PermissionSet')
        self.assertEqual(pp.constants.meta_folder('PermissionSet'), 'permissionsets')
        self.assertEqual(pp.constants.meta_filename('PermissionSet', 'X'), 'X.permissionset-meta.xml')
        self.assertEqual(pp.constants.meta_manifest('PermissionSet'), 'PermissionSet')
        self.assertEqual(pp.constants.tab_section('Profile'), 'tabVisibilities')
        self.assertEqual(pp.constants.tab_section('PermissionSet'), 'tabSettings')

    def test_detect_metadata_type(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x.permissionset-meta.xml')
            self._write(d, 'x.permissionset-meta.xml', self._ps(''))
            self.assertEqual(pp.detect_metadata_type(p), 'PermissionSet')
            p2 = os.path.join(d, 'x.profile-meta.xml')
            self._write(d, 'x.profile-meta.xml',
                        '<?xml version="1.0"?><Profile xmlns="%s"></Profile>' % self.NS)
            self.assertEqual(pp.detect_metadata_type(p2), 'Profile')

    def test_build_subprofile_permissionset_root(self):
        root = pp.etree.fromstring('<PermissionSet xmlns="%s"></PermissionSet>' % self.NS)
        el = pp.etree.SubElement(root, '{%s}userPermissions' % self.NS)
        pp.etree.SubElement(el, '{%s}name' % self.NS).text = 'X'
        xml = pp.build_subprofile([el], mdtype='PermissionSet', label='MyPS')
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}PermissionSet' % self.NS)
        # a PermissionSet requires a label even for partial dry-runs
        self.assertEqual(r.find('{%s}label' % self.NS).text, 'MyPS')

    def test_build_subprofile_permissionset_placeholder_label(self):
        """A PermissionSet sub-profile must never be emitted without a label."""
        xml = pp.build_subprofile([], mdtype='PermissionSet')
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}PermissionSet' % self.NS)
        self.assertIsNotNone(r.find('{%s}label' % self.NS))
        self.assertTrue((r.find('{%s}label' % self.NS).text or '').strip())

    def test_profile_json_to_xml_permissionset(self):
        xml = profile_json_to_xml(
            {'fullName': 'PS1', 'label': 'PS1',
             'userPermissions': [{'name': 'ViewSetup', 'enabled': True}]},
            clean=False, mdtype='PermissionSet')
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}PermissionSet' % pp.NS)

    def test_merge_profile_source_into_permissionset_dest(self):
        """Cross-type: Profile source -> PermissionSet destination. The merged
        file is a PermissionSet, tabs are converted to tabSettings, and a
        destination-only tab is turned off with None."""
        src = ('<Profile xmlns="%s">\n'
               '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
               '<fieldPermissions><field>Acc.Skill__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
               '</Profile>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<tabSettings><tab>TabA__c</tab><visibility>Visible</visibility></tabSettings>\n'
               '<tabSettings><tab>TabB__c</tab><visibility>Visible</visibility></tabSettings>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}PermissionSet' % self.NS)
        tabs = {el.find('{%s}tab' % self.NS).text: el.find('{%s}visibility' % self.NS).text
                for el in r.findall('{%s}tabSettings' % self.NS)}
        # source TabA converted to destination vocabulary (DefaultOn -> Visible)
        self.assertEqual(tabs['TabA__c'], 'Visible')
        # destination-only TabB turned off with the PermissionSet off value
        self.assertEqual(tabs['TabB__c'], 'None')
        # fieldPermissions carried across verbatim
        fp = r.find('{%s}fieldPermissions' % self.NS)
        self.assertEqual(fp.find('{%s}field' % self.NS).text, 'Acc.Skill__c')
        kinds = sorted(c['kind'] for c in changes)
        self.assertIn('grant', kinds)   # fieldPermissions grant
        self.assertIn('revoke', kinds)  # TabB turned off

    def test_merge_permissionset_source_into_profile_dest(self):
        """Cross-type: PermissionSet source -> Profile destination; tabSettings
        becomes tabVisibilities and the off value is Hidden."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<tabSettings><tab>TabA__c</tab><visibility>Visible</visibility></tabSettings>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
               '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}Profile' % self.NS)
        tabs = {el.find('{%s}tab' % self.NS).text: el.find('{%s}visibility' % self.NS).text
                for el in r.findall('{%s}tabVisibilities' % self.NS)}
        self.assertEqual(tabs['TabA__c'], 'DefaultOn')   # Visible -> DefaultOn
        self.assertEqual(tabs['TabB__c'], 'Hidden')      # dest-only -> Hidden

    def test_diff_cross_type_normalizes_tab_section(self):
        """Cross-type diff maps tabVisibilities/tabSettings to one comparable
        section with on/off visibility."""
        src = ('<Profile xmlns="%s">\n'
               '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
               '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
               '</Profile>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<tabSettings><tab>TabA__c</tab><visibility>Visible</visibility></tabSettings>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            sections = pp.diff_profiles(os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        tab = sections['tabVisibilities']
        self.assertEqual(tab['source_count'], 2)
        self.assertEqual(tab['dest_count'], 1)
        # TabA present in both with the same effective state -> common, no diff
        self.assertEqual(len(tab['different']), 0)
        self.assertEqual(len(tab['only_source']), 1)  # TabB (off side has none)

    def test_tab_mapping_is_three_level_and_round_trips(self):
        """The mapping must be level-based and reversible: DefaultOn<->Visible,
        DefaultOff<->Available, Hidden<->None (never collapsed into off)."""
        from prune_profile.merge import _convert_tab_visibility
        # Profile -> PermissionSet
        self.assertEqual(_convert_tab_visibility('DefaultOn', 'Profile', 'PermissionSet'), 'Visible')
        self.assertEqual(_convert_tab_visibility('DefaultOff', 'Profile', 'PermissionSet'), 'Available')
        self.assertEqual(_convert_tab_visibility('Hidden', 'Profile', 'PermissionSet'), 'None')
        # PermissionSet -> Profile (round-trip)
        self.assertEqual(_convert_tab_visibility('Visible', 'PermissionSet', 'Profile'), 'DefaultOn')
        self.assertEqual(_convert_tab_visibility('Available', 'PermissionSet', 'Profile'), 'DefaultOff')
        self.assertEqual(_convert_tab_visibility('None', 'PermissionSet', 'Profile'), 'Hidden')

    def test_merge_carries_source_only_defaultoff_as_available(self):
        """A source-only tab at DefaultOff is 'off but available' (level 1), so
        it must be carried as Available into the PermissionSet — not dropped as
        if it were Hidden/None (level 0)."""
        src = ('<Profile xmlns="%s">\n'
               '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOff</visibility></tabVisibilities>\n'
               '</Profile>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s"></PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        tabs = {el.find('{%s}tab' % self.NS).text: el.find('{%s}visibility' % self.NS).text
                for el in r.findall('{%s}tabSettings' % self.NS)}
        self.assertEqual(tabs.get('TabA__c'), 'Available')  # carried, level 1

    def test_diff_distinguishes_defaultoff_from_none(self):
        """Cross-type diff must NOT flatten DefaultOff (available) and None
        (unavailable) into 'both off': they are different semantic levels."""
        src = ('<Profile xmlns="%s">\n'
               '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOff</visibility></tabVisibilities>\n'
               '</Profile>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<tabSettings><tab>TabA__c</tab><visibility>None</visibility></tabSettings>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            sections = pp.diff_profiles(os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        tab = sections['tabVisibilities']
        self.assertEqual(len(tab['different']), 1)
        self.assertEqual(tab['different'][0]['diffs'],
                         [('visibility', 'available', 'off')])

    def test_profile_exclusive_sections_are_not_injected_into_permissionset(self):
        """A Profile source merged into a PermissionSet destination must NOT
        carry its Profile-only sections (layoutAssignments, loginFlows,
        loginIpRanges, loginHours, userLicense) into the PermissionSet output —
        they have no PS schema and would make the file invalid."""
        src = ('<Profile xmlns="%s">\n'
               '<userLicense>Salesforce</userLicense>\n'
               '<fieldPermissions><field>Acc.Skill__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
               '<layoutAssignments><layout>Lead-Lead Layout</layout></layoutAssignments>\n'
               '<loginFlows><flow>MyLoginFlow</flow></loginFlows>\n'
               '<loginIpRanges><startAddress>1.1.1.1</startAddress><endAddress>1.1.1.1</endAddress></loginIpRanges>\n'
               '<loginHours><mondayStart>08:00</mondayStart><mondayEnd>18:00</mondayEnd></loginHours>\n'
               '</Profile>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s"></PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}PermissionSet' % self.NS)
        present = {el.tag.split('}')[-1] for el in r}
        self.assertIn('fieldPermissions', present)  # shared section carried
        for exclusive in ('layoutAssignments', 'loginFlows', 'loginIpRanges',
                          'loginHours', 'userLicense'):
            self.assertNotIn(exclusive, present)

    def test_permissionset_deploy_warning_is_logged(self):
        """The PermissionSet authoritative-deploy warning must be logged (and
        suppressed for a Profile destination)."""
        from prune_profile.cli import _warn_permissionset_deploy
        lines = []
        logger = types.SimpleNamespace(log=lambda *a: lines.append(' '.join(map(str, a))))
        _warn_permissionset_deploy(logger, 'PermissionSet', quiet=True, deploy=True)
        text = '\n'.join(lines)
        self.assertIn('PERMISSIONSET SEMANTICS', text)
        self.assertIn('AUTHORITATIVE', text)
        self.assertIn('REVOKED', text)
        # Profile destination: no warning
        lines2 = []
        logger2 = types.SimpleNamespace(log=lambda *a: lines2.append(' '.join(map(str, a))))
        _warn_permissionset_deploy(logger2, 'Profile', quiet=True, deploy=True)
        self.assertEqual(lines2, [])

    def test_convert_profile_to_permissionset(self):
        """Cross-type puro: a Profile source converts to a PermissionSet with
        tabs remapped, Profile-only sections dropped, and a label synthesised."""
        src = ('<Profile xmlns="%s">\n'
               '<userLicense>Salesforce</userLicense>\n'
               '<custom>false</custom>\n'
               '<tabVisibilities><tab>TabA__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
               '<tabVisibilities><tab>TabB__c</tab><visibility>DefaultOff</visibility></tabVisibilities>\n'
               '<fieldPermissions><field>Acc.Skill__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
               '<layoutAssignments><layout>Lead-Lead Layout</layout></layoutAssignments>\n'
               '<loginFlows><flow>MyLoginFlow</flow></loginFlows>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'),
                                                  label='MyPS')
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}PermissionSet' % self.NS)
        present = {el.tag.split('}')[-1] for el in r}
        # shared + converted tab section present, Profile-only dropped
        self.assertIn('tabSettings', present)
        self.assertIn('fieldPermissions', present)
        self.assertIn('label', present)
        for exclusive in ('layoutAssignments', 'loginFlows', 'loginIpRanges',
                          'loginHours', 'userLicense', 'custom'):
            self.assertNotIn(exclusive, present)
        tabs = {el.find('{%s}tab' % self.NS).text: el.find('{%s}visibility' % self.NS).text
                for el in r.findall('{%s}tabSettings' % self.NS)}
        self.assertEqual(tabs['TabA__c'], 'Visible')     # DefaultOn -> Visible
        self.assertEqual(tabs['TabB__c'], 'Available')   # DefaultOff -> Available
        self.assertEqual(r.find('{%s}label' % self.NS).text, 'MyPS')

    def test_convert_permissionset_to_profile_keeps_exclusive(self):
        """Cross-type puro: a PermissionSet source converts to a Profile, and
        the destination Profile's own exclusive sections are kept verbatim."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<label>MyPS</label>\n'
               '<tabSettings><tab>TabA__c</tab><visibility>Visible</visibility></tabSettings>\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<userLicense>Salesforce</userLicense>\n'
               '<custom>false</custom>\n'
               '<layoutAssignments><layout>Lead-Lead Layout</layout></layoutAssignments>\n'
               '<loginIpRanges><startAddress>1.1.1.1</startAddress><endAddress>1.1.1.1</endAddress></loginIpRanges>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'),
                                                  dst_path=os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}Profile' % self.NS)
        present = {el.tag.split('}')[-1] for el in r}
        # shared content present, tabs converted back to tabVisibilities
        self.assertIn('tabVisibilities', present)
        self.assertIn('objectPermissions', present)
        # Profile-only sections kept from destination
        self.assertIn('userLicense', present)
        self.assertIn('custom', present)
        self.assertIn('layoutAssignments', present)
        self.assertIn('loginIpRanges', present)
        # PS scalar label NOT copied into a Profile
        self.assertNotIn('label', present)
        tab = r.findall('{%s}tabVisibilities' % self.NS)[0]
        self.assertEqual(tab.find('{%s}tab' % self.NS).text, 'TabA__c')
        self.assertEqual(tab.find('{%s}visibility' % self.NS).text, 'DefaultOn')
        # the kept exclusive section is present and unchanged
        la = r.find('{%s}layoutAssignments' % self.NS)
        self.assertEqual(la.find('{%s}layout' % self.NS).text, 'Lead-Lead Layout')

    def test_align_ps_to_profile_keeps_exclusive_sections_unchanged(self):
        """Align PS->Profile must behave EXACTLY like a Profile->Profile align:
        destination-only NON-alignable sections (layoutAssignments, loginFlows,
        loginIpRanges, loginHours) are manual operations (NOT kept verbatim),
        identity scalars (userLicense, custom) keep the destination value, and
        destination-only entries in shared sections are still turned OFF."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<userLicense>Salesforce</userLicense>\n'
               '<custom>false</custom>\n'
               '<layoutAssignments><layout>Lead-Lead Layout</layout></layoutAssignments>\n'
               '<loginFlows><flow>MyLoginFlow</flow></loginFlows>\n'
               '<loginIpRanges><startAddress>1.1.1.1</startAddress><endAddress>1.1.1.1</endAddress></loginIpRanges>\n'
               '<loginHours><mondayStart>08:00</mondayStart><mondayEnd>18:00</mondayEnd></loginHours>\n'
               '<objectPermissions><object>Account</object><allowRead>true</allowRead></objectPermissions>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.tag, '{%s}Profile' % self.NS)
        present = {el.tag.split('}')[-1] for el in r}
        # identity scalars keep the destination value
        for scalar in ('userLicense', 'custom'):
            self.assertIn(scalar, present)
        # NON-alignable destination-only sections: manual ops, not in the file
        for exclusive in ('layoutAssignments', 'loginFlows', 'loginIpRanges',
                          'loginHours'):
            self.assertNotIn(exclusive, present)
        # ...and reported as manual operations (the Profile->Profile behaviour)
        for exclusive in ('layoutAssignments', 'loginFlows', 'loginIpRanges',
                          'loginHours'):
            self.assertTrue(any(o['section'] == exclusive for o in manual_ops),
                            '%s mancante tra le manual op' % exclusive)
        # shared section still aligned: Account (dest-only) turned OFF
        obj_perm = {el.find('{%s}object' % self.NS).text: el
                    for el in r.findall('{%s}objectPermissions' % self.NS)}
        self.assertIn('Lead', obj_perm)     # source entry kept
        self.assertIn('Account', obj_perm)  # dest-only -> explicit off
        self.assertEqual(obj_perm['Account'].find('{%s}allowRead' % self.NS).text, 'false')

    def test_convert_profile_to_ps_drops_app_default(self):
        """Profile applicationVisibilities has a `default` child the PS schema
        does not allow: cross-type conversion must drop it."""
        src = ('<Profile xmlns="%s">\n'
               '<applicationVisibilities><application>AppX</application><default>true</default><visible>true</visible></applicationVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'), label='PS')
        r = pp.etree.fromstring(xml)
        av = r.find('{%s}applicationVisibilities' % self.NS)
        self.assertIsNotNone(av)
        self.assertIsNone(av.find('{%s}default' % self.NS))
        self.assertEqual(av.find('{%s}visible' % self.NS).text, 'true')

    def test_convert_profile_to_ps_drops_person_account_default(self):
        """Profile recordTypeVisibilities for person accounts carry the
        Profile-only `personAccountDefault` child, forbidden in a PermissionSet:
        cross-type conversion must drop it (along with `default`)."""
        src = ('<Profile xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>PersonAccount.PersonAccount</recordType>'
               '<default>false</default><personAccountDefault>true</personAccountDefault>'
               '<visible>true</visible></recordTypeVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'), label='PS')
        r = pp.etree.fromstring(xml)
        rt = r.find('{%s}recordTypeVisibilities' % self.NS)
        self.assertIsNotNone(rt)
        self.assertEqual(rt.find('{%s}recordType' % self.NS).text,
                         'PersonAccount.PersonAccount')
        self.assertIsNone(rt.find('{%s}default' % self.NS))
        self.assertIsNone(rt.find('{%s}personAccountDefault' % self.NS))
        self.assertEqual(rt.find('{%s}visible' % self.NS).text, 'true')

    def test_merge_profile_to_ps_drops_person_account_default(self):
        """Align Profile->PS: a shared recordTypeVisibilities entry must not
        carry the Profile-only `personAccountDefault` child in the merged PS."""
        src = ('<Profile xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>PersonAccount.PersonAccount</recordType>'
               '<default>false</default><personAccountDefault>true</personAccountDefault>'
               '<visible>true</visible></recordTypeVisibilities>\n'
               '</Profile>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>PersonAccount.PersonAccount</recordType>'
               '<visible>true</visible></recordTypeVisibilities>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        rt = r.find('{%s}recordTypeVisibilities' % self.NS)
        self.assertIsNotNone(rt)
        self.assertIsNone(rt.find('{%s}default' % self.NS))
        self.assertIsNone(rt.find('{%s}personAccountDefault' % self.NS))
        self.assertEqual(rt.find('{%s}visible' % self.NS).text, 'true')

    def test_merge_profile_to_ps_drops_app_default_and_off(self):
        """Align Profile->PS: applicationVisibilities must not carry `default`
        (invalid in a PS) and the off value must not emit a `default` child."""
        src = ('<Profile xmlns="%s">\n'
               '<applicationVisibilities><application>AppA</application><default>true</default><visible>true</visible></applicationVisibilities>\n'
               '</Profile>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<applicationVisibilities><application>AppA</application><visible>true</visible></applicationVisibilities>\n'
               '<applicationVisibilities><application>AppB</application><visible>true</visible></applicationVisibilities>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        avs = {el.find('{%s}application' % self.NS).text: el
               for el in r.findall('{%s}applicationVisibilities' % self.NS)}
        self.assertIn('AppA', avs)
        self.assertIn('AppB', avs)  # dest-only -> turned off
        for el in avs.values():
            self.assertIsNone(el.find('{%s}default' % self.NS))
        self.assertEqual(avs['AppB'].find('{%s}visible' % self.NS).text, 'false')

    def test_merge_ps_to_profile_drops_ps_scalars(self):
        """Align PS->Profile: PermissionSet-only scalars (label /
        hasActivationRequired / license) must not leak into the Profile output."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<label>PS</label>\n'
               '<hasActivationRequired>true</hasActivationRequired>\n'
               '<license>Salesforce</license>\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s"></Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        present = {el.tag.split('}')[-1] for el in r}
        self.assertNotIn('label', present)
        self.assertNotIn('hasActivationRequired', present)
        self.assertNotIn('license', present)
        self.assertIn('objectPermissions', present)

    def test_merge_ps_to_profile_keeps_default_app(self):
        """Align PS->Profile must not turn off a destination app marked default
        (Salesforce forbids removing the only default app)."""
        src = ('<PermissionSet xmlns="%s"></PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<applicationVisibilities><application>AppDef</application><default>true</default><visible>true</visible></applicationVisibilities>\n'
               '<applicationVisibilities><application>AppOther</application><default>false</default><visible>true</visible></applicationVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        avs = {el.find('{%s}application' % self.NS).text: el
               for el in r.findall('{%s}applicationVisibilities' % self.NS)}
        # default app kept verbatim (not turned off)
        self.assertEqual(avs['AppDef'].find('{%s}visible' % self.NS).text, 'true')
        self.assertEqual(avs['AppDef'].find('{%s}default' % self.NS).text, 'true')
        # non-default dest-only app still turned off
        self.assertEqual(avs['AppOther'].find('{%s}visible' % self.NS).text, 'false')

    def test_convert_profile_to_ps_drops_recordtype_default(self):
        """recordTypeVisibilities also carries a `default` child that is invalid
        in a PermissionSet: cross-type conversion must drop it too."""
        src = ('<Profile xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>Case.IT</recordType><default>true</default><visible>true</visible></recordTypeVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'), label='PS')
        r = pp.etree.fromstring(xml)
        rv = r.find('{%s}recordTypeVisibilities' % self.NS)
        self.assertIsNotNone(rv)
        self.assertIsNone(rv.find('{%s}default' % self.NS))

    def test_convert_ps_to_profile_preserves_default_record_type(self):
        """PS -> Profile conversion must preserve the destination's default
        record type (a PS has no `default`; a Profile without a default record
        type fails the deploy)."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>Account.Business</recordType><visible>true</visible></recordTypeVisibilities>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>Account.Business</recordType><default>false</default><visible>true</visible></recordTypeVisibilities>\n'
               '<recordTypeVisibilities><recordType>Account.IT</recordType><default>true</default><visible>true</visible></recordTypeVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'),
                                                  dst_path=os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        rvs = {el.find('{%s}recordType' % self.NS).text: el
               for el in r.findall('{%s}recordTypeVisibilities' % self.NS)}
        # Business comes from source; its default is preserved from destination (false)
        self.assertEqual(rvs['Account.Business'].find('{%s}default' % self.NS).text, 'false')
        # IT is destination-only default=true -> kept so the Profile stays valid
        self.assertEqual(rvs['Account.IT'].find('{%s}default' % self.NS).text, 'true')

    def test_convert_ps_to_profile_preserves_default_app(self):
        """PS -> Profile conversion must preserve the destination's default app."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<applicationVisibilities><application>AppA</application><visible>true</visible></applicationVisibilities>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<applicationVisibilities><application>AppA</application><default>false</default><visible>true</visible></applicationVisibilities>\n'
               '<applicationVisibilities><application>AppB</application><default>true</default><visible>true</visible></applicationVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'),
                                                  dst_path=os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        avs = {el.find('{%s}application' % self.NS).text: el
               for el in r.findall('{%s}applicationVisibilities' % self.NS)}
        self.assertEqual(avs['AppA'].find('{%s}default' % self.NS).text, 'false')
        self.assertEqual(avs['AppB'].find('{%s}default' % self.NS).text, 'true')

    def test_convert_ps_to_profile_synthesizes_default_when_no_dest(self):
        """PS -> Profile conversion with NO destination Profile must still emit a
        valid Profile: exactly one default record type per object and one default
        app (first in source order)."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<applicationVisibilities><application>AppA</application><visible>true</visible></applicationVisibilities>\n'
               '<applicationVisibilities><application>AppB</application><visible>true</visible></applicationVisibilities>\n'
               '<recordTypeVisibilities><recordType>Account.Business</recordType><visible>true</visible></recordTypeVisibilities>\n'
               '<recordTypeVisibilities><recordType>Account.IT</recordType><visible>true</visible></recordTypeVisibilities>\n'
               '<recordTypeVisibilities><recordType>Lead.LeadRT</recordType><visible>true</visible></recordTypeVisibilities>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            xml, notes = pp.convert_metadata_type(os.path.join(d, 'src.xml'))
        r = pp.etree.fromstring(xml)
        rvs = {el.find('{%s}recordType' % self.NS).text:
               el.find('{%s}default' % self.NS).text
               for el in r.findall('{%s}recordTypeVisibilities' % self.NS)}
        # one default per object: Account.Business (first) and Lead.LeadRT
        self.assertEqual(rvs['Account.Business'], 'true')
        self.assertEqual(rvs['Account.IT'], 'false')
        self.assertEqual(rvs['Lead.LeadRT'], 'true')
        avs = {el.find('{%s}application' % self.NS).text:
               el.find('{%s}default' % self.NS).text
               for el in r.findall('{%s}applicationVisibilities' % self.NS)}
        self.assertEqual(avs['AppA'], 'true')   # first app = default
        self.assertEqual(avs['AppB'], 'false')

    def test_merge_ps_to_profile_preserves_user_permissions(self):
        """Align PS->Profile: userPermissions are license-bound (a PS has no
        license), so the destination's own values are preserved verbatim rather
        than turned off."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<userPermissions><name>ApiEnabled</name><enabled>true</enabled></userPermissions>\n'
               '<userPermissions><name>ViewHelpLink</name><enabled>true</enabled></userPermissions>\n'
               '<objectPermissions><object>Account</object><allowRead>true</allowRead></objectPermissions>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        ups = {el.find('{%s}name' % self.NS).text: el.find('{%s}enabled' % self.NS).text
               for el in r.findall('{%s}userPermissions' % self.NS)}
        # userPermissions preserved verbatim (still enabled=true, not turned off)
        self.assertEqual(ups.get('ApiEnabled'), 'true')
        self.assertEqual(ups.get('ViewHelpLink'), 'true')
        # objectPermissions still aligned: Account (dest-only) turned off
        ops = {el.find('{%s}object' % self.NS).text: el
               for el in r.findall('{%s}objectPermissions' % self.NS)}
        self.assertEqual(ops['Account'].find('{%s}allowRead' % self.NS).text, 'false')

    def test_merge_ps_to_profile_grants_source_only_user_permission(self):
        """Align PS->Profile: a source-only userPermission is still GRANTED
        (brought in ON), while dest-only userPermissions are preserved (kept ON,
        not turned off) because they are license-bound."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<userPermissions><name>RunReports</name><enabled>true</enabled></userPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<userPermissions><name>ApiEnabled</name><enabled>true</enabled></userPermissions>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        ups = {el.find('{%s}name' % self.NS).text: el.find('{%s}enabled' % self.NS).text
               for el in r.findall('{%s}userPermissions' % self.NS)}
        self.assertEqual(ups.get('RunReports'), 'true')   # source-only granted
        self.assertEqual(ups.get('ApiEnabled'), 'true')   # dest-only preserved

    def test_merge_ps_to_profile_preserves_recordtype_default(self):
        """Align PS->Profile: the source PS has no `default` concept, so the
        destination's record-type default must be preserved (else Salesforce
        fails with "No default record type specified")."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>Account.IT</recordType><visible>true</visible></recordTypeVisibilities>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<recordTypeVisibilities><recordType>Account.IT</recordType><default>true</default><visible>true</visible></recordTypeVisibilities>\n'
               '<recordTypeVisibilities><recordType>Account.Business</recordType><default>false</default><visible>true</visible></recordTypeVisibilities>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r = pp.etree.fromstring(xml)
        rvs = {el.find('{%s}recordType' % self.NS).text: el
               for el in r.findall('{%s}recordTypeVisibilities' % self.NS)}
        # IT kept with its destination default preserved
        self.assertEqual(rvs['Account.IT'].find('{%s}default' % self.NS).text, 'true')
        # Business is dest-only + default=false -> turned off
        self.assertEqual(rvs['Account.Business'].find('{%s}visible' % self.NS).text, 'false')

    def test_merge_keep_user_permissions(self):
        """keep_user_permissions preserves the named userPermissions verbatim
        instead of turning them off (license-mandated)."""
        src = ('<Profile xmlns="%s"></Profile>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<userPermissions><name>ApiEnabled</name><enabled>true</enabled></userPermissions>\n'
               '<userPermissions><name>ViewHelpLink</name><enabled>true</enabled></userPermissions>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'),
                keep_user_permissions={'ViewHelpLink'})
        r = pp.etree.fromstring(xml)
        ups = {el.find('{%s}name' % self.NS).text: el.find('{%s}enabled' % self.NS).text
               for el in r.findall('{%s}userPermissions' % self.NS)}
        self.assertEqual(ups.get('ApiEnabled'), 'false')      # turned off
        self.assertEqual(ups.get('ViewHelpLink'), 'true')     # kept verbatim

    def test_merge_keep_object_permissions(self):
        """keep_object_permissions preserves the named objectPermissions verbatim
        instead of turning them off (dependency on a preserved userPermission)."""
        src = ('<Profile xmlns="%s"></Profile>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead><allowEdit>true</allowEdit></objectPermissions>\n'
               '<objectPermissions><object>Account</object><allowRead>true</allowRead></objectPermissions>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'),
                keep_object_permissions={'Lead'})
        r = pp.etree.fromstring(xml)
        ops = {el.find('{%s}object' % self.NS).text: el
               for el in r.findall('{%s}objectPermissions' % self.NS)}
        self.assertEqual(ops['Lead'].find('{%s}allowRead' % self.NS).text, 'true')
        self.assertEqual(ops['Account'].find('{%s}allowRead' % self.NS).text, 'false')

    def test_dependency_target_parsing(self):
        from prune_profile.engine import _dependency_target
        self.assertEqual(
            _dependency_target('Permission Override Forecasts depends on permission(s): Read Opportunity'),
            'Opportunity')
        self.assertEqual(
            _dependency_target('Permission Convert Leads depends on permission(s): Edit Lead, Read Lead'),
            'Lead')
        self.assertEqual(
            _dependency_target('Permission X depends on permission(s): View All Account'),
            'Account')
        self.assertIsNone(_dependency_target('something else entirely'))

    def test_metadata_license(self):
        """metadata_license returns the PS license scalar, '' for a Profile or a PS
        without the element."""
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', self._ps('<label>X</label><license>Salesforce</license>'))
            self.assertEqual(pp.metadata_license(os.path.join(d, 'src.xml')), 'Salesforce')
            self._write(d, 'nolabel.xml', self._ps('<label>X</label>'))
            self.assertEqual(pp.metadata_license(os.path.join(d, 'nolabel.xml')), '')
            self._write(d, 'prof.xml',
                        '<?xml version="1.0"?><Profile xmlns="%s"></Profile>' % self.NS)
            self.assertEqual(pp.metadata_license(os.path.join(d, 'prof.xml')), '')

    def test_license_mismatch(self):
        """license_mismatch is true only when both licenses are present and differ
        (case-insensitive); empty on either side is not a mismatch."""
        self.assertTrue(pp.license_mismatch('Salesforce', 'SalesforceIntegration'))
        self.assertTrue(pp.license_mismatch('salesforce', 'SalesforceIntegration'))
        self.assertFalse(pp.license_mismatch('Salesforce', 'Salesforce'))
        self.assertFalse(pp.license_mismatch('Salesforce', 'salesforce'))
        self.assertFalse(pp.license_mismatch('Salesforce', ' salesforce '))
        self.assertFalse(pp.license_mismatch('', 'Salesforce'))
        self.assertFalse(pp.license_mismatch('Salesforce', ''))
        self.assertFalse(pp.license_mismatch('', ''))
        self.assertFalse(pp.license_mismatch(None, 'Salesforce'))
        self.assertFalse(pp.license_mismatch('Salesforce', None))

    def test_validate_ps_api_name(self):
        """--new-ps-name: Salesforce PermissionSet API-name rules (no extension,
        start letter, alnum + single underscore, no double/trailing underscore,
        max 80)."""
        from prune_profile.cli import _validate_ps_api_name as v
        self.assertEqual(v('MyPS')[0], True)
        self.assertEqual(v('My_PS_2')[0], True)
        self.assertEqual(v('A' * 80)[0], True)
        self.assertEqual(v('MyPS.permissionset-meta.xml')[0], False)  # extension
        self.assertEqual(v('1PS')[0], False)        # starts with digit
        self.assertEqual(v('_PS')[0], False)        # starts with underscore
        self.assertEqual(v('My__PS')[0], False)     # double underscore
        self.assertEqual(v('MyPS_')[0], False)      # trailing underscore
        self.assertEqual(v('My-PS')[0], False)      # hyphen
        self.assertEqual(v('My.PS')[0], False)      # dot
        self.assertEqual(v('')[0], False)           # empty
        self.assertEqual(v('A' * 81)[0], False)     # too long

    def test_is_admin_profile(self):
        """is_admin_profile: exact localized System Administrator names +
        conventional custom admin names; non-admin names are rejected."""
        for name in ('System Administrator', 'system administrator',
                     'Amministratore di sistema', 'Administrateur système',
                     'Systemadministrator', 'Administrador del sistema',
                     'システム管理者', '系统管理员', 'Системный администратор'):
            self.assertTrue(pp.is_admin_profile(name), name)
        for name in ('Amministratore LI', 'Sales Administrator', 'Admin'):
            self.assertTrue(pp.is_admin_profile(name), name)
        for name in ('Standard User', 'Standard Platform User', 'Utente standard',
                     '', None):
            self.assertFalse(pp.is_admin_profile(name), repr(name))

    def test_normalize_xml_declaration(self):
        """normalize_xml_declaration rewrites a single-quoted declaration to
        double quotes (BOM and newline preserved); double-quoted / absent
        declarations are left untouched."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x.xml')
            write_text(p, "<?xml version='1.0' encoding='UTF-8'?>\n<X/>\n")
            self.assertTrue(pp.normalize_xml_declaration(p))
            self.assertTrue(read_text(p).startswith(
                '<?xml version="1.0" encoding="UTF-8"?>\n'))
            self.assertFalse(pp.normalize_xml_declaration(p))  # idempotent
            p2 = os.path.join(d, 'bom.xml')
            write_text(p2, "\ufeff<?xml version='1.0' encoding='UTF-8'?>\n<X/>")
            self.assertTrue(pp.normalize_xml_declaration(p2))
            self.assertTrue(read_text(p2).startswith(
                "\ufeff<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"))
            p3 = os.path.join(d, 'plain.xml')
            write_text(p3, '<X/>')
            self.assertFalse(pp.normalize_xml_declaration(p3))

    def test_merge_preserve_dest_label(self):
        """A NEW PermissionSet (dest missing) keeps its own unique label instead
        of the source's label, which may already be in use in the org."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<label>Direttore Object Permission</label>\n'
               '<license>Salesforce</license>\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<label>ZZZ_New_PS</label>\n'
               '<license>Salesforce</license>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, _, _ = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'),
                preserve_dest_label=True)
        r = pp.etree.fromstring(xml)
        self.assertEqual(r.find('{%s}label' % self.NS).text, 'ZZZ_New_PS')
        # without the flag the source label still wins
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml2, _, _ = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        r2 = pp.etree.fromstring(xml2)
        self.assertEqual(r2.find('{%s}label' % self.NS).text, 'Direttore Object Permission')

    def test_merge_preserve_dest_only_keeps_dest_entries(self):
        """preserve_dest_only=True keeps destination-only entries verbatim (a
        plain prune on an authoritative PermissionSet never revokes)."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>\n'
               '<objectPermissions><object>Account</object><allowRead>true</allowRead></objectPermissions>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, manual_ops, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'),
                preserve_dest_only=True)
        r = pp.etree.fromstring(xml)
        ops = {el.findtext('{%s}object' % self.NS):
               el.findtext('{%s}allowRead' % self.NS)
               for el in r.findall('{%s}objectPermissions' % self.NS)}
        self.assertEqual(ops.get('Account'), 'true')   # kept, not turned off
        self.assertEqual(ops.get('Lead'), 'true')
        self.assertFalse(any(c['kind'] == 'revoke' for c in changes))

    def test_dest_only_members(self):
        """dest_only_members lists destination-only entries, grouped by section."""
        src = self._ps(
            '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>')
        dst = self._ps(
            '<objectPermissions><object>Lead</object><allowRead>true</allowRead></objectPermissions>'
            '<objectPermissions><object>Account</object><allowRead>true</allowRead></objectPermissions>'
            '<fieldPermissions><field>Case.Status</field><editable>true</editable><readable>true</readable></fieldPermissions>')
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            members = pp.dest_only_members(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'))
        self.assertEqual(members['objectPermissions'], ['Account'])
        self.assertEqual(members['fieldPermissions'], ['Case.Status'])

    def test_write_prune_what_is_changed_preserved_section(self):
        """The plain-prune WIC reports the PRESERVED destination-only entries."""
        removed = {'ApexClass': {'Foo'}}
        preserved = {'objectPermissions': ['Account'],
                     'fieldPermissions': ['Case.Status']}
        with tempfile.TemporaryDirectory() as d:
            p = pp.write_prune_what_is_changed(
                os.path.join(d, 'wic.txt'), removed, [], 'devorg',
                preserved=preserved)
            s = read_text(p)
        self.assertIn('PRESERVED (destination-only entries kept verbatim, NOT revoked): 2', s)
        self.assertIn('objectPermissions: 1', s)
        self.assertIn('- Account', s)
        self.assertIn('fieldPermissions: 1', s)
        self.assertIn('- Case.Status', s)

    def test_parse_ignore_package(self):
        """parse_ignore_package maps package.xml names to BLOCK_MAP types and
        keeps the '*' wildcard; CustomMetadata maps to CustomMetadataType."""
        pkg = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<Package xmlns="%s">\n'
               '  <types><members>Foo</members><members>Bar</members><name>ApexClass</name></types>\n'
               '  <types><members>MyObj__c</members><name>CustomObject</name></types>\n'
               '  <types><members>*</members><name>CustomTab</name></types>\n'
               '  <types><members>MyMdt</members><name>CustomMetadata</name></types>\n'
               '  <types><members>Unused</members><name>StandardValueSet</name></types>\n'
               '  <version>68.0</version>\n'
               '</Package>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'ignore.xml')
            write_text(p, pkg)
            out = pp.parse_ignore_package(p)
        self.assertEqual(out['ApexClass'], {'Foo', 'Bar'})
        self.assertEqual(out['CustomObject'], {'MyObj__c'})
        self.assertEqual(out['CustomTab'], {'*'})
        self.assertEqual(out['CustomMetadataType'], {'MyMdt'})
        self.assertNotIn('StandardValueSet', out)

    def test_merge_ignore_keeps_dest_value(self):
        """--ignore on align: the ignored entry keeps the DESTINATION value
        (the source's change is not propagated)."""
        src = ('<PermissionSet xmlns="%s">\n'
               '<classAccesses><apexClass>Foo</apexClass><enabled>true</enabled></classAccesses>\n'
               '</PermissionSet>\n' % self.NS)
        dst = ('<PermissionSet xmlns="%s">\n'
               '<classAccesses><apexClass>Foo</apexClass><enabled>false</enabled></classAccesses>\n'
               '</PermissionSet>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            xml, _, changes = pp.merge_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'),
                ignore={'ApexClass': {'Foo'}})
        r = pp.etree.fromstring(xml)
        cls = r.find('{%s}classAccesses' % self.NS)
        self.assertEqual(cls.findtext('{%s}enabled' % self.NS), 'false')  # dest value

    def test_diff_ignore_excludes_entry(self):
        """--ignore on diff: the ignored entry is excluded from both sides, so
        it is not reported as a difference."""
        src = self._ps('<classAccesses><apexClass>Foo</apexClass><enabled>true</enabled></classAccesses>')
        dst = self._ps('<classAccesses><apexClass>Foo</apexClass><enabled>false</enabled></classAccesses>')
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'src.xml', src)
            self._write(d, 'dst.xml', dst)
            sections = pp.diff_profiles(
                os.path.join(d, 'src.xml'), os.path.join(d, 'dst.xml'),
                ignore={'ApexClass': {'Foo'}})
        self.assertEqual(sections['classAccesses']['source_count'], 0)
        self.assertEqual(sections['classAccesses']['dest_count'], 0)
        self.assertEqual(sections['classAccesses']['different'], [])

    def test_patch_ignored_entries(self):
        """patch_ignored_entries: ignored entries take the DESTINATION value
        (replaced in place when shared, appended when source-only), everything
        else is untouched; absent from the destination = stays absent."""
        deliverable = ('<Profile xmlns="%s">\n'
                       '<classAccesses><apexClass>Foo</apexClass><enabled>true</enabled></classAccesses>\n'
                       '<classAccesses><apexClass>Bar</apexClass><enabled>true</enabled></classAccesses>\n'
                       '<fieldPermissions><field>Acc.Keep__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
                       '</Profile>\n' % self.NS)
        dst = ('<Profile xmlns="%s">\n'
               '<classAccesses><apexClass>Foo</apexClass><enabled>false</enabled></classAccesses>\n'
               '<classAccesses><apexClass>Baz</apexClass><enabled>true</enabled></classAccesses>\n'
               '</Profile>\n' % self.NS)
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'del.xml', deliverable)
            self._write(d, 'dst.xml', dst)
            xml, patched = pp.patch_ignored_entries(
                os.path.join(d, 'del.xml'), os.path.join(d, 'dst.xml'),
                ignore={'ApexClass': {'Foo', 'Baz'}})
        r = pp.etree.fromstring(xml)
        cls = {el.findtext('{%s}apexClass' % self.NS):
               el.findtext('{%s}enabled' % self.NS)
               for el in r.findall('{%s}classAccesses' % self.NS)}
        self.assertEqual(cls['Foo'], 'false')    # replaced with dest value
        self.assertEqual(cls['Bar'], 'true')     # untouched
        self.assertEqual(cls['Baz'], 'true')     # appended (dest-only)
        fps = r.findall('{%s}fieldPermissions' % self.NS)
        self.assertEqual(len(fps), 1)            # untouched section intact
        self.assertEqual(patched, {'classAccesses': ['Baz', 'Foo']})

    def test_finalize_prune_classifies_layout_ops(self):
        """The plain-prune finalizer must classify layoutAssignments removals
        (REDUNDANT vs NEEDS CHECK) exactly like the alignment flow, instead of
        leaving them unclassified under a flat "OTHER" group."""
        from prune_profile import cli as cli
        orig = ('<Profile xmlns="%s">\n'
                '<layoutAssignments><layout>Account-L1</layout>'
                '<recordType>Account.Business</recordType></layoutAssignments>\n'
                '</Profile>\n' % self.NS)
        clean = '<Profile xmlns="%s"></Profile>\n' % self.NS
        with tempfile.TemporaryDirectory() as d:
            self._write(d, 'orig.profile-meta.xml', orig)
            self._write(d, 'clean.profile-meta.xml', clean)
            src_out = os.path.join(d, '1-source-pruned')
            os.makedirs(src_out, exist_ok=True)
            open(os.path.join(src_out, 'missing_log.txt'), 'w').close()
            logger = mock.MagicMock()
            with mock.patch.object(
                    cli, 'list_metadata',
                    return_value=(['Account-L1', 'Account-L2'], None)) as lm, \
                 mock.patch.object(
                    cli, 'classify_layout_ops',
                    wraps=cli.classify_layout_ops) as cl:
                cli._finalize_prune_output(
                    'sf', {'common_profile_path': os.path.join(d, 'clean.profile-meta.xml')},
                    os.path.join(d, '4-merged'), src_out,
                    os.path.join(d, 'orig.profile-meta.xml'),
                    'Probe', 'devorg', logger, quiet=True)
                lm.assert_called_once_with('sf', 'devorg', 'Layout')
                cl.assert_called_once()
                ops = cl.call_args[0][0]
                self.assertIn('NEEDS CHECK', {o.get('verdict') for o in ops})


class TestOnniscent(unittest.TestCase):
    """Tests for the --onniscent repair (pure functions only)."""

    NS = 'http://soap.sforce.com/2006/04/metadata'

    @classmethod
    def _profile(cls, sections_xml):
        return ('<Profile xmlns="%s">\n%s\n</Profile>\n'
                % (cls.NS, sections_xml))

    @staticmethod
    def _flip(xml, ignore=None):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, xml)
            return pp.flip_profile_on(p, ignore=ignore)

    def test_flip_turns_everything_on_but_keeps_defaults(self):
        xml, flipped, already = self._flip(self._profile(
            '<classAccesses><apexClass>A_cls</apexClass><enabled>false</enabled></classAccesses>\n'
            '<objectPermissions><object>Account</object><allowRead>false</allowRead></objectPermissions>\n'
            '<fieldPermissions><field>User.Email</field><readable>false</readable><editable>false</editable></fieldPermissions>\n'
            '<recordTypeVisibilities><recordType>Account.Business</recordType>'
            '<default>true</default><visible>false</visible></recordTypeVisibilities>\n'
            '<tabVisibilities><tab>standard-Account</tab><visibility>Hidden</visibility></tabVisibilities>\n'
            '<layoutAssignments><layout>Lead-Lead Layout</layout></layoutAssignments>\n'
            '<loginHours><mondayStart>08:00</mondayStart></loginHours>'))
        r = pp.etree.fromstring(xml)
        by_obj = {e.findtext('{%s}object' % self.NS): e
                  for e in r if e.tag == '{%s}objectPermissions' % self.NS}
        acc = by_obj['Account']
        for flag in ('allowRead', 'allowCreate', 'allowEdit', 'allowDelete',
                     'viewAllRecords', 'modifyAllRecords', 'viewAllFields'):
            self.assertEqual(acc.findtext('{%s}%s' % (self.NS, flag)), 'true')
        fe = [e for e in r if e.tag == '{%s}fieldPermissions' % self.NS][0]
        self.assertEqual(fe.findtext('{%s}readable' % self.NS), 'true')
        self.assertEqual(fe.findtext('{%s}editable' % self.NS), 'true')
        rt = [e for e in r if e.tag == '{%s}recordTypeVisibilities' % self.NS][0]
        self.assertEqual(rt.findtext('{%s}visible' % self.NS), 'true')
        self.assertEqual(rt.findtext('{%s}default' % self.NS), 'true')  # untouched
        tab = [e for e in r if e.tag == '{%s}tabVisibilities' % self.NS][0]
        self.assertEqual(tab.findtext('{%s}visibility' % self.NS), 'DefaultOn')
        # non-permission sections untouched
        self.assertEqual(len([e for e in r
                              if e.tag == '{%s}layoutAssignments' % self.NS]), 1)
        self.assertEqual(len([e for e in r
                              if e.tag == '{%s}loginHours' % self.NS]), 1)
        self.assertEqual(flipped, {'classAccesses': 1, 'objectPermissions': 1,
                                   'fieldPermissions': 1,
                                   'recordTypeVisibilities': 1,
                                   'tabVisibilities': 1})
        self.assertEqual(already, 0)

    def test_flip_counts_already_on_entries(self):
        xml, flipped, already = self._flip(self._profile(
            '<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>'))
        self.assertEqual(flipped, {})
        self.assertEqual(already, 1)

    def test_flip_respects_ignore(self):
        ignore = {'ApexClass': {'A_cls'}}
        xml, flipped, already = self._flip(
            self._profile('<classAccesses><apexClass>A_cls</apexClass>'
                          '<enabled>false</enabled></classAccesses>'),
            ignore=ignore)
        r = pp.etree.fromstring(xml)
        fe = [e for e in r if e.tag == '{%s}classAccesses' % self.NS][0]
        self.assertEqual(fe.findtext('{%s}enabled' % self.NS), 'false')
        self.assertEqual(flipped, {})

    def test_grant_adds_missing_and_synthesizes_default(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<recordTypeVisibilities><recordType>Account.Business</recordType>'
                '<default>true</default><visible>true</visible></recordTypeVisibilities>'))
            xml, granted, synth, defaults = pp.grant_missing(
                p, {'classAccesses': ['B_cls'],
                    'recordTypeVisibilities': ['Account.Business',
                                               'Case.NewRT', 'Case.OtherRT']})
        r = pp.etree.fromstring(xml)
        classes = [e.findtext('{%s}apexClass' % self.NS)
                   for e in r if e.tag == '{%s}classAccesses' % self.NS]
        self.assertEqual(classes, ['B_cls'])
        rts = {e.findtext('{%s}recordType' % self.NS): e
               for e in r if e.tag == '{%s}recordTypeVisibilities' % self.NS}
        self.assertEqual(rts['Account.Business'].findtext('{%s}default' % self.NS), 'true')
        self.assertEqual(rts['Case.NewRT'].findtext('{%s}default' % self.NS), 'true')
        self.assertIsNone(rts['Case.OtherRT'].find('{%s}default' % self.NS))
        self.assertEqual(rts['Case.NewRT'].findtext('{%s}visible' % self.NS), 'true')
        self.assertEqual(synth, 1)
        self.assertEqual(granted, {'classAccesses': 1, 'recordTypeVisibilities': 2})
        self.assertEqual(defaults, {'rt_defaults': 0, 'default_app': None})

    def test_grant_category_group_on_value_is_ALL(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(''))
            xml, _granted, _synth, _defaults = pp.grant_missing(
                p, {'categoryGroupVisibilities': ['FAQ_Test_LI']})
        r = pp.etree.fromstring(xml)
        vis = r.findtext('{%s}categoryGroupVisibilities/{%s}visibility' % (self.NS, self.NS))
        self.assertEqual(vis, 'ALL')

    def test_grant_sets_default_app_when_missing(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(''))
            xml, _granted, _synth, defaults = pp.grant_missing(
                p, {'applicationVisibilities': ['Zapp', 'App']})
        r = pp.etree.fromstring(xml)
        apps = [e for e in r if e.tag == '{%s}applicationVisibilities' % self.NS]
        names = {e.findtext('{%s}application' % self.NS) for e in apps}
        self.assertEqual(names, {'App', 'Zapp'})
        defaulted = [e.findtext('{%s}application' % self.NS) for e in apps
                     if e.findtext('{%s}default' % self.NS) == 'true']
        self.assertEqual(defaulted, ['App'])
        self.assertEqual(defaults['default_app'], 'App')

    def test_grant_sets_rt_default_when_visible_without_default(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<recordTypeVisibilities><recordType>Obj.rt1</recordType>'
                '<visible>true</visible></recordTypeVisibilities>'))
            xml, _granted, _synth, defaults = pp.grant_missing(
                p, {'recordTypeVisibilities': ['Obj.rt2']})
        r = pp.etree.fromstring(xml)
        rts = {e.findtext('{%s}recordType' % self.NS): e
               for e in r if e.tag == '{%s}recordTypeVisibilities' % self.NS}
        self.assertEqual(rts['Obj.rt1'].findtext('{%s}default' % self.NS), 'true')
        self.assertIsNone(rts['Obj.rt2'].find('{%s}default' % self.NS))
        self.assertEqual(defaults['rt_defaults'], 1)

    def test_grant_keeps_existing_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<applicationVisibilities><application>Sales</application>'
                '<default>true</default><visible>true</visible></applicationVisibilities>'
                '<recordTypeVisibilities><recordType>Obj.rt1</recordType>'
                '<default>true</default><visible>true</visible></recordTypeVisibilities>'))
            xml, _granted, _synth, defaults = pp.grant_missing(
                p, {'applicationVisibilities': ['Sales', 'Service'],
                    'recordTypeVisibilities': ['Obj.rt1', 'Obj.rt2']})
        r = pp.etree.fromstring(xml)
        apps = [e for e in r if e.tag == '{%s}applicationVisibilities' % self.NS]
        self.assertEqual([e.findtext('{%s}default' % self.NS) for e in apps
                          if e.findtext('{%s}default' % self.NS)], ['true'])
        rts = [e for e in r if e.tag == '{%s}recordTypeVisibilities' % self.NS]
        self.assertEqual([e.findtext('{%s}default' % self.NS) for e in rts
                          if e.findtext('{%s}default' % self.NS)], ['true'])
        self.assertEqual(defaults, {'rt_defaults': 0, 'default_app': None})

    def test_standard_profile_permission_pattern_by_label(self):
        cf = [{'problem': 'You may not modify the permission Replenishment '
                         'while editing a Standard Profile'}]
        with mock.patch('prune_profile.repair._user_permission_label_map',
                        return_value={'Replenishment': 'Replenishment'}):
            removals = pp.entry_removals_from_failures(cf, 'sf', 'devorg')
        self.assertIn(('userPermissions', 'name', 'exact', 'Replenishment'),
                      removals)

    def test_standard_profile_permission_pattern_by_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, '<?xml version="1.0" encoding="UTF-8"?>\n'
                          '<Profile xmlns="http://soap.sforce.com/2006/04/metadata">\n'
                          '    <userPermissions><name>TerritoryOperations</name>'
                          '<enabled>true</enabled></userPermissions>\n'
                          '</Profile>\n')
            cf = [{'problem': 'You may not modify the permission Territory '
                             'Operations while editing a Standard Profile',
                   'lineNumber': 3}]
            removals = pp.entry_removals_from_failures(cf, None, None, p)
        self.assertIn(('userPermissions', 'name', 'exact',
                       'TerritoryOperations'), removals)

    def test_fallback_oracles(self):
        with mock.patch('prune_profile.repair.tooling_query',
                        return_value=([{'Name': 'A_cls'}, {'Name': ''}], None)):
            names, err = pp.repair._tl_tooling('sf', 'devorg', 'ApexClass',
                                               'Name')
        self.assertEqual((names, err), (['A_cls'], None))
        with mock.patch('prune_profile.repair.list_metadata',
                        return_value=(['Copilot_for_Salesforce'], None)):
            names, err = pp.repair._tl_agent_fallback('sf', 'devorg')
        self.assertEqual((names, err), (['Copilot_for_Salesforce'], None))
        with mock.patch('prune_profile.repair._run_sf',
                        return_value=({'status': 0, 'result': {'metadataObjects': [
                            {'xmlName': 'CustomApplication'},
                            {'xmlName': 'AiAgentDefinition'}]}}, None)):
            self.assertEqual(pp.repair._org_metadata_types('sf', 'devorg'),
                             {'CustomApplication', 'AiAgentDefinition'})

    def test_entry_removals_from_failures(self):
        cf = [
            {'problem': 'In field: object - no CustomObject named FooShare found'},
            {'problem': 'Unknown user permission: MysteryPackagePerm'},
            {'problem': 'You cannot deploy to a required field: '
                        'SampleObj__c.RequiredFld__c'},
            {'problem': 'Some other unrelated deploy failure'},
        ]
        removals = pp.entry_removals_from_failures(cf)
        self.assertIn(('objectPermissions', 'object', 'exact', 'FooShare'), removals)
        self.assertIn(('userPermissions', 'name', 'exact',
                       'MysteryPackagePerm'), removals)
        self.assertIn(('fieldPermissions', 'field', 'exact',
                       'SampleObj__c.RequiredFld__c'), removals)

    def test_strip_flagged_entries(self):
        xml = self._profile(
            '<classAccesses><apexClass>A_cls</apexClass><enabled>true</enabled></classAccesses>\n'
            '<userPermissions><enabled>true</enabled><name>ViewSetup</name></userPermissions>\n'
            '<objectPermissions><object>FooShare</object><allowRead>true</allowRead></objectPermissions>')
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, xml)
            n = pp.strip_flagged_entries(p, {
                ('userPermissions', 'name', 'exact', 'ViewSetup'),
                ('objectPermissions', 'object', 'exact', 'FooShare'),
            })
            self.assertEqual(n, 2)
            r = pp.etree.parse(p).getroot()
            self.assertEqual([e.tag.split('}')[-1] for e in r], ['classAccesses'])

    def test_wic_renders_all_sections(self):
        with tempfile.TemporaryDirectory() as d:
            path = pp.write_onniscent_wic(
                os.path.join(d, 'w.txt'),
                {'classAccesses': 2}, {'userPermissions': 3},
                [('userPermissions', 'X'), ('fieldPermissions', 'A.B')],
                4, 7, 1, 'devorg')
            s = read_text(path)
        self.assertIn('FLIPPED (turned ON): 2', s)
        self.assertIn('GRANTED (added ON): 3', s)
        self.assertIn('DROPPED (rejected by the deploy, removed): 2', s)
        self.assertIn('userPermissions: X', s)
        self.assertIn('NORMALIZED (read-only fields rewritten to editable=false): 4', s)
        self.assertIn('ALREADY ON: 7', s)
        self.assertIn('SYNTHESIZED DEFAULTS: 1', s)

    def test_wic_extra_sections(self):
        with tempfile.TemporaryDirectory() as d:
            path = pp.write_onniscent_wic(
                os.path.join(d, 'w.txt'), {}, {}, [], 0, 0, 0, 'devorg',
                extra={'standard_profile': True, 'skipped_restrictive': ['PermA'],
                       'excluded_objects': ['ObjX'], 'incomplete': ['note one']})
            s = read_text(path)
        for frag in ('STANDARD PROFILE', 'SKIPPED (restrictive): 1',
                     'EXCLUDED OBJECTS', 'INCOMPLETE:', 'note one'):
            self.assertIn(frag, s)

    def test_flip_skips_restrictive_and_uncarriable_flags(self):
        from prune_profile import repair as rp
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(
                '<userPermissions><enabled>false</enabled><name>ForceTwoFactor</name></userPermissions>\n'
                '<userPermissions><enabled>false</enabled><name>PlainPerm</name></userPermissions>\n'
                '<objectPermissions><object>ObjA</object><allowCreate>false</allowCreate>'
                '<allowRead>false</allowRead></objectPermissions>'))
            info = {}
            xml, _f, _a = rp.flip_profile_on(
                p, info=info, object_caps={'ObjA': {
                    'allowRead': True, 'allowCreate': False}})
        r = pp.etree.fromstring(xml)
        perms = {e.findtext('{%s}name' % self.NS): e.findtext('{%s}enabled' % self.NS)
                 for e in r if e.tag == '{%s}userPermissions' % self.NS}
        self.assertEqual(perms, {'ForceTwoFactor': 'false', 'PlainPerm': 'true'})
        self.assertIn('ForceTwoFactor', info['skipped_restrictive'])
        obj = [e for e in r if e.tag == '{%s}objectPermissions' % self.NS][0]
        self.assertEqual(obj.findtext('{%s}allowRead' % self.NS), 'true')
        self.assertEqual(obj.findtext('{%s}allowCreate' % self.NS), 'false')

    def test_grant_skips_restrictive_and_standard_user_permissions(self):
        universe = {'userPermissions': ['ForceTwoFactor', 'PlainPerm'],
                    'classAccesses': ['K_cls']}
        for standard, expect in ((False, {'PlainPerm'}), (True, set())):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, 'p.xml')
                write_text(p, self._profile('<custom>%s</custom>'
                                            % ('false' if standard else 'true')))
                info = {}
                xml, granted, _s, _d = pp.grant_missing(
                    p, universe, standard_profile=standard, info=info)
            r = pp.etree.fromstring(xml)
            names = {e.findtext('{%s}name' % self.NS) for e in r
                     if e.tag == '{%s}userPermissions' % self.NS}
            self.assertEqual(names, expect)
            self.assertIn('ForceTwoFactor', info['skipped_restrictive'])
            self.assertEqual(granted.get('classAccesses'), 1)

    def test_plan_heal_classifies_failures(self):
        from prune_profile import repair as rp
        cf = [{'problem': "You can't remove the only default app from the profile"},
              {'problem': 'Parse error in file'}]
        plan = rp.plan_heal(cf)
        self.assertTrue(plan['fix_default_app'])
        self.assertTrue(plan['parse_errors'])
        plan = rp.plan_heal([{'problem': 'Unknown user permission: GoneThing'}])
        self.assertEqual(plan['hard'],
                         {('userPermissions', 'name', 'exact', 'GoneThing')})

    def test_apply_heal_restores_original_then_drops(self):
        from prune_profile import repair as rp
        orig = self._profile(
            '<userPermissions><enabled>false</enabled><name>LockedPerm</name></userPermissions>')
        cur = self._profile(
            '<userPermissions><enabled>true</enabled><name>LockedPerm</name></userPermissions>\n'
            '<userPermissions><enabled>true</enabled><name>NewPerm</name></userPermissions>')
        plan = {'hard': set(), 'lower': set(), 'enable': set(),
                'fix_default_app': False,
                'soft': {('userPermissions', 'name', 'exact', 'LockedPerm'),
                         ('userPermissions', 'name', 'exact', 'NewPerm')}}
        with tempfile.TemporaryDirectory() as d:
            po, pc = os.path.join(d, 'o.xml'), os.path.join(d, 'c.xml')
            write_text(po, orig)
            write_text(pc, cur)
            restored, blocked = set(), set()
            st = rp.apply_heal_actions(pc, po, plan, restored, blocked)
            self.assertEqual(st['restored'], 1)
            self.assertEqual(st['removed'], [('userPermissions', 'NewPerm')])
            r = pp.etree.parse(pc).getroot()
            self.assertEqual(r[0].findtext('{%s}enabled' % self.NS), 'false')
            # rejected again after the restore: now dropped
            st = rp.apply_heal_actions(pc, po, plan, restored, blocked)
            self.assertEqual(st['removed'], [('userPermissions', 'LockedPerm')])
            self.assertIn('LockedPerm', blocked)

    def test_apply_heal_lowers_flag_and_enables_prerequisite(self):
        from prune_profile import repair as rp
        cur = self._profile(
            '<objectPermissions><object>ObjA</object><allowRead>true</allowRead>'
            '<viewAllRecords>true</viewAllRecords></objectPermissions>')
        plan = {'hard': set(), 'soft': set(), 'fix_default_app': False,
                'lower': {('objectPermissions', 'ObjA', 'viewAllRecords')},
                'enable': {'PrereqPerm'}}
        with tempfile.TemporaryDirectory() as d:
            pc = os.path.join(d, 'c.xml')
            write_text(pc, cur)
            st = rp.apply_heal_actions(pc, None, plan, set(), set())
            r = pp.etree.parse(pc).getroot()
        self.assertEqual((st['lowered'], st['enabled']), (1, 1))
        self.assertEqual(r[0].findtext('{%s}viewAllRecords' % self.NS), 'false')
        self.assertEqual(r[1].findtext('{%s}name' % self.NS), 'PrereqPerm')

    def test_label_map_does_not_cache_empty_result(self):
        from prune_profile import repair as rp
        rp._PERM_LABEL_CACHE.clear()
        calls = []

        def fake(sf, org, name):
            calls.append(name)
            if len(calls) == 1:
                return None, 'boom'
            return {'fields': [{'name': 'PermissionsThing', 'label': 'Do Thing'}]}, None
        orig = rp.describe_object
        rp.describe_object = fake
        try:
            self.assertEqual(rp._user_permission_label_map('sf', 'o'), {})
            self.assertEqual(rp._user_permission_label_map('sf', 'o'),
                             {'Do Thing': 'Thing'})
        finally:
            rp.describe_object = orig
            rp._PERM_LABEL_CACHE.clear()

    def test_parallel_map_reports_errors(self):
        from prune_profile import repair as rp
        seen = []

        def boom():
            raise ValueError('x')
        res = rp._parallel_map([lambda: 1, boom], 2,
                               on_error=lambda i, e: seen.append(i))
        self.assertEqual(res[0], 1)
        self.assertIsNone(res[1])
        self.assertEqual(seen, [1])

    def test_describe_many_batch_equals_single_and_falls_back(self):
        from prune_profile import repair as rp
        names = ['ObjA', 'ObjB', 'ObjC']

        def desc(n):
            return {'name': n, 'fields': [{'name': 'F1', 'permissionable': True}]}
        orig_run, orig_desc = rp._run_sf, rp.describe_object
        rp.describe_object = lambda sf, org, n: (desc(n), None)
        try:
            single = {n: desc(n) for n in names}
            rp._run_sf = lambda cmd, sf, label: (
                {'results': [{'statusCode': 200, 'result': desc(n)}
                             for n in names]}, None)
            batch, st = rp._describe_many('sf', 'o', '60.0', names, 2)
            self.assertEqual(batch, single)
            self.assertEqual(st['singles'], 0)
            # one failed subrequest -> single fallback only for it
            rp._run_sf = lambda cmd, sf, label: (
                {'results': [{'statusCode': 200, 'result': desc('ObjA')},
                             {'statusCode': 404, 'result': []},
                             {'statusCode': 200, 'result': desc('ObjC')}]}, None)
            batch, st = rp._describe_many('sf', 'o', '60.0', names, 2)
            self.assertEqual(batch, single)
            self.assertEqual(st['singles'], 1)
            # whole batch call fails -> all singles
            rp._run_sf = lambda cmd, sf, label: (None, 'unsupported')
            batch, st = rp._describe_many('sf', 'o', '60.0', names, 2)
            self.assertEqual(batch, single)
            self.assertEqual(st['batches_failed'], 1)
        finally:
            rp._run_sf, rp.describe_object = orig_run, orig_desc

    def test_composite_describe_command_uses_file_body_prefix(self):
        from prune_profile import repair as rp
        seen = {}

        def fake(cmd, sf, label):
            seen['cmd'] = cmd
            return None, 'boom'
        orig = rp._run_sf
        rp._run_sf = fake
        try:
            why = []
            self.assertIsNone(rp._composite_describe('sf', 'o', '60.0',
                                                     ['ObjA'], reason=why))
        finally:
            rp._run_sf = orig
        cmd = seen['cmd']
        self.assertTrue(cmd[cmd.index('--body') + 1].startswith('@'))
        self.assertIn('Content-Type: application/json', cmd)
        self.assertIn('boom', why[0])

    def test_describe_many_probe_failure_skips_batch_for_the_rest(self):
        from prune_profile import repair as rp
        names = ['Obj%d' % i for i in range(60)]
        calls = []
        orig_run, orig_desc = rp._run_sf, rp.describe_object
        rp._run_sf = lambda cmd, sf, label: (calls.append(1), (None, 'nope'))[1]
        rp.describe_object = lambda sf, org, n: ({'name': n, 'fields': []}, None)
        try:
            described, st = rp._describe_many('sf', 'o', '60.0', names, 4)
        finally:
            rp._run_sf, rp.describe_object = orig_run, orig_desc
        self.assertEqual(len(calls), 1)
        self.assertEqual(st['singles'], 60)
        self.assertEqual(st['batches_failed'], 1)
        self.assertIn('nope', st['reason'])
        self.assertTrue(all(described[n] for n in names))

    def test_grant_uses_canonical_agent_and_config_keys(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(''))
            xml, _g, _s, _d = pp.grant_missing(
                p, {'agentAccesses': ['AgentA'],
                    'genComputingSummaryDefAccesses': ['CfgA']})
        r = pp.etree.fromstring(xml)
        ns = '{%s}' % self.NS
        ag = [e for e in r if e.tag == ns + 'agentAccesses'][0]
        cf = [e for e in r if e.tag == ns + 'genComputingSummaryDefAccesses'][0]
        self.assertEqual(ag.findtext(ns + 'agentName'), 'AgentA')
        self.assertIsNone(ag.find(ns + 'agent'))
        self.assertEqual(cf.findtext(ns + 'configName'), 'CfgA')
        self.assertIsNone(cf.find(ns + 'name'))

    def test_grant_prefers_standard_default_app(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, self._profile(''))
            _xml, _g, _s, defaults = pp.grant_missing(
                p, {'applicationVisibilities': [
                    'CustomApp', 'standard__Other', 'standard__LightningSales']})
        self.assertEqual(defaults['default_app'], 'standard__LightningSales')

    def test_plan_heal_maps_structural_errors_to_sections(self):
        from prune_profile import repair as rp
        plan = rp.plan_heal([
            {'problem': 'Error parsing file: Element {http://soap.sforce.com/'
                        '2006/04/metadata}agent invalid at this location in '
                        'type ProfileAgentAccess'},
            {'problem': 'Error parsing file: Element {http://soap.sforce.com/'
                        '2006/04/metadata}loginHours invalid at this location '
                        'in type Profile'}])
        self.assertEqual(plan['revert_sections'],
                         {'agentAccesses', 'loginHours'})
        self.assertEqual(plan['parse_errors'], [])

    def test_heal_reverts_section_on_structural_error(self):
        from prune_profile import cli as cl
        orig_xml = self._profile(
            '<classAccesses><apexClass>A_cls</apexClass>'
            '<enabled>true</enabled></classAccesses>')
        cur_xml = self._profile(
            '<agentAccesses><agentName>AgentA</agentName>'
            '<enabled>true</enabled></agentAccesses>\n'
            '<classAccesses><apexClass>A_cls</apexClass>'
            '<enabled>true</enabled></classAccesses>')
        bad = [{'problem': 'Error parsing file: Element {http://soap.sforce.'
                           'com/2006/04/metadata}agent invalid at this '
                           'location in type ProfileAgentAccess'}]
        rounds = [('FAILED', bad), ('clean', [])]
        orig = cl._validate_profile_dry_run
        cl._validate_profile_dry_run = lambda *a, **k: rounds.pop(0)
        args = types.SimpleNamespace(max_iter=5000, api_version='60.0',
                                     poll_interval=1, job_timeout=1)
        logger = types.SimpleNamespace(log=lambda *a, **k: None)
        try:
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, 'p.xml')
                po = os.path.join(d, 'o.xml')
                write_text(p, cur_xml)
                write_text(po, orig_xml)
                dropped, hi = [], {}
                cl._onniscent_heal('sf', args, p, 'Prof', 'o', d, logger,
                                   dropped, original_path=po, heal_info=hi)
                with open(p, encoding='utf-8') as f:
                    out = f.read()
        finally:
            cl._validate_profile_dry_run = orig
        self.assertNotIn('agentAccesses', out)
        self.assertIn('A_cls', out)
        self.assertEqual(dropped, [('agentAccesses', 'AgentA')])
        self.assertEqual(hi['reverted'], {'agentAccesses'})

    def test_heal_fails_when_reverted_section_is_rejected_again(self):
        bad = [{'problem': "Error parsing file: 'zzz' is not a valid value "
                           "for the enum 'TabVisibility'"}]
        xml = self._profile('<tabVisibilities><tab>T</tab>'
                            '<visibility>zzz</visibility></tabVisibilities>')
        err, _dropped, _hi = self._heal(
            [('FAILED', bad), ('FAILED', bad + bad)], xml)
        self.assertIsNotNone(err)
    def test_object_excluded_needs_two_signals(self):
        from prune_profile import repair as rp
        ro = {'createable': False, 'updateable': False, 'deletable': False}
        self.assertTrue(rp._object_excluded('Thing__ViewStat', ro))
        self.assertTrue(rp._object_excluded('Thing__VoteStat', None))
        self.assertFalse(rp._object_excluded(
            'Thing__ViewStat', {'createable': True}))
        self.assertFalse(rp._object_excluded('ObjA', ro))

    def test_object_caps_lower_flags(self):
        from prune_profile import repair as rp
        caps = rp.object_caps_from_describe(
            {'queryable': True, 'createable': False, 'updateable': True,
             'deletable': False}, 'ControlledByParent')
        flags = rp.object_flags(caps)
        self.assertEqual(flags['allowCreate'], 'false')
        self.assertEqual(flags['viewAllRecords'], 'false')
        self.assertEqual(flags['allowEdit'], 'true')


    def test_plan_heal_missing_object_drops_related_entries(self):
        from prune_profile import repair as rp
        plan = rp.plan_heal([{'problem': 'no CustomObject named Thing__ViewStat found'}])
        self.assertIn(('objectPermissions', 'object', 'exact', 'Thing__ViewStat'),
                      plan['hard'])
        self.assertIn(('fieldPermissions', 'field', 'prefix', 'Thing__ViewStat'),
                      plan['hard'])
        self.assertIn(('recordTypeVisibilities', 'recordType', 'prefix',
                       'Thing__ViewStat'), plan['hard'])

    def _heal(self, cf_rounds, xml, standard=False):
        from prune_profile import cli as cl
        rounds = list(cf_rounds)
        orig = cl._validate_profile_dry_run
        cl._validate_profile_dry_run = lambda *a, **k: (
            rounds.pop(0) if rounds else ('FAILED', rounds_last[0]))
        rounds_last = [rounds[-1][1]] if rounds else [[]]
        args = types.SimpleNamespace(max_iter=5000, api_version='60.0',
                                     poll_interval=1, job_timeout=1)
        logger = types.SimpleNamespace(log=lambda *a, **k: None)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            po = os.path.join(d, 'o.xml')
            write_text(p, xml)
            write_text(po, xml)
            dropped, hi = [], {}
            try:
                cl._onniscent_heal('sf', args, p, 'Prof', 'o', d, logger,
                                   dropped, original_path=po, heal_info=hi,
                                   standard_profile=standard)
                err = None
            except cl.OnniscentHealError as e:
                err = e
            finally:
                cl._validate_profile_dry_run = orig
            return err, dropped, hi

    def test_heal_aborts_when_failures_cannot_be_fixed(self):
        xml = self._profile('<classAccesses><apexClass>A_cls</apexClass>'
                            '<enabled>true</enabled></classAccesses>')
        bad = [{'problem': 'Some unmappable deploy message'}]
        err, dropped, _hi = self._heal([('FAILED', bad)], xml)
        self.assertIsNotNone(err)
        self.assertIn('no progress', str(err))
        self.assertEqual(dropped, [])

    def test_heal_drops_missing_object_then_clean(self):
        xml = self._profile(
            '<objectPermissions><object>Thing__ViewStat</object>'
            '<allowRead>true</allowRead></objectPermissions>')
        bad = [{'problem': 'In field: object - no CustomObject named Thing__ViewStat found'}]
        err, dropped, _hi = self._heal([('FAILED', bad), ('clean', [])], xml)
        self.assertIsNone(err)
        self.assertEqual(dropped, [('objectPermissions', 'Thing__ViewStat')])

    def test_heal_standard_profile_bulk_restores_after_lock_rounds(self):
        from prune_profile import repair as rp
        n = rp.ONNISCENT_STANDARD_LOCK_ROUNDS
        perms = ''.join('<userPermissions><enabled>true</enabled><name>P%d</name>'
                        '</userPermissions>' % i for i in range(n + 2))
        rounds = [('FAILED', [{'problem': 'You may not modify the permission '
                                          'Label%d while editing a Standard Profile' % i,
                               'lineNumber': 0}]) for i in range(n)]
        rounds.append(('clean', []))
        # labels unknown + no usable line number: map through a patched label map
        orig = rp._user_permission_label_map
        rp._user_permission_label_map = lambda sf, org: {
            'Label%d' % i: 'P%d' % i for i in range(n)}
        try:
            err, dropped, hi = self._heal(rounds, self._profile(perms),
                                          standard=True)
        finally:
            rp._user_permission_label_map = orig
        self.assertIsNone(err)
        self.assertGreaterEqual(len(hi['restored']), n + 2)

    def test_person_mirror_rule_is_data_based_then_name_based(self):
        from prune_profile import repair as rp
        acc = {'PersonEmail', 'PersonMailingAddress', 'Plan__pc', 'Own__pc',
               'PersonContactId', 'IsPersonAccount', 'Name', 'Note__c'}
        con = {'Email', 'MailingAddress', 'Plan__c'}
        self.assertEqual(rp.person_mirror_fields(acc, con),
                         {'PersonEmail', 'PersonMailingAddress', 'Plan__pc'})
        self.assertEqual(
            rp.person_mirror_fields(acc, None),
            {'PersonEmail', 'PersonMailingAddress', 'Plan__pc', 'Own__pc'})

    def test_proven_user_permissions_by_license(self):
        from prune_profile import repair as rp
        calls = []

        def fake_soql(sf, org, q):
            calls.append(q)
            return [{'PermissionsA': True, 'PermissionsB': False},
                    {'PermissionsA': False, 'PermissionsB': False,
                     'PermissionsC': True}], None
        with mock.patch('prune_profile.repair.soql_query', fake_soql):
            proven, err = rp.proven_user_permissions(
                'sf', 'o', 'Lic', ['PermissionsA', 'PermissionsB',
                                   'PermissionsC'], block=2)
        self.assertEqual(proven, {'A', 'C'})
        self.assertEqual(len(calls), 2)
        self.assertIn("UserLicense.Name = 'Lic'", calls[0])
        with mock.patch('prune_profile.repair.soql_query',
                        return_value=(None, 'boom')):
            proven, err = rp.proven_user_permissions('sf', 'o', 'L',
                                                     ['PermissionsA'])
        self.assertIsNone(proven)
        self.assertEqual(err, 'boom')

    def test_standard_profile_skips_standard_objects(self):
        from prune_profile import repair as rp
        xml = self._profile(
            '<objectPermissions><object>Account</object>'
            '<allowRead>true</allowRead></objectPermissions>\n'
            '<objectPermissions><object>Thing__c</object>'
            '<allowRead>false</allowRead></objectPermissions>')
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'p.xml')
            write_text(p, xml)
            info = {}
            out, flipped, _a = rp.flip_profile_on(
                p, info=info, standard_profile=True)
            r = pp.etree.fromstring(out)
            ns = '{%s}' % self.NS
            by = {e.findtext(ns + 'object'): e for e in r}
            self.assertEqual(by['Thing__c'].findtext(ns + 'allowRead'),
                             'true')
            self.assertEqual(by['Account'].findtext(ns + 'allowEdit'), None)
            self.assertEqual(info['standard_objects_skipped'], ['Account'])
            gi = {}
            write_text(p, xml)
            out, granted, _s, _d = rp.grant_missing(
                p, {'objectPermissions': ['Account', 'Other', 'New__c']},
                standard_profile=True, info=gi)
            self.assertEqual(granted, {'objectPermissions': 1})
            self.assertEqual(gi['standard_objects_skipped'], ['Other'])

    def test_plan_heal_invalid_field_and_license_with_group_drop(self):
        from prune_profile import repair as rp
        cf = [{'problem': 'Invalid field permission field name Account '
                          'field Account.PersonOtherState'},
              {'problem': "The user license doesn't allow the permission: "
                          "SomeLicPerm"}]
        groups = {'mirrors': {'Account.PersonOtherState',
                              'Account.PersonTitle'}}
        plan = rp.plan_heal(cf, groups=groups)
        for f in ('Account.PersonOtherState', 'Account.PersonTitle'):
            self.assertIn(('fieldPermissions', 'field', 'exact', f),
                          plan['hard'])
        self.assertIn(('userPermissions', 'name', 'exact', 'SomeLicPerm'),
                      plan['hard'])
        self.assertEqual(plan['group_drops'], ['mirrors'])
        self.assertFalse(plan['unmapped'])
        plan = rp.plan_heal([{'problem': 'Invalid field permission field '
                                         'name: Case field: Case.Zed'}])
        self.assertIn(('fieldPermissions', 'field', 'exact', 'Case.Zed'),
                      plan['hard'])

    def test_build_universe_uses_oracles(self):
        def fld(name, perm=True, custom=False):
            return {'name': name, 'permissionable': perm, 'custom': custom}

        descs = {
            'Account': {'fields': [
                fld('Name'), fld('PersonContactId', False), fld('PersonEmail'),
                fld('Lonely'), fld('ShippingState')]},
            'Contact': {'fields': [fld('Email')]},
            'Hidden__c': {'fields': [fld('X__c')]},
        }
        pick = {'ObjectPermissions': {'Account', 'Contact'},
                'FieldPermissions': {'Account', 'Contact'}}

        def fake_describe(sf, org, name):
            if name == 'PermissionSet':
                return {'fields': [{'name': 'PermissionsProven'},
                                   {'name': 'PermissionsOther'}]}, None
            vals = [{'value': v, 'active': True} for v in pick[name]]
            return {'fields': [{'name': 'SobjectType',
                                'picklistValues': vals}]}, None

        def fake_tooling(sf, org, q):
            return [{'QualifiedApiName': n,
                     'EntityDefinition': {'QualifiedApiName': 'Account'}}
                    for n in ('Name', 'PersonEmail', 'PersonContactId')] + [
                {'QualifiedApiName': 'Email',
                 'EntityDefinition': {'QualifiedApiName': 'Contact'}}], None

        stats = {'batches_ok': 1, 'batches_failed': 0, 'singles': 0}
        with mock.patch('prune_profile.repair.list_metadata',
                        return_value=(None, 'skip')), \
                mock.patch('prune_profile.repair._sobject_list',
                           return_value=(['Account', 'Contact', 'Hidden__c'],
                                         None)), \
                mock.patch('prune_profile.repair._classify_objects',
                           return_value=([('Account', False, None),
                                          ('Contact', False, None),
                                          ('Hidden__c', False, None)], None)), \
                mock.patch('prune_profile.repair._describe_many',
                           return_value=(descs, stats)), \
                mock.patch('prune_profile.repair.describe_object',
                           fake_describe), \
                mock.patch('prune_profile.repair.tooling_query',
                           fake_tooling), \
                mock.patch('prune_profile.repair.soql_query',
                           return_value=([{'PermissionsProven': True}],
                                         None)):
            info = {}
            uni = build_universe('sf', 'o', '60.0', info=info,
                                 license_name='Lic')
        self.assertEqual(uni['objectPermissions'], ['Account', 'Contact'])
        self.assertEqual(info['skipped_not_picklist_objects'], ['Hidden__c'])
        # describe AND FieldDefinition; mirrors and describe-only excluded
        self.assertEqual(uni['fieldPermissions'],
                         ['Account.Name', 'Contact.Email'])
        self.assertIn('Account.Lonely', info['skipped_unconfirmed_fields'])
        self.assertIn('Account.PersonEmail', info['skipped_person_mirrors'])
        self.assertEqual(uni['userPermissions'], ['Proven'])
        self.assertEqual(info['skipped_unproven'], ['Other'])


class TestSfErrors(unittest.TestCase):
    """sf JSON error envelopes are flattened into clear messages, and a
    missing/unauthenticated org is reported as such (not as a generic
    'no username')."""

    NAMED_ORG = {
        'name': 'NamedOrgNotFoundError',
        'message': ('Parsing --target-org \n\tNo authorization information '
                    'found for ghostorg.\nSee more help with --help'),
        'exitCode': 2,
        'actions': ['It looks like you mistyped the username or alias. '
                    'Did you mean "ghostorg2"?'],
        'status': 2,
    }

    def test_sf_error_flattens_named_org_not_found(self):
        from prune_profile.sfcli import sf_error
        msg = sf_error(self.NAMED_ORG, None)
        self.assertIn('NamedOrgNotFoundError', msg)
        self.assertIn('No authorization information found for ghostorg', msg)
        self.assertIn('Did you mean "ghostorg2"?', msg)
        self.assertNotIn('Parsing --target-org', msg)
        self.assertNotIn('See more help', msg)

    def test_sf_error_prefers_transport_error(self):
        from prune_profile.sfcli import sf_error
        self.assertEqual(sf_error(None, 'boom'), 'boom')

    def test_org_username_reports_missing_org(self):
        from prune_profile.sfcli import org_username
        with mock.patch('prune_profile.sfcli._run_sf',
                        return_value=(self.NAMED_ORG, None)):
            username, err = org_username('sf', 'ghostorg')
        self.assertIsNone(username)
        self.assertIn("org 'ghostorg' not found or not authenticated", err)
        self.assertIn('Did you mean "ghostorg2"?', err)

    def test_org_api_version_reports_missing_org(self):
        from prune_profile.sfcli import org_api_version
        with mock.patch('prune_profile.sfcli._run_sf',
                        return_value=(self.NAMED_ORG, None)):
            version, err = org_api_version('sf', 'ghostorg')
        self.assertIsNone(version)
        self.assertIn('not found or not authenticated', err)

    def test_org_username_generic_no_username(self):
        from prune_profile.sfcli import org_username
        res = {'status': 0, 'result': {}}
        with mock.patch('prune_profile.sfcli._run_sf', return_value=(res, None)):
            username, err = org_username('sf', 'okalias')
        self.assertIsNone(username)
        self.assertIn('no username', err)

    def test_empty_profile_xml_has_license(self):
        xml = _empty_profile_xml('NuovoProfilo', 'Salesforce')
        root = pp.etree.fromstring(xml)
        tags = [c.tag.split('}')[1] for c in root]
        self.assertEqual(tags, ['userLicense'])
        self.assertEqual(root[0].text, 'Salesforce')

    def test_connecting_user_license(self):
        with mock.patch(
                'prune_profile.cli.soql_query',
                return_value=([{'Profile': {'UserLicense': {'Name': 'Salesforce'}}}], None)):
            self.assertEqual(_connecting_user_license('sf', 'org', 'u@x.com'),
                             'Salesforce')
        with mock.patch('prune_profile.cli.soql_query', return_value=([], None)):
            self.assertIsNone(_connecting_user_license('sf', 'org', 'u@x.com'))
        with mock.patch('prune_profile.cli.soql_query',
                        side_effect=RuntimeError('no net')):
            self.assertIsNone(_connecting_user_license('sf', 'org', 'u@x.com'))
    def test_sf_error_strips_tool_prefix_and_repeat(self):
        from prune_profile.sfcli import sf_error
        inv = {'name': 'sf:INVALID_TYPE',
               'message': 'INVALID_TYPE: Unknown type:GenComputingSummaryDefinition',
               'status': 2}
        msg = sf_error(inv, None)
        self.assertIn('sf INVALID_TYPE', msg)
        self.assertIn('Unknown type:GenComputingSummaryDefinition', msg)
        self.assertNotIn('sf sf:', msg)
        self.assertNotIn('INVALID_TYPE: INVALID_TYPE', msg)

    def test_sobject_list_parses_protected_run(self):
        res = {'status': 0,
               'result': {'standard': ['Account', 'Contact'],
                          'custom': ['SampleObj__c']}}
        with mock.patch('prune_profile.repair._run_sf',
                        return_value=(res, None)):
            names, err = _sobject_list('sf', 'devorg')
        self.assertIsNone(err)
        self.assertEqual(names, ['Account', 'Contact', 'SampleObj__c'])

    def test_sobject_list_passes_error_through(self):
        with mock.patch('prune_profile.repair._run_sf',
                        return_value=(None, 'boom')):
            names, err = _sobject_list('sf', 'devorg')
        self.assertIsNone(names)
        self.assertEqual(err, 'boom')

    def test_build_universe_aborts_when_objects_missing(self):
        with mock.patch('prune_profile.repair.list_metadata',
                        return_value=(None, 'skip')), \
                mock.patch('prune_profile.repair.tooling_query',
                           return_value=(None, 'x')), \
                mock.patch('prune_profile.repair.soql_query',
                           return_value=(None, 'x')), \
                mock.patch('prune_profile.repair._sobject_list',
                           return_value=(None, 'sobject boom')):
            with self.assertRaises(RuntimeError) as ctx:
                build_universe('sf', 'devorg', '999.0', logger=None)
        self.assertIn('sobject boom', str(ctx.exception))
        self.assertIn('aborted', str(ctx.exception))




class TestTransientRowLock(unittest.TestCase):

    def _res(self, error_message, number_component_errors=0, success=False):
        return {'result': {'success': success,
                           'errorMessage': error_message,
                           'numberComponentErrors': number_component_errors}}

    def test_lock_with_zero_component_errors_is_transient(self):
        self.assertTrue(is_transient_row_lock(
            self._res('UNABLE_TO_LOCK_ROW: unable to obtain exclusive '
                      'access to this record')))

    def test_lock_with_component_errors_is_not_transient(self):
        self.assertFalse(is_transient_row_lock(
            self._res('UNABLE_TO_LOCK_ROW: x', number_component_errors=2)))

    def test_other_failures_are_not_transient(self):
        self.assertFalse(is_transient_row_lock(
            self._res('no CustomField named X found')))
        self.assertFalse(is_transient_row_lock(
            self._res('UNABLE_TO_LOCK_ROW: x', success=True)))
        self.assertFalse(is_transient_row_lock({'status': 'Failed'}))
        self.assertFalse(is_transient_row_lock(None))


class TestSfCliVersion(unittest.TestCase):

    def test_parses_modern_cli_output(self):
        self.assertEqual(
            parse_sf_version('@salesforce/cli/2.156.8 win32-x64 node-v22.11.0'),
            (2, 156, 8))

    def test_rejects_legacy_sfdx_output(self):
        self.assertIsNone(
            parse_sf_version('sfdx-cli/7.200.0 win32-x64 node-v18.15.0'))

    def test_rejects_garbage(self):
        self.assertIsNone(parse_sf_version(''))
        self.assertIsNone(parse_sf_version('command not found'))


class TestDeployHeal(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.profile = os.path.join(self.tmp, 'HealMe.profile-meta.xml')
        write_text(self.profile, (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Profile xmlns="http://soap.sforce.com/2006/04/metadata">\n'
            '    <fieldPermissions><field>SampleObj__c.RequiredFld__c</field>'
            '<editable>true</editable><readable>true</readable>'
            '</fieldPermissions>\n'
            '    <fieldPermissions><field>Keep__c.KeepFld__c</field>'
            '<editable>true</editable><readable>true</readable>'
            '</fieldPermissions>\n'
            '</Profile>\n'
        ))
        self.missing_log = os.path.join(self.tmp, 'missing_log.txt')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _detail(self, problems):
        return 'deploy failed: %s' % json.dumps({
            'status': 'Failed', 'message': None, 'errorMessage': None,
            'numberComponentErrors': 1, 'componentFailures': problems,
        })

    def test_removes_mapped_failure_and_logs_it(self):
        detail = self._detail(
            ['In field: field - no CustomField named '
             'SampleObj__c.RequiredFld__c found'])
        removed, unmappable = _heal_from_deploy_failures(
            self.profile, self.missing_log, detail)
        self.assertEqual(removed, 1)
        self.assertEqual(unmappable, [])
        text = read_text(self.profile)
        self.assertNotIn('SampleObj__c.RequiredFld__c', text)
        self.assertIn('Keep__c.KeepFld__c', text)
        self.assertIn('1|CustomField|SampleObj__c.RequiredFld__c|deploy-heal',
                      read_text(self.missing_log))

    def test_unmappable_failures_are_left_for_the_prune(self):
        detail = self._detail(['some other failure'])
        removed, unmappable = _heal_from_deploy_failures(
            self.profile, self.missing_log, detail)
        self.assertEqual(removed, 0)
        self.assertEqual(unmappable, ['some other failure'])

    def test_extract_problems_parses_and_degrades(self):
        self.assertEqual(
            _extract_deploy_problems(self._detail(['p1', 'p2'])), ['p1', 'p2'])
        self.assertEqual(_extract_deploy_problems('stopped by user'), [])
        self.assertEqual(_extract_deploy_problems('deploy failed: {bad json'), [])
        self.assertEqual(_extract_deploy_problems(None), [])



class TestBannerPolicy(unittest.TestCase):

    def test_bare_invocation_shows_the_banner(self):
        self.assertTrue(_want_banner([]))

    def test_help_shows_the_banner(self):
        self.assertTrue(_want_banner(['-h']))
        self.assertTrue(_want_banner(['--help']))

    def test_runs_and_version_show_no_banner(self):
        self.assertFalse(_want_banner(['-so', 'dev', '-sp', 'Sales Rep',
                                       '-do', 'prod', '-dp', 'Sales Rep']))
        self.assertFalse(_want_banner(['-V']))


class TestOnlyTrueEntries(unittest.TestCase):

    SYNTH = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Profile xmlns="http://soap.sforce.com/2006/04/metadata">\n'
        '    <classAccesses><apexClass>OffClass</apexClass><enabled>false</enabled></classAccesses>\n'
        '    <classAccesses><apexClass>OnClass</apexClass><enabled>true</enabled></classAccesses>\n'
        '    <userPermissions><name>OffPerm</name><enabled>false</enabled></userPermissions>\n'
        '    <fieldPermissions><field>SampleObj__c.BothOff__c</field><editable>false</editable><readable>false</readable></fieldPermissions>\n'
        '    <fieldPermissions><field>SampleObj__c.ReadOnly__c</field><editable>false</editable><readable>true</readable></fieldPermissions>\n'
        '    <objectPermissions><object>AllOff__c</object><allowRead>false</allowRead><allowCreate>false</allowCreate><allowEdit>false</allowEdit><allowDelete>false</allowDelete><viewAllRecords>false</viewAllRecords><modifyAllRecords>false</modifyAllRecords></objectPermissions>\n'
        '    <objectPermissions><object>PartOn__c</object><allowRead>true</allowRead><allowCreate>false</allowCreate><allowEdit>false</allowEdit><allowDelete>false</allowDelete><viewAllRecords>false</viewAllRecords><modifyAllRecords>false</modifyAllRecords></objectPermissions>\n'
        '    <tabVisibilities><tab>standard-HiddenTab</tab><visibility>Hidden</visibility></tabVisibilities>\n'
        '    <applicationVisibilities><application>HiddenApp</application><default>false</default><visible>false</visible></applicationVisibilities>\n'
        '</Profile>\n'
    )

    def _run(self):
        path = os.path.join(tempfile.mkdtemp(), 'p.profile-meta.xml')
        write_text(path, self.SYNTH)
        return path

    def test_strips_fully_off_entries(self):
        path = self._run()
        stripped, _not = strip_false_entries(path)
        removed = {(s, m) for s in stripped for m in stripped[s]}
        self.assertIn(('classAccesses', 'OffClass'), removed)
        self.assertIn(('userPermissions', 'OffPerm'), removed)
        self.assertIn(('fieldPermissions', 'SampleObj__c.BothOff__c'), removed)
        self.assertIn(('objectPermissions', 'AllOff__c'), removed)
        text = read_text(path)
        self.assertNotIn('OffClass', text)
        self.assertNotIn('OffPerm', text)
        self.assertNotIn('BothOff__c', text)
        self.assertNotIn('AllOff__c', text)

    def test_keeps_granting_entries(self):
        path = self._run()
        strip_false_entries(path)
        text = read_text(path)
        self.assertIn('OnClass', text)
        self.assertIn('ReadOnly__c', text)
        self.assertIn('PartOn__c', text)

    def test_excluded_sections_reported_but_kept(self):
        path = self._run()
        _stripped, not_stripped = strip_false_entries(path)
        kept = {(s, m) for s in not_stripped for m in not_stripped[s]}
        self.assertIn(('tabVisibilities', 'standard-HiddenTab'), kept)
        self.assertIn(('applicationVisibilities', 'HiddenApp'), kept)
        text = read_text(path)
        self.assertIn('standard-HiddenTab', text)
        self.assertIn('HiddenApp', text)

    def test_is_idempotent(self):
        path = self._run()
        strip_false_entries(path)
        stripped2, _not = strip_false_entries(path)
        self.assertEqual(stripped2, {})

    def test_wic_reports_stripped_and_kept(self):
        wic = os.path.join(tempfile.mkdtemp(), 'what-is-changed.txt')
        write_prune_what_is_changed(
            wic, {}, [], 'testorg',
            stripped_false={'classAccesses': ['OffClass']},
            not_stripped_false={'tabVisibilities': ['standard-HiddenTab']})
        text = read_text(wic)
        self.assertIn('STRIPPED (--only-true-entries', text)
        self.assertIn('OffClass', text)
        self.assertIn('KEPT DESPITE BEING OFF', text)
        self.assertIn('standard-HiddenTab', text)



class TestCanonicalSort(unittest.TestCase):

    UNSORTED = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Profile xmlns="http://soap.sforce.com/2006/04/metadata">\n'
        '    <userPermissions>\n'
        '        <userPermissions><name>PermZ</name><enabled>false</enabled></userPermissions>\n'
        '        <userPermissions><name>PermA</name><enabled>true</enabled></userPermissions>\n'
        '    </userPermissions>\n'
        '    <classAccesses>\n'
        '        <classAccesses><apexClass>ClassB</apexClass><enabled>true</enabled></classAccesses>\n'
        '        <classAccesses><apexClass>ClassA</apexClass><enabled>true</enabled></classAccesses>\n'
        '    </classAccesses>\n'
        '    <tabVisibilities>\n'
        '        <tabVisibilities><tab>standard-ZTab</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
        '        <tabVisibilities><tab>CustomZTab__c</tab><visibility>DefaultOn</visibility></tabVisibilities>\n'
        '    </tabVisibilities>\n'
        '    <fieldPermissions>\n'
        '        <fieldPermissions><field>SampleObj__c.B__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
        '        <fieldPermissions><field>SampleObj__c.A__c</field><editable>true</editable><readable>true</readable></fieldPermissions>\n'
        '    </fieldPermissions>\n'
        '</Profile>\n'
    )

    def _sorted(self):
        path = os.path.join(tempfile.mkdtemp(), 'p.profile-meta.xml')
        write_text(path, self.UNSORTED)
        sort_canonical(path)
        return path

    def test_root_sections_sorted_alphabetically(self):
        root = etree.parse(self._sorted()).getroot()
        tags = [c.tag.split('}')[-1] for c in root]
        self.assertEqual(tags, ['classAccesses', 'fieldPermissions',
                                'tabVisibilities', 'userPermissions'])

    def test_entries_sorted_by_key_child(self):
        root = etree.parse(self._sorted()).getroot()
        classes = [e.findtext('{*}apexClass')
                   for e in root.findall('{*}classAccesses/{*}classAccesses')]
        self.assertEqual(classes, ['ClassA', 'ClassB'])
        fields = [e.findtext('{*}field')
                  for e in root.findall('{*}fieldPermissions/{*}fieldPermissions')]
        self.assertEqual(fields, ['SampleObj__c.A__c', 'SampleObj__c.B__c'])
        perms = [e.findtext('{*}name')
                 for e in root.findall('{*}userPermissions/{*}userPermissions')]
        self.assertEqual(perms, ['PermA', 'PermZ'])
        tabs = [e.findtext('{*}tab')
                for e in root.findall('{*}tabVisibilities/{*}tabVisibilities')]
        self.assertEqual(tabs, ['CustomZTab__c', 'standard-ZTab'])

    def test_entry_children_sorted_by_tag(self):
        root = etree.parse(self._sorted()).getroot()
        up = root.find('{*}userPermissions/{*}userPermissions')
        self.assertEqual([c.tag.split('}')[-1] for c in up],
                         ['enabled', 'name'])
        fp = root.find('{*}fieldPermissions/{*}fieldPermissions')
        self.assertEqual([c.tag.split('}')[-1] for c in fp],
                         ['editable', 'field', 'readable'])

    def test_idempotent_and_deterministic(self):
        p1 = self._sorted()
        with open(p1, 'rb') as f:
            before = f.read()
        sort_canonical(p1)
        with open(p1, 'rb') as f:
            self.assertEqual(before, f.read())
        p2 = self._sorted()
        with open(p2, 'rb') as f:
            self.assertEqual(before, f.read())



if __name__ == '__main__':
    unittest.main(verbosity=2)
