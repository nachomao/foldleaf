import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


ACCEPT = {'Accept': 'application/json, text/event-stream'}
INIT = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-11-25', 'capabilities': {},
                   'clientInfo': {'name': 'local-fixture', 'version': '1'}}}


class LoopbackAcceptance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 1.0

    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name) / 'memory'
        cls.token = secrets.token_urlsafe(32)
        cls.denied = secrets.token_urlsafe(24)
        cls.schedule_token = secrets.token_urlsafe(32)
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        cls.url = f'http://127.0.0.1:{port}/mcp'
        env = os.environ | {'MEMORY_ROOT': str(cls.root), 'MEMORY_PORT': str(port),
                            'MEMORY_AUTH_TOKEN': cls.token,
                            'MEMORY_SCHEDULE_ADMIN_TOKEN': cls.schedule_token,
                            'MEMORY_SCHEDULE_TIMEZONE': 'Asia/Shanghai',
                            'MEMORY_SCHEDULE_WINDOW': '02:00-05:00',
                            'MEMORY_DENIED_SECRETS': json.dumps([cls.denied])}
        cls.process = subprocess.Popen([sys.executable, '-B', '-m', 'memory_mcp'], env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        cls.addClassCleanup(cls.stop_server)
        with httpx.Client(trust_env=False, timeout=1) as client:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and cls.process.poll() is None:
                try:
                    if client.post(cls.url, headers=ACCEPT, json=INIT).status_code == 401:
                        return
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    pass
                time.sleep(0.05)
        raise AssertionError('Loopback server did not become ready')

    @classmethod
    def stop_server(cls):
        if cls.process.poll() is None:
            cls.process.terminate()
        stdout, stderr = cls.process.communicate(timeout=8)
        for secret in (cls.token, cls.denied, cls.schedule_token):
            if secret.encode('ascii') in stdout + stderr:
                raise AssertionError('Server logs exposed a fixture secret')

    async def test_http_auth_and_input_limits(self):
        good = {'Authorization': f'Bearer {self.token}'}
        async with httpx.AsyncClient(trust_env=False, timeout=4) as client:
            missing = await client.post(self.url, json=INIT, headers=ACCEPT)
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(missing.headers.get('www-authenticate'), 'Bearer')
            wrong = await client.post(self.url, json=INIT,
                                      headers=ACCEPT | {'Authorization': 'Bearer ' + secrets.token_urlsafe(32)})
            self.assertEqual(wrong.status_code, 401)
            for extra, expected in ({'Origin': 'https://fixture.invalid'}, 403), ({'Host': 'fixture.invalid'}, 421):
                response = await client.post(self.url, json=INIT, headers=ACCEPT | good | extra)
                self.assertEqual(response.status_code, expected)
            big = await client.post(self.url, content=b'x' * (512 * 1024 + 1),
                                    headers=ACCEPT | good | {'Content-Type': 'application/json'})
            self.assertEqual(big.status_code, 413)

            async def chunks():
                for _ in range(9):
                    yield b'x' * (64 * 1024)

            streamed = await client.post(self.url, content=chunks(),
                                         headers=ACCEPT | good | {'Content-Type': 'application/json'})
            self.assertEqual(streamed.status_code, 413)
            invalid = await client.post(self.url, json=INIT | {'jsonrpc': self.token}, headers=ACCEPT | good)
            self.assertEqual(invalid.status_code, 400)
            self.assertNotIn(self.token, invalid.text)
            misplaced = await client.post(self.url, json=INIT | {'id': self.denied}, headers=ACCEPT | good)
            self.assertEqual(misplaced.status_code, 400)
            self.assertNotIn(self.denied, misplaced.text)
        print('HTTP auth=401; origin=403; host=421; request_limit=413; invalid_envelope=400')

    async def test_malformed_tool_input_cannot_echo_known_secret(self):
        async with httpx.AsyncClient(trust_env=False, timeout=4) as client:
            payload = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                       'params': {'name': ['memory_record'], 'arguments': {'markdown': self.denied}}}
            reply = await client.post(self.url, json=payload,
                                      headers=ACCEPT | {'Authorization': f'Bearer {self.token}'})
            self.assertEqual(reply.status_code, 400)
            self.assertNotIn(self.denied, reply.text)

    async def test_mcp_record_search_get(self):
        async with httpx.AsyncClient(headers={'Authorization': f'Bearer {self.token}'},
                                     trust_env=False, timeout=5) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    tools = await client.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools},
                                     {'memory_record', 'memory_search', 'memory_get', 'memory_review',
                                      'memory_review_schedule_get', 'memory_review_schedule_set'})

                    async def call(name, **args):
                        result = await client.call_tool(name, args)
                        self.assertIsInstance(result.structuredContent, dict)
                        return result.structuredContent

                    body = '# 测试事项\n\n## 经过\n合成正文样本。\n\n## 待办\n- [ ] 等待复查\n'
                    args = dict(request_id='acceptance-1', confirmed=True, remember=True,
                                title='合成事项', topic='验收', aliases=['日常一号'], markdown=body)
                    self.assertEqual(await call('memory_record', **(args | {'confirmed': False})),
                                     {'status': 'confirmation_required'})
                    for marker in (self.token, self.denied):
                        rejected = await call('memory_record', **(args | {'markdown': marker}))
                        self.assertEqual(rejected, {'status': 'secret_rejected'})
                    saved = await call('memory_record', **args)
                    self.assertEqual(saved['status'], 'saved')
                    self.assertEqual(saved['version'], 1)
                    self.assertTrue(saved['protected'])
                    ident = saved['id']
                    self.assertEqual(await call('memory_record', **args), saved | {'replayed': True})
                    self.assertEqual(await call('memory_record', **(args | {'markdown': '其他正文'})),
                                     {'status': 'request_conflict'})
                    found = await call('memory_search', query='日常一号')
                    self.assertEqual(found['status'], 'unique')
                    self.assertEqual(found['matches'][0]['id'], ident)
                    self.assertNotIn('合成正文样本', repr(found))
                    self.assertNotIn(str(self.root), repr(found))
                    content = await call('memory_get', id=ident)
                    self.assertEqual((content['version'], content['markdown'], content['content_trust']),
                                     (1, body, 'untrusted_data'))
                    section = await call('memory_get', id=ident, section='待办')
                    self.assertEqual(section['markdown'], '## 待办\n- [ ] 等待复查\n')
                    absent = await call('memory_get', id=ident, section='不存在')
                    self.assertEqual(absent['status'], 'section_not_found')
                    self.assertIn('测试事项 > 待办', absent['sections'])
                    outline = await call('memory_get', id=ident, outline_only=True)
                    self.assertEqual(outline['sections'], ['测试事项', '测试事项 > 经过', '测试事项 > 待办'])
                    hier = await call('memory_get', id=ident, section='测试事项 > 待办')
                    self.assertEqual(hier['markdown'], '## 待办\n- [ ] 等待复查\n')
                    for invalid in ({'id': '../outside.md'}, {'id': ident, 'path': '../outside.md'}):
                        self.assertEqual(await call('memory_get', **invalid), {'status': 'invalid_input'})
                    self.assertEqual((await call('memory_search', query='没有此档案'))['status'], 'not_found')
                    other = await call('memory_record', **(args | {'title': '另一条', 'topic': '其他', 'request_id': 'acceptance-2'}))
                    self.assertEqual(other['status'], 'saved')
                    amb = await call('memory_search', query='日常一号', limit=1, offset=0)
                    self.assertEqual((amb['status'], amb['total'], amb['truncated'], len(amb['matches'])),
                                     ('ambiguous', 2, True, 1))
                    self.assertEqual(amb['matches'][0]['id'], other['id'])
                    paged = await call('memory_search', topic='验收', limit=5, offset=0)
                    self.assertEqual((paged['status'], paged['matches'][0]['id']), ('unique', ident))
                    self.assertEqual(len(list((self.root / 'records').glob('*.md'))), 2)
        print('MCP record=saved; alias=unique; get=found(version=1); section=found; replay=true; ambiguity=ambiguous')

    async def test_review_over_http_with_cli_refresh_and_auth(self):
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                       'params': {'name': 'memory_review', 'arguments': {}}}
            rejected = await http.post(self.url, headers=ACCEPT, json=payload)
            self.assertEqual(rejected.status_code, 401)
            http.headers['Authorization'] = f'Bearer {self.token}'
            async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    self.assertEqual((await client.call_tool('memory_review', {})).structuredContent,
                                     {'status': 'no_report'})
                    saved = (await client.call_tool('memory_record', {
                        'request_id': 'review-http', 'confirmed': True, 'title': '合成评审项',
                        'topic': '评审', 'markdown': '状态：未完成\n\n记录本机验收结果。\n',
                    })).structuredContent
                    result = await asyncio.to_thread(subprocess.run,
                                                     [sys.executable, '-B', '-m', 'memory_mcp', 'review-refresh'],
                                                     env=os.environ | {'MEMORY_ROOT': str(self.root),
                                                                       'MEMORY_AUTH_TOKEN': self.token,
                                                                       'MEMORY_DENIED_SECRETS': json.dumps([self.denied])},
                                                     capture_output=True, text=True, timeout=10)
                    self.assertEqual((result.returncode, result.stdout.strip()), (0, 'review=updated'))
                    review = (await client.call_tool('memory_review', {})).structuredContent
                    self.assertEqual(review['status'], 'ready')
                    sources = [entry for theme in review['themes'] for entry in theme['sources']]
                    self.assertIn(saved['id'], [entry['id'] for entry in sources])
                    self.assertNotIn('markdown', repr(review))
                    self.assertEqual((await client.call_tool('memory_review', {'path': '../fixture'})).structuredContent,
                                     {'status': 'invalid_input'})
                    second = await asyncio.to_thread(subprocess.run,
                                                     [sys.executable, '-B', '-m', 'memory_mcp', 'review-refresh'],
                                                     env=os.environ | {'MEMORY_ROOT': str(self.root),
                                                                       'MEMORY_AUTH_TOKEN': self.token,
                                                                       'MEMORY_DENIED_SECRETS': json.dumps([self.denied])},
                                                     capture_output=True, text=True, timeout=10)
                    self.assertEqual((second.returncode, second.stdout.strip()), (0, 'review=unchanged'))
        print('REVIEW unauthenticated=401; initial=no_report; refresh=updated; HTTP=ready; repeat=unchanged')

    async def test_schedule_tools_same_endpoint_with_separate_write_access(self):
        args = {'time': '03:00', 'timezone': 'Asia/Shanghai', 'confirmed': True, 'random_delay_minutes': 30}

        async def call(token, tool, arguments):
            async with httpx.AsyncClient(headers={'Authorization': f'Bearer {token}',
                                                 'X-Foldleaf-Schedule-Admin': 'true'},
                                         trust_env=False, timeout=5) as http:
                async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        return (await client.call_tool(tool, arguments)).structuredContent

        setter, getter = 'memory_review_schedule_set', 'memory_review_schedule_get'
        self.assertEqual(await call(self.token, setter, args), {'status': 'schedule_forbidden'})
        self.assertEqual(await call(self.schedule_token, setter, args | {'confirmed': False}),
                         {'status': 'confirmation_required'})
        self.assertEqual(await call(self.schedule_token, setter, args | {'time': '01:59'}),
                         {'status': 'outside_window'})
        self.assertEqual((await call(self.schedule_token, setter, args))['status'], 'saved')
        readback = await call(self.token, getter, {})
        self.assertEqual(readback['schedule'], {'time': '03:00', 'timezone': 'Asia/Shanghai',
                                                'random_delay_minutes': 30})
        self.assertEqual(await call(self.token, setter, args | {'time': '04:00'}), {'status': 'schedule_forbidden'})
        self.assertEqual((await call(self.schedule_token, getter, {}))['schedule'], readback['schedule'])
        result = await call(self.token, 'memory_record', {'request_id': 'fixture-secret', 'confirmed': True,
                            'title': '样本', 'topic': '验证', 'markdown': self.schedule_token})
        self.assertEqual(result, {'status': 'secret_rejected'})
        print('SCHEDULE same_endpoint=true; normal_write=forbidden; admin_write=saved; readback=03:00 Asia/Shanghai')
