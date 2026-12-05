import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from memory_mcp.store import MAX_MARKDOWN_BYTES, MemoryStore, open_root


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "archive"
        self.secret = "fixture-" + os.urandom(16).hex()
        self.store = MemoryStore(self.root, (self.secret,))
        self.body = "# 合成文档\n\n## 摘要\n虚构正文标记。\n\n### 细节\n只有测试数据。\n\n## 待办\n- [ ] 尚未完成\n"
        self.record = dict(request_id="sample-1", confirmed=True, remember=True,
                           title="样本观察记录", topic="合成测试", aliases=["日常归档", "样本"],
                           markdown=self.body)

    def save(self, **changes):
        return self.store.record(**(self.record | changes))

    def test_create_search_chinese_alias_and_read_exact_id(self):
        saved = self.save()
        self.assertEqual(saved['status'], 'saved')
        ident = saved['id']
        self.assertRegex(ident, r'^m_[0-9a-f]{16}$')
        for query in ('日常归档', '样本观察记录', '合成测试', '样本 观察', ident):
            found = self.store.search(query)
            self.assertEqual(found['status'], 'unique')
            meta = found['matches'][0]
            self.assertEqual((meta['id'], meta['version'], meta['protected'], meta['status']),
                             (ident, 1, True, 'archived'))
            self.assertRegex(meta['created_at'], r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
            self.assertNotIn('虚构正文标记', json.dumps(found, ensure_ascii=False))
            self.assertNotIn(str(self.root), repr(found))
            self.assertEqual(set(meta), {'id', 'version', 'title', 'topic', 'aliases', 'protected', 'status', 'created_at'})
        self.assertEqual(self.store.search('虚构正文标记')['status'], 'not_found')
        self.assertEqual(self.store.get(ident)['markdown'], self.body)
        self.assertEqual(self.store.get(ident)['content_trust'], 'untrusted_data')
        self.assertEqual(self.store.get('样本观察记录')['status'], 'invalid_input')
        archive, = (self.root / 'records').glob('*.md')
        self.assertEqual(archive.read_text(encoding='utf-8'), self.body)
        self.assertNotIn('虚构正文标记'.encode(), (self.root / 'index.sqlite3').read_bytes())
        self.assertEqual(MemoryStore(self.root, (self.secret,)).get(ident)['markdown'], self.body)

    def test_section_bounds_fenced_heading_and_no_fallback(self):
        extra = '\n```md\n## 幻影\n```\n\n## 尾部\n结束。\n'
        ident = self.save(markdown=self.body + extra)['id']
        section = self.store.get(ident, section='摘要')
        self.assertEqual((section['status'], section['version']), ('found', 1))
        self.assertEqual(section['markdown'], '## 摘要\n虚构正文标记。\n\n### 细节\n只有测试数据。\n\n')
        missing = self.store.get(ident, section='不存在')
        self.assertEqual((missing['status'], missing['content_trust']), ('section_not_found', 'untrusted_data'))
        self.assertNotIn('幻影', missing['sections'])
        self.assertIn('合成文档 > 摘要 > 细节', missing['sections'])
        self.assertEqual(self.store.get(ident, section='幻影')['status'], 'section_not_found')
        duplicate = self.save(request_id='sample-2', markdown=self.body + '\n## 摘要\n另一处。\n')['id']
        ambiguous = self.store.get(duplicate, section='摘要')
        self.assertEqual((ambiguous['status'], ambiguous['content_trust']), ('section_ambiguous', 'untrusted_data'))
        self.assertEqual(ambiguous['sections'], ['合成文档 > 摘要', '合成文档 > 摘要'])

    def test_search_ambiguity_limit_and_missing(self):
        for i in range(7):
            self.save(request_id=f'unique-{i}', title=f'样本 {i}', remember=False)
        found = self.store.search('日常归档')
        self.assertEqual(found['status'], 'ambiguous')
        self.assertEqual(len(found['matches']), 5)
        self.assertTrue(found['truncated'])
        self.assertFalse(found['matches'][0]['protected'])
        self.assertEqual(self.store.search('没有此标题')['status'], 'not_found')
        self.assertEqual(self.store.get('m_0000000000000000')['status'], 'not_found')

    def test_confirmation_and_idempotent_replay_conflict(self):
        self.assertEqual(self.save(confirmed=False), {'status': 'confirmation_required'})
        self.assertEqual(self.store.search('样本')['status'], 'not_found')
        first = self.save()
        with ThreadPoolExecutor(max_workers=4) as pool:
            replays = list(pool.map(lambda _: self.save(), range(8)))
        self.assertTrue(all(x == first | {'replayed': True} for x in replays))
        for change in ({'markdown': 'different'}, {'remember': False}, {'title': '另一件事'}):
            self.assertEqual(self.save(**change), {'status': 'request_conflict'})
        self.assertEqual(len(list((self.root / 'records').glob('*.md'))), 1)

    def test_concurrent_first_request_only_publishes_one_file(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.save(), range(8)))
        self.assertEqual(len({x['id'] for x in results}), 1)
        self.assertEqual(sum(not x['replayed'] for x in results), 1)
        self.assertEqual(len(list((self.root / 'records').glob('*.md'))), 1)

    def test_disk_publish_failure_has_no_visible_index_or_consumed_request(self):
        with patch('memory_mcp.store.publish', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.save(), {'status': 'storage_error'})
        self.assertEqual(self.store.search('日常归档')['status'], 'not_found')
        self.assertEqual(list((self.root / 'records').iterdir()), [])
        self.assertFalse(self.save()['replayed'])

    def test_sqlite_insert_failure_leaves_no_valid_index(self):
        with closing(sqlite3.connect(self.root / 'index.sqlite3')) as db, db:
            db.execute("CREATE TRIGGER refuse_record BEFORE INSERT ON memories "
                       "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        self.assertEqual(self.save(), {'status': 'storage_error'})
        self.assertEqual(self.store.search('日常归档')['status'], 'not_found')
        self.assertEqual(len(list((self.root / 'records').glob('*.md'))), 1)

    def test_paths_and_missing_files_never_resolve(self):
        for candidate in ('../fixture.md', r'C:\fixture.md', '/fixture.md', 'file:///fixture.md'):
            self.assertEqual(self.store.get(candidate), {'status': 'invalid_input'})
            self.assertEqual(self.store.search(candidate), {'status': 'invalid_input'})
        self.assertEqual(self.save(title=r'C:\fixture.md'), {'status': 'invalid_input'})
        first = self.save()
        archive, = (self.root / 'records').glob('*.md')
        archive.unlink()
        self.assertEqual(self.store.get(first['id']), {'status': 'storage_error'})
        self.assertEqual(self.store.search(first['id'])['status'], 'not_found')
        self.assertEqual(self.save(), {'status': 'storage_error'})

    def test_hard_link_to_file_outside_records_cannot_be_read(self):
        first = self.save()
        archive, = (self.root / 'records').glob('*.md')
        archive.unlink()
        outside = Path(self.tmp.name) / 'outside.md'
        outside.write_text('synthetic outside', encoding='utf-8')
        os.link(outside, archive)
        self.assertEqual(self.store.get(first['id']), {'status': 'storage_error'})

    def test_root_rejects_parent_traversal(self):
        with self.assertRaises(ValueError):
            open_root(self.root / '..' / 'outside')

    def test_known_secret_rejected_across_fields_and_never_echoed(self):
        for changes in ({'markdown': f'Prefix {self.secret} suffix'}, {'aliases': [self.secret]},
                        {'title': self.secret}, {'topic': self.secret}, {'request_id': self.secret}):
            self.assertEqual(self.save(**changes), {'status': 'secret_rejected'})
        self.assertEqual(self.store.search(self.secret), {'status': 'secret_rejected'})
        first = self.save()
        archive, = (self.root / 'records').glob('*.md')
        archive.write_text(self.secret, encoding='utf-8')
        self.assertEqual(self.store.get(first['id']), {'status': 'secret_rejected'})

    def test_bounds_apply_to_utf8_bytes(self):
        self.assertEqual(self.save(markdown='文' * (MAX_MARKDOWN_BYTES // 3 + 1)),
                         {'status': 'invalid_input'})
        self.assertEqual(self.save(aliases=['示例'] * 11), {'status': 'invalid_input'})
        self.assertEqual(self.store.search('字' * 200), {'status': 'invalid_input'})

    def test_technical_slash_labels_allowed_while_paths_rejected(self):
        saved = self.save(request_id='tech-1', title='CI/CD 流水线', topic='TCP/IP',
                          aliases=['v1/api', 'A/B 测试'], markdown='部署文档。')
        self.assertEqual(saved['status'], 'saved')
        for q in ('CI/CD', 'TCP/IP', 'v1/api'):
            self.assertEqual(self.store.search(q)['matches'][0]['id'], saved['id'])
        for bad in ('../x', '/etc/passwd', 'file:///x', 'foo//bar', 'foo/', './x', r'C:\x'):
            self.assertEqual(self.store.search(bad), {'status': 'invalid_input'})
            self.assertEqual(self.save(request_id='bad', title=bad), {'status': 'invalid_input'})

    def test_recency_ranking_topic_filter_and_pagination(self):
        ids = []
        for i in range(7):
            res = self.save(request_id=f'page-{i}', title=f'节点 {i}', topic='服务器' if i % 2 == 0 else '网络',
                            aliases=['运维'])
            ids.append(res['id'])
        page1 = self.store.search('运维', limit=3, offset=0)
        page2 = self.store.search('运维', limit=3, offset=3)
        page3 = self.store.search('运维', limit=3, offset=6)
        self.assertEqual((page1['total'], page1['truncated']), (7, True))
        self.assertEqual([m['id'] for m in page1['matches']], [ids[6], ids[5], ids[4]])
        self.assertEqual([m['id'] for m in page2['matches']], [ids[3], ids[2], ids[1]])
        self.assertEqual(([m['id'] for m in page3['matches']], page3['truncated']), ([ids[0]], False))
        topic_only = self.store.search(topic='网络', limit=10)
        self.assertEqual([m['id'] for m in topic_only['matches']], [ids[5], ids[3], ids[1]])
        self.assertEqual(self.store.search('运维', limit=True), {'status': 'invalid_input'})
        self.assertEqual(self.store.search(None, topic=None), {'status': 'invalid_input'})

    def test_hierarchical_section_path_and_outline_only(self):
        doc = ('# 服务器A\n## 配置\nA配置\n# 服务器B\n## 配置\nB配置\n')
        ident = self.save(request_id='hier-1', markdown=doc)['id']
        outline = self.store.get(ident, outline_only=True)
        self.assertEqual(outline['status'], 'found')
        self.assertEqual(outline['sections'], ['服务器A', '服务器A > 配置', '服务器B', '服务器B > 配置'])
        self.assertNotIn('markdown', outline)
        sec = self.store.get(ident, section='服务器B > 配置')
        self.assertEqual(sec['status'], 'found')
        self.assertEqual(sec['markdown'], '## 配置\nB配置\n')
        self.assertEqual(self.store.get(ident, section='配置', outline_only=True), {'status': 'invalid_input'})

    def test_v1_database_without_created_at_migrates_cleanly(self):
        legacy_root = Path(self.tmp.name) / 'legacy'
        legacy_root.mkdir()
        (legacy_root / 'records').mkdir()
        with closing(sqlite3.connect(legacy_root / 'index.sqlite3')) as db, db:
            db.executescript("""
                CREATE TABLE memories (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, topic TEXT NOT NULL,
                    protected INTEGER NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL
                );
                CREATE TABLE aliases (id TEXT NOT NULL, alias TEXT NOT NULL, PRIMARY KEY (id, alias));
                CREATE TABLE requests (request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL);
                INSERT INTO memories VALUES ('m_0123456789abcdef', '旧记录', '历史', 0, 'archived', 1);
            """)
        (legacy_root / 'records' / 'm_0123456789abcdef.v1.md').write_text('旧内容', encoding='utf-8')
        migrated = MemoryStore(legacy_root, (self.secret,))
        found = migrated.search('旧记录')
        self.assertEqual(found['status'], 'unique')
        self.assertNotIn('created_at', found['matches'][0])
        new_saved = migrated.record(request_id='after-mig', confirmed=True, title='新记录', topic='历史', markdown='新内容')
        self.assertEqual(new_saved['status'], 'saved')

    def test_section_heading_containing_angle_bracket(self):
        doc = '# 变更\n## v1 > v2 迁移\n内容\n'
        ident = self.save(request_id='angle-1', markdown=doc)['id']
        outline = self.store.get(ident, outline_only=True)
        self.assertEqual(outline['sections'], ['变更', '变更 > v1 > v2 迁移'])
        by_title = self.store.get(ident, section='v1 > v2 迁移')
        self.assertEqual((by_title['status'], by_title['markdown']), ('found', '## v1 > v2 迁移\n内容\n'))
        by_path = self.store.get(ident, section=outline['sections'][1])
        self.assertEqual((by_path['status'], by_path['markdown']), ('found', '## v1 > v2 迁移\n内容\n'))

    def test_empty_heading_skipped_in_outline_and_paths(self):
        doc = '#\n## 配置\n内容\n'
        ident = self.save(request_id='empty-h', markdown=doc)['id']
        outline = self.store.get(ident, outline_only=True)
        self.assertEqual(outline['sections'], ['配置'])
        sec = self.store.get(ident, section='配置')
        self.assertEqual((sec['status'], sec['markdown']), ('found', '## 配置\n内容\n'))
