setup:
	python3 bootstrap.py
mock:
	.venv/bin/python -m portal_runner mock-server
run-mock:
	.venv/bin/python -m portal_runner run -i inputs/mock.json
run-github:
	.venv/bin/python -m portal_runner run -i inputs/github.json
corrupt-github:
	.venv/bin/python -m portal_runner corrupt-state --portal github
test:
	.venv/bin/python -m pytest -q
offline:
	.venv/bin/python -m portal_runner resolve-offline --targets mock.statement_form --html fixtures/mock_statements_page.html fixtures/mock_statements_page.mutated.html fixtures/mock_statements_page.harsh.html
.PHONY: setup mock run-mock run-github corrupt-github test offline
