PYTHON ?= python

.PHONY: install test coverage

install:
	$(PYTHON) -m pip install -e ".[dev]"

test:
	$(PYTHON) -m pytest

coverage:
	$(PYTHON) -m pytest --cov
	$(PYTHON) -m coverage report --fail-under=100 src/sweetsoft/core/job.py src/sweetsoft/core/dispatcher.py
