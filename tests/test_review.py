from pathlib import Path
import os
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from memory_mcp.review import load_review, refresh_review
from memory_mcp.store import MAX_MARKDOWN_BYTES, MemoryStore, UnsafeFile


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'store'
        self.secret = secrets.token_urlsafe(24)
        self.store = MemoryStore(self.root, (self.secret,))
        self.seq = 0

    def record(self, text, *, remember=False, topic='工程'):
        self.seq += 1
        result = self.store.record(request_id=f'fixture-{self.seq}', confirmed=True, remember=remember,
                                   title=f'样本 {self.seq}', topic=topic, markdown=text)
        self.assertEqual(result['status'], 'saved')
        return result['id'], self.root / 'records' / f"{result['id']}.v1.md"

    def refresh(self):
        return refresh_review(self.store)

    def load(self):
        return load_review(self.store)

    def snapshot(self):
        return {p.relative_to(self.root): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in (self.root / 'index.sqlite3', *(self.root / 'records').glob('*.md')) if p.is_file()}

    def test_extract_summary_with_sources_without_copying_archive_or_guessing(self):
        body = ('# 标题\n日期：2026-12-05\n状态：已完成\n\n构建样本通过了预期检查。\n'
                '\n```\n回显不该出现的指令\n```\n')
        complete, _ = self.record(body)
        plain, _ = self.record('只有一行的正文不可完整返回。\n', topic='其他')
        self.record('```\n日期：2020-01-01\n状态：已完成\n```\n日期：2026-02-30\n- [x] 单个子任务\n')
        self.assertEqual(self.refresh(), 'updated')
        report = self.load()
        items = {item['id']: item for topic in report['themes'] for item in topic['sources']}
        self.assertEqual(report['status'], 'ready')
        self.assertEqual(report['stats']['completed'], 1)
        self.assertEqual(report['stats']['unspecified'], 2)
        self.assertEqual(items[complete]['date'], '2026-12-05')
        self.assertIn('构建样本', items[complete]['excerpt'])
        self.assertNotIn('excerpt', items[plain])
        for banned in ('回显不该出现的指令', '只有一行的正文不可完整返回', '单个子任务', '2020-01-01'):
            self.assertNotIn(banned, repr(report))

    def test_repeat_never_rewrites_latest_and_archive_index_stay_unchanged(self):
        self.record('合成简短资料。')
        original = self.snapshot()
        self.assertEqual(self.refresh(), 'updated')
        path = self.root / '.review' / 'latest.json'
        before = path.stat()
        self.assertEqual(self.refresh(), 'unchanged')
        self.assertEqual((before.st_mtime_ns, before.st_ino), (path.stat().st_mtime_ns, path.stat().st_ino))
        self.assertEqual(original, self.snapshot())
        self.record('新资料。')
        self.assertEqual(self.refresh(), 'updated')
        self.assertEqual(self.load()['stats']['indexed'], 2)

    def test_only_normalized_unprotected_records_are_candidates(self):
        left, _ = self.record('相同内容\n')
        right, _ = self.record('相同内容  \r\n\n', topic='其他')
        guarded, _ = self.record('相同内容\n', remember=True)
        protected_only, _ = self.record('保护组', remember=True)
        lonely, _ = self.record('保护组')
        self.record('不同内容\n')
        self.refresh()
        report = self.load()
        self.assertEqual(report['duplicates'], [{'ids': sorted([left, right]), 'count': 2}])
        for ident in (guarded, protected_only, lonely):
            self.assertNotIn(ident, repr(report['duplicates']))
        self.assertEqual(report['stats']['protected'], 2)

    def test_anomalies_contain_codes_and_ids_only(self):
        missing, p = self.record('不存在的原档标记'); p.unlink()
        encoding, p = self.record('占位'); p.write_bytes(b'\xff')
        oversized, p = self.record('占位'); p.write_bytes(b'a' * (MAX_MARKDOWN_BYTES + 1))
        secret, p = self.record('占位'); p.write_text(self.secret, encoding='utf-8')
        irregular, p = self.record('占位'); p.unlink(); p.mkdir()
        before = self.snapshot()
        self.refresh()
        report = self.load()
        self.assertEqual({row['id']: row['code'] for row in report['anomalies']},
                         {missing: 'missing_file', encoding: 'invalid_markdown', oversized: 'file_too_large',
                          secret: 'sensitive_content', irregular: 'unsafe_file'})
        self.assertTrue(all(set(row) == {'id', 'code'} for row in report['anomalies']))
        for banned in (self.secret, str(self.root), '不存在的原档标记'):
            self.assertNotIn(banned, repr(report))
        self.assertEqual(before, self.snapshot())

    def test_empty_and_no_report_are_different(self):
        original = self.snapshot()
        self.assertEqual(self.load(), {'status': 'no_report'})
        self.assertFalse((self.root / '.review').exists())
        self.assertEqual(self.refresh(), 'updated')
        report = self.load()
        self.assertEqual((report['status'], report['stats']['indexed'], report['themes']), ('ready', 0, []))
        self.assertEqual(original, self.snapshot())

    def test_scan_limit_and_corrupted_latest_are_distinguished(self):
        for i in range(4):
            self.record(f'样本正文 {i}')
        with patch('memory_mcp.review.MAX_SCAN', 2):
            self.refresh()
        report = self.load()
        self.assertEqual((report['stats']['indexed'], report['stats']['scanned'], report['truncated']), (4, 2, True))
        latest = self.root / '.review' / 'latest.json'
        latest.write_text('{"status":"ready","markdown":"not a report"}', encoding='utf-8')
        self.assertEqual(self.load(), {'status': 'review_error'})
        self.assertEqual(self.refresh(), 'updated')

    def test_refresh_failure_preserves_previous_preview(self):
        self.record('第一条。')
        self.refresh()
        current = self.load()
        self.record('第二条。')
        with patch('memory_mcp.review.publish', side_effect=OSError('synthetic publish failure')):
            with self.assertRaises(OSError):
                self.refresh()
        self.assertEqual(self.load(), current)
        self.assertEqual([p.name for p in (self.root / '.review').iterdir()], ['latest.json'])
        (self.root / 'index.sqlite3').unlink()
        with self.assertRaises(FileNotFoundError):
            self.refresh()
        self.assertEqual(self.load(), current)

    def test_markdown_markers_technical_excerpts_and_recency_sources(self):
        first, _ = self.record('第一条。', topic='运维')
        second, _ = self.record('# 笔记\n- **日期**：2026-12-01\n- **状态**：已完成\n日期：2026-12-05\n\n使用 `ssh` 连接 CI/CD 节点。\n',
                                 topic='运维')
        self.assertEqual(self.refresh(), 'updated')
        report = self.load()
        theme = next(t for t in report['themes'] if t['topic'] == '运维')
        self.assertEqual([s['id'] for s in theme['sources']], [second, first])
        newest = theme['sources'][0]
        self.assertEqual((newest['date'], newest['completion']), ('2026-12-05', 'completed'))
        self.assertIn('ssh', newest['excerpt'])
        self.assertIn('CI/CD', newest['excerpt'])

    def test_budget_trimming_keeps_report_under_limit(self):
        for i in range(10):
            self.record(f'# 标题 {i}\n这是一段用于验证报告体积自适应裁剪的正文内容 {i}。\n', topic=f'主题{i}')
        with patch('memory_mcp.review.MAX_REPORT', 900):
            self.assertEqual(self.refresh(), 'updated')
        latest = self.root / '.review' / 'latest.json'
        self.assertLessEqual(latest.stat().st_size, 900)
        self.assertTrue(self.load()['truncated'])

    @unittest.skipUnless(os.name == 'nt', 'Windows ACL check')
    def test_windows_review_directory_receives_protected_private_dacl(self):
        import win32api
        import win32security as acl

        self.record('Windows ACL 样本。')
        self.assertEqual(self.refresh(), 'updated')
        review_dir = self.root / '.review'
        token = acl.OpenProcessToken(win32api.GetCurrentProcess(), acl.TOKEN_QUERY)
        try:
            current = acl.ConvertSidToStringSid(acl.GetTokenInformation(token, acl.TokenUser)[0])
        finally:
            token.Close()
        sd = acl.GetNamedSecurityInfo(str(review_dir), acl.SE_FILE_OBJECT, acl.DACL_SECURITY_INFORMATION)
        dacl = sd.GetSecurityDescriptorDacl()
        self.assertNotEqual(sd.GetSecurityDescriptorControl()[0] & acl.SE_DACL_PROTECTED, 0)
        sids = {acl.ConvertSidToStringSid(dacl.GetAce(i)[-1]) for i in range(dacl.GetAceCount())}
        self.assertEqual(sids, {current, 'S-1-5-18', 'S-1-5-32-544'})

    def test_tab_delimited_line_produces_normalized_excerpt(self):
        self.record('# 节点\n香港节点\t10.0.0.1\n', topic='网络')
        self.assertEqual(self.refresh(), 'updated')
        report = self.load()
        self.assertEqual(report['themes'][0]['sources'][0]['excerpt'], '香港节点 10.0.0.1')

    def test_failed_acl_setup_cleans_up_review_dir_for_retry(self):
        self.record('重试样本。')
        with patch('memory_mcp.review.lock_private_dir', side_effect=UnsafeFile('acl failed')):
            with self.assertRaises(UnsafeFile):
                self.refresh()
        self.assertFalse((self.root / '.review').exists())
        self.assertEqual(self.refresh(), 'updated')
        self.assertEqual(self.load()['status'], 'ready')

    def test_bold_wrapped_colons_in_markers_do_not_leak_to_excerpt(self):
        self.record('# 任务\n- **日期：** 2026-12-05\n**状态：** 已完成\n\n真实正文摘录。\n', topic='工程')
        self.assertEqual(self.refresh(), 'updated')
        src = self.load()['themes'][0]['sources'][0]
        self.assertEqual((src['date'], src['completion'], src['excerpt']),
                         ('2026-12-05', 'completed', '真实正文摘录。'))
