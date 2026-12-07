.PHONY: test demo pair-demo run
test:
	python3 -m unittest
demo:
	python3 -m service demo
pair-demo:
	python3 -m service --db state/pair-demo.sqlite3 demo --scenario fixtures/pair-demo.json
run:
	python3 -m service serve
