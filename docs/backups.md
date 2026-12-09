# Backup Strategy

## Tool: Duplicati
We use [Duplicati](../stacks/duplicati/compose.yaml) to create daily encrypted, deduplicated snapshots of our Docker stacks and Ubuntu Server host configuration.

### Scheduled Jobs (Daily at 04:00 AM PST)

1. **Docker Backup**
   - **Sources:**
     - `/source/opt_stacks` (`/opt/stacks:ro`) â€” all active Docker Compose stacks, configurations, and application databases
     - `/source/docker_stacks` (`/home/steve/docker:ro`) â€” legacy Docker files
   - **Target:** `/backups/Docker Backup` on the Synology NAS

2. **System Recovery**
   - **Sources:**
     - `/source/host_etc` (`/etc:ro`) â€” Ubuntu system configuration files
     - `/source/host_home` (`/home:ro`) â€” user configs, SSH keys, scripts, `package_list.txt`, and `my_crontab_backup.txt` (generated nightly at 03:00 AM via cron)
     - `/source/host_usr_local_bin` (`/usr/local/bin:ro`) â€” locally installed host binaries
   - **Exclusions:** Heavy re-downloadable/temporary folders (`.ollama/`, `backups/`, `.vscode-server/`, `ollama-intel/`, `.trivy/`, `.npm/`, `.cache/`, `docker/`), lockfiles (`*.lock`), and root-only system secret files unreadable by UID `1000`.
   - **Target:** `/backups/System` on the Synology NAS

### Destination / Target
- **Synology NAS (`10.0.0.100`)** mounted via NFSv4 at `/mnt/synology/backups/Elitedesk` (`/backups` inside the Duplicati container).

### Restore Procedure
1. Deploy the `duplicati` stack (`stacks/duplicati/compose.yaml`) with the Synology NFS mount and encryption passphrase.
2. In the Duplicati Web UI (`:8200`), choose **Restore â†’ Direct restore from backup files**.
3. Point to `/backups/Docker Backup` or `/backups/System`, supply the passphrase, and restore the target snapshot.
