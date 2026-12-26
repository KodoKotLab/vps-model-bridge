import json
import secrets

import pytest
from fastapi.testclient import TestClient
from fastapi.responses import StreamingResponse

from app import main, quota
from app.config import Settings
from app import cli
from app.routes import chat

URL='/v1/responses'
BASE={'model':'sonnet','input':'Привет','store':False}


@pytest.fixture
def client(monkeypatch,tmp_path):
    settings = Settings(api_key=secrets.token_urlsafe(32), workdir=tmp_path,
                        codex_sonnet_efforts="low,medium,high,xhigh,max",
                        codex_opus_efforts="", codex_haiku_efforts="", codex_fable_efforts="")
    with TestClient(main.create_app(settings), headers={"authorization": "Bearer " + settings.api_key}) as client:
        yield client


@pytest.mark.parametrize("stream", [False, True])
def test_chat_completions_for_dsh_and_opencode(client, monkeypatch, stream):
    """Keep the original Chat Completions path working next to the Codex catalog."""
    async def output(settings, req):
        assert req.model == "sonnet"
        yield json.dumps({"type": "result", "subtype": "success", "result": "hello"})

    monkeypatch.setattr(cli, "lines", output)
    body = {"model": "sonnet", "stream": stream, "messages": [{"role": "user", "content": "hi"}]}
    response = client.post("/v1/chat/completions", json=body)
    assert response.status_code == 200
    if stream:
        assert "text/event-stream" in response.headers["content-type"]
        assert "hello" in response.text and response.text.strip().endswith("data: [DONE]")
    else:
        assert response.json()["choices"][0]["message"]["content"] == "hello"


def test_catalog(client):
    url='/v1/codex/models?client_version=0.180.0'
    for bad in ('', 'Bearer ' + secrets.token_urlsafe(32)):
        assert client.get(url, headers={'authorization':bad}).status_code==401
        assert client.post(URL,content='bad',headers={'authorization':bad}).status_code==401
    model,=client.get(url).json()['models']
    assert model['slug']=='sonnet' and model['model_messages']['instructions_template']
    assert model['default_reasoning_level'] in [i['effort'] for i in model['supported_reasoning_levels']]
    assert 'data' in client.get('/v1/models').json()
    assert 'five_hour' in client.get('/v1/usage').json()


@pytest.mark.parametrize('bad,code', [({'model':'gpt-5'},'model_not_found'),({'model':None},'model_not_found'),
    ({'reasoning':{'effort':'auto'}},'unsupported_reasoning_effort'),({'previous_response_id':'resp_1'},'unsupported_parameter'),
    ({'tools':[{'type':'function','name':'ok'},{'type':'namespace','name':'ns','tools':[{'type':'function','name':'ok'}]},{'type':'web_search'}]},'unsupported_tool')])
def test_guard(client,bad,code,monkeypatch):
    monkeypatch.setattr(chat,'chat_completions',lambda *_:pytest.fail('must not launch'))
    r=client.post(URL,json=BASE|bad)
    assert r.status_code==400 and r.json()['error']['code']==code


@pytest.mark.parametrize('effort',[None,'low','medium','high','xhigh','max'])
@pytest.mark.parametrize('stream',[False,True])
def test_cli(client,effort,stream,monkeypatch):
    seen=[]
    async def output(settings, req):
        args = cli.build_command(settings, req, settings.workdir)
        assert args[args.index('--tools')+1]=='' and '--strict-mcp-config' in args
        seen.append(args[args.index('--effort')+1] if '--effort' in args else None)
        for text in ('Привет', '!'):
            yield json.dumps({'type':'stream_event','event':{'delta':{'type':'text_delta','text':text}}})
        yield json.dumps({'type':'result', 'subtype':'success', 'usage':{'input_tokens':2, 'output_tokens':1}})

    monkeypatch.setattr(cli,'lines',output)
    r=client.post(URL,json=BASE|{'stream':stream,'reasoning':{'effort':effort} if effort else {}})
    assert r.status_code==200 and seen==[effort],r.text
    if stream:
        assert 'text/event-stream' in r.headers['content-type']
        for event in r.text.strip().split('\n\n'):
            name,line=event.splitlines(); item=json.loads(line[6:]); assert name=='event: '+item['type']
        result=item['response']
    else: result=r.json()
    assert result['output'][0]['content'][0]['text']=='Привет!'
    assert result['usage']['total_tokens']==3


def test_round_trip(client,monkeypatch):
    t={'type':'function','name':'echo'}
    data=BASE|{'tools':[t,{'type':'namespace','name':'project','tools':[t]}]}
    seen=[]
    async def fake(req,request):
        seen.append(req)
        async def frames():
            delta={'content':'ok'}; reason='stop'
            if len(seen)==1:
                delta={'tool_calls':[dict(index=i,id='call_'+str(i),function=dict(name=x.function.name,arguments='{}')) for i,x in enumerate(req.tools)]}
                reason='tool_calls'
            yield 'data: '+json.dumps({'choices':[dict(delta=delta,finish_reason=reason)]})+'\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(frames())
    monkeypatch.setattr(chat,'chat_completions',fake)
    calls=client.post(URL,json=data).json()['output']
    assert calls[1]['namespace']=='project'
    history=[dict(role='user',content='Привет')]
    results=[dict(type='function_call_output',call_id=c['call_id'],output='ok') for c in calls]
    for invalid in [history+calls[:1]+results[:1],[dict(role='user',content='other')]+calls+results]:
        assert client.post(URL,json=data|{'input':invalid}).status_code==400
    follow=data|{'input':history+calls+results[::-1]}
    assert client.post(URL,json=follow).json()['status']=='completed'
    assert client.post(URL,json=follow).status_code==400 and len(seen)==2
    assert client.post(URL,json=follow|{'input':follow['input']+[dict(role='assistant',content='ok'),dict(role='user',content='next')]}).status_code==200


def test_quota(monkeypatch):
    monkeypatch.setattr(quota,'_last',{})
    quota.record(json.dumps(dict(type='rate_limit_event',rate_limit_info=dict(unifiedWindows=dict(
        five_hour={'utilization':0},seven_day={'utilization':.1234,'resetsAt':1})))))
    assert quota.snapshot()['five_hour']=={'used_percentage':0,'resets_at':None}
    assert quota.snapshot()['seven_day'] is None
