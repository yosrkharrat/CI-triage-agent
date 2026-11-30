# The Temporal CLI, whose `server start-dev` is the free shape's Temporal
# server (infra/terraform/free-cloud-init.yaml). Built here rather than pulled,
# so the VM runs a release pinned by version and by hash, the same one CI tests
# against (.github/workflows/ci.yml).
FROM debian:12-slim

ARG VERSION=1.10.1
ARG SHA256=4c1500e2ce2d4de136e5fe8852d9b7f82eb62f19b6b383b3e0c040519a9d20b1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && curl -sSfL -o /tmp/temporal.tar.gz \
      "https://github.com/temporalio/cli/releases/download/v${VERSION}/temporal_cli_${VERSION}_linux_amd64.tar.gz" \
 && echo "${SHA256}  /tmp/temporal.tar.gz" | sha256sum --check --strict \
 && tar -xzf /tmp/temporal.tar.gz -C /usr/local/bin temporal \
 && rm /tmp/temporal.tar.gz \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

# Owns /data, where the SQLite database lives (mounted from the VM's disk).
RUN useradd --uid 10002 --no-create-home temporal
USER temporal
ENTRYPOINT ["temporal"]
