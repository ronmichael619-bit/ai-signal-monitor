.PHONY: run collect report test sources clean

run:            ## full daily run: collect, derive, evaluate, notify
	python run.py

collect:        ## collection only, stop before the signal layer
	python run.py --collect-only

report:         ## recompute and re-render from stored data, send nothing
	python run.py --no-collect --no-email

test:
	python -m pytest tests/ -q

sources:        ## which collectors are live, and why not
	python run.py --list-sources

clean:
	rm -rf output/*.html output/snapshot_*.json output/outbox
