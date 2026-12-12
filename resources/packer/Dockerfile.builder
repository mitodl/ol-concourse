# Image for `packer build` (mitodl/concourse-packer-resource-builder). bilder's
# templates provision with pyinfra through shell-local, so this starts from the
# ol-infrastructure image, which has pyinfra and bilder's dependencies installed.
# The pins below must match Dockerfile; Renovate bumps both files in one PR.
# renovate: datasource=github-releases depName=hashicorp/packer extractVersion=^v(?<version>.+)$
ARG PACKER_VERSION=1.16.3
# renovate: datasource=github-releases depName=hashicorp/packer-plugin-amazon extractVersion=^v(?<version>.+)$
ARG PACKER_PLUGIN_AMAZON_VERSION=1.8.4

FROM python:3.14-alpine@sha256:5862d971d1f0ae26b258cefa4e893556b1d3aba81bd2ff30888704ad378bab67 AS packer-download
ARG PACKER_VERSION
WORKDIR /tmp/packer
SHELL ["/bin/ash", "-eo", "pipefail", "-c"]
# HashiCorp's release signing key; fingerprint from
# https://developer.hashicorp.com/well-architected-framework/operational-excellence/verify-hashicorp-binary
ARG HASHICORP_GPG_FINGERPRINT=C874011F0AB405110D02105534365D9472D7468F
RUN apk add --no-cache curl gnupg && \
    curl -fsSLO "https://releases.hashicorp.com/packer/${PACKER_VERSION}/packer_${PACKER_VERSION}_linux_amd64.zip" && \
    curl -fsSLO "https://releases.hashicorp.com/packer/${PACKER_VERSION}/packer_${PACKER_VERSION}_SHA256SUMS" && \
    curl -fsSLO "https://releases.hashicorp.com/packer/${PACKER_VERSION}/packer_${PACKER_VERSION}_SHA256SUMS.sig" && \
    curl -fsSL https://www.hashicorp.com/.well-known/pgp-key.txt | gpg --batch --import && \
    gpg --batch --status-fd 1 --verify "packer_${PACKER_VERSION}_SHA256SUMS.sig" "packer_${PACKER_VERSION}_SHA256SUMS" \
      | grep -E "^\[GNUPG:\] VALIDSIG .* ${HASHICORP_GPG_FINGERPRINT}\$" && \
    grep " packer_${PACKER_VERSION}_linux_amd64.zip\$" "packer_${PACKER_VERSION}_SHA256SUMS" | sha256sum -c - && \
    unzip "packer_${PACKER_VERSION}_linux_amd64.zip" -d /usr/local/bin/

FROM mitodl/ol-infrastructure:latest@sha256:f15c85c61c3aa1a262f93bdda6b019c054ef5fbe4d26f9c666a67c46cdcc003e

ENV PYTHONUNBUFFERED=1
COPY --from=packer-download /usr/local/bin/packer /usr/local/bin/packer

# Packer's SSH communicator and pyinfra both connect to the build instance.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --no-install-recommends -y openssh-client && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# The resource gets its own venv so concoursetools can't change the
# ol-infrastructure packages pyinfra runs with; pyinfra stays on the system Python.
RUN python3 -m venv /opt/venv
COPY dist/ /tmp/dist/
RUN /opt/venv/bin/pip install --no-cache-dir /tmp/dist/*.whl && rm -rf /tmp/dist

WORKDIR /opt/resource/
COPY concourse.py ./concourse.py
COPY packer.py ./packer.py
COPY io_utils.py ./io_utils.py

ARG PACKER_PLUGIN_AMAZON_VERSION
RUN packer plugins install github.com/hashicorp/amazon "v${PACKER_PLUGIN_AMAZON_VERSION}"
RUN /opt/venv/bin/python3 -m concoursetools assets . -r concourse.py

ENV PATH="/opt/venv/bin:$PATH"
ENTRYPOINT ["python3"]
