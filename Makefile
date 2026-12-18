CONFIG ?= baseline
CONCURRENCY ?= 1
RUN = CONFIG=$(CONFIG) CONCURRENCY=$(CONCURRENCY) bash tools/run.sh

.PHONY: env up down clean health seed rebuild-memory test release-check eval load

env:
	$(RUN) env

up:
	$(RUN) up

down:
	$(RUN) down

clean:
	$(RUN) clean

health:
	$(RUN) health

seed:
	$(RUN) seed

rebuild-memory:
	$(RUN) rebuild-memory

test:
	$(RUN) test

release-check:
	$(RUN) release-check

eval:
	$(RUN) eval

load:
	$(RUN) load
