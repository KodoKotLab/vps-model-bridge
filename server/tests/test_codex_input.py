import secrets
import unittest

from app.codex_input import convert
from app.errors import OpenAIError


FN = {'type': 'function', 'name': 'echo', 'strict': False,
      'parameters': {'type': 'object', 'properties': {'n': {'type': 'integer'}}}}
USER = {'role': 'user', 'content': 'Question'}
CALL = {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_1', 'name': 'echo', 'arguments': '{"n": 1}'}
OUT = {'type': 'function_call_output', 'call_id': 'call_1', 'output': 'Answer'}


class CodexInputTests(unittest.TestCase):
    def test_string_and_allowlist(self):
        marker = secrets.token_urlsafe(24)
        req, names = convert(dict(model='sonnet', input='hello', metadata={'workdir': '/tmp'},
                                  workdir='/root', client_metadata={'token': marker}, include=['anything']))
        self.assertEqual([(m.role, m.content) for m in req.messages], [('user', 'hello')])
        self.assertNotIn("workdir", req.model_dump())
        self.assertIsNone(req.effort)
        self.assertFalse(req.stream)
        self.assertNotIn(marker, req.model_dump_json())
        self.assertFalse(names)

    def test_complete_transcript(self):
        req, names = convert(dict(model='sonnet', instructions='top', stream=True, store=False,
                                  tools=[FN], tool_choice='auto', parallel_tool_calls=True,
                                  reasoning={'effort': 'max'}, input=[
                                      {'role': 'developer', 'content': 'dev'},
                                      {'role': 'system', 'content': 'sys'}, USER,
                                      {'type': 'reasoning', 'encrypted_content': 'hidden'},
                                      {'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'A'},
                                                                       {'type': 'output_text', 'text': 'B'}]},
                                      CALL, OUT]))
        self.assertEqual([(m.role, m.content) for m in req.messages], [
            ('system', 'top'), ('system', 'dev'), ('system', 'sys'), ('user', 'Question'),
            ('assistant', 'A\nB'), ('assistant', None), ('tool', 'Answer')])
        self.assertEqual(req.messages[-1].tool_call_id, 'call_1')
        self.assertEqual(req.messages[-2].tool_calls[0].id, 'call_1')
        self.assertEqual(req.messages[-2].tool_calls[0].function.arguments, CALL['arguments'])
        self.assertEqual(req.tools[0].function.parameters, FN['parameters'])
        self.assertEqual(names, {'echo': (None, 'echo')})
        self.assertEqual(req.effort, 'max')
        self.assertTrue(req.stream)

    def test_namespaced_parallel_and_reverse_order(self):
        tools = [FN] + [dict(type='namespace', name=n, tools=[FN]) for n in ('alpha', 'beta')]
        call2 = dict(CALL, namespace='beta', call_id='call_2', id='fc_2')
        output = [dict(type='input_text', text=t) for t in ('First', 'Second')]
        req, names = convert(dict(tools=tools, input=[USER, dict(CALL, namespace='alpha'), call2,
                                                      dict(OUT, call_id='call_2', output=output), OUT]))
        self.assertEqual(len(names), 3)
        self.assertEqual(names, convert(dict(tools=tools[::-1], input='x'))[1])
        self.assertEqual(len(req.messages), 4)
        self.assertEqual(req.messages[2].content, 'First\nSecond')
        self.assertEqual([names[c.function.name] for c in req.messages[1].tool_calls],
                         [('alpha', 'echo'), ('beta', 'echo')])
        self.assertEqual([m.tool_call_id for m in req.messages[2:]], ['call_2', 'call_1'])

    def test_none_removes_tools(self):
        req, names = convert(dict(input='hello', tools=[FN], tool_choice='none'))
        self.assertIsNone(req.tools)
        self.assertEqual(names, {})

    def test_bad_history(self):
        for tail in ([OUT], [CALL], [CALL, USER, OUT], [CALL, OUT, OUT], [CALL, OUT, CALL, OUT],
                     [CALL, dict(OUT, call_id='fc_1')], [dict(CALL, namespace='foreign'), OUT],
                     [dict(CALL, arguments='{"n":NaN}'), OUT], [dict(CALL, arguments='[]'), OUT],
                     [dict(CALL, arguments={}), OUT], [{'role': 'tool', 'content': 'x'}],
                     [dict(USER, content=[dict(type='input_image')])]):
            with self.subTest(tail=tail), self.assertRaises(OpenAIError):
                convert(dict(input=[USER, *tail], tools=[FN]))

    def test_unsupported(self):
        for option in (dict(store=True), dict(background=True), dict(previous_response_id='abc'),
                       dict(tool_choice='required'), dict(tool_choice=dict(type='function', name='echo')),
                       dict(parallel_tool_calls=False), dict(tools=[dict(FN, strict=True)]),
                       dict(tools=[FN, FN]), dict(tools=[dict(type='web_search')]),
                       dict(tools=[dict(type='custom', name='my_custom')])):
            with self.subTest(option=option), self.assertRaises(OpenAIError) as err:
                convert({'input': 'hello', 'tools': [FN], **option})
            self.assertEqual(err.exception.status_code, 400)
            if option.get('tools', [{}])[0].get('type') in ('web_search', 'custom'):
                self.assertEqual(err.exception.code, 'unsupported_tool')
