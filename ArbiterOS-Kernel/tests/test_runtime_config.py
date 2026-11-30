"""Live config changes: enforcement, private control, verification and failure reporting."""
import asyncio
import copy
import json
from pathlib import Path

import pytest

from arbiteros_kernel.runtime import broker as broker_module
from arbiteros_kernel.runtime.broker import Broker
from arbiteros_kernel.runtime.control import validate_network
from arbiteros_kernel.runtime.manager import SandboxManager, LABEL, write_json
from arbiteros_kernel.runtime.profile import Profile, SandboxError
from arbiteros_kernel.runtime.__main__ import parse_config_changes


def test_parse_live_config():
    assert parse_config_changes(['cpus=0.5', 'memory_mb=768', 'allowed_hosts=example.com,example.org',
                                 'allowed_ports=80,443']) == {
        'cpus': 0.5, 'memory_mb': 768, 'allowed_hosts': ['example.com', 'example.org'], 'allowed_ports': [80,443]}
    assert parse_config_changes(['allowed_hosts=[]']) == {'allowed_hosts': []}
    assert parse_config_changes(['workspace_read_only=true']) == {'workspace_read_only': True}
    for values in [['cpus'], ['cpus=1','cpus=2'], ['allowed_hosts=[bad]']]:
        with pytest.raises(SandboxError):
            parse_config_changes(values)


@pytest.mark.parametrize('bad', [
    {'allowed_hosts': 'example.com', 'allowed_ports':[443]},
    {'allowed_hosts':['127.0.0.1'], 'allowed_ports':[443]},
    {'allowed_hosts':['*.example.com'], 'allowed_ports':[443]},
    {'allowed_hosts':[], 'allowed_ports':[True]},
    {'allowed_hosts':[], 'allowed_ports':[22]},
    {'allowed_hosts':[], 'allowed_ports':[443], 'gateway_key':'bad'},
])
def test_reject_bad_network_config(bad):
    with pytest.raises(SandboxError): validate_network(bad)


