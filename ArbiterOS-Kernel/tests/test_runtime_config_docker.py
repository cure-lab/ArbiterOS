"""Live Docker checks: no agent restart, effective cgroups, broker-private updates."""
import json
import os
import time

import pytest

from arbiteros_kernel.runtime.manager import SandboxManager
from arbiteros_kernel.runtime.profile import Profile, SandboxError

pytestmark = pytest.mark.skipif(os.environ.get('ARBITEROS_DOCKER_TESTS') != '1', reason='Opt-in Docker test')


def test_live_config_keeps_agent_running_and_is_instance_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv('ARBITEROS_RUNTIME_DIR',str(tmp_path/'state'))
    manager=SandboxManager();ids=[]
    try:
        for label in ('one','two'):
            root=tmp_path/label;root.mkdir()
            profile=Profile(workspace=str(root.resolve()),model='test;codex',memory_mb=512,cpus=1,pids=64)
            sid=manager.create(profile, command=['python3','-c','import time; time.sleep(180)'])
            ids.append(sid);manager.start(sid,detach=True)
        a,b=[manager.load(sid) for sid in ids]
        before=manager.docker.inspect('container',a['agent'])['State']
        initial=manager.configuration(a['id'])
        assert initial['verification']['network']=='broker_live'
        assert 'allowed_hosts' in initial['live_editable']
        updated=manager.update_config(a['id'],{'cpus':0.5,'memory_mb':768,'pids':80,'allowed_hosts':['example.com']})
        assert updated['profile']['allowed_hosts']==['example.com']
        assert updated['profile']['cpus']==0.5 and updated['profile']['memory_mb']==768
        assert updated['profile']['pids']==80
        assert updated['initial_profile']['memory_mb']==512
        after=manager.docker.inspect('container',a['agent'])['State']
        assert after['Pid']==before['Pid'] and after['StartedAt']==before['StartedAt']
        actual=manager.docker.call('exec',a['agent'],'python3','-c',
            "from pathlib import Path; import json; print(json.dumps([Path('/sys/fs/cgroup/'+p).read_text().strip() for p in ['memory.max','cpu.max','pids.max']]))")
        limits=json.loads(actual)
        assert limits==[str(768*1024*1024),'50000 100000','80']
        other=manager.configuration(b['id'])
        assert other['profile']['allowed_hosts']==[] and other['profile']['memory_mb']==512
        # The control socket is only in the broker's filesystem. No TCP control API.
        manager.docker.call('exec',a['agent'],'python3','-c',
            "from pathlib import Path; import socket; assert not Path('/tmp/arbiteros-control.sock').exists(); "
            "s=socket.create_connection(('127.0.0.1',8081)); "
            "s.sendall(b'POST /control HTTP/1.1\\r\\nHost: localhost\\r\\nContent-Length: 0\\r\\n\\r\\n'); "
            "assert b'403' in s.recv(4096)")
        with pytest.raises(SandboxError,match='Nothing changed'):
            manager.update_config(a['id'],{'workspace_read_only':True,'cpus':0.25})
        assert manager.configuration(a['id'])['profile']['cpus']==0.5
        # Optional real public CONNECT: retain an open tunnel, then revoke it.
        if os.environ.get('ARBITEROS_NETWORK_TESTS')=='1':
            probe="""import socket
from pathlib import Path
s=socket.create_connection(('127.0.0.1',8080),timeout=15)
s.sendall(b'CONNECT example.com:443 HTTP/1.1\\r\\nHost: example.com:443\\r\\n\\r\\n')
assert b'200 Connection Established' in s.recv(4096)
Path('/workspace/tunnel-open').write_text('ready')
s.settimeout(20)
assert s.recv(4096)==b''
Path('/workspace/tunnel-closed').write_text('closed')
"""
            manager.docker.call('exec','-d',a['agent'],'python3','-c',probe)
            deadline=time.monotonic()+20
            while not (tmp_path/'one/tunnel-open').exists() and time.monotonic()<deadline: time.sleep(0.1)
            assert (tmp_path/'one/tunnel-open').exists()
        manager.update_config(a['id'],{'allowed_hosts':[]})
        if os.environ.get('ARBITEROS_NETWORK_TESTS')=='1':
            deadline=time.monotonic()+5
            while not (tmp_path/'one/tunnel-closed').exists() and time.monotonic()<deadline: time.sleep(0.1)
            assert (tmp_path/'one/tunnel-closed').exists()
        manager.docker.call('exec',a['agent'],'python3','-c',
            "import socket; s=socket.create_connection(('127.0.0.1',8080)); "
            "s.sendall(b'CONNECT example.com:443 HTTP/1.1\\r\\nHost: example.com\\r\\n\\r\\n'); assert b'403' in s.recv(4096)")
        assert manager.docker.inspect('container',a['agent'])['State']['Pid']==before['Pid']
        state_dir=tmp_path/'state'/a['id']
        assert json.loads((state_dir/'control/network.json').read_text())['allowed_hosts']==[]
        assert 'config_updated' in (state_dir/'events.jsonl').read_text()
    finally:
        for sid in reversed(ids):manager.stop(sid)
