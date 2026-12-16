# Files & Docs Skill Playbook
- All file operations are jailed to `Desktop`, `Documents`, `Downloads`, and the workspace.
- Sensitive paths (`.env`, `.env.*`, `.master.key`, `vault.json`, `*.pem`, `*.key`, `*.keystore`, `*.jks`, `.git/`) and system paths (`C:\Windows`, `Program Files`) are strictly refused.
- `files_read` supports `.pdf` (via `pypdf`) and text files, and automatically redacts secrets via `guard.redact`.
- `files_trash` is `high` risk and moves items to the OS Recycle Bin via `send2trash`; never use permanent delete commands.
- `files_organize_downloads` defaults to `dry_run=true` — preview the move plan before running with `dry_run=false`.
