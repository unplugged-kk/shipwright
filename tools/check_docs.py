#!/usr/bin/env python3
"""Fail if a relative Markdown link points at a missing file or anchor target."""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
LINK = re.compile(r'\[[^\]]+\]\(([^)#]+)(#[^)]*)?\)')
CODE = re.compile(r'```.*?```', re.S)
SCANNED = 0
PROBLEMS = []


def main() -> int:
    global SCANNED
    for doc in sorted(ROOT.rglob('*.md')):
        if any(part.startswith('.') for part in doc.relative_to(ROOT).parts):
            continue
        SCANNED += 1
        text = CODE.sub('', doc.read_text(encoding='utf-8', errors='replace'))
        for match in LINK.finditer(text):
            target = match.group(1).strip()
            if target.startswith(('http://', 'https://', 'mailto:', '#')):
                continue
            resolved = (doc.parent / target).resolve()
            if not resolved.exists():
                PROBLEMS.append(f'{doc.relative_to(ROOT)}: missing {target}')
    for problem in PROBLEMS:
        print(problem, file=sys.stderr)
    print(f'{SCANNED} documents, {len(PROBLEMS)} broken links')
    return int(bool(PROBLEMS))


if __name__ == '__main__':
    sys.exit(main())
