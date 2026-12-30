import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import configure_router
import install_orca_integration as installer
import router_doctor as doctor


class DoctorTests(unittest.TestCase):
    def test_six_categories_and_missing_sources(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(doctor, "_query", return_value=None):
            p = Path(tmp) / "config.json"
            p.write_text('{}', encoding='utf-8')
            result = doctor.run_doctor(p, bot_root=Path(tmp) / 'missing')
        self.assertEqual(set(result['checks']), set(doctor.NAMES))
        self.assertTrue(all(c['status'] == 'NEEDS_ACTION' for c in result['checks'].values()))
        self.assertTrue(all(i['action'] for c in result['checks'].values() for i in c['issues']))

    def test_live_shapes_detect_missing_chats_automations_memory_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'config.json'
            config.write_text(json.dumps({'three_layer_exempt_bots': ['Router'], 'chat_switch': {'exempt_bots': []},
                                          'neon': {'roles': {'main': {'tier': 'standard'}}}}), encoding='utf-8')
            bot = root / 'bots' / 'biz'
            bot.mkdir(parents=True)
            (bot / 'bot.json').write_text('{"name":"Biz"}', encoding='utf-8')
            (bot / 'MEMORY.md').write_text('SKILL.md\n' * 41, encoding='utf-8')
            def query(*args):
                if args == ('agent', 'installed'): return {'agents': [{'id': 'codex'}, {'id': 'antigravity'}]}
                if args == ('agent', 'models'): return {'models': []}
                if args == ('bot', 'list'): return {'bots': [{'id': 'r', 'name': 'Router'}, {'id': 'b', 'name': 'Biz'}]}
                if args[:2] == ('bot', 'chats'): return {'chats': [{'title': '0.🧭主控', 'id': 'old'}]}
                if args == ('automations', 'list'): return {'automations': []}
                if args == ('plugin', 'list'): return {'plugins': []}
            with patch.object(doctor, '_query', side_effect=query):
                result = doctor.run_doctor(config, bot_root=root / 'bots')
            for name in doctor.NAMES[1:]:
                self.assertEqual(result['checks'][name]['status'], 'NEEDS_ACTION', name)
            self.assertIn('Biz', str(result['checks']['dual_base_analysis_chats']['issues']))
            actions = [i['action'] for i in result['checks']['router_automations']['issues']]
            self.assertTrue(any(str(doctor.ROOT / 'templates' / 'patrol-automation-prompt.md') in a for a in actions))
            self.assertTrue(any(str(doctor.ROOT / 'templates' / 'memory-hygiene-automation-prompt.md') in a for a in actions))
            for action in actions:
                self.assertIn(str(doctor.ROOT / 'repair_router_automation.py'), action)
                self.assertIn('orca orchestration send', action)
                self.assertIn('orca automations create', action)
                self.assertIn('--runs-in', action)
            self.assertTrue(any('*/15 * * * *' in action for action in actions))
            self.assertTrue(any('0 20 * * 0' in action for action in actions))
            memory_action = result['checks']['memory_hygiene']['issues'][0]['action']
            self.assertIn('SHA256', memory_action)
            self.assertIn('memory forget', memory_action)
            self.assertIn('precheck', memory_action)

    def test_remote_magpie_and_old_tier_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'config.json'
            cfg = {'neon': {'roles': {'main': {'tier': '5x', 'confirmed_tier': '5x'}}},
                   'sol': {'quota_source': 'magpie', 'ssh_host': 'gateway', 'quota_command': 'quota'}}
            p.write_text(json.dumps(cfg), encoding='utf-8')
            with patch.object(doctor, '_query', return_value=None), patch.object(doctor.shutil, 'which', return_value=None):
                report = doctor.run_doctor(p, bot_root=Path(tmp) / 'bots', skip_memory_audit=True)
            env = report['checks']['environment_and_quota']
            self.assertTrue(env['details']['remote_magpie_configured'])
            self.assertFalse(env['details']['local_magpie'])
            self.assertFalse(env['details']['tier_confirmed_by_owner'])
            self.assertFalse(any('采集入口' in i['message'] for i in env['issues']))
            cfg['sol'] = {'quota_source': 'magpie', 'remote_url': 'https://gateway.invalid', 'local_command': ['fetch-quota']}
            p.write_text(json.dumps(cfg), encoding='utf-8')
            with patch.object(doctor, '_query', return_value=None), patch.object(doctor.shutil, 'which', return_value=None):
                report = doctor.run_doctor(p, bot_root=Path(tmp) / 'bots', skip_memory_audit=True)
            self.assertTrue(report['checks']['environment_and_quota']['details']['remote_magpie_configured'])

    def test_strict_exit_and_skip_memory(self):
        report = {'checks': {}, 'needs_action_count': 1}
        with patch('router_doctor.run_doctor', return_value=report) as run, patch('sys.argv', ['configure_router.py', 'doctor', '--json', '--strict', '--skip-memory-audit', '--config', 'sample.json']), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(configure_router.main(), 1)
            self.assertTrue(run.call_args.kwargs['skip_memory_audit'])
        with patch('router_doctor.run_doctor', return_value=report), patch('sys.argv', ['configure_router.py', 'doctor', '--json']), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(configure_router.main(), 0)

    def test_explicit_tier_records_confirmation(self):
        config, _ = configure_router.apply_onboarding_config({}, neon_tier='5x')
        self.assertEqual(config['neon']['roles']['main']['tier'], '5x')
        self.assertEqual(config['onboarding_meta']['confirmed_tier'], '5x')
        self.assertTrue(config['onboarding_meta']['tier_confirmed_by_owner'])
        self.assertTrue(config['onboarding_meta']['confirmed_at'])

    def test_fix_safe_aligns_lists_and_rechecks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'three_layer_exempt_bots': ['A'], 'chat_switch': {'exempt_bots': ['B']}, 'other': 42}), encoding='utf-8')
            with patch('router_doctor.run_doctor', return_value={'checks': {}, 'needs_action_count': 0}) as run, patch('sys.argv', ['configure_router.py', 'doctor', '--fix-safe', '--json', '--config', str(path)]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(configure_router.main(), 0)
                self.assertEqual(run.call_count, 1)
            cfg = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(cfg['three_layer_exempt_bots'], ['A', 'B'])
            self.assertEqual(cfg['chat_switch']['exempt_bots'], ['A', 'B'])
            self.assertEqual(cfg['other'], 42)
            first = path.read_bytes()
            with patch('router_doctor.run_doctor', return_value={'checks': {}, 'needs_action_count': 0}), patch('sys.argv', ['configure_router.py', 'doctor', '--fix-safe', '--json', '--config', str(path)]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(configure_router.main(), 0)
            self.assertEqual(path.read_bytes(), first)

    def test_healthy_checks_and_disabled_automation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'config.json'
            config.write_text(json.dumps({'three_layer_exempt_bots': ['Router'],
                'chat_switch': {'exempt_bots': ['router']},
                'neon': {'roles': {'main': {'tier': 'standard', 'confirmed_tier': 'standard'}}}, 'onboarding_meta': {'tier_confirmed_by_owner': True, 'confirmed_at': '2026-01-01', 'confirmed_tier': 'standard'}, 'sol': {'quota_source': 'orca'}}), encoding='utf-8')
            chats = [{'id': 'one', 'title': '1.🛡️ 全服额度与模型自动巡查救援'},
                     {'id': 'two', 'title': '2.🧹 全服记忆洁净与无损瘦身巡检'}]
            jobs = [{'enabled': True, 'rrule': cron, 'bot': {'botId': 'r', 'chat': {'sessionId': sid}}}
                    for cron, sid in [('*/15 * * * *', 'one'), ('0 20 * * 0', 'two')]]
            def query(*args):
                return {('agent', 'installed'): {'agents': []}, ('agent', 'models'): {'models': []},
                        ('account', 'list'): {'rateLimits': {'codex': {'planType': 'plus'}}},
                        ('bot', 'list'): {'bots': [{'id': 'r', 'name': 'Router'}]},
                        ('bot', 'chats', '--bot', 'Router'): {'chats': chats},
                        ('automations', 'list'): {'automations': jobs},
                        ('plugin', 'list'): {'plugins': [{'pluginKey': 'local.quota-router', 'status': 'running'}]}}.get(args)
            def dry_install(_, **kwargs):
                print(json.dumps({'changed_files': []}))
                return 0
            with patch.object(doctor, '_query', side_effect=query), patch.object(installer, 'main', side_effect=dry_install):
                healthy = doctor.run_doctor(config, bot_root=root, skip_memory_audit=True)
                self.assertEqual(healthy['needs_action_count'], 0)
                self.assertEqual(healthy['checks']['memory_hygiene']['status'], 'SKIPPED')
                jobs[1]['enabled'] = False
                unhealthy = doctor.run_doctor(config, bot_root=root, skip_memory_audit=True)
                self.assertEqual(unhealthy['checks']['router_automations']['status'], 'NEEDS_ACTION')

    def test_installer_summary_and_unavailable_are_nonfatal(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(installer, 'CONFIG_PATH', Path(tmp) / 'no-config'):
            for outcome in ({'checks': {}, 'needs_action_count': 0}, RuntimeError('offline')):
                out, err = io.StringIO(), io.StringIO()
                with patch('router_doctor.run_doctor', side_effect=outcome if isinstance(outcome, Exception) else None, return_value=outcome), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(installer.main(['--bot-root', tmp, '--render-root', tmp]), 0)
                self.assertIn('Post-Install Doctor Summary', err.getvalue())
                if isinstance(outcome, Exception): self.assertIn('NEEDS_ACTION', err.getvalue())
                self.assertIn('changed_count', json.loads(out.getvalue()))


if __name__ == '__main__':
    unittest.main()
