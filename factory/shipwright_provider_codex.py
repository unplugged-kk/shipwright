#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""OpenAI Codex provider adapter for the factory routing core.

Implements the adapter contract in `shipwright_providers.py` for the
`openai-codex` Pi provider. It answers exactly one question: can this launch
authenticate to the Codex subscription route with a stored oauth credential?

This adapter does not establish remaining included allowance or rule out paid
extra usage. It reports `unavailable`, so the policy engine refuses dispatch
regardless of OAuth credential validity. This adapter offers no API-key path.
"""
from __future__ import annotations

from pathlib import Path

import shipwright_providers as core
from shipwright_providers import Billing

PROVIDER = 'openai-codex'
# The configured candidate is not a billing qualification. Other catalogue
# entries, including gpt-6.2-astra, are not routable through this adapter.
MODELS = ('gpt-6.2-sol',)
CAPABILITIES = {'supported': ['text', 'structured-output', 'long-context'],
                'unsupported': ['tool-execution', 'image-input']}


class CodexAdapter:
    """Adapter instance: one per preflight, no shared mutable state."""

    name = PROVIDER
    billing = Billing.INCLUDED_SUBSCRIPTION
    # Codex app-server can describe quota for its own account. The factory
    # cannot bind that snapshot to an included-only request through Pi.
    entitlement_support = 'unavailable'

    def discovery(self) -> dict:
        return {'models': list(MODELS), 'capabilities': dict(CAPABILITIES)}

    def authenticate(self, *, directory: Path | None = None) -> dict:
        directory = directory or core.agent_directory()
        entry = core.oauth_credential(PROVIDER, directory=directory,
                                      fields=('access', 'refresh'))
        account = entry.get('accountId')
        return {'account': account if isinstance(account, str) and account else None,
                'mechanism': 'oauth'}

    def entitlement(self, *, directory: Path | None = None, transport=None, now=None) -> dict:
        return {'source': 'unavailable', 'account': None,
                'reason': 'Codex included-only eligibility is not verified for the factory Pi route',
                'windows': None}

    def usage(self, *, directory: Path | None = None, transport=None, now=None) -> dict:
        return {'cost': 'unknown', 'detail': {'quota': 'not-programmatically-verified'}}

    def runtime(self, model: str) -> dict:
        if model not in MODELS:
            core.refuse(f'{PROVIDER} adapter does not serve model {model!r}')
        # A built-in Pi provider: no extension re-added, and never `openai`.
        return {'provider': PROVIDER, 'extension': None}
