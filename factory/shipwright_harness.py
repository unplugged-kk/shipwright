# SPDX-License-Identifier: Apache-2.0
"""The supported Pi harness launch contract. No billing or isolation authority."""
import os


def arguments(binary, provider, model, extension, sessions, session_id, role_contract):
    return [
        binary, '--print', '--mode', 'json', '--provider', provider, '--model', model,
        '--no-tools', '--no-mcp', '--no-approve', '--no-context-files', '--no-skills',
        '--no-prompt-templates', '--no-extensions',
        *(['--extension', extension] if extension else []),
        # Offline disables catalogue refresh, not requests to the selected model.
        '--offline', '--session-dir', str(sessions), '--session-id', session_id,
        '--append-system-prompt', role_contract,
    ]


def child_environment(agent_dir, home):
    """Do not forward provider keys, host HOME or endpoint overrides."""
    keys = {'PATH', 'LANG', 'LC_ALL', 'TZ', 'SSL_CERT_FILE', 'SSL_CERT_DIR'}
    home.mkdir(mode=0o700, exist_ok=True)
    return {**{key: os.environ[key] for key in keys if key in os.environ},
            'HOME': str(home), 'TMPDIR': str(home), 'PI_CODING_AGENT_DIR': str(agent_dir)}
