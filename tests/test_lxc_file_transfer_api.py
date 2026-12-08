import base64
import io
import json
import shlex
import tarfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from app import create_app
from app.routes.api import _guest_push_metadata_commands, _proxmox_ssh_username
from app.storage.projects import Project, VMConfig


class _StoreStub:
    def __init__(self, project):
        self.project = project

    def get(self, pid):
        return self.project if pid == self.project.id else None


class _Channel:
    def __init__(self, code=0):
        self.code = code

    def recv_exit_status(self):
        return self.code


class _Stream(io.BytesIO):
    def __init__(self, data=b'', code=0):
        super().__init__(data)
        self.channel = _Channel(code)

    def readline(self, *args):
        # Match Paramiko's default: text lines, but binary read() for archives.
        return super().readline(*args).decode('utf-8')


class _Sftp:
    def __init__(self):
        self.uploads = {}
        self.removed = []
        self.helpers = {}
        self.helper_programs = []

    def open(self, path, mode):
        assert path.endswith('.py') and mode == 'wx'
        content = io.BytesIO()
        original_close = content.close
        def close():
            self.helpers[path] = content.getvalue()
            self.helper_programs.append(content.getvalue().decode('utf-8'))
            original_close()
        content.close = close
        return content

    def chmod(self, path, mode):
        assert path.endswith('.py') and mode == 0o600

    def putfo(self, stream, remote_path, file_size=None, callback=None):
        self.uploads[remote_path] = stream.read()
        if callback:
            callback(len(self.uploads[remote_path]), file_size)

    def remove(self, remote_path):
        if remote_path.endswith('.py'):
            self.helpers.pop(remote_path, None)
            return
        self.removed.append(remote_path)

    def close(self):
        pass


class _Ssh:
    def __init__(self, stdout=b'', stderr=b'', code=0):
        self.stdout = stdout
        self.stderr = stderr
        self.code = code
        self.commands = []
        self.sftp = _Sftp()
        self.closed = False

    def open_sftp(self):
        return self.sftp

    def exec_command(self, command, timeout=None):
        self.commands.append(command)
        output = (f'TRANSFER_SIZE={len(self.stdout)}\n'.encode() + self.stdout) if 'TRANSFER_SIZE=' in command else self.stdout
        return io.BytesIO(), _Stream(output, self.code), io.BytesIO(self.stderr)

    def close(self):
        self.closed = True


