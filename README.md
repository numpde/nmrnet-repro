# NMRNet++ for the NMR API

Per-atom ¹H/¹³C chemical-shift prediction from molecular 3D coordinates, using
the released NMRNet++ fold-0 models.

**[Scientific guide](https://numpde.github.io/nmrnet-repro/)** — inputs, units,
hydrogens, conformers, worked results, numerical evidence, limitations and sources.

[Run the provider](https://numpde.github.io/nmrnet-repro/provider.html) ·
[Reproduce calculations](https://numpde.github.io/nmrnet-repro/reproduction.html) ·
[Technical reference](https://numpde.github.io/nmrnet-repro/reference.html) ·
[Design records](https://numpde.github.io/nmrnet-repro/notes/)

Documentation is maintained directly as HTML in `docs/` and published by GitHub
Pages. Every maintained command that uses Docker accepts `DOCKER_CONTEXT=<name>`
on the Make command line. When omitted in a terminal, it offers a menu of
configured local Unix-socket contexts; unattended commands fail without a
selection. The selected socket stays fixed for the whole operation. Run
`make help` for maintained commands.

The single target declaration is `compose/images.yaml`; normal package and image
operations use the released common Make fragment. Use `make images/acquire` with
an explicit WLAN, then `packages/tool`, `packages/prepare`, `packages/stage`,
`packages/apply`, `packages/acquire`, `packages/check` and `build` for the selected
`PROFILE`. Each actual installation has one project and complete Wheelhouse lock.
Issued SDK/input requirements constrain resolution; they are never installed as
separate dependency graphs. Scientific Dockerfiles consume the shared installed
environment and retain only actual assembly.

The source cutover requires the qualified shared Tool/SDK distribution and normal
complete-lock issuance before execution. First prepare the genuine Uni-Core wheel
through `packages/unicore/prepare`, review its emitted `inference-project.patch`,
and apply its exact wheel path/hash before inference `packages/lock`. No unknown
wheel hash or PyPI fallback is supplied. The independently checked backend project
is `requirements/build.pyproject.toml`; its complete lock is issued through the
common standalone package contract. `provider/prepare` owns only scientific
source/model preparation. Select package/build targets explicitly through the
common front doors; it contains no second build-profile registry.

Builds, tests, preparation and deployment retain captured inputs, logs and results
under dated `tmp/` operations. Common capture, selection, leases, worker joins,
publication and retirement have no local controller copies. Source distribution
is authenticated by `hub/release.json`; runtime SDK identity remains
separate. Run `make hub/setup` to install the pinned host release and
`make hub/verify` to verify it. `make tmp/clean` and `make images/retire` preserve current borrowers and
unfinished work. Scientific payloads remain durable under `data/`.

Compose reads the whole test declaration, so supply `WHEELHOUSE` even for
suites that do not mount it. The runtime suite uses the installed provider.
The imports suite checks the installed checker entry point in isolated Python.

```sh
make test PROFILE=provider TEST_SUITE=provider-runtime DOCKER_CONTEXT=science WHEELHOUSE=/path/to/wheelhouse
make test PROFILE=checker TEST_SUITE=provider-imports DOCKER_CONTEXT=science WHEELHOUSE=/path/to/wheelhouse
```

After an SDK change, build the checker against the new lock before acquiring
its matching protocol fixtures. Acquisition checks the same image inputs as
the test suite and stops before network access if the checker is stale.

```sh
make build PROFILE=checker DOCKER_CONTEXT=science WHEELHOUSE=/path/to/wheelhouse
make test/support/acquire DOCKER_CONTEXT=science WHEELHOUSE=/path/to/wheelhouse NETWORK_INTERFACE="$WLAN_INTERFACE"
make test PROFILE=checker TEST_SUITE=provider-core DOCKER_CONTEXT=science WHEELHOUSE=/path/to/wheelhouse
```

Run user-client contracts with `make test/api-client API_REPOSITORY=/path/to/nmr-api-v1 DOCKER_CONTEXT=science`.
The API's existing networkless Python runner owns the client lane and reads only
its test subtree and four scientific fixtures. Provider runtime dependencies stay
independent of the API application.

### Named deployment workflow

The current source port uses the same checked-in Compose and operator workflow
as Chef/Mol. Run `make config DEPLOYMENT=nmr-localhost DOCKER_CONTEXT=science`
to inspect it, then `make up`, `make status`, `make logs` or `make down` with the
same explicit inputs. `up` first admits startup files in the selected provider
image, compiles each installed native role's SDK contract without loading models,
then requires the incumbent provider's clean SDK retirement before
replacing workers. `down` preserves named state volumes.

Interpreter conversation and transport limits live in `[interpreter.policy]` and
`[interpreter.transport]` in that same captured provider TOML. Endpoint key and CA
material are captured once. Proxy binding preserves those captured grants and
limits, while the SDK owns their semantic admission.
`[uploads].recovery_attempts` includes the first source operation. The existing
upload time, request and byte budgets still bound every retry.

The process records only hashes of the startup TOML and model declaration it
actually reads. There is no hand-maintained `execution.json` or caller-authored
image/source attestation. Native runtime and model-byte observations remain
owned by the original prediction contribution and released model loader.

Provider policy is in `deployments/<name>/config/provider.toml`. To update
reporting for subsequent Attempts, atomically replace the file inside that
directory, preserving its admitted permissions. Each active Attempt keeps its
snapshot. Recreate the provider to apply startup settings. The signer and ordered
interpreter TOMLs/sibling keys are mounted directly from the common host tree;
ordinary deployment never copies keys. Credential rotation requires a newly
issued API credential and actual provider recreation, followed by a signed
check and review of pending outbox deliveries before retiring the old key.

The prediction worker needs `data/prepared/weight/` and
`data/prepared/checkpoints/`, including their `provenance.json` extraction
receipts. The existing `weights/download` and `weights/extract` targets for
`weight.zip` and `checkpoints.zip` prepare those read-only binds; deployment
does not extract or grant access to model files. The selected dictionary,
checkpoint and scaler members are declared in `artifacts/prediction-models.json`
and verified by the native released-model loader. See the existing
[model preparation instructions](https://numpde.github.io/nmrnet-repro/reproduction.html)
for archive acquisition and extraction.

Scientific archives and extracted models remain durable under `data/`; the
scheduled cleanup never removes them. Each weights operation retains its inputs,
verification or inspection log, and result in a dated `tmp/` run and prints the
completed record and log paths. ProArt's deployment overlay explicitly retains
its existing model locations until a separately coordinated service cutover.

On 2026-12-02, the `nmr-localhost` CPU images were built and started on fw's
rootless `science` engine, and the API accepted the provider's signed Hello.
The provider's credential mounts are read-only; native workers receive no
credentials or GPU grants. Focused workflow and lifecycle tests pass; no new
scientific Job was submitted. This local startup does not qualify the ProArt deployment. See
[the deferred responsibilities](docs/notes/028_deployment_workflow_port.html). Retained
legacy generations and ProArt services are preserved; the old generation
install/update commands are no longer part of the operator interface.

For credential rotation, the API owner first registers a **new credential
reference** for this provider; overwriting the old reference is not rotation.
Run `make down` with the selected deployment/context and require its clean
retirement. Explicitly install the new issued credential atomically at the
canonical host path, retaining the measured runtime owner and mode 0400/0600.
Then run `make up`: the removed provider is recreated, so its file bind and
startup signer use the new inode. Confirm accepted signed Hello and review
pending outbox deliveries before the API owner revokes the old credential.
Ordinary `up` does not force recreation of an unchanged existing container.

If `up` fails after retiring the incumbent, inspect `make status` and `make logs`
using the same deployment/context. Replacement services may already exist; the
command does not imply rollback. Preserve named volumes and diagnose the exact
reported failure before another `up`. A nonzero or unconfirmed provider exit
requires investigation and cannot be bypassed by stopping its workers first.
