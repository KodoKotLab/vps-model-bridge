import asyncio
import json
import unittest

from app.codex_output import collect, events


def sse(data):
    return 'data: ' + json.dumps(data, ensure_ascii=False) + '\n\n'


def chunk(reason=None, **delta):
    return sse(dict(choices=[dict(index=0, delta=delta, finish_reason=reason)]))


DONE = 'data: [DONE]\n\n'
NAMES = {'run_a': ('tools', 'echo'), 'run_b': (None, 'echo')}


async def stream(*parts):
    for part in parts:
        yield part


def tool(i, args, **extra):
    name = extra.pop('name', None)
    fn = {'arguments': args}
    if name:
        fn['name'] = name
    return dict(index=i, function=fn, **extra)


class TestEvents(unittest.IsolatedAsyncioTestCase):
    async def read(self, *parts):
        values = [v async for v in events(stream(*parts), 'sonnet', NAMES)]
        self.assertEqual(list(range(len(values))), [v['sequence_number'] for v in values])
        self.assertEqual([v['type'] for v in values[:2]], ['response.created', 'response.in_progress'])
        self.assertEqual(values[0]['response']['id'], values[-1]['response']['id'])
        self.assertEqual(values[0]['response']['output'], [])
        return values

    async def test_byte_boundaries(self):
        usage = dict(prompt_tokens=5, completion_tokens=2, total_tokens=7, cost_usd=1)
        wire = ('\ufeff: keepalive\n\n' + chunk(role='assistant') + chunk(content='Ё🙂')
                + chunk('stop', content='!') + sse(dict(usage=usage, choices=[])) + DONE)
        wire = wire.replace('"choices":', '"choices":\ndata: ').replace('\n', '\r\n').encode()
        values = await self.read(*(wire[i:i + 1] for i in range(len(wire))))
        self.assertEqual([x['type'].split('.', 1)[1] for x in values[2:]], [
            'output_item.added', 'content_part.added', 'output_text.delta', 'output_text.delta',
            'output_text.done', 'content_part.done', 'output_item.done', 'completed'])
        self.assertEqual(values[2]['item']['content'], [])
        self.assertEqual(values[4]['delta'], 'Ё🙂')
        self.assertEqual(values[5]['delta'], '!')
        self.assertEqual(values[-1]['response']['output'][0]['content'][0]['text'], 'Ё🙂!')
        self.assertEqual(values[-1]['response']['usage'], dict(input_tokens=5, output_tokens=2, total_tokens=7))

    async def test_parallel_interleaved(self):
        wire = (chunk(content='tools:')
                + chunk(tool_calls=[tool(0, '{', id='a', name='run_a'), tool(1, '{', id='b', name='run_b')])
                + chunk(tool_calls=[tool(1, '"b":"1"}')]) + chunk(tool_calls=[tool(0, '}')])
                + chunk('tool_calls') + DONE)
        result = await self.read(wire)
        parts = [v for v in result if v['type'] == 'response.function_call_arguments.delta']
        self.assertEqual([v['output_index'] for v in parts], [1, 2, 2, 1])
        final = result[-1]['response']
        self.assertEqual(final['status'], 'completed')
        self.assertNotIn('usage', final)
        msg, a, b = final['output']
        self.assertEqual([msg, a, b], [v['item'] for v in result if v['type']=='response.output_item.done'])
        self.assertEqual(a['namespace'], 'tools')
        self.assertNotIn('namespace', b)
        self.assertEqual((a['name'], b['name']), ('echo', 'echo'))
        self.assertEqual((a['call_id'], b['call_id']), ('a', 'b'))
        self.assertNotEqual(a['id'], b['id'])
        self.assertEqual((a['arguments'], b['arguments']), ('{}', '{"b":"1"}'))

    async def test_split_unicode_pair_counts_as_one_call(self):
        chunks = stream(chunk(tool_calls=[tool(0, r'{"cat":"\ud83d', id='a', name='run_b')]),
                        chunk('tool_calls', tool_calls=[tool(0, r'\udc08"}')]), DONE)
        result = [e async for e in events(chunks, 'sonnet', NAMES, max_calls=1)]
        self.assertEqual(result[-1]['type'], 'response.completed')
        item, = result[-1]['response']['output']
        self.assertEqual(json.loads(item['arguments']), {'cat': '🐈'})

    async def test_non_stream_delayed_name(self):
        result = await collect(stream(chunk(tool_calls=[tool(0, '{', id='a')]),
                                      chunk('tool_calls', tool_calls=[tool(0, '}', name='run_b')]),
                                      DONE), 'sonnet', NAMES)
        self.assertEqual(result['output'][0]['arguments'], '{}')

    async def test_never_release_partially_valid_batch(self):
        for bad in [tool(1, '{', id='b', name='run_a'), tool(1, '{}', id='a', name='run_b'),
                    tool(1, r'{"nested":["\ud800"]}', id='b', name='run_b'),
                    tool(1, '{"n":NaN}', id='b', name='run_b'), tool(1, '{}', id='b', name='secret')]:
            values = await self.read(chunk('tool_calls', tool_calls=[tool(0, '{}', id='a', name='run_a'),bad]), DONE)
            self.assertEqual(values[-1]['response']['error']['code'], 'invalid_tool_call')
            self.assertNotIn('response.output_item.done', [x['type'] for x in values])

    async def test_length(self):
        values = await self.read(chunk(content='part'), chunk('length', tool_calls=[tool(0, '{', id='a', name='run_a')]), DONE)
        self.assertEqual(values[-1]['type'], 'response.incomplete')
        self.assertEqual(values[-1]['response']['incomplete_details']['reason'], 'max_output_tokens')
        self.assertEqual([x['type'] for x in values[-1]['response']['output']], ['message'])

    async def test_errors(self):
        for wire, code in [(chunk('content_filter') + DONE, 'content_filter'),
                           (sse({'error': {'message': 'SECRET', 'code': 429}}) + DONE, 'rate_limit_exceeded'),
                           (sse({'error': {'message': 'SECRET', 'type': 'timeout_error'}}), 'timeout'),
                           ('data: SECRET\n\n', 'server_error'),
                           (chunk(content='text') + DONE, 'upstream_disconnected'),
                           (chunk('stop'), 'upstream_disconnected')]:
            values = await self.read(wire)
            self.assertEqual(values[-1]['type'], 'response.failed')
            self.assertEqual(values[-1]['response']['error']['code'], code)
            self.assertNotIn('SECRET', repr(values))
            self.assertNotIn('response.completed', [v['type'] for v in values])

    async def test_early_close(self):
        closed = asyncio.Event()
        async def source():
            try:
                yield chunk(content='partial')
                self.fail('text delta must be emitted immediately')
            finally:
                closed.set()
        reader = events(source(), 'sonnet', {})
        async for part in reader:
            if part['type'] == 'response.output_text.delta':
                break
        await reader.aclose()
        self.assertTrue(closed.is_set())

    async def test_cancel(self):
        started = asyncio.Event()
        closed = asyncio.Event()
        async def source():
            try:
                started.set()
                await asyncio.Event().wait()
                yield DONE
            finally:
                closed.set()
        task = asyncio.create_task(collect(source(), 'sonnet', {}))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
