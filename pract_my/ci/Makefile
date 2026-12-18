# Запуск из pract_my: make -f ci/Makefile
PYTHON ?= python3
.PHONY: all gate unit triage
all:
	$(PYTHON) -B run_demo.py
gate:
	$(PYTHON) -B ci_check.py
unit:
	$(PYTHON) -B -m unittest discover -s tests -v
triage:
	$(PYTHON) -B score_triage.py
