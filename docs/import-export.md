# Import / Export

DeployForge supports exporting Projects to a ZIP bundle and importing them back later.

## Export

- Export a single project from the project card in the UI, or via the API.
- Exports include the complete project configuration in `project.json`, including
  startup, stored, and validation commands for every VM.
- Project materials are included under `materials/<project_id>/`.
- Uploaded notification audio is included both in the project manifest for
  backward compatibility and as files under `audio/` with `audio/manifest.json`.
- Proxmox VM backup exports include the same configuration, materials, and audio
  content in addition to files under `backups/`.
- Backup downloads stream over the existing authenticated SSH connection with a
  16 MiB receive window and bounded buffers. SFTP is used only to discover files
  and sizes. Each completed file logs its average transfer rate in MiB/s.
- Already compressed Proxmox backups (`.zst`, `.gz`, `.lzo`) are stored in the ZIP
  without another compression pass; configuration and logs are compressed normally.
- Downloads verify the remote command's exit status and the expected byte count
  before accepting a file. Failed or cancelled transfers remove partial local
  files. Failed transfers leave remote backups in place.
- After writing the ZIP, export verifies its members and checks that every VM has
  a backup archive and every selected project material is present. Missing files
  mark the export incomplete. The progress dialog and Exports page offer a retry
  that runs only missing VM backups and reuses backups already downloaded.

See also: `docs/api.md`.

## Import

### What’s inside an import ZIP

- `project.json` with `schemaVersion: 1`
- Optional materials under `materials/…`
- Optional notification audio under `audio/…` with `audio/manifest.json`
- Optional Proxmox backups under `backups/<vm_name>/...` when VM restore is included

Import restores all persisted project and VM configuration fields. Audio can be
restored from embedded data URLs or reconstructed from the audio files in the ZIP.

### UI options

The Import Options dialog controls what is applied:

- **Credentials**: include credentials from the bundle.
- **VMs**:
  - When enabled, import includes VM config and can optionally restore VM backups to Proxmox. Restored VMs use the new IDs allocated by the target Proxmox cluster.
  - When disabled, VM configuration is imported without VMIDs.
  - VMIDs from the export are never reused as target VMIDs.
- **Import VMs as templates**:
  - Only applies when importing VMs.
  - After each VM restore, DeployForge will attempt to run `qm template <vmid>` on the target Proxmox node (best-effort).

### Legacy vs async import endpoints

- Legacy (sync): `POST /api/projects/import`
- Async (VM restore flow): `POST /api/projects/import/start` then poll `GET /api/projects/import/status?id=...`

The UI will automatically use the async flow when VM restore is requested.

### Proxmox VM restore

When VM restore is enabled, the UI prompts for Proxmox API + SSH details and the server will:

- Upload the backup archive(s) to the Proxmox node over SFTP
- Run `qmrestore ...` to restore each VM
- Apply `bridge-ageing 0` to both `/etc/network/interfaces` and `/etc/network/interfaces.new` (best-effort, logged)
- Optionally convert restored VMs to templates (`qm template <vmid>`) when requested

## Upload size limits

- By default, the app is configured to allow very large imports.
- If you want a cap when running with Waitress, set `WAITRESS_MAX_REQUEST_BODY` to a positive byte value.

See: `docs/configuration.md`.
