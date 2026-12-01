# Security and privacy

AI Time Guard is local-first. The report server binds to `127.0.0.1`, and local
usage history, configuration, and logs stay under `~/.ai-time-guard/`.

Opt-in sync uploads AES-256-GCM encrypted snapshots to a folder or private
GitHub repository the user selects. The encryption key is derived locally
from the sync passphrase with PBKDF2-SHA256. Connection credentials and the
sync passphrase are stored in the local `sync-credentials.json` file with
permissions limited to the current user (0600). The dashboard never returns
these secrets. GitHub receives an opaque random device ID in each filename
and retains encrypted versions in Git history. Camera images, diagnostic
traces, local runtime state, and log files are absent from snapshots.

The app records durations and detected tool names. It does not record prompt
content, source code, keystrokes, or window contents. On macOS, process and
frontmost-app detection may require Accessibility permission.

The local API has no authentication. Do not expose port `19527` through a
reverse proxy, port-forward, tunnel, or public network interface. The sync API
checks the loopback Host and requires a same-origin JSON request for changes.

To report a vulnerability, open a private GitHub security advisory in this
repository. Please do not include personal usage history in a public issue.
