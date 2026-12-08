# booking-dst-replay
# One command from a fresh clone:  make verify
#
# Creates a local virtualenv, installs the pinned dependencies
# (pgserver, which bundles real PostgreSQL binaries, and the psycopg
# driver), and runs the full DST booking scenario with assertions.

VENV := .venv
PY := $(VENV)/bin/python

.PHONY: verify clean

verify: $(PY)
	$(PY) scripts/verify.py

$(PY): requirements.txt
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install -q -r requirements.txt
	touch $(PY)

clean:
	rm -rf $(VENV)
