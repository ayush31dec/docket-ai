.PHONY: web-dev test setup check up demo demo-all logs logs-api kill-reader down reset
setup:  ## create .env from the template (never overwrites an existing one)
	@test -f .env && echo ".env already exists" || (cp .env.example .env && echo "Created .env: put your Gemini key in it")
check:  ## prove Docker, the papers and (if set) the key work
	./run.sh check.py

up:  ## build and start Postgres, Redis, the API/screen and both worker pools
	docker compose up --build -d
	@echo "Screen + API  http://localhost:8014   (Swagger at /docs)   Postgres 5437   Redis 6383"
	@echo "Web screen    http://localhost:8081"
	@echo "Flower        http://localhost:5557   (workers, tasks, queue depth)"
demo:  ## upload PO-40002 and PO-40010 through the real API; the request returns at once
	docker compose run --rm api python scripts/seed_demo.py
demo-all:  ## upload all 51 demo papers (for the worker-kill test)
	docker compose run --rm api python scripts/seed_all.py
logs:  ## watch both worker pools pick up work
	docker compose logs -f --tail=50 worker-reader worker-agent
logs-api:  ## watch the API's JSON log lines (uploads, decisions)
	docker compose logs -f --tail=50 api
kill-reader:  ## kill the reader worker mid-batch, to watch its task get redelivered (upload a batch first)
	docker compose kill -s SIGKILL worker-reader
	docker compose up -d worker-reader
down:  ## stop the stack
	docker compose down
reset:  ## stop the stack and delete the database
	docker compose down -v
web-dev:  ## React dev server with hot reload on :5173 (needs `make up` for the API)
	cd web && npm install && npm run dev
test:  ## unit tests (no Docker needed)
	python -m pytest tests -q
