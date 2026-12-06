# Baseline image for the pinned Click release.
# Build context (prepared by the pipeline, never the live worktree):
#   source/                 `git archive` of the exact baseline commit
#   test-requirements.txt   test dependencies pinned with hashes from the release's uv.lock
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

ARG BASELINE_SHA
LABEL org.anything-can-traceable.baseline-sha="${BASELINE_SHA}" \
      org.anything-can-traceable.role="baseline"

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN useradd --create-home --uid 10001 runner

# Click's echo_via_pager tests run PAGER=less; slim images do not ship it (Click CI runs on ubuntu-latest).
RUN apt-get update \
 && apt-get install -y --no-install-recommends less \
 && rm -rf /var/lib/apt/lists/*

COPY test-requirements.txt /opt/baseline/test-requirements.txt
RUN python -m pip install --require-hashes -r /opt/baseline/test-requirements.txt

COPY --chown=runner:runner source/ /work/repo/
WORKDIR /work/repo
RUN python -m pip install -e . \
 && printf '%s\n' "${BASELINE_SHA}" > /opt/baseline/BASELINE_SHA

USER runner
