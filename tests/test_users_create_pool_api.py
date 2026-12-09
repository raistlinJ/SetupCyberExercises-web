from urllib.parse import unquote, urlsplit

import pytest

from app import create_app
from app.connectors.proxmox import ProxmoxClient
from app.storage.projects import Project, VMConfig


class _Response:
    def __init__(self, status_code=200, data=None, text='', reason='', errors=None):
        self.status_code = status_code
        self.payload = {'data': data, 'errors': errors}
        self.text = text
        self.reason = reason

    def json(self):
        return self.payload


class _ProxmoxSession:
    def __init__(self, destination_exists, move_parameter):
        self.users = {'alice@pve'} if destination_exists else set()
        self.pools = {'source': {101, 102, 103}}
        if destination_exists:
            self.pools['alice'] = {104}
        self.move_parameter = move_parameter
        self.blocked_vmids = set()

    @staticmethod
    def _path(url):
        return unquote(urlsplit(url).path.removeprefix('/api2/json'))

    def get(self, url, **kwargs):
        path = self._path(url)
        if path.startswith('/pools/'):
            poolid = path.removeprefix('/pools/')
            if poolid not in self.pools:
                return _Response(404)
            return _Response(data={'members': [
                {'vmid': vmid, 'type': 'lxc' if vmid == 102 else 'qemu'}
                for vmid in self.pools[poolid]
            ]})
        if path == '/pools':
            return _Response(data=[{'poolid': poolid} for poolid in self.pools])
        if path.startswith('/access/users/'):
            userid = path.removeprefix('/access/users/')
            return _Response(data={'userid': userid}) if userid in self.users else _Response(404)
        inventory = {
            '/nodes': [{'node': 'node1'}],
            '/nodes/node1/qemu': [{'vmid': 101, 'name': 'web-lab-1'}, {'vmid': 103, 'name': 'db-lab-1'}],
            '/nodes/node1/lxc': [{'vmid': 102, 'name': 'cache-lab-1'}],
            '/access/roles/AcostaPowerRollback': {'roleid': 'AcostaPowerRollback'},
            '/access/roles/AcostaRollback': {'roleid': 'AcostaRollback'},
        }
        return _Response(data=inventory[path])

    def post(self, url, data, **kwargs):
        path = self._path(url)
        if path == '/access/users':
            self.users.add(data['userid'])
        elif path == '/pools':
            self.pools[data['poolid']] = set()
        else:
            assert path == '/access/roles'
        return _Response()

    def put(self, url, data=None, params=None, **kwargs):
        path = self._path(url)
        if path == '/access/acl':
            return _Response()
        fields = {**(params or {}), **(data or {})}
        poolid = fields.get('poolid') if path == '/pools' else path.removeprefix('/pools/')
        vmid = int(fields['vms'])
        for flag in ('allow-move', 'transfer'):
            if flag in fields and flag != self.move_parameter:
                return _Response(400, errors={flag: 'property is not defined in schema'})
        if vmid in self.blocked_vmids:
            return _Response(403, text='Permission check failed (/pool/source, Pool.Allocate)')
        if poolid not in self.pools:
            return _Response(404)
        if vmid in self.pools[poolid]:
            return _Response(500, reason=f'VM {vmid} is already a pool member')
        for current_pool, members in self.pools.items():
            if vmid in members:
                if str(fields.get(self.move_parameter)) != '1':
                    return _Response(500, reason=f"VM {vmid} belongs already to pool '{current_pool}'")
                members.remove(vmid)
                break
        self.pools[poolid].add(vmid)
        return _Response()


@pytest.fixture
def users_create(monkeypatch):
    project = Project(id='pool-move-test', name='Pool move test')
    project.tag = '-lab-'
    project.proxmox_url = 'https://proxmox.local'
    project.proxmox_api_token = 'test-token'
    project.credentials = [{'username': 'alice', 'password': 'test-password'}]
    project.vms = [VMConfig(name=name) for name in ('web', 'cache', 'db')]
    monkeypatch.setattr('app.routes.api._store', lambda: {project.id: project})
    monkeypatch.setattr('app.routes.api._vm_is_in_project_notes', lambda *args: True)

    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    url = f'/api/projects/{project.id}/instances/actions/users_create'
    payload = {'targets': [{'index': 1, 'name': 'web'}, {'index': 1, 'name': 'cache-lab-1'}]}

    def post(session):
        monkeypatch.setattr(ProxmoxClient, '_ensure_session', lambda self: session)
        response = client.post(url, json=payload)
        assert response.status_code == 200
        return response.get_json()

    return post


@pytest.mark.parametrize(
    'destination_exists,move_parameter', [(True, 'allow-move'), (False, 'allow-move'), (True, 'transfer')]
)
def test_create_users_moves_selected_guests_into_the_credential_pool(users_create, destination_exists, move_parameter):
    session = _ProxmoxSession(destination_exists, move_parameter)
    result = users_create(session)

    assert result['errors'] == []
    assert {entry['vmid'] for entry in result['added_members']} == {101, 102}
    assert result['created_users'] == ([] if destination_exists else [{'index': 1, 'userid': 'alice@pve'}])
    assert result['created_pools'] == ([] if destination_exists else [{'index': 1, 'pool': 'alice'}])
    assert session.users == {'alice@pve'}
    assert session.pools == {'source': {103}, 'alice': {101, 102, 104} if destination_exists else {101, 102}}

    repeated = users_create(session)
    assert repeated['errors'] == []
    assert repeated['created_pools'] == []


@pytest.mark.parametrize('move_parameter', ['allow-move', None])
def test_create_users_reports_transfer_failure_and_continues_with_other_selected_guests(users_create, move_parameter):
    session = _ProxmoxSession(destination_exists=True, move_parameter=move_parameter)
    if move_parameter is None:
        session.pools['source'].remove(102)
        error = "belongs already to pool 'source'"
    else:
        session.blocked_vmids.add(101)
        error = 'Pool.Allocate'

    result = users_create(session)

    assert len(result['errors']) == 1
    assert result['errors'][0]['name'] == 'web-lab-1'
    assert error in result['errors'][0]['reason']
    assert {entry['vmid'] for entry in result['added_members']} == {102}
    assert session.pools == {'source': {101, 103}, 'alice': {102, 104}}
