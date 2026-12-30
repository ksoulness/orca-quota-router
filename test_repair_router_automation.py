import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import repair_router_automation as repair


class RepairAutomationTests(unittest.TestCase):
    def test_create_missing_fixed_chats_and_render_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'with spaces'
            (root / 'templates').mkdir(parents=True)
            for kind, (title, cron, name, script) in repair.JOBS.items():
                (root / 'templates' / name).write_text(
                    'root={{QUOTA_ROUTER_DIR}}\n`node "{{SIDECAR_CLI_PATH}}" chat stop --session <session_id> --json`',
                    encoding='utf-8')
                calls = []
                def fake(*args):
                    calls.append(args)
                    if args[:2] == ('automations', 'list'):
                        return {'automations': []}
                    if args[:2] == ('bot', 'chats'):
                        if any(c[:2] == ('orchestration', 'send') for c in calls):
                            return {'chats': [{'title': title, 'id': 'fixed-id'}]}
                        return {'chats': []}
                    return {}
                with patch.object(repair, '_orca', side_effect=fake):
                    self.assertEqual(repair.create(kind, root), 'Created')
                handoff = next(c for c in calls if c[:2] == ('orchestration', 'send'))
                self.assertEqual(handoff[handoff.index('--subject') + 1], title)
                create = next(c for c in calls if c[:2] == ('automations', 'create'))
                self.assertEqual(create[create.index('--trigger') + 1], cron)
                self.assertEqual(create[create.index('--runs-in') + 1], 'chat:fixed-id')
                prompt = create[create.index('--prompt') + 1]
                self.assertIn(str(root), prompt)
                self.assertNotIn('{{QUOTA_ROUTER_DIR}}', prompt)
                self.assertNotIn('{{SIDECAR_CLI_PATH}}', prompt)
                self.assertIn(script, create[create.index('--precheck') + 1])
                self.assertIn('--enabled', create)

    def test_existing_enabled_or_disabled_job_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'templates').mkdir()
            title, cron, name, _ = repair.JOBS['memory']
            (root / 'templates' / name).write_text('root={{QUOTA_ROUTER_DIR}}', encoding='utf-8')
            for enabled in (True, False):
                calls = []
                def fake(*args):
                    calls.append(args)
                    if args[:2] == ('automations', 'list'):
                        return {'automations': [{'id': 'job-id', 'enabled': enabled, 'rrule': cron,
                                                 'bot': {'chat': {'sessionId': 'fixed-id'}}}]}
                    if args[:2] == ('bot', 'chats'):
                        return {'chats': [{'title': title, 'id': 'fixed-id'}]}
                    return {}
                with patch.object(repair, '_orca', side_effect=fake):
                    repair.create('memory', root)
                self.assertFalse(any(c[:2] in (('orchestration', 'send'), ('automations', 'create')) for c in calls))
                self.assertEqual(any(c[:3] == ('automations', 'edit', 'job-id') for c in calls), not enabled)

    def test_missing_automation_list_fails_before_creating_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'templates').mkdir()
            (root / 'templates' / repair.JOBS['memory'][2]).write_text('text', encoding='utf-8')
            with patch.object(repair, '_orca', return_value={}) as call:
                with self.assertRaisesRegex(RuntimeError, 'Cannot read automations'):
                    repair.create('memory', root)
                self.assertEqual(call.call_count, 1)


if __name__ == '__main__':
    unittest.main()
