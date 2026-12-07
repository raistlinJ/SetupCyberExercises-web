from unittest.mock import patch

import pytest
import requests

from app.storage.projects import ProjectStore
from test_account_checkout import checkout, connect, reply


def test_usage_uses_saved_accessforge_connection_and_checks_cluster(checkout):
    app, client, _ = checkout
    store = ProjectStore(app.config['DATA_DIR'])
    project = store.get('lab')
    project.proxmox_url = 'https://pve.example'
    store.upsert(project)
    connect(client)
    payload = {'usage': {'101': {'to_vm': {'used': 20}}}, 'cluster': {'host': 'pve.example', 'port': 8006}}
    with patch('app.account_checkout.requests.request', return_value=reply(payload)) as remote:
        result = client.post('/api/projects/lab/accessforge/clipboard/usage', json={'vmids': [101]})
    assert result.status_code == 200 and result.json['usage']['101']['to_vm']['used'] == 20
    assert remote.call_args.args[1].endswith('/api/admin/clipboard/usage?vmids=101')
    assert remote.call_args.kwargs['auth'] == ('root@pam', 'admin-password')
    payload['cluster']['host'] = 'different.example'
    with patch('app.account_checkout.requests.request', return_value=reply(payload)):
        assert client.post('/api/projects/lab/accessforge/clipboard/usage', json={'vmids': [101]}).status_code == 409


@pytest.mark.parametrize('use_token', [True, False])
def test_usage_uses_proxmox_credentials_with_only_an_accessforge_url(checkout, use_token):
    app, client, project = checkout
    project.proxmox_url = 'https://pve.example'
    project.proxmox_api_port = 8443
    project.proxmox_api_token = 'root@pam!refresh=example' if use_token else ''
    ProjectStore(app.config['DATA_DIR']).upsert(project)
    assert client.patch('/api/projects/lab/accessforge/connection', json={'url': 'https://accessforge.example'}).status_code == 200
    credentials = {} if use_token else {'username': 'teacher@pam', 'password': 'proxmox-password'}
    headers = ({'Authorization': 'PVEAPIToken=root@pam!refresh=example'} if use_token
               else {'X-AccessForge-Proxmox-Ticket': 'refresh-ticket'})
    payload = {'usage': {'101': {'to_vm': {'used': 20}}}, 'cluster': {'host': 'pve.example', 'port': 8443}}
    with requests.Session() as session:
        session.cookies.set('PVEAuthCookie', 'refresh-ticket')
        with patch('app.account_checkout.ProxmoxClient._ensure_session', return_value=session), \
             patch('app.account_checkout.requests.request', return_value=reply(payload)) as remote:
            result = client.post('/api/projects/lab/accessforge/clipboard/usage', json={'vmids': [101, 101], **credentials})
    assert result.status_code == 200 and result.json['usage']['101']['to_vm']['used'] == 20
    assert remote.call_args.args == ('POST', 'https://accessforge.example/api/admin/clipboard/usage')
    assert remote.call_args.kwargs['headers'] == headers
    assert 'auth' not in remote.call_args.kwargs
    assert remote.call_args.kwargs['json'] == {'vmids': [101], 'cluster': {'host': 'pve.example', 'port': 8443}}


def test_usage_can_fall_back_to_a_saved_connection_with_older_accessforge(checkout):
    app, client, project = checkout
    project.proxmox_url = 'https://pve.example'
    project.proxmox_api_token = 'root@pam!refresh=example'
    ProjectStore(app.config['DATA_DIR']).upsert(project)
    connect(client)
    payload = {'usage': {}, 'cluster': {'host': 'pve.example', 'port': 8006}}
    with patch('app.account_checkout.requests.request', side_effect=[reply({}, 405), reply(payload)]) as remote:
        assert client.post('/api/projects/lab/accessforge/clipboard/usage', json={'vmids': [101]}).status_code == 200
    assert [call.args[0] for call in remote.call_args_list] == ['POST', 'GET']
    assert remote.call_args.kwargs['auth'] == ('root@pam', 'admin-password')


def test_usage_can_use_vm_manager_password_with_older_accessforge(checkout):
    app, client, project = checkout
    project.proxmox_url = 'https://pve.example'
    ProjectStore(app.config['DATA_DIR']).upsert(project)
    assert client.patch('/api/projects/lab/accessforge/connection', json={'url': 'https://accessforge.example'}).status_code == 200
    payload = {'usage': {'101': {'to_vm': {'used': 3}}},
               'cluster': {'host': 'pve.example', 'port': 8006}}
    with requests.Session() as session:
        session.cookies.set('PVEAuthCookie', 'refresh-ticket')
        with patch('app.account_checkout.ProxmoxClient._ensure_session', return_value=session), \
             patch('app.account_checkout.requests.request', side_effect=[reply({}, 405), reply(payload)]) as remote:
            result = client.post('/api/projects/lab/accessforge/clipboard/usage', json={
                'vmids': [101], 'username': 'teacher@pam', 'password': 'proxmox-password'})
    assert result.status_code == 200 and result.json['usage']['101']['to_vm']['used'] == 3
    assert [call.args[0] for call in remote.call_args_list] == ['POST', 'GET']
    assert remote.call_args.kwargs['auth'] == ('teacher@pam', 'proxmox-password')


def test_usage_reports_the_missing_project_url_or_proxmox_login(checkout):
    app, client, project = checkout
    project.proxmox_url = 'https://pve.example'
    ProjectStore(app.config['DATA_DIR']).upsert(project)
    route = '/api/projects/lab/accessforge/clipboard/usage'
    query = {'vmids': [101]}
    with patch('app.account_checkout.requests.request') as remote:
        assert client.post(route, json=query).json['code'] == 'accessforge_url_required'
        assert client.patch('/api/projects/lab/accessforge/connection', json={'url': 'https://accessforge.example'}).status_code == 200
        assert client.post(route, json=query).json['code'] == 'proxmox_login_required'
        remote.assert_not_called()


def test_clipboard_connection_does_not_require_account_checkout_enabled(checkout):
    _, client, _ = checkout
    responses = [reply({'error': 'Account checkout is disabled on this AccessForge server.'}, 404),
                 reply({'service': 'AccessForge', 'clipboard_api': 1, 'administrator': 'root@pam'})]
    with patch('app.account_checkout.requests.request', side_effect=responses) as remote:
        result = client.post('/api/projects/lab/accessforge/connection', json={
            'url': 'https://accessforge.example', 'username': 'root@pam', 'password': 'admin-password'})
    assert result.status_code == 200 and result.json['connected']
    assert remote.call_args.args[1].endswith('/api/admin/clipboard/status')
