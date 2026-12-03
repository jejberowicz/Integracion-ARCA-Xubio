# Atajos para correr todo en esta máquina (WSL), sin Docker.
#   make run          panel web + programador diario (Ctrl+C corta los dos)
#   make panel        solo el panel web: http://localhost:8080
#   make programador  solo la carga diaria
#   make ahora        una pasada de la carga ya mismo, y sale
#   make test         corre los tests
#   make docker       lo mismo que make run, pero en Docker

PY      := .venv/bin/python
PUERTO  ?= $(shell grep -s "^WEB_PUERTO=" .env | cut -d= -f2 || true)
PUERTO  := $(or $(PUERTO),8080)
PANEL   := .venv/bin/gunicorn --bind 127.0.0.1:$(PUERTO) --workers 2 "src.web.app:main()"

.PHONY: run panel programador ahora test instalar docker docker-logs docker-down

run: instalar
	@echo "Panel en http://localhost:$(PUERTO)  -  Ctrl+C para cortar todo"
	@trap 'kill 0' INT TERM EXIT; \
	  $(PY) scripts/programador.py & \
	  $(PANEL)

panel: instalar
	@echo "Panel en http://localhost:$(PUERTO)"
	$(PANEL)

programador: instalar
	$(PY) scripts/programador.py

ahora: instalar
	$(PY) scripts/programador.py --ahora

test:
	$(PY) -m pytest -q

# Instala lo del panel si falta y deja la base al día. Es rápido si ya está.
instalar:
	@test -x .venv/bin/gunicorn || .venv/bin/pip install -q -r requirements-web.txt
	@grep -qs "^WEB_PASSWORD=..*" .env || { echo "Falta WEB_PASSWORD en el .env (nano .env)"; exit 1; }
	@$(PY) main.py init-db > /dev/null

docker:
	docker compose up -d --build
	@echo "Panel en http://localhost:$(PUERTO)"

docker-logs:
	docker compose logs -f

docker-down:
	docker compose down
