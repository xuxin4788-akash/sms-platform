"""Check application imports without booting workers or opening any database."""
import ast
from hashlib import sha256
from graphlib import TopologicalSorter
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def dependencies(path):
    package = path.parent.relative_to(ROOT).parts
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            prefix = package[:len(package)-node.level+1] if node.level else ()
            name = '.'.join((*prefix, node.module or '')).strip('.')
            yield name
            for item in node.names:
                yield name + '.' + item.name


class ModuleBoundaries(unittest.TestCase):
    def test_runtime_import_graph(self):
        paths = list(ROOT.glob('*.py'))
        for package in ROOT.glob('*/__init__.py'):
            if package.parent.name not in ('tests','scripts','deploy'):
                paths.extend(package.parent.rglob('*.py'))
        modules = {'.'.join(p.relative_to(ROOT).with_suffix('').parts).removesuffix('.__init__'):p
                   for p in paths}
        self.assertTrue({'cases','cases.routes','settings','settings.api','settings.routes','settings.limits','settings.prices',
                         'database.legacy_schema','database.runtime','auth.api','auth.routes','auth.scope',
                         'reports.pricing','reports.cache','contacts.normalization',
                         'core','core.time_utils','core.http_utils','core.errors','cli',
                         'desktop_watch.routes','desktop_watch.sessions','desktop_watch.activity','desktop_watch.schema',
                         'sms','sms.api','sms.dispatch','sms.dr','sms.records','sms.routes','sms.shortlinks',
                         'voice','voice.api','voice.routes','voice.extensions','voice.infinity','voice.callbacks',
                         'mailer','mailer.api','mailer.config','mailer.queue','mailer.feedback','mailer.routes',
                         'reports.api','reports.routes','users','users.api','users.routes','users.batch','users.permissions',
                         'contacts','contacts.api','contacts.routes','contacts.cleanup','watch','watch.core','watch.api','watch.events','watch.scanner','watch.routes'} <= modules.keys())
        graph = {name:set(dependencies(path)) & modules.keys() for name,path in modules.items()}
        for name, deps in graph.items():
            self.assertNotIn('app',deps, name+' must receive its Flask dependencies at registration')
        tuple(TopologicalSorter(graph).static_order())

    def test_account_and_monitoring_imports_do_not_start_flask_or_load_documents(self):
        subprocess.run([sys.executable,'-B','-c',"""
import sys
import account_grants, business_policy, access_policy, work_watch, infinity_archive
assert not {'app','staff.documents','staff.photos','staff.routes','watch.scanner'} & sys.modules.keys()
"""],cwd=ROOT,check=True)

    def test_no_self_module_injection(self):
        # Ban even storing a module reference for indirect forwarding later.
        for source in ROOT.rglob('*.py'):
            relative = source.relative_to(ROOT)
            if relative.parts[0] in ('tests','instance','node_modules') or not all(
                    part.isidentifier() for part in relative.parts[:-1]):
                continue
            tree = ast.parse(source.read_bytes(), filename=str(source))
            aliases = {'sys'}
            tables = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    aliases.update(a.asname or a.name for a in node.names if a.name == 'sys')
                if isinstance(node, ast.ImportFrom) and node.module == 'sys':
                    tables.update(a.asname or a.name for a in node.names if a.name == 'modules')
            for node in ast.walk(tree):
                if not isinstance(node, ast.Subscript) or not isinstance(node.slice, ast.Name):
                    continue
                table = node.value
                registry = (isinstance(table, ast.Name) and table.id in tables) or (
                    isinstance(table, ast.Attribute) and table.attr == 'modules'
                    and isinstance(table.value, ast.Name) and table.value.id in aliases)
                self.assertFalse(registry and node.slice.id == '__name__', f'{relative}:{node.lineno}')

    def test_library_imports_are_inert(self):
        subprocess.run([sys.executable, '-B', '-c', """
import importlib, pkgutil, sys, sqlite3, threading
from unittest.mock import patch
from contextlib import ExitStack
def forbidden(*args, **kwargs):
    raise AssertionError('Unexpected startup during library import')
with ExitStack() as stack:
    for target in (threading.Thread, sqlite3):
        stack.enter_context(patch.object(target, 'connect' if target is sqlite3 else 'start', forbidden))
    try:
        import psycopg2
    except ImportError:
        pass
    else:
        stack.enter_context(patch.object(psycopg2, 'connect', forbidden))
    for name in ('core','reports','database','auth','users','contacts','watch','mailer','voice','sms','settings','staff','cases','payroll','desktop_watch'):
        package = importlib.import_module(name)
        for item in pkgutil.walk_packages(package.__path__, name+'.'):
            importlib.import_module(item.name)
    import cli
    assert 'app' not in sys.modules
"""], cwd=ROOT, check=True, timeout=30)

    def test_domain_endpoints_match_b789396(self):
        # Test real routing without importing the web application or executing handlers.
        import re
        from flask import Flask, request
        from unittest.mock import Mock
        from users import api as users
        from contacts import api as contacts

        server = Flask('boundary', static_folder=None)
        deps = Mock()
        deps.login_required = deps.manager_required = deps.admin_required = lambda fn: fn
        users.install(server, deps)
        contacts.install(server, deps)
        expected = [
            ('/api/apps', 'GET', 'list_apps'),
            ('/api/config/auto-clear', 'GET', 'api_auto_clear_config'),
            ('/api/config/auto-clear', 'PUT', 'api_auto_clear_update'),
            ('/api/config/auto-clear/run-now', 'POST', 'api_auto_clear_run_now'),
            ('/api/contacts', 'GET', 'list_contacts'),
            ('/api/contacts', 'POST', 'create_contact'),
            ('/api/contacts/<int:cid>/card', 'GET', 'contact_card'),
            ('/api/contacts/<int:contact_id>', 'DELETE', 'delete_contact'),
            ('/api/contacts/<int:contact_id>', 'PUT', 'update_contact'),
            ('/api/contacts/import', 'POST', 'import_contacts'),
            ('/api/contacts/import-device', 'POST', 'import_device_contacts'),
            ('/api/contacts/quick', 'POST', 'quick_contacts'),
            ('/api/contacts/template', 'GET', 'download_contact_template'),
            ('/api/contacts/template-xlsx', 'GET', 'download_contact_template_xlsx'),
            ('/api/groups', 'GET', 'list_groups'),
            ('/api/groups', 'POST', 'create_group'),
            ('/api/groups/<int:group_id>', 'DELETE', 'delete_group'),
            ('/api/groups/<int:group_id>', 'PUT', 'update_group'),
            ('/api/permissions/<int:user_id>', 'PUT', 'update_permissions'),
            ('/api/role-permissions', 'GET', 'get_role_permissions'),
            ('/api/role-permissions', 'POST', 'create_role_permission'),
            ('/api/role-permissions/<role>', 'DELETE', 'delete_role_permission'),
            ('/api/role-permissions/<role>', 'PUT', 'update_role_permissions'),
            ('/api/teams', 'GET', 'list_teams'),
            ('/api/user-categories', 'GET', 'list_user_categories'),
            ('/api/user-categories', 'POST', 'create_user_category'),
            ('/api/user-categories/<int:cat_id>', 'DELETE', 'delete_user_category'),
            ('/api/user-categories/<int:cat_id>', 'PUT', 'update_user_category'),
            ('/api/users', 'GET', 'list_users'),
            ('/api/users', 'POST', 'create_user'),
            ('/api/users/<int:user_id>', 'DELETE', 'delete_user'),
            ('/api/users/<int:user_id>', 'PUT', 'update_user'),
            ('/api/users/bulk', 'POST', 'bulk_create_users'),
            ('/api/users/bulk-delete', 'POST', 'bulk_delete_users'),
            ('/api/users/bulk-import', 'POST', 'bulk_import_users'),
            ('/api/users/bulk-password', 'POST', 'bulk_update_passwords'),
            ('/api/users/export', 'GET', 'export_users'),
            ('/api/users/export-passwords', 'POST', 'export_passwords'),
            ('/api/users/extension-availability', 'GET', 'extension_availability'),
            ('/api/users/extension-preview', 'POST', 'preview_extension_countries'),
            ('/api/users/template', 'GET', 'download_user_template'),
        ]
        self.assertCountEqual(
            [(r.rule, method, r.endpoint) for r in server.url_map.iter_rules()
             for method in r.methods - {'HEAD', 'OPTIONS'}], expected)
        for path, method, endpoint in expected:
            url = re.sub(r'<int:\w+>', '123', path).replace('<role>', 'team_member')
            with server.test_request_context(url, method=method):
                self.assertEqual(request.endpoint, endpoint, (method, url))
        deps.get_db.assert_not_called()

    def test_report_endpoints_match_227009b(self):
        from flask import Flask, request
        from unittest.mock import Mock
        from reports import api

        server = Flask('reports', static_folder=None)
        deps = Mock()
        deps.login_required = deps.manager_required = deps.admin_required = lambda fn: fn
        caches = {}
        def namespace(name):
            def capture(fn):
                caches[fn.__name__] = name
                return fn
            return capture
        deps.stats_cache_namespace = namespace
        api.install(server, deps)
        self.assertEqual(caches, {
            'sms_statistics': 'sms_stats', 'get_user_usage': 'user_usage',
            'get_unified_stats': 'unified_stats', 'voice_statistics': 'voice_stats',
            'email_statistics_api': 'email_stats',
        })
        expected = [
            ('/api/sms/statistics', 'sms_statistics'),
            ('/api/admin/user-usage', 'get_user_usage'),
            ('/api/admin/unified-stats', 'get_unified_stats'),
            ('/api/admin/settlement', 'admin_settlement'),
            ('/api/team/settlement/export-check', 'team_export_check'),
            ('/api/team/settlement', 'team_settlement'),
            ('/api/admin/work-quality', 'admin_work_quality'),
            ('/api/admin/export-teams', 'export_teams_stats'),
            ('/api/admin/team-daily-stats', 'get_team_daily_stats'),
            ('/api/admin/team-stats', 'get_team_stats'),
            ('/api/voice/statistics', 'voice_statistics'),
            ('/api/email/statistics', 'email_statistics_api'),
        ]
        self.assertCountEqual([(r.rule, r.endpoint) for r in server.url_map.iter_rules()], expected)
        for path, endpoint in expected:
            with server.test_request_context(path):
                self.assertEqual(request.endpoint, endpoint)
            self.assertCountEqual(server.url_map.bind('localhost').allowed_methods(path),
                                  ['GET', 'HEAD', 'OPTIONS'])
        deps.get_db.assert_not_called()

    def test_mailer_endpoints_match_39eed3b(self):
        from flask import Flask, request
        from unittest.mock import Mock
        from auth import security
        from mailer import api

        server = Flask('mailer-test', static_folder=None)
        server.config['APP_ENVIRONMENT'] = 'test'
        security.configure(server)
        deps = Mock()
        deps.login_required = deps.manager_required = deps.admin_required = lambda fn: fn
        api.install(server, deps)
        # The statistics endpoint belongs to reports and is checked separately.
        expected = [
            ('/api/config/email', 'GET', 'get_email_config_api'),
            ('/api/config/email', 'POST,PUT', 'save_email_config_api'),
            ('/api/config/email/frequency', 'GET,PUT', 'email_frequency_config'),
            ('/api/config/email/pricing', 'GET', 'get_email_pricing'),
            ('/api/config/email/pricing', 'POST', 'set_email_pricing'),
            ('/api/config/email/providers', 'GET', 'email_providers'),
            ('/api/config/email/senders', 'GET', 'email_app_senders_list'),
            ('/api/config/email/senders', 'POST', 'email_app_senders_create'),
            ('/api/config/email/senders/<int:sid>', 'DELETE', 'email_app_senders_delete'),
            ('/api/config/email/senders/<int:sid>', 'PUT', 'email_app_senders_update'),
            ('/api/config/email/senders/bulk', 'POST', 'email_app_senders_bulk'),
            ('/api/config/email/senders/template', 'GET', 'download_email_senders_template'),
            ('/api/config/email/test', 'POST', 'test_email_config_api'),
            ('/api/email/fixed-template', 'GET', 'get_fixed_email_template'),
            ('/api/email/fixed-template', 'POST', 'save_fixed_email_template'),
            ('/api/email/inbound/sns', 'POST', 'email_inbound_sns'),
            ('/api/email/jobs/<job_id>', 'GET', 'email_job_status'),
            ('/api/email/records', 'GET', 'email_records_api'),
            ('/api/email/records/export', 'GET', 'export_email_records'),
            ('/api/email/replies', 'GET', 'email_replies_api'),
            ('/api/email/replies/<int:reply_id>/contact', 'DELETE,POST', 'email_reply_link_contact'),
            ('/api/email/replies/<int:reply_id>/contacts', 'GET', 'email_reply_contact_candidates'),
            ('/api/email/replies/<int:reply_id>/panel-contact', 'GET', 'email_reply_contact_panel'),
            ('/api/email/replies/<int:reply_id>/read', 'POST', 'email_reply_mark_read'),
            ('/api/email/send', 'POST', 'send_email'),
            ('/api/email/sender-preview', 'POST', 'email_sender_preview'),
            ('/api/email/sns/callback', 'POST', 'email_sns_callback'),
            ('/api/email/suppressions', 'GET', 'email_suppressions_list'),
            ('/api/email/suppressions', 'POST', 'email_suppressions_add'),
            ('/api/email/suppressions/<int:sid>', 'DELETE', 'email_suppressions_delete'),
            ('/api/email/unsubscribe', 'GET,POST', 'email_unsubscribe'),
        ]
        self.assertCountEqual([(r.rule, ','.join(sorted(r.methods - {'OPTIONS', 'HEAD'})), r.endpoint)
                               for r in server.url_map.iter_rules()], expected)
        callbacks = {'email_sns_callback', 'email_unsubscribe', 'email_inbound_sns'}
        self.assertEqual(security.CALLBACKS.intersection(e for _, _, e in expected), callbacks)
        for path, methods, endpoint in expected:
            if 'POST' not in methods:
                continue
            path = path.replace('<int:reply_id>', '1')
            with server.test_request_context(path, method='POST', headers={'Sec-Fetch-Site':'cross-site'}):
                self.assertEqual(request.endpoint, endpoint)
                verdict = server.preprocess_request()
                if endpoint in callbacks:
                    self.assertIsNone(verdict)
                else:
                    self.assertEqual(server.make_response(verdict).status_code, 403)
        deps.get_db.assert_not_called()

    def test_voice_endpoints_match_18c4af2(self):
        from flask import Flask, request
        from unittest.mock import Mock
        from auth import security
        from voice import api

        server = Flask('voice-test', static_folder=None)
        server.config['APP_ENVIRONMENT'] = 'test'
        security.configure(server)
        deps = Mock()
        deps.login_required = deps.manager_required = deps.admin_required = lambda fn: fn
        api.install(server, deps)
        expected = [
            ('/api/admin/voice/cdr', 'GET', 'admin_voice_report'),
            ('/api/admin/voice/extension-stats', 'GET', 'admin_voice_report'),
            ('/api/admin/voice/extension-summary', 'GET', 'admin_voice_extension_summary'),
            ('/api/agent/voice/<report>', 'GET', 'agent_voice'),
            ('/api/config/voice', 'GET', 'voice_get_config'),
            ('/api/config/voice', 'POST', 'voice_create_config'),
            ('/api/config/voice/<int:config_id>', 'DELETE', 'voice_delete_config'),
            ('/api/config/voice/<int:config_id>', 'PUT', 'voice_update_config'),
            ('/api/config/voice/test', 'POST', 'voice_test_config'),
            ('/api/extensions', 'GET', 'list_extensions'),
            ('/api/extensions', 'POST', 'add_extensions'),
            ('/api/extensions/<int:ext_id>', 'DELETE', 'delete_extension'),
            ('/api/extensions/template', 'GET', 'download_extensions_template'),
            ('/api/my-extension', 'GET', 'my_extension'),
            ('/api/users/refill-extensions', 'POST', 'refill_extensions'),
            ('/api/voice/call', 'POST', 'voice_place_call_route'),
            ('/api/voice/cdr', 'GET', 'voice_cdr_export'),
            ('/api/voice/cdr', 'POST', 'voice_cdr_callback'),
            ('/api/voice/cdr-recording', 'GET', 'voice_cdr_recording_url'),
            ('/api/voice/cdr/status', 'POST', 'voice_cdr_status_callback'),
            ('/api/voice/extension-stats', 'GET', 'voice_extension_stats'),
            ('/api/voice/extension-summary', 'GET', 'voice_extension_summary'),
            ('/api/voice/hangup', 'POST', 'voice_hangup_route'),
            ('/api/voice/monitor', 'GET', 'voice_monitor'),
            ('/api/voice/query-status', 'POST', 'voice_query_status_route'),
            ('/api/voice/recording', 'GET', 'voice_recording_url'),
            ('/api/voice/records', 'GET', 'voice_list_records'),
        ]
        self.assertCountEqual([(r.rule, ','.join(sorted(r.methods - {'OPTIONS', 'HEAD'})), r.endpoint)
                               for r in server.url_map.iter_rules()], expected)
        callbacks = {'voice_cdr_callback', 'voice_cdr_status_callback'}
        self.assertEqual(security.CALLBACKS.intersection(e for _, _, e in expected), callbacks)
        for path, methods, endpoint in expected:
            if 'POST' not in methods:
                continue
            with server.test_request_context(path, method='POST', headers={'Sec-Fetch-Site':'cross-site'}):
                self.assertEqual(request.endpoint, endpoint)
                verdict = server.preprocess_request()
                if endpoint in callbacks:
                    self.assertIsNone(verdict)
                else:
                    self.assertEqual(server.make_response(verdict).status_code, 403)
        # Private writes get 403 even for a trusted cross-origin client. Private
        # reads keep the existing API response but never grant CORS access.
        trusted = {'Origin':'http://localhost', 'Sec-Fetch-Site':'cross-site'}
        with server.test_request_context('/api/voice/call', method='POST', headers=trusted):
            self.assertIsNone(server.preprocess_request())
        for path in ('/api/extensions', '/api/my-extension', '/api/users/refill-extensions'):
            for method in ('GET', 'POST'):
                with server.test_request_context(path, method=method, headers=trusted):
                    if method == 'POST':
                        self.assertEqual(server.make_response(server.preprocess_request()).status_code, 403)
                    response = server.process_response(server.response_class())
                    self.assertNotIn('Access-Control-Allow-Origin', response.headers)
        deps.get_db.assert_not_called()

    def test_sms_endpoints_match_51d33a0(self):
        from flask import Flask
        from unittest.mock import Mock
        from auth import security
        from sms import api

        server = Flask('sms-test', static_folder=None)
        server.config['APP_ENVIRONMENT'] = 'test'
        security.configure(server)
        deps = Mock()
        deps.login_required = deps.manager_required = deps.admin_required = lambda fn: fn
        api.install(server, deps)
        expected = [
            ('/api/activity', 'GET', 'activity_feed'),
            ('/api/config/sms', 'GET', 'get_sms_configs'),
            ('/api/config/sms', 'POST', 'create_sms_config'),
            ('/api/config/sms/<int:config_id>', 'DELETE', 'delete_sms_config'),
            ('/api/config/sms/<int:config_id>', 'PUT', 'update_sms_config'),
            ('/api/config/sms/pricing', 'GET', 'list_sms_pricing'),
            ('/api/config/sms/pricing', 'POST', 'add_sms_pricing'),
            ('/api/config/sms/pricing/<int:pid>', 'DELETE', 'delete_sms_pricing'),
            ('/api/config/sms/pricing/<int:pid>', 'PUT', 'update_sms_pricing'),
            ('/api/config/sms/reconciliation', 'GET', 'sms_carrier_report'),
            ('/api/config/sms/test', 'POST', 'test_sms_config'),
            ('/api/records/filters', 'GET', 'records_filters_api'),
            ('/api/sms/check-charset', 'POST', 'check_sms_charset'),
            ('/api/sms/dr-sync', 'POST', 'api_sms_dr_sync'),
            ('/api/sms/query-status', 'POST', 'query_sms_status_endpoint'),
            ('/api/sms/recompute-billing', 'POST', 'api_sms_recompute_billing'),
            ('/api/sms/records', 'GET', 'list_sms_records'),
            ('/api/sms/records/export', 'GET', 'export_sms_records'),
            ('/api/sms/send', 'POST', 'send_sms'),
            ('/api/templates', 'GET', 'list_templates'),
            ('/api/templates', 'POST', 'create_template'),
            ('/api/templates/<int:template_id>', 'DELETE', 'delete_template'),
            ('/api/templates/<int:template_id>', 'PUT', 'update_template'),
            ('/l/<code>', 'GET', 'short_link_redirect'),
        ]
        self.assertCountEqual([(r.rule, ','.join(sorted(r.methods - {'OPTIONS', 'HEAD'})), r.endpoint)
                               for r in server.url_map.iter_rules()], expected)
        deps.get_db.assert_not_called()

    def test_shell_and_settings_endpoints_match_e9ce9d6(self):
        from flask import Flask
        from unittest.mock import Mock
        from auth import api as auth
        from settings import api as settings

        server = Flask('boundary', static_folder=None)
        deps = Mock()
        session = auth.install(server, deps)
        deps.login_required = session.login_required
        deps.manager_required = session.manager_required
        deps.admin_required = session.admin_required
        settings.install(server, deps)
        # /login and /panel both dispatch to panel.
        expected = [
            ('/', 'GET', 'index'),
            ('/api/ai/assist', 'POST', 'ai_assist'),
            ('/api/ai/status', 'GET', 'ai_status'),
            ('/api/auth/impersonate/targets', 'GET', 'impersonate_targets'),
            ('/api/auth/impersonate', 'POST', 'impersonate'),
            ('/api/auth/impersonate/exit', 'POST', 'impersonate_exit'),
            ('/api/auth/login', 'POST', 'login'),
            ('/api/auth/logout', 'POST', 'logout'),
            ('/api/auth/password', 'POST', 'change_password'),
            ('/api/auth/me', 'GET', 'get_me'),
            ('/api/config/daily-limit', 'GET', 'get_daily_limit'),
            ('/api/config/daily-limit', 'POST', 'set_daily_limit'),
            ('/api/config/logs', 'GET', 'get_send_logs'),
            ('/api/config/team-api-config', 'GET', 'get_team_api_configs'),
            ('/api/config/team-api-config', 'PUT', 'update_team_api_config'),
            ('/api/my/send-quota', 'GET', 'my_send_quota'),
            ('/api/settings/billing', 'GET', 'get_billing_settings'),
            ('/api/settings/billing', 'PUT', 'update_billing_settings'),
            ('/home', 'GET', 'public_landing'),
            ('/empleado', 'GET', 'panel'),
            ('/login', 'GET', 'panel'),
            ('/panel', 'GET', 'panel'),
        ]
        self.assertCountEqual([(r.rule, ','.join(sorted(r.methods - {'OPTIONS', 'HEAD'})), r.endpoint)
                               for r in server.url_map.iter_rules()], expected)
        deps.get_db.assert_not_called()

    def test_capture_routes(self):
        from flask import Flask
        from staff import capture
        server=Flask(__name__,static_folder=None)
        capture.install(server,None,lambda f:f,None,None,None)
        capture.install_apply(server,None,None)
        self.assertEqual({r.rule for r in server.url_map.iter_rules()}, {
            '/api/staff/apply/<token>/capture-token','/api/staff/apply/<token>/capture/<cid>',
            '/api/staff/apply/<token>/capture/<cid>/photo','/capture/apply/<token>',
            '/api/staff/capture/apply/<token>',
            '/capture/<token>','/api/staff/capture/<token>','/api/staff/change-requests/<rid>/photo',
            '/api/staff-portal/payout-capture/token','/api/staff-portal/payout-capture/<cid>',
            '/api/staff-portal/payout-capture/<cid>/photo'})

    def test_staff_table_ownership(self):
        for source in ROOT.rglob('*.py'):
            relative = source.relative_to(ROOT)
            if relative.parts[0] in ('staff','tests','instance','node_modules') or any(
                    not part.isidentifier() for part in relative.parts[:-1]):
                continue
            text = source.read_text()
            # The reviewed migration verifies zero captured photos. Allow only
            # those two read-only counts in the exact published artifact.
            if (relative.as_posix() == 'deploy/release-21837f9.py' and
                    sha256(source.read_bytes()).hexdigest() ==
                    '74904e74e330bd2fc64dcc146cc12b01515b065b6feed08486df7aeb3a2b7494'):
                for table in ('staff_capture_tokens', 'staff_profile_change_requests'):
                    text = text.replace('SELECT count(*) FROM ' + table, '', 1)
            self.assertNotRegex(text,
                r'(?i)\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+staff_(?:bindings|profiles|requests|bind_requests|documents|document_log|review_log|invite_links|lead_codes|sequences|blacklist|attachments|apply_rate|capture_tokens|apply_capture_tokens|profile_change_requests|profile_corrections|change_attachments|duty_schedules|duty_change_requests)\b',
                f'{source.name} must use staff interfaces')


if __name__ == '__main__':
    unittest.main()
