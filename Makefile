.PHONY: install check test results report

install:
	pip install -e ".[dev]" "mcp>=1.2"

check:
	ruff check .
	ruff format --check .
	mypy

test:
	pytest -q

# Regenerate the deterministic scripted results. Model results are produced with
# `faultline bench --agent <provider>:<model> --out results/<model>.json` (resumable).
results:
	rm -f results/scripted.json
	faultline bench --out results/scripted.json --no-trace

report:
	faultline report results/scripted.json $(sort $(filter-out results/scripted.json,$(wildcard results/*.json))) \
		--out docs/RESULTS.md --chart docs/outcomes.svg
