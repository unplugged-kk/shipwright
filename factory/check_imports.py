#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Keep the CLI -> flow -> worker/evidence imports acyclic and adapters independent."""
import ast
from pathlib import Path
import sys

FLOW = 'shipwright_flow'
WORKER = 'shipwright_worker'
EVIDENCE = 'shipwright_evidence'
TELEMETRY = 'shipwright_telemetry'
SECURITY = 'shipwright_security'
QUOTA = 'shipwright_quota'
PROVIDERS = 'shipwright_providers'
PROVIDER_CODEX = 'shipwright_provider_codex'
HARNESS = 'shipwright_harness'
PROCESS = 'shipwright_process'
PROGRESS = 'shipwright_progress'
BOUNDARIES = {
    'shipwright': {FLOW},
    f'{FLOW}.py': {WORKER, EVIDENCE, TELEMETRY, SECURITY, PROGRESS},
    f'{WORKER}.py': {SECURITY, PROVIDERS, HARNESS, PROCESS, PROGRESS, TELEMETRY},
    f'{EVIDENCE}.py': {SECURITY, TELEMETRY},
    f'{HARNESS}.py': set(),
    f'{PROCESS}.py': set(),
    f'{PROGRESS}.py': set(),
    f'{TELEMETRY}.py': set(),
    f'{SECURITY}.py': set(),
    f'{QUOTA}.py': {PROVIDERS},
    f'{PROVIDERS}.py': {QUOTA, PROVIDER_CODEX},
    f'{PROVIDER_CODEX}.py': {PROVIDERS},
}
INTERNAL = {FLOW, WORKER, EVIDENCE, TELEMETRY, SECURITY, QUOTA, PROVIDERS, PROVIDER_CODEX,
            HARNESS, PROCESS, PROGRESS}


def imports(node):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        if node.module in (None, 'factory'):
            return [alias.name for alias in node.names]
        return [node.module]
    return []


ROOT = Path(__file__).resolve().parent


def main():
    failed = False
    for name, allowed in BOUNDARIES.items():
        path = ROOT / name
        try:
            tree = ast.parse(path.read_bytes(), filename=str(path))
        except (OSError, SyntaxError, ValueError) as error:
            print(f'{path}: {error}', file=sys.stderr)
            failed = True
            continue
        for node in ast.walk(tree):
            for imported in imports(node):
                module = imported.removeprefix('factory.').split('.')[0]
                if module in INTERNAL and module not in allowed:
                    print(f'{path}:{node.lineno}: forbidden import {module}', file=sys.stderr)
                    failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