def test_network_revocation_closes_tunnel_without_interrupting_allowed_connections(monkeypatch):
    async def run():
        closed = asyncio.Event()
        async def endpoint(reader, writer):
            try: await reader.read()
            finally:
                writer.close()
                closed.set()
        target = await asyncio.start_server(endpoint, '127.0.0.1', 0)
        target_port = target.sockets[0].getsockname()[1]
        async def fake_public(host, port):
            return await asyncio.open_connection('127.0.0.1', target_port)
        monkeypatch.setattr(broker_module, 'open_public', fake_public)
        b = Broker({'instance_id':'test', 'allowed_hosts':['example.com'], 'allowed_ports':[443]})
        proxy = await asyncio.start_server(lambda r,w:b.serve_client(r,w,model=False), '127.0.0.1', 0)
        async with target, proxy:
            reader, writer = await asyncio.open_connection('127.0.0.1', proxy.sockets[0].getsockname()[1])
            writer.write(b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n')
            await writer.drain()
            assert b'200' in await reader.readuntil(b'\r\n\r\n')
            assert await b.apply_network({'allowed_hosts':['example.com','example.org'], 'allowed_ports':[443]}) == 0
            assert len(b.connections) == 1
            assert await b.apply_network({'allowed_hosts':[], 'allowed_ports':[443]}) == 1
            assert await asyncio.wait_for(reader.read(), 2) == b''
            await asyncio.wait_for(closed.wait(), 2)
            with pytest.raises(SandboxError): b.destination('example.com:443', 'CONNECT')
            writer.close()
    asyncio.run(run())


def test_revocation_cancels_request_still_resolving(monkeypatch):
    async def run():
        entered = asyncio.Event()
        async def delayed_connect(host, port):
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError('revoked request connected')
        monkeypatch.setattr(broker_module, 'open_public', delayed_connect)
        b=Broker({'instance_id':'test','allowed_hosts':['example.com'],'allowed_ports':[443]})
        server=await asyncio.start_server(lambda r,w:b.serve_client(r,w,model=False),'127.0.0.1',0)
        async with server:
            reader,writer=await asyncio.open_connection('127.0.0.1',server.sockets[0].getsockname()[1])
            writer.write(b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com\r\n\r\n');await writer.drain()
            await asyncio.wait_for(entered.wait(),2)
            assert await b.apply_network({'allowed_hosts':[],'allowed_ports':[443]}) == 1
            assert await asyncio.wait_for(reader.read(),2) == b''
            writer.close()
    asyncio.run(run())


class ConfigDocker:
    def __init__(self, state, root):
        self.state=state; self.root=root; self.calls=[]; self.fail_reload=False; self.fail_resources=False
        self.network={'allowed_hosts':[], 'allowed_ports':[443]}
        self.host={'Memory':512*1024*1024, 'NanoCpus':1_000_000_000, 'PidsLimit':64}
    def inspect(self, kind, name):
        return {'Config':{'Labels':{LABEL:self.state['id']}}, 'State':{'Running':True},
                'HostConfig':dict(self.host), 'Mounts':[{'Destination':'/workspace','Source':self.state['profile']['workspace'],'RW':True}]}
    def call(self,*args,**kwargs):
        self.calls.append(args)
        if args[0]=='update':
            if '--cpus' in args: self.host['NanoCpus']=int(float(args[args.index('--cpus')+1])*1e9)
            if self.fail_resources: raise SandboxError('simulated partial Docker update')
            return ''
        if args[0]=='exec':
            if args[-1]=='reload':
                if self.fail_reload: raise SandboxError('simulated reload failure')
                self.network=json.loads((self.root/'control/network.json').read_text())
            return json.dumps({'ok':True,'protocol':1,'network':self.network,'revision':1})
        raise AssertionError(args)


@pytest.fixture
def controller(tmp_path,monkeypatch):
    monkeypatch.setenv('ARBITEROS_RUNTIME_DIR',str(tmp_path/'state'))
    work=tmp_path/'project';work.mkdir()
    identity='sb-'+'a'*24
    root=tmp_path/'state'/identity;(root/'control').mkdir(parents=True)
    profile=Profile(workspace=str(work.resolve()),model='test;codex',memory_mb=512,cpus=1,pids=64).to_dict()
    state={'id':identity,'status':'running','profile':profile,'agent':identity+'-agent','broker':identity+'-broker'}
    write_json(root/'state.json',state)
    write_json(root/'control/network.json',{'allowed_hosts':[],'allowed_ports':[443]})
    docker=ConfigDocker(state,root)
    return SandboxManager(docker),docker,identity,root


def test_live_update_reads_back_effective_config_and_keeps_initial(controller):
    manager,docker,identity,root=controller
    result=manager.update_config(identity,{'cpus':0.5,'allowed_hosts':['EXAMPLE.COM']})
    assert result['profile']['cpus']==0.5
    assert result['profile']['allowed_hosts']==['example.com']
    assert result['initial_profile']['cpus']==1
    assert result['verification']=={'resources':'docker_inspect','network':'broker_live'}
    assert not any(call[0] in {'stop','restart','rm','create'} for call in docker.calls)
    assert json.loads((root/'state.json').read_text())['profile']['cpus']==0.5
    assert 'config_updated' in (root/'events.jsonl').read_text()


@pytest.mark.parametrize('patch',[{'workspace_read_only':True,'cpus':0.5}, {'cpus':-1}, {'pids':False}, {'unknown':1}])
def test_invalid_or_creation_only_fields_do_not_mutate(controller,patch):
    manager,docker,identity,root=controller
    before=(root/'state.json').read_bytes()
    with pytest.raises(SandboxError): manager.update_config(identity,patch)
    assert (root/'state.json').read_bytes()==before
    assert not any(call[0]=='update' or call[-1]=='reload' for call in docker.calls)


def test_partial_update_failure_is_reported_and_state_matches_actual(controller):
    manager,docker,identity,root=controller
    docker.fail_reload=True
    with pytest.raises(SandboxError,match='some changes may have applied'):
        manager.update_config(identity,{'cpus':0.5,'allowed_hosts':['example.com']})
    result=manager.configuration(identity)
    assert result['profile']['cpus']==0.5
    assert result['profile']['allowed_hosts']==[]
    assert json.loads((root/'control/network.json').read_text())['allowed_hosts']==[]
    assert 'config_update_failed' in (root/'events.jsonl').read_text()
