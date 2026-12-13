# SPDX-License-Identifier: Apache-2.0
"""Passive sampling of Pi's documented, one-shot JSONL stream."""
import json
import os

SAMPLE_BYTES = 512 * 1024
PROGRESS_OBSERVED = 'PROGRESS_OBSERVED'
POSSIBLE_STALL = 'POSSIBLE_STALL'
PROGRESS_UNKNOWN = 'PROGRESS_UNKNOWN'


def strict_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError('duplicate event field')
    return obj


def nonfinite(_):
    raise ValueError('nonfinite event number')


class Capture:
    """Launcher-owned cursor; receipts only contain a count and monotonic time."""

    def __init__(self, cwd):
        self.cwd = cwd
        self.offset = 0
        self.header = False
        self.running = False
        self.invalid = False
        self.sequence = 0
        self.last_ns = None

    def sample(self, fd, now):
        if self.invalid:
            return None
        try:
            if os.fstat(fd).st_size < self.offset:
                raise ValueError('capture was truncated')
            raw = os.pread(fd, SAMPLE_BYTES + 1, self.offset)
            if len(raw) > SAMPLE_BYTES:
                raise ValueError('capture exceeded bounded sample')
            records = raw.split(b'\n')
            for line in records[:-1]:
                event = json.loads(line.decode('utf-8'), object_pairs_hook=strict_object,
                                   parse_constant=nonfinite)
                if not isinstance(event, dict) or not isinstance(event.get('type'), str):
                    raise ValueError('missing event type')
                kind = event['type']
                if not self.header:
                    if (kind != 'session' or type(event.get('version')) is not int or event['version'] != 3
                            or not isinstance(event.get('id'), str) or not event['id']
                            or event.get('cwd') != self.cwd):
                        raise ValueError('unsupported session header')
                    self.header = True
                elif kind == 'session':
                    raise ValueError('multiple session headers')
                elif kind == 'agent_start':
                    self.running = True
                elif kind in ('agent_end', 'agent_settled'):
                    self.running = False
                elif kind == 'message_update':
                    delta = event.get('assistantMessageEvent')
                    if not self.running or not isinstance(delta, dict) or not isinstance(delta.get('type'), str):
                        raise ValueError('invalid assistant event')
                    if delta['type'] in ('text_delta', 'thinking_delta'):
                        if (type(delta.get('contentIndex')) is not int or delta['contentIndex'] < 0
                                or not isinstance(delta.get('delta'), str)):
                            raise ValueError('invalid assistant delta')
                        if delta['delta']:
                            self.sequence += 1
                            self.last_ns = now
                self.offset += len(line) + 1
            if records[-1] or not self.running or not self.sequence:
                return None
            return {'sequence': self.sequence, 'last_ns': self.last_ns}
        except (OSError, RecursionError, ValueError):
            self.invalid = True
            return None
