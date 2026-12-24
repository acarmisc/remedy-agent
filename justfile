set shell := ["bash", "-euo", "pipefail", "-c"]

chart := "deploy/helm/remedy-agent"
image := env_var_or_default("IMAGE", "remedy-agent")
tag := `git rev-parse --short HEAD 2>/dev/null || echo dev`
# CI sets this to a docker invocation so that no unverified kubeconform binary is downloaded.
kubeconform := env_var_or_default("KUBECONFORM", "kubeconform")
actionlint_image := "rhysd/actionlint:1.7.7"

default: check

# Offline gate: no registry, no upstream download. Same commands as AGENTS.md.
check: lint typecheck test helm-lint kustomize-lint

lint:
    uv run ruff check .
    uv run ruff format --check .

fmt:
    uv run ruff check --fix .
    uv run ruff format .

typecheck:
    uv run mypy src tests evals

test *args:
    uv run pytest {{ args }}

helm-lint:
    #!/usr/bin/env bash
    set -euo pipefail
    chart="{{ chart }}"
    helm lint "$chart"
    helm template remedy "$chart" | {{ kubeconform }} -strict -summary -ignore-missing-schemas -kubernetes-version 1.30.0
    for f in "$chart"/values-examples/*.yaml; do
      helm lint "$chart" -f "$f" >/dev/null
      helm template remedy "$chart" -f "$f" | {{ kubeconform }} -strict -summary -ignore-missing-schemas -kubernetes-version 1.30.0
    done

# The manifests for people who do not use Helm.
kustomize-lint:
    #!/usr/bin/env bash
    set -euo pipefail
    for name in report propose propose-gitlab; do
      kubectl kustomize "deploy/kubernetes/$name" | {{ kubeconform }} -strict -summary -kubernetes-version 1.30.0
    done

actionlint:
    docker run --rm -v "{{ justfile_directory() }}:/repo" -w /repo {{ actionlint_image }}

# Build one target locally with every pinned version.
image target="runtime":
    #!/usr/bin/env bash
    set -euo pipefail
    args=()
    while IFS= read -r line; do args+=(--build-arg "$line"); done < <(grep -E '^[A-Z0-9_]+=' deploy/versions.env)
    docker build -f deploy/Dockerfile --target "{{ target }}" "${args[@]}" \
      --build-arg VERSION=dev --build-arg REVISION="{{ tag }}" \
      -t "{{ image }}:{{ tag }}-{{ target }}" .

image-multi target="runtime":
    #!/usr/bin/env bash
    set -euo pipefail
    args=()
    while IFS= read -r line; do args+=(--build-arg "$line"); done < <(grep -E '^[A-Z0-9_]+=' deploy/versions.env)
    docker buildx build -f deploy/Dockerfile --target "{{ target }}" --platform linux/amd64,linux/arm64 \
      "${args[@]}" --build-arg VERSION=dev --build-arg REVISION="{{ tag }}" \
      -t "{{ image }}:{{ tag }}-{{ target }}" .

# Harness against sdk on seeded cases. Calls a paid model: see evals/run.py for arguments.
evals *args:
    uv run python -m evals.run {{ args }}
