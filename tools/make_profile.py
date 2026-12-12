#!/usr/bin/env python3
"""Observe a local Git repository and emit a Shipwright profile.

A profile is a contract: it records what the factory observed about a repository at one
exact commit. Because it is pinned to HEAD, it must be regenerated whenever the repository
advances (`shipwright repo refresh <id> <profile>`).

    tools/make_profile.py --identity myapp --path /path/to/repo > profile.json

Everything here is a static read of the working tree plus `git rev-parse`. Nothing is
executed, nothing is written to the repository, and no network is used. Guesses are marked
with a low confidence so an operator knows what to check.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

EXTENSIONS = {
    '.py': 'python', '.js': 'javascript', '.ts': 'typescript', '.tsx': 'typescript',
    '.go': 'go', '.rs': 'rust', '.rb': 'ruby', '.java': 'java', '.kt': 'kotlin',
    '.c': 'c', '.h': 'c', '.cc': 'c++', '.cpp': 'c++', '.cs': 'csharp',
    '.sh': 'shell', '.ex': 'elixir', '.php': 'php', '.swift': 'swift',
}
TEST_HINTS = (
    ('make check', ['Makefile']),
    ('make test', ['Makefile']),
    ('python3 -m unittest discover -s tests', ['tests']),
    ('python3 -m pytest -q', ['pytest.ini', 'pyproject.toml', 'tests']),
    ('go test ./...', ['go.mod']),
    ('cargo test', ['Cargo.toml']),
    ('npm test', ['package.json']),
)


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True,
                         timeout=30, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
    if out.returncode != 0:
        raise SystemExit(f'git {" ".join(args)} failed: {out.stderr.strip()}')
    return out.stdout.strip()


def observe_languages(repo: Path) -> tuple[list[str], dict[str, int]]:
    counts: dict[str, int] = {}
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in {'.git', 'node_modules', '.venv', 'venv', 'dist', 'build'}]
        for name in files:
            language = EXTENSIONS.get(Path(name).suffix.lower())
            if language:
                counts[language] = counts.get(language, 0) + 1
    ranked = sorted(counts, key=lambda k: (-counts[k], k))
    return ranked[:5], counts


def detect(repo: Path) -> tuple[str, str, str]:
    """Return (command, method, confidence) for the test command."""
    for command, markers in TEST_HINTS:
        for marker in markers:
            if (repo / marker).exists():
                return command, 'static-read', 'medium'
    return 'true', 'owner', 'low'


def profile(identity: str, repo: Path, platform: str) -> dict:
    languages, _ = observe_languages(repo)
    command, method, confidence = detect(repo)
    facts = {
        'languages': {'source': 'file extensions in the working tree', 'method': 'static-read',
                      'confidence': 'high' if languages else 'low'},
        'build': {'source': 'no build system detected', 'method': 'static-read', 'confidence': 'low'},
        'test': {'source': f'detected from repository layout ({method})', 'method': method,
                 'confidence': confidence},
        'ci': {'source': 'repository layout probes', 'method': 'static-read',
               'confidence': 'medium' if (repo / '.github' / 'workflows').exists() else 'low'},
        'toolchain': {'source': 'operator declaration required', 'method': 'owner', 'confidence': 'low'},
        'security': {'source': 'operator declaration required', 'method': 'owner', 'confidence': 'low'},
        'operational': {'source': 'operator declaration required', 'method': 'owner', 'confidence': 'low'},
    }
    return {
        'version': 1,
        'identity': identity,
        'path': str(repo.resolve()),
        'default_branch': git(repo, 'rev-parse', '--abbrev-ref', 'HEAD') or 'main',
        'observed_at': git(repo, 'rev-parse', 'HEAD'),
        'platform': platform,
        'languages': languages or ['unknown'],
        'build': {'command': 'true'},
        'test': {'command': command},
        'ci': {'required': [command]},
        'toolchain': {'declared_by': 'operator'},
        'security': {'secrets': 'operator-managed; never in the repository or the journal'},
        'operational': {'activation': 'never performed by a factory run'},
        'provenance': {fact: entry for fact, entry in facts.items()},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--identity', required=True, help='repository id used by shipwright')
    parser.add_argument('--path', default='.', help='path to the repository (default: cwd)')
    parser.add_argument('--platform', default='ubuntu', choices=('ubuntu', 'macos', 'ubuntu+macos'))
    args = parser.parse_args(argv)
    repo = Path(args.path).expanduser().resolve()
    if not (repo / '.git').exists():
        raise SystemExit(f'{repo} is not a Git repository')
    json.dump(profile(args.identity, repo, args.platform), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
