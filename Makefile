.PHONY: up down restart logs ps seed test install
COMPOSE ?= docker compose

install: ## First-time VPS setup (docker + .env + start)
	./install.sh

up: ## Start the shop
	$(COMPOSE) up -d --build

down: ## Stop the shop
	$(COMPOSE) down

restart: down up ## Restart the shop

logs: ## Tail bot logs
	$(COMPOSE) logs -f bot

ps: ## Show containers
	$(COMPOSE) ps

seed: ## (Re)seed starter catalog into the running DB (idempotent)
	$(COMPOSE) exec bot python -m bot.seed

test: ## Run the test suite locally (needs .env + .venv-test or venv)
	python -m pytest tests/ -q
