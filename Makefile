# Shipwright task runner. Every target is offline and deterministic.
PYTHON ?= python3
FACTORY := factory
PY := $(PYTHON) -B

.PHONY: help doctor imports test test-fast check sandbox mutations journal-faults runtime model-smoke docs clean

help:  ## list targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/'

doctor:  ## environment check (no network, no model calls)
	@$(PY) $(FACTORY)/shipwright doctor

imports:  ## import-boundary check
	@$(PY) $(FACTORY)/check_imports.py && echo "import boundaries ok"

test:  ## full offline suite
	@for t in scheduler workers evidence sandbox repos cli providers quota inbox telemetry; do \
		echo "== $$t"; $(PY) $(FACTORY)/test-shipwright-$$t.py || exit 1; done

test-fast:  ## suites that do not need Bubblewrap
	@for t in evidence repos providers quota inbox telemetry; do \
		echo "== $$t"; $(PY) $(FACTORY)/test-shipwright-$$t.py || exit 1; done

sandbox:  ## candidate-test containment tests (Linux + Bubblewrap)
	@$(PY) $(FACTORY)/test-shipwright-sandbox.py

mutations:  ## verify the suite catches 8 injected defects
	@cd $(FACTORY) && $(PY) test-shipwright-mutations.py

runtime:  ## harness/runtime integration with offline loopback fixtures
	@$(PY) $(FACTORY)/test-shipwright-runtime.py

model-smoke:  ## OPT-IN live model smoke test; costs money, never run by CI
	@test -n "$$SHIPWRIGHT_LIVE_SMOKE" || { echo "refusing: set SHIPWRIGHT_LIVE_SMOKE=1 and a verified route"; exit 2; }
	@$(PY) $(FACTORY)/test-shipwright-model-smoke.py

journal-faults:  ## journal fault injection
	@rm -rf /tmp/shipwright-jf && mkdir -p /tmp/shipwright-jf && \
		$(PY) $(FACTORY)/test-shipwright-journal-faults.py $(FACTORY)/shipwright /tmp/shipwright-jf

docs:  ## verify every relative documentation link resolves
	@$(PY) tools/check_docs.py

check: imports test docs  ## what CI runs

clean:
	@rm -rf .shipwright .pytest_cache
