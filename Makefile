# Root task runner — consolidates scripts/ setup wrappers behind one interface.
# scripts/* are treated as READ-ONLY: targets wrap them, never modify them.
# Shared env-validation, error-handler, and logging live in mk/common.mk.
#
# Prerequisite chaining:
#   setup-mcp  -> setup-gh-auth (gh login persisted first), then MCP pieces
#   setup-all  -> setup-mcp + setup-hooks
#
# Usage: make help | make setup-all | make setup-mcp | make bootstrap

include mk/common.mk

SCRIPTS := scripts

.PHONY: help check-env setup-gh-auth setup-boomtick-mcp setup-browser-mcp \
	setup-hooks setup-mcp setup-all bootstrap lint s5-stack-health

help:
	@echo "Targets:"
	@echo "  check-env            validate gh + docker compose + token presence"
	@echo "  setup-gh-auth        persist gh CLI login from GH_TOKEN env"
	@echo "  setup-boomtick-mcp   configure shared BoomTick and Browser MCP servers"
	@echo "  setup-browser-mcp    install Browser MCP schemas and rules for agy"
	@echo "  setup-hooks          install tracked git hooks into checkouts"
	@echo "  setup-mcp            gh-auth + shared MCP setup"
	@echo "  setup-all            setup-mcp + setup-hooks (full workstation setup)"
	@echo "  bootstrap            first-boot hardening (must run as root)"
	@echo "  lint                 bash -n + shellcheck over scripts/"
	@echo "  s5-stack-health      verify live S5 dependencies (read-only)"

s5-stack-health:
	@python3 $(SCRIPTS)/s5-stack-health.py

setup-gh-auth: check-gh
	@$(call LOG,setup-gh-auth)
	@$(SCRIPTS)/setup-gh-auth.sh
	@$(call OK,setup-gh-auth done)

setup-boomtick-mcp: setup-gh-auth
	@$(call LOG,setup-boomtick-mcp)
	@$(SCRIPTS)/setup-boomtick-mcp.sh
	@$(call OK,setup-boomtick-mcp done)

setup-browser-mcp:
	@$(call LOG,setup-browser-mcp)
	@$(SCRIPTS)/setup-browser-mcp.sh
	@$(call OK,setup-browser-mcp done)

setup-hooks:
	@$(call LOG,setup-hooks)
	@$(SCRIPTS)/setup-hooks.sh
	@$(call OK,setup-hooks done)

# gh-auth first, then all MCP pieces.
setup-mcp: setup-boomtick-mcp
	@$(call OK,setup-mcp done)

# Full workstation setup.
setup-all: setup-mcp setup-hooks
	@$(call OK,setup-all done)

bootstrap:
	@$(call LOG,bootstrap — requires root)
	@$(SCRIPTS)/bootstrap.sh
	@$(call OK,bootstrap done)

lint:
	@bash -n $(SCRIPTS)/*.sh && (command -v shellcheck >/dev/null 2>&1 && shellcheck -S warning $(SCRIPTS)/*.sh || true)
