override REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
override .DEFAULT_GOAL := help
include $(REPOSITORY_ROOT)/make/bootstrap/acquisition/tools/provider.mk

# Scientific choices are literal command-line inputs. Shared inputs and their
# discovery remain owned by provider.mk; these values do not select an engine.
override export NMRNET_ARCHIVE_INPUT := $(if $(filter command line,$(origin ARCHIVE)),$(value ARCHIVE))
override export NMRNET_RUN_ID_INPUT := $(if $(filter command line,$(origin RUN_ID)),$(value RUN_ID))
override export NMRNET_LABEL_ATOL_INPUT := $(if $(filter command line,$(origin LABEL_ATOL)),$(value LABEL_ATOL))
override export NMRNET_ATOL_INPUT := $(if $(filter command line,$(origin ATOL)),$(value ATOL))
override export NMRNET_RTOL_INPUT := $(if $(filter command line,$(origin RTOL)),$(value RTOL))
override export NMRNET_RESUME_STAGE_INPUT := $(if $(filter command line,$(origin RESUME_STAGE)),$(value RESUME_STAGE))
unexport ARCHIVE RUN_ID LABEL_ATOL ATOL RTOL RESUME_STAGE

.PHONY: help
help: ## List common operations and scientific preparation/qualification recipes.
	@awk -F ':.*## ' '/^[a-z][a-z0-9_./-]*:.*## / { printf "  make %-30s %s\n", $$1, $$2 }' "$(provider_tools)/provider.mk" "$(REPOSITORY_ROOT)/Makefile"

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

.PHONY: packages/unicore/prepare packages/unicore/prepare/offline provider/prepare
packages/unicore/prepare: ## Acquire the pinned source, then prepare its wheel in the checked build environment.
packages/unicore/prepare/offline: ## Prepare the pinned source wheel from already acquired bytes.
packages/unicore/prepare packages/unicore/prepare/offline:
	@$(provider_inputs); pool=$$(choose WHEELHOUSE); route=none; \
	if [[ '$@' == packages/unicore/prepare ]]; then route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); fi; \
	exec bash "$(REPOSITORY_ROOT)/tools/unicore_prepare.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$pool" "$$route"
provider/prepare: ## Run the fixed package/image/scientific-asset preparation sequence.
	@$(provider_inputs); pool=$$(choose WHEELHOUSE); route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); \
	exec bash "$(REPOSITORY_ROOT)/tools/provider_prepare.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$pool" "$$route"

.PHONY: provider-tools/verify-checked-in-source-hashes provider-tools/update-checked-in-source-from-pinned-release provider-tools/import-checked-in-source
provider-tools/verify-checked-in-source-hashes:
	python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py verify --source-dir make/bootstrap/acquisition
provider-tools/update-checked-in-source-from-pinned-release:
	bash make/bootstrap/acquisition/acquisition_tool/maintain_source.sh update --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json
override export NMRNET_SOURCE_ARCHIVE_INPUT := $(if $(filter command line,$(origin INPUT_RELEASE_ARCHIVE)),$(value INPUT_RELEASE_ARCHIVE))
unexport INPUT_RELEASE_ARCHIVE
provider-tools/import-checked-in-source:
	@test -n "$${NMRNET_SOURCE_ARCHIVE_INPUT}" || { printf '%s\n' 'Set INPUT_RELEASE_ARCHIVE=<archive path> on the Make command line.' >&2; exit 2; }
	python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py import --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json --archive "$${NMRNET_SOURCE_ARCHIVE_INPUT}"

.PHONY: test/support/acquire
test/support/acquire: ## Acquire the installed SDK's exact source fakes for consumer protocol tests.
	@$(provider_inputs); pool=$$(choose WHEELHOUSE); route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); \
	exec bash "$(REPOSITORY_ROOT)/tools/test_support.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$pool" "$$route"
