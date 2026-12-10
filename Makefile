override REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
override .DEFAULT_GOAL := help
include $(REPOSITORY_ROOT)/hub/bootstrap/tools/hub.mk

# Scientific choices are literal command-line inputs. Shared inputs and their
# discovery remain owned by hub.mk; these values do not select an engine.
override export NMRNET_ARCHIVE_INPUT := $(if $(filter command line,$(origin ARCHIVE)),$(value ARCHIVE))
override export NMRNET_RUN_ID_INPUT := $(if $(filter command line,$(origin RUN_ID)),$(value RUN_ID))
override export NMRNET_LABEL_ATOL_INPUT := $(if $(filter command line,$(origin LABEL_ATOL)),$(value LABEL_ATOL))
override export NMRNET_ATOL_INPUT := $(if $(filter command line,$(origin ATOL)),$(value ATOL))
override export NMRNET_RTOL_INPUT := $(if $(filter command line,$(origin RTOL)),$(value RTOL))
override export NMRNET_RESUME_STAGE_INPUT := $(if $(filter command line,$(origin RESUME_STAGE)),$(value RESUME_STAGE))
unexport ARCHIVE RUN_ID LABEL_ATOL ATOL RTOL RESUME_STAGE
override export API_REPOSITORY_INPUT := $(if $(filter command line,$(origin API_REPOSITORY)),$(value API_REPOSITORY))
unexport API_REPOSITORY

.PHONY: test/api-client
test/api-client: ## Qualify the user client in API_REPOSITORY's API-owned test environment.
	@[[ -n $$API_REPOSITORY_INPUT && -f $$API_REPOSITORY_INPUT/Makefile ]] || { printf '%s\n' 'Supply API_REPOSITORY=<nmr-api-v1 checkout> on the make command line.' >&2; exit 2; }; \
	exec env -u MAKEFLAGS -u MFLAGS -u MAKEOVERRIDES -u GNUMAKEFLAGS -u MAKEFILES make --no-print-directory -C "$$API_REPOSITORY_INPUT" \
		test/nmrnet-client-contract "NMRNET_REPOSITORY=$(REPOSITORY_ROOT)" "DOCKER_CONTEXT=$$DOCKER_CONTEXT_INPUT"

.PHONY: help
help: ## List common operations and scientific preparation/qualification recipes.
	@awk -F ':.*## ' '/^[a-z][a-z0-9_./-]*:.*## / { printf "  make %-30s %s\n", $$1, $$2 }' "$(hub_bootstrap)/tools/hub.mk" "$(REPOSITORY_ROOT)/Makefile"

.PHONY: weights/download weights/check weights/inspect weights/extract
weights/download: ## Acquire the declared ARCHIVE through the selected WLAN, preserving resumable bytes.
weights/check: ## Verify the declared archive without networking.
weights/inspect: ## Retain the bounded ZIP member inspection.
weights/extract: ## Install selected verified scientific members into data/prepared.
weights/download weights/check weights/inspect weights/extract:
	@$(provider_inputs); route=none; \
	if [[ '$(@F)' == download ]]; then route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); fi; \
	exec bash "$(REPOSITORY_ROOT)/tools/artifacts.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" '$(@F)' "$$route" "$$NMRNET_ARCHIVE_INPUT"

.PHONY: checks/dependencies/download checks/dependencies/check
checks/dependencies/download: ## Acquire the declared Debian checker closure in an owned preparation run.
checks/dependencies/check: ## Verify the latest captured Debian checker closure offline.
checks/dependencies/download checks/dependencies/check:
	@$(provider_inputs); route=none; \
	if [[ '$(@F)' == download ]]; then route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); fi; \
	exec bash "$(REPOSITORY_ROOT)/tools/checker.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" '$(@F)' "$$route" "$$NMRNET_RESUME_STAGE_INPUT"

.PHONY: baseline/prepare baseline/run prediction/tensor-parity prediction/model-parity prediction/model-parity/state prediction/qualify
baseline/prepare: ## Prepare the fixed intact H/C scientific reference inputs.
baseline/run: ## Compare predictions with explicit RUN_ID, LABEL_ATOL, ATOL and RTOL.
prediction/tensor-parity: ## Verify tensors from the latest successful reference preparation.
prediction/model-parity: ## Qualify the installed prediction model against its pinned reference.
prediction/model-parity/state: ## Verify installed state against checkpoint bytes.
baseline/prepare baseline/run prediction/tensor-parity prediction/model-parity prediction/model-parity/state:
	@$(provider_inputs); \
	exec bash "$(REPOSITORY_ROOT)/tools/baseline.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" '$@'
prediction/qualify: prediction/tensor-parity prediction/model-parity ## Run both actual numerical gates.

.PHONY: packages/unicore/backend/tool packages/unicore/backend/prepare packages/unicore/backend/lock packages/unicore/backend/acquire packages/unicore/backend/check
packages/unicore/backend/tool: ## Acquire the pinned Wheelhouse tool for the independent Uni-Core build environment.
packages/unicore/backend/prepare: ## Acquire declared source wheels for the Uni-Core build environment.
packages/unicore/backend/lock: ## Resolve the complete independent Uni-Core build environment.
packages/unicore/backend/acquire: ## Acquire the locked Uni-Core backend wheels through the selected WLAN.
packages/unicore/backend/check: ## Verify the locked Uni-Core backend environment offline.
packages/unicore/backend/tool packages/unicore/backend/prepare packages/unicore/backend/lock packages/unicore/backend/acquire packages/unicore/backend/check:
	@$(provider_inputs); pool=$$(choose WHEELHOUSE); route=none; \
	if [[ '$(@F)' != check ]]; then route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); fi; \
	backend=$$($(provider_declaration) | python3 -I -S -B -c 'import json,sys; environment=json.load(sys.stdin)["x-build-targets"]["worker-cpu"]["x-package"]; print(environment["base"], environment["resolver"])'); \
	read -r base resolver <<< "$$backend"; \
	exec bash "$(provider_tools)/package.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" '$(@F)' "$$pool" "$$route" \
	    --project requirements/build.pyproject.toml --lock requirements/build.wheelhouse.lock --base "$$base" --resolver "$$resolver"

.PHONY: packages/unicore/prepare packages/unicore/prepare/offline provider/prepare
packages/unicore/prepare: ## Acquire the pinned source, then prepare its wheel in the checked build environment.
packages/unicore/prepare/offline: ## Prepare the pinned source wheel from already acquired bytes.
packages/unicore/prepare packages/unicore/prepare/offline:
	@$(provider_inputs); pool=$$(choose WHEELHOUSE); route=none; \
	if [[ '$@' == packages/unicore/prepare ]]; then route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); fi; \
	exec bash "$(REPOSITORY_ROOT)/tools/unicore_prepare.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$pool" "$$route"
provider/prepare: ## Prepare the scientific Uni-Core wheel and durable model assets; package locks and image builds remain separate.
	@$(provider_inputs); pool=$$(choose WHEELHOUSE); route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); \
	exec bash "$(REPOSITORY_ROOT)/tools/provider_prepare.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$pool" "$$route"

.PHONY: test/support/acquire
test/support/acquire: ## Acquire the installed SDK's exact source fakes for consumer protocol tests.
	@$(provider_inputs); pool=$$(choose WHEELHOUSE); route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); \
	exec bash "$(REPOSITORY_ROOT)/tools/test_support.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$pool" "$$route"