def _tar_bytes(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w') as archive:
        for path, content in entries.items():
            info = tarfile.TarInfo(path)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return output.getvalue()


class LxcFileTransferApiTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()
        self.project = Project(
            id='lxc-project',
            name='LXC Project',
            tag='-lab-',
            proxmox_url='https://node1:8006',
            vms=[VMConfig(name='alpha', vm_type='lxc')],
        )
        self.target_name = 'alpha-lab-1'
        self.payload = {
            'username': 'jcacosta@pam',
            'password': 'secret',
            'baseUrl': self.project.proxmox_url,
            'targets': [{'index': 1, 'name': self.target_name}],
        }

    def _mapped(self, vm_type='lxc'):
        return [{
            'index': 1,
            'name': self.target_name,
            'vmid': 101,
            'node': 'node1',
            'type': vm_type,
        }]

    def test_guest_actions_parallel_limit_and_transfer_integrity(self):
        from contextlib import ExitStack
        import threading
        import time

        for action in ('push', 'pull', 'delete'):
            for transport in ('qemu', 'lxc'):
                for limit in (1, 2):
                    with self.subTest(action=action, transport=transport, limit=limit), ExitStack() as stack:
                        self.project.proxmox_max_create_jobs = limit
                        mapped = [{
                            'index': i, 'name': f'guest-{i}', 'vmid': 100 + i,
                            'node': str(i), 'type': transport,
                        } for i in range(1, 5)]
                        lock = threading.Lock()
                        overlap = threading.Event()
                        active = peak = 0
                        seen = []
                        connections = []

                        def execute(entry, stream=None):
                            nonlocal active, peak
                            with lock:
                                active += 1
                                peak = max(peak, active)
                                if active == limit:
                                    overlap.set()
                            try:
                                self.assertTrue(overlap.wait(2), 'Guest operations did not overlap')
                                time.sleep(0.01)
                                if stream is not None:
                                    # Interleave reads to detect shared file offsets.
                                    stream.seek(0)
                                    data = stream.read(512)
                                    time.sleep(0.01)
                                    data += stream.read()
                                    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                                        self.assertEqual(archive.extractfile('payload.txt').read(), b'payload-content')
                                with lock:
                                    seen.append(entry['index'])
                                if entry['index'] == 3:
                                    raise RuntimeError('guest unavailable')
                                return _tar_bytes({'output.txt': f"guest {entry['index']}".encode()})
                            finally:
                                with lock:
                                    active -= 1

                        def connect(host, *args):
                            ssh = _Ssh()
                            ssh.entry = mapped[int(host) - 1]
                            if action == 'push':
                                ssh.sftp.putfo = lambda stream, *args, **kwargs: execute(ssh.entry, stream)
                            connections.append(ssh)
                            return ssh

                        def ssh_exec(ssh, *args, **kwargs):
                            if action == 'delete':
                                execute(ssh.entry)
                            return 0, '', ''

                        stack.enter_context(patch('app.routes.api._block_when_remote', return_value=None))
                        stack.enter_context(patch('app.routes.api._guest_transfer_context', return_value=(
                            self.project, MagicMock(), self.project.proxmox_url, 'secret', mapped, [], [],
                        )))
                        stack.enter_context(patch('app.routes.api._lxc_transfer_ssh_host', side_effect=lambda proj, url, node: node))
                        stack.enter_context(patch('app.routes.api._ssh_connect', side_effect=connect))
                        stack.enter_context(patch('app.routes.api._ssh_exec_result', side_effect=ssh_exec))
                        stack.enter_context(patch('app.routes.api._ssh_run_cmd', side_effect=lambda ssh, *args, **kwargs: (
                            _Stream(b'TRANSFER_SIZE=10240\n' + execute(ssh.entry)), io.BytesIO(),
                        )))
                        stack.enter_context(patch('app.routes.api._push_tar_through_guest_agent', side_effect=lambda client, entry, stream, *args: execute(entry, stream)))
                        stack.enter_context(patch('app.routes.api._pull_tar_through_guest_agent', side_effect=lambda client, entry, paths: io.BytesIO(execute(entry))))
                        stack.enter_context(patch('app.routes.api._ensure_linux_qemu_guest'))
                        stack.enter_context(patch('app.routes.api._guest_agent_exec_checked', side_effect=lambda client, entry, *args, **kwargs: execute(entry)))
                        url = f'/api/projects/{self.project.id}/instances/actions/guest_{action}'
                        if action == 'push':
                            response = self.client.post(url, data={
                                'payload': json.dumps({**self.payload, 'destination': '/opt', 'relativePaths': ['payload.txt']}),
                                'files': (io.BytesIO(b'payload-content'), 'payload.txt'),
                            }, content_type='multipart/form-data')
                        else:
                            response = self.client.post(url, json={
                                **self.payload, 'paths': ['/output.txt'], 'path': '/output.txt',
                                'selectionType': 'file', 'confirmed': True,
                            })
                        self.assertEqual(response.status_code, 200)
                        body = response.get_json()
                        self.assertEqual(peak, limit)
                        self.assertEqual(sorted(seen), [1, 2, 3, 4])
                        key = {'push': 'pushed', 'pull': 'pulled', 'delete': 'removed_guest_paths'}[action]
                        self.assertEqual([entry['index'] for entry in body[key]], [1, 2, 4])
                        self.assertEqual(len(body['errors']), 1)
                        self.assertEqual(body['errors'][0]['index'], 3)
                        self.assertTrue(all(ssh.closed for ssh in connections))
                        if action == 'pull':
                            self.assertTrue(body['outputs_zip']['auto_download'])
                            with zipfile.ZipFile(io.BytesIO(base64.b64decode(body['outputs_zip']['base64']))) as archive:
                                self.assertIsNone(archive.testzip())
                                summary = json.loads(archive.read('summary.json'))
                                self.assertEqual(summary['errors'], body['errors'])
                                self.assertEqual(summary['pulled'], body['pulled'])
                                self.assertIn('[ERROR]', archive.read('summary.txt').decode())
                                for i in (1, 2, 4):
                                    self.assertEqual(archive.read(f'guest-{i}-{100+i}/output.txt'), f'guest {i}'.encode())

    def test_proxmox_ssh_username_strips_realm_and_honors_override(self):
        self.assertEqual(_proxmox_ssh_username(self.project, 'jcacosta@pam'), 'jcacosta')
        self.project.proxmox_ssh_user = 'automation'
        self.assertEqual(_proxmox_ssh_username(self.project, 'jcacosta@pam'), 'automation')
        self.project.proxmox_ssh_user = ''
        self.assertEqual(_proxmox_ssh_username(self.project, None), 'root')

    def test_push_preserves_folder_paths_and_reports_success(self):
        ssh = _Ssh()
        payload = {
            **self.payload,
            'destination': '/opt/new/parent/scenario files',
            'relativePaths': ['bundle/a.txt', 'bundle/nested/deeper/b.txt'],
            'selectionType': 'folder',
        }
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh) as ssh_connect:
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_push',
                data={
                    'payload': json.dumps(payload),
                    'files': [
                        (io.BytesIO(b'alpha'), 'a.txt'),
                        (io.BytesIO(b'beta'), 'b.txt'),
                    ],
                },
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(len(body['pushed']), 1)
        self.assertEqual(body['pushed'][0]['file_count'], 2)
        self.assertEqual(body['pushed'][0]['selection_type'], 'folder')
        self.assertFalse(body['errors'])
        ssh_connect.assert_called_once_with('node1', 22, 'jcacosta', 'secret')
        self.assertTrue(ssh.commands[0].startswith("sudo -S -p '' sh -c "))
        self.assertIn('pct exec 101', ssh.commands[0])
        self.assertIn('/opt/new/parent/scenario files', ssh.commands[0])
        uploaded = next(iter(ssh.sftp.uploads.values()))
        with tarfile.open(fileobj=io.BytesIO(uploaded), mode='r:') as archive:
            self.assertEqual(archive.getnames(), ['bundle', 'bundle/nested', 'bundle/nested/deeper', 'bundle/a.txt', 'bundle/nested/deeper/b.txt'])
            self.assertEqual(archive.extractfile('bundle/a.txt').read(), b'alpha')
            self.assertEqual(archive.extractfile('bundle/nested/deeper/b.txt').read(), b'beta')
        self.assertIn('mkdir -p', ssh.commands[0])
        self.assertIn('rm -rf', ssh.commands[0])
        self.assertIn('mkdir -p -- /opt/new', ssh.commands[0])
        self.assertIn('mkdir -p -- /opt/new/parent', ssh.commands[0])
        self.assertIn('/opt/new/parent/scenario files', ssh.commands[0])
        self.assertIn('tar --overwrite -xpf', ssh.commands[0])
        self.assertEqual(len(ssh.sftp.removed), 1)
        self.assertTrue(ssh.closed)

    def test_mixed_batch_stages_once_per_node_and_retains_archive_after_guest_failure(self):
        mapped = [
            {'index': i, 'name': f'guest-{i}', 'vmid': 100 + i,
             'node': 'node1' if i < 4 else 'node2', 'type': 'qemu' if i == 2 else 'lxc'}
            for i in range(1, 5)
        ]
        connections = {}
        def connect(host, *args):
            ssh = _Ssh()
            connections.setdefault(host, []).append(ssh)
            return ssh
        def execute(ssh, command, **kwargs):
            self.assertFalse(ssh.sftp.removed, 'Archive removed before batch finished')
            ssh.commands.append(command)
            return (1, '', 'guest failed') if 'pct exec 101' in command else (0, '', '')
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._guest_transfer_context', return_value=(
                    self.project, MagicMock(), self.project.proxmox_url, 'secret', mapped, [], [])), \
                patch('app.routes.api._lxc_transfer_ssh_host', side_effect=lambda p, u, n: n), \
                patch('app.routes.api._ensure_linux_qemu_guest'), \
                patch('app.routes.api._ssh_connect', side_effect=connect), \
                patch('app.routes.api._ssh_exec_result', side_effect=execute), \
                patch('app.routes.api._push_tar_through_guest_agent') as direct:
            response = self.client.post(f'/api/projects/{self.project.id}/instances/actions/guest_push', data={
                'payload': json.dumps({**self.payload, 'destination': '/models', 'relativePaths': ['model.gguf']}),
                'files': (io.BytesIO(b'GGUF'), 'model.gguf'),
            })
        body = response.get_json()
        self.assertEqual([r['index'] for r in body['pushed']], [2, 3, 4])
        self.assertEqual([r['index'] for r in body['errors']], [1])
        self.assertEqual(body['pushed'][0]['transfer_method'], 'qm-over-ssh')
        direct.assert_not_called()
        self.assertEqual(len(connections), 2)
        for clients in connections.values():
            self.assertEqual(sum(len(ssh.sftp.uploads) for ssh in clients), 1)
            self.assertEqual(sum(len(ssh.sftp.removed) for ssh in clients), 1)
            self.assertTrue(all(ssh.closed for ssh in clients))

    def test_same_host_push_obeys_max_jobs_without_duplicate_uploads(self):
        import threading
        import time
        for transport in ('lxc', 'qemu', 'mixed'):
            for limit in (1, 2, 3):
                with self.subTest(transport=transport, limit=limit):
                    self.project.proxmox_max_create_jobs = limit
                    mapped = [dict(self._mapped()[0], index=i, vmid=100+i,
                                   type=('qemu' if i % 2 else 'lxc') if transport == 'mixed' else transport)
                              for i in range(1, 7)]
                    lock = threading.Lock()
                    overlap = threading.Event()
                    staged = threading.Event()
                    active = peak = upload_count = 0
                    clients = []
                    consumed = []

                    def connect(*args):
                        ssh = _Ssh()
                        original_put = ssh.sftp.putfo
                        def upload(*args, **kwargs):
                            nonlocal upload_count
                            time.sleep(.02)  # Let other workers reach the staging lock.
                            original_put(*args, **kwargs)
                            with lock:
                                upload_count += 1
                            staged.set()
                        ssh.sftp.putfo = upload
                        with lock:
                            clients.append(ssh)
                        return ssh

                    def copy(ssh, identity):
                        nonlocal active, peak
                        self.assertTrue(staged.is_set())
                        with lock:
                            active += 1
                            peak = max(peak, active)
                            if active == limit:
                                overlap.set()
                        try:
                            self.assertTrue(overlap.wait(2), 'Copies on the same host did not overlap')
                            time.sleep(.02)
                            self.assertFalse(any(client.sftp.removed for client in clients))
                            consumed.append(identity)
                            if identity == 103:
                                raise RuntimeError('guest copy failed')
                        finally:
                            with lock:
                                active -= 1

                    def execute(ssh, command, **kwargs):
                        import re
                        copy(ssh, int(re.search(r'pct exec (\d+)', command).group(1)))
                        return 0, '', ''

                    with patch('app.routes.api._block_when_remote', return_value=None), \
                            patch('app.routes.api._guest_transfer_context', return_value=(
                                self.project, MagicMock(), self.project.proxmox_url, 'secret', mapped, [], [])), \
                            patch('app.routes.api._ensure_linux_qemu_guest'), \
                            patch('app.routes.api._ssh_connect', side_effect=connect), \
                            patch('app.routes.api._ssh_exec_result', side_effect=execute), \
                            patch('app.routes.api._push_staged_tar_to_qemu', side_effect=lambda ssh, entry, *args: copy(ssh, entry['vmid'])):
                        response = self.client.post(f'/api/projects/{self.project.id}/instances/actions/guest_push', data={
                            'payload': json.dumps({**self.payload, 'destination': '/models', 'relativePaths': ['model.gguf']}),
                            'files': (io.BytesIO(b'GGUF'), 'model.gguf'),
                        })
                    body = response.get_json()
                    self.assertEqual(peak, limit)
                    self.assertEqual(upload_count, 1)
                    self.assertEqual(len(clients), limit)
                    self.assertEqual(sorted(consumed), list(range(101, 107)))
                    self.assertEqual(len(body['pushed']), 5)
                    self.assertEqual([entry['vmid'] for entry in body['errors']], [103])
                    self.assertEqual(sum(len(client.sftp.removed) for client in clients), 1)
                    self.assertTrue(all(client.closed for client in clients))

    def test_batch_staging_failure_is_not_reuploaded_for_each_guest(self):
        ssh = _Ssh()
        ssh.sftp.putfo = MagicMock(side_effect=OSError('No space left'))
        mapped = [dict(self._mapped()[0], index=i, vmid=100+i) for i in range(1, 4)]
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._guest_transfer_context', return_value=(
                    self.project, MagicMock(), self.project.proxmox_url, 'secret', mapped, [], [])), \
                patch('app.routes.api._ssh_connect', return_value=ssh):
            response = self.client.post(f'/api/projects/{self.project.id}/instances/actions/guest_push', data={
                'payload': json.dumps({**self.payload, 'destination': '/models', 'relativePaths': ['model.gguf']}),
                'files': (io.BytesIO(b'GGUF'), 'model.gguf'),
            })
        self.assertEqual(len(response.get_json()['errors']), 3)
        ssh.sftp.putfo.assert_called_once()
        self.assertEqual(len(ssh.sftp.removed), 1)
        self.assertTrue(ssh.closed)

    def test_push_applies_metadata_after_extract_for_both_transports(self):
        for guest_type, owner, permissions in [('lxc', 'www-data', '0640'), ('qemu', '1000', '4755')]:
            with self.subTest(guest_type=guest_type):
                ssh = _Ssh()
                prox = MagicMock()
                prox.get_qemu_config.return_value = {'ostype': 'l26'}
                prox.agent_exec.return_value = {'exitcode': 0}
                payload = {
                    **self.payload, 'destination': '/srv/scenario files',
                    'relativePaths': ["bundle/a 'quoted'.txt", 'bundle/nested/b.txt'],
                    'selectionType': 'folder', 'ownerOnRemote': f' {owner} ',
                    'filePermissions': f' {permissions} ',
                }
                with patch('app.routes.api._block_when_remote', return_value=None), \
                        patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                        patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(guest_type), [], [])), \
                        patch('app.routes.api.ProxmoxClient', return_value=prox), \
                        patch('app.routes.api._ssh_connect', return_value=ssh):
                    response = self.client.post(
                        f'/api/projects/{self.project.id}/instances/actions/guest_push',
                        data={'payload': json.dumps(payload), 'files': [
                            (io.BytesIO(b'alpha'), 'a.txt'), (io.BytesIO(b'beta'), 'b.txt'),
                        ]}, content_type='multipart/form-data',
                    )
                body = response.get_json()
                self.assertEqual(response.status_code, 200)
                self.assertFalse(body['errors'])
                self.assertEqual(body['pushed'][0]['owner_on_remote'], owner)
                self.assertEqual(body['pushed'][0]['file_permissions'], permissions)
                if guest_type == 'qemu':
                    commands = ssh.commands + [call.kwargs['command'][-1] for call in prox.agent_exec.call_args_list]
                    # Extraction now lives in the staged helper, launched
                    # before the later guest-agent metadata commands.
                    self.assertEqual(len(ssh.sftp.helper_programs), 1)
                    commands[0] = ssh.sftp.helper_programs[0]
                else:
                    # Unwrap the sudo/pct shell argument for exact path checks.
                    commands = [shlex.split(command)[-1] for command in ssh.commands]
                    self.assertEqual(len(ssh.sftp.removed), 1)
                chown_index = next(i for i, cmd in enumerate(commands) if cmd.startswith('chown '))
                chmod_index = next(i for i, cmd in enumerate(commands) if cmd.startswith('chmod '))
                self.assertTrue(any('tar --overwrite -xpf' in cmd for cmd in commands[:chown_index]))
                self.assertTrue(any(f'chown -- {owner} ' in cmd for cmd in commands[:chown_index]))
                self.assertGreater(chmod_index, chown_index)
                files = [f"/srv/scenario files/{path}" for path in payload['relativePaths']]
                self.assertEqual(shlex.split(commands[chown_index]), [
                    'chown', '--', owner, '/srv/scenario files/bundle', '/srv/scenario files/bundle/nested', *files,
                ])
                self.assertEqual(shlex.split(commands[chmod_index]), ['chmod', '--', permissions, *files])

    def test_push_rejects_invalid_metadata_before_connecting(self):
        for field, values in {
            'ownerOnRemote': ['-R', 'root; touch /tmp/injected', 'root:root', {}, None],
            'filePermissions': ['888', '64', '10000', 'u+rwx', '644;id', 644, None],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), \
                        patch('app.routes.api._block_when_remote', return_value=None), \
                        patch('app.routes.api._guest_transfer_context') as context:
                    response = self.client.post(
                        f'/api/projects/{self.project.id}/instances/actions/guest_push',
                        data={'payload': json.dumps({**self.payload, 'destination': '/opt', field: value}),
                              'files': (io.BytesIO(b'data'), 'file.txt')},
                        content_type='multipart/form-data',
                    )
                    self.assertEqual(response.status_code, 400)
                    context.assert_not_called()

    def test_push_reports_metadata_failure_without_claiming_success(self):
        for guest_type in ('lxc', 'qemu'):
            with self.subTest(guest_type=guest_type):
                ssh = _Ssh()
                prox = MagicMock()
                prox.get_qemu_config.return_value = {'ostype': 'l26'}
                prox.agent_exec.side_effect = lambda **kwargs: (
                    {'exitcode': 1, 'stderr': 'chown: invalid user'}
                    if kwargs['command'][-1].startswith('chown ') else {'exitcode': 0}
                )
                with patch('app.routes.api._block_when_remote', return_value=None), \
                        patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                        patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(guest_type), [], [])), \
                        patch('app.routes.api.ProxmoxClient', return_value=prox), \
                        patch('app.routes.api._ssh_connect', return_value=ssh), \
                        patch('app.routes.api._ssh_exec_result', side_effect=[(0, b'', ''), (1, b'', 'chown: invalid user')]):
                    response = self.client.post(
                        f'/api/projects/{self.project.id}/instances/actions/guest_push',
                        data={'payload': json.dumps({**self.payload, 'destination': '/opt',
                              'ownerOnRemote': 'missing-user', 'filePermissions': '600'}),
                              'files': (io.BytesIO(b'data'), 'file.txt')},
                        content_type='multipart/form-data',
                    )
                body = response.get_json()
                self.assertFalse(body['pushed'])
                self.assertIn('files uploaded, but setting remote ownership or permissions failed', body['errors'][0]['reason'])
                self.assertIn("Guest owner 'missing-user' does not exist in this guest", body['errors'][0]['reason'])
                if guest_type == 'lxc':
                    self.assertEqual(len(ssh.sftp.removed), 1)
                    self.assertTrue(ssh.closed)

    def test_metadata_commands_bound_large_folder_arguments_and_allow_independent_options(self):
        paths = [f'bundle/{i:05d}-file.txt' for i in range(1000)]
        commands = _guest_push_metadata_commands('/opt', paths, {'bundle'}, '', '000')
        self.assertGreater(len(commands), 1)
        self.assertTrue(all(len(cmd.encode('utf-8')) <= 8192 for cmd in commands))
        self.assertEqual([path for cmd in commands for path in shlex.split(cmd)[3:]], [f'/opt/{p}' for p in paths])
        self.assertEqual(_guest_push_metadata_commands('/opt', paths, {'bundle'}, '', ''), [])
        owner_only = _guest_push_metadata_commands('/opt', ['a.txt'], set(), 'root', '')
        self.assertEqual(owner_only, ['chown -- root /opt/a.txt'])

    def test_folder_push_accepts_dedicated_multipart_destination(self):
        ssh = _Ssh()
        payload = {
            **self.payload,
            'relativePaths': ['bundle/a.txt'],
            'selectionType': 'folder',
        }
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_push',
                data={
                    'payload': json.dumps(payload),
                    'destination': '/srv/new/folder',
                    'files': (io.BytesIO(b'alpha'), 'a.txt'),
                },
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        self.assertEqual(body['pushed'][0]['destination'], '/srv/new/folder')
        self.assertIn('/srv/new/folder', ssh.commands[0])

    def test_folder_push_accepts_safari_query_destination_fallback(self):
        ssh = _Ssh()
        payload = {
            **self.payload,
            'relativePaths': ['bundle/a.txt'],
            'selectionType': 'folder',
        }
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_push?destination=%2Fsrv%2Fsafari%20folder',
                data={
                    'payload': json.dumps(payload),
                    'files': (io.BytesIO(b'alpha'), 'a.txt'),
                },
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        self.assertEqual(body['pushed'][0]['destination'], '/srv/safari folder')
        self.assertIn('/srv/safari folder', ssh.commands[0])

    def test_push_rejects_relative_destination_and_path_traversal(self):
        for destination, relative_path, expected in [
            ('tmp/files', 'file.txt', 'Destination must be an absolute'),
            ('/tmp/files', '../file.txt', 'Invalid upload path'),
        ]:
            payload = {
                **self.payload,
                'destination': destination,
                'relativePaths': [relative_path],
            }
            with patch('app.routes.api._block_when_remote', return_value=None):
                response = self.client.post(
                    f'/api/projects/{self.project.id}/instances/actions/lxc_push',
                    data={
                        'payload': json.dumps(payload),
                        'files': (io.BytesIO(b'data'), 'file.txt'),
                    },
                    content_type='multipart/form-data',
                )
            self.assertEqual(response.status_code, 400)
            self.assertIn(expected, response.get_json()['error'])

    def test_push_rejects_payload_without_uploaded_content(self):
        with patch('app.routes.api._block_when_remote', return_value=None):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_push',
                data={'payload': json.dumps({**self.payload, 'destination': '/opt/scenario'})},
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn('Select at least one file or folder', response.get_json()['error'])

    def test_qemu_push_streams_archive_through_guest_agent_without_ssh(self):
        prox = MagicMock()
        prox.get_qemu_config.return_value = {'ostype': 'l26'}
        prox.agent_exec.return_value = {'exitcode': 0, 'stdout': '', 'stderr': ''}
        self.project.proxmox_api_token = 'token-id=secret'
        payload = {
            'baseUrl': self.project.proxmox_url,
            'targets': [{'index': 1, 'name': self.target_name}],
            'destination': '/opt/scenario',
            'relativePaths': ['bundle/a.txt'],
            'selectionType': 'folder',
        }
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped('qemu'), [], [])), \
                patch('app.routes.api.ProxmoxClient', return_value=prox), \
                patch('app.routes.api._ssh_connect') as ssh_connect:
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/guest_push',
                data={
                    'payload': json.dumps(payload),
                    'files': (io.BytesIO(b'alpha'), 'a.txt'),
                },
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        self.assertEqual(body['pushed'][0]['type'], 'qemu')
        self.assertEqual(body['pushed'][0]['transfer_method'], 'qemu-guest-agent')
        input_chunks = [
            call.kwargs['input_data'] for call in prox.agent_exec.call_args_list
            if call.kwargs.get('input_data')
        ]
        self.assertTrue(input_chunks)
        uploaded = b''.join(base64.b64decode(chunk) for chunk in input_chunks)
        with tarfile.open(fileobj=io.BytesIO(uploaded), mode='r:') as archive:
            self.assertEqual(archive.extractfile('bundle/a.txt').read(), b'alpha')
        ssh_connect.assert_not_called()

    def test_pull_zip_includes_assigned_username_in_guest_directory(self):
        self.project.credentials = [{'username': 'student/one'}]
        ssh = _Ssh(stdout=_tar_bytes({
            'etc/hosts': b'127.0.0.1 localhost\n',
            'var/log/app/output.log': b'ok\n',
        }))
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh) as ssh_connect:
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_pull',
                json={**self.payload, 'paths': '/etc/hosts\n/var/log/app'},
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(len(body['pulled']), 1)
        self.assertEqual(body['pulled'][0]['file_count'], 2)
        ssh_connect.assert_called_once_with('node1', 22, 'jcacosta', 'secret')
        self.assertTrue(ssh.commands[0].startswith("sudo -S -p '' pct exec 101"))
        archive_bytes = base64.b64decode(body['outputs_zip']['base64'])
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            names = set(archive.namelist())
            prefix = f'{self.target_name}-101_student_one'
            self.assertIn(f'{prefix}/', names)
            self.assertIn(f'{prefix}/etc/hosts', names)
            self.assertIn(f'{prefix}/var/log/app/output.log', names)
            self.assertEqual(archive.read(f'{prefix}/etc/hosts'), b'127.0.0.1 localhost\n')
            summary = json.loads(archive.read('summary.json'))
            self.assertEqual(summary['status'], 'completed')
            self.assertEqual(summary['paths'], ['/etc/hosts', '/var/log/app'])
            self.assertIn('[SUCCESS]', archive.read('summary.txt').decode())
        self.assertIn('pct exec 101 -- sh -c ', ssh.commands[0])
        self.assertIn('cd / && tar --exclude=', ssh.commands[0])
        self.assertIn('-- etc/hosts var/log/app', ssh.commands[0])

    def test_qemu_pull_reads_archive_in_chunks_through_guest_agent_without_ssh(self):
        self.project.credentials = [{'username': 'student/two'}]
        prox = MagicMock()
        prox.get_qemu_config.return_value = {'ostype': 'l26'}
        prox.agent_exec.return_value = {'exitcode': 0, 'stdout': '', 'stderr': ''}
        archive_bytes = _tar_bytes({'etc/hosts': b'127.0.0.1 localhost\n'})
        prox.agent_file_read.return_value = {
            'content': base64.b64encode(archive_bytes).decode('ascii'),
            'bytes-read': len(archive_bytes),
            'truncated': 0,
        }
        self.project.proxmox_api_token = 'token-id=secret'
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped('qemu'), [], [])), \
                patch('app.routes.api.ProxmoxClient', return_value=prox), \
                patch('app.routes.api._ssh_connect') as ssh_connect:
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/guest_pull',
                json={
                    'baseUrl': self.project.proxmox_url,
                    'targets': [{'index': 1, 'name': self.target_name}],
                    'paths': '/etc/hosts',
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        self.assertEqual(body['pulled'][0]['type'], 'qemu')
        self.assertEqual(body['pulled'][0]['transfer_method'], 'qemu-guest-agent')
        output = base64.b64decode(body['outputs_zip']['base64'])
        with zipfile.ZipFile(io.BytesIO(output)) as archive:
            self.assertEqual(
                archive.read(f'{self.target_name}-101_student_two/etc/hosts'),
                b'127.0.0.1 localhost\n',
            )
        prox.agent_file_read.assert_called_once()
        ssh_connect.assert_not_called()

    def test_qemu_pull_falls_back_to_legacy_proxmox_file_read(self):
        prox = MagicMock()
        prox.get_qemu_config.return_value = {'ostype': 'l26'}
        archive_bytes = _tar_bytes({'etc/hosts': b'legacy endpoint\n'})

        def exec_result(**kwargs):
            command = str((kwargs.get('command') or [''])[-1])
            if 'for part in' in command:
                return {'exitcode': 0, 'stdout': '/tmp/archive.b64.part.aa\n', 'stderr': ''}
            return {'exitcode': 0, 'stdout': '', 'stderr': ''}

        prox.agent_exec.side_effect = exec_result
        prox.agent_file_read.side_effect = [
            RuntimeError('Proxmox guest agent file-read error 400: Parameter verification failed'),
            {'content': base64.b64encode(archive_bytes).decode('ascii')},
        ]
        self.project.proxmox_api_token = 'token-id=secret'
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped('qemu'), [], [])), \
                patch('app.routes.api.ProxmoxClient', return_value=prox):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/guest_pull',
                json={
                    'baseUrl': self.project.proxmox_url,
                    'targets': [{'index': 1, 'name': self.target_name}],
                    'paths': '/etc/hosts',
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        output = base64.b64decode(body['outputs_zip']['base64'])
        with zipfile.ZipFile(io.BytesIO(output)) as archive:
            self.assertEqual(
                archive.read(f'{self.target_name}-101/etc/hosts'),
                b'legacy endpoint\n',
            )
        self.assertTrue(prox.agent_file_read.call_args_list[-1].kwargs['legacy'])

    def test_qemu_windows_guest_reports_clear_transfer_error(self):
        prox = MagicMock()
        prox.get_qemu_config.return_value = {'ostype': 'win11'}
        self.project.proxmox_api_token = 'token-id=secret'
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped('qemu'), [], [])), \
                patch('app.routes.api.ProxmoxClient', return_value=prox):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/guest_push',
                data={
                    'payload': json.dumps({
                        'baseUrl': self.project.proxmox_url,
                        'targets': [{'index': 1, 'name': self.target_name}],
                        'destination': '/opt/scenario',
                        'relativePaths': ['a.txt'],
                    }),
                    'files': (io.BytesIO(b'alpha'), 'a.txt'),
                },
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['pushed'])
        self.assertIn('supports Linux guests only', body['errors'][0]['reason'])

    def test_delete_file_uses_realm_stripped_ssh_user_and_sudo_pct(self):
        ssh = _Ssh()
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh) as ssh_connect:
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/guest_delete',
                json={
                    **self.payload,
                    'path': '/opt/scenario old/file.txt',
                    'selectionType': 'file',
                    'confirmed': True,
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        self.assertEqual(body['removed_guest_paths'][0]['path'], '/opt/scenario old/file.txt')
        self.assertEqual(body['removed_guest_paths'][0]['selection_type'], 'file')
        ssh_connect.assert_called_once_with('node1', 22, 'jcacosta', 'secret')
        self.assertTrue(ssh.commands[0].startswith("sudo -S -p '' pct exec 101"))
        self.assertIn('rm -f --', ssh.commands[0])
        self.assertIn('/opt/scenario old/file.txt', ssh.commands[0])
        self.assertNotIn('rm -rf', ssh.commands[0])

    def test_delete_folder_uses_qemu_guest_agent(self):
        prox = MagicMock()
        prox.get_qemu_config.return_value = {'ostype': 'l26'}
        prox.agent_exec.return_value = {'exitcode': 0, 'stdout': '', 'stderr': ''}
        self.project.proxmox_api_token = 'token-id=secret'
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped('qemu'), [], [])), \
                patch('app.routes.api.ProxmoxClient', return_value=prox), \
                patch('app.routes.api._ssh_connect') as ssh_connect:
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/guest_delete',
                json={
                    'baseUrl': self.project.proxmox_url,
                    'targets': [{'index': 1, 'name': self.target_name}],
                    'path': '/opt/old-folder',
                    'selectionType': 'folder',
                    'confirmed': True,
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        self.assertEqual(body['removed_guest_paths'][0]['type'], 'qemu')
        command = prox.agent_exec.call_args.kwargs['command'][-1]
        self.assertIn('rm -rf -- /opt/old-folder', command)
        self.assertIn('Guest path is not a folder', command)
        ssh_connect.assert_not_called()

    def test_delete_rejects_unconfirmed_or_unsafe_paths(self):
        cases = [
            ({'path': '/tmp/file', 'selectionType': 'file'}, 'cannot be undone'),
            ({'path': '/', 'selectionType': 'folder', 'confirmed': True}, 'root directory'),
            ({'path': 'tmp/file', 'selectionType': 'file', 'confirmed': True}, 'must be absolute'),
            ({'path': '/tmp/*.log', 'selectionType': 'file', 'confirmed': True}, 'literal'),
            ({'path': '/tmp/a\n/tmp/b', 'selectionType': 'file', 'confirmed': True}, 'exactly one'),
        ]
        for values, expected in cases:
            with self.subTest(values=values), patch('app.routes.api._block_when_remote', return_value=None):
                response = self.client.post(
                    f'/api/projects/{self.project.id}/instances/actions/guest_delete',
                    json={**self.payload, **values},
                )
            self.assertEqual(response.status_code, 400)
            self.assertIn(expected, response.get_json()['error'])

    def test_pull_expands_one_wildcard_pattern_per_line_and_quotes_literals(self):
        ssh = _Ssh(stdout=_tar_bytes({
            'var/log/app/one.log': b'one\n',
            'var/log/app/two.log': b'two\n',
        }))
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_pull',
                json={
                    **self.payload,
                    'paths': '/var/log/app/*.log\n/opt/folder with spaces/[0-9]?.txt',
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['errors'])
        self.assertEqual(body['pulled'][0]['paths'], [
            '/var/log/app/*.log',
            '/opt/folder with spaces/[0-9]?.txt',
        ])
        inner_command = shlex.split(ssh.commands[0])[-1]
        self.assertIn('var/log/app/*.log', inner_command)
        self.assertIn("'opt/folder with spaces/'[0-9]?.txt", inner_command)

    def test_pull_pattern_cannot_inject_shell_commands(self):
        ssh = _Ssh(stdout=_tar_bytes({'tmp/report.txt': b'ok'}))
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_pull',
                json={**self.payload, 'paths': '/tmp/*.txt; touch /tmp/injected'},
            )

        self.assertEqual(response.status_code, 200)
        inner_command = shlex.split(ssh.commands[0])[-1]
        inner_arguments = shlex.split(inner_command)
        path_index = inner_arguments.index('--', inner_arguments.index('tar')) + 1
        self.assertEqual(inner_arguments[path_index:path_index + 2], ['tmp/*.txt; touch /tmp/injected', '&&'])
        self.assertNotIn('touch', inner_arguments)

    def test_failed_pull_downloads_a_report_archive(self):
        ssh = _Ssh(stderr=b'file not found', code=2)
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped(), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect', return_value=ssh):
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_pull',
                json={**self.payload, 'paths': ['/missing']},
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['pulled'])
        self.assertEqual(len(body['errors']), 1)
        self.assertEqual(body['errors'][0]['name'], self.target_name)
        self.assertIn('file not found', body['errors'][0]['reason'])
        self.assertTrue(body['outputs_zip']['auto_download'])
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(body['outputs_zip']['base64']))) as archive:
            self.assertEqual(set(archive.namelist()), {'summary.txt', 'summary.json'})
            summary = json.loads(archive.read('summary.json'))
            self.assertEqual(summary['errors'], body['errors'])
            self.assertEqual(summary['status'], 'completed with errors')
            self.assertIn('file not found', archive.read('summary.txt').decode())

    def test_non_lxc_target_is_skipped_without_ssh(self):
        with patch('app.routes.api._block_when_remote', return_value=None), \
                patch('app.routes.api._store', return_value=_StoreStub(self.project)), \
                patch('app.routes.api._resolve_targets_to_vm_info', return_value=(self._mapped('qemu'), [], [])), \
                patch('app.routes.api.ProxmoxClient'), \
                patch('app.routes.api._ssh_connect') as ssh_connect:
            response = self.client.post(
                f'/api/projects/{self.project.id}/instances/actions/lxc_pull',
                json={**self.payload, 'paths': ['/etc/hosts']},
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertFalse(body['pulled'])
        self.assertEqual(body['skipped'][0]['reason'], 'not an LXC container')
        ssh_connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
