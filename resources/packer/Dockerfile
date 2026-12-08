# Dockerfile.builder repeats these pins; Renovate bumps both files in one PR.
# renovate: datasource=github-releases depName=hashicorp/packer extractVersion=^v(?<version>.+)$
ARG PACKER_VERSION=1.16.3
# renovate: datasource=github-releases depName=hashicorp/packer-plugin-amazon extractVersion=^v(?<version>.+)$
ARG PACKER_PLUGIN_AMAZON_VERSION=1.8.4

FROM python:3.14-alpine@sha256:5862d971d1f0ae26b258cefa4e893556b1d3aba81bd2ff30888704ad378bab67 AS packer-download
ARG PACKER_VERSION
WORKDIR /tmp/packer
SHELL ["/bin/ash", "-eo", "pipefail", "-c"]
RUN apk add --no-cache curl && \
    curl -fsSLO "https://releases.hashicorp.com/packer/${PACKER_VERSION}/packer_${PACKER_VERSION}_linux_amd64.zip" && \
    curl -fsSLO "https://releases.hashicorp.com/packer/${PACKER_VERSION}/packer_${PACKER_VERSION}_SHA256SUMS" && \
    grep " packer_${PACKER_VERSION}_linux_amd64.zip\$" "packer_${PACKER_VERSION}_SHA256SUMS" | sha256sum -c - && \
    unzip "packer_${PACKER_VERSION}_linux_amd64.zip" -d /usr/local/bin/

FROM python:3.14-alpine@sha256:5862d971d1f0ae26b258cefa4e893556b1d3aba81bd2ff30888704ad378bab67

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1

COPY --from=packer-download /usr/local/bin/packer /usr/local/bin/packer

# Install OpenSSH for Packer SSH communicator
RUN apk add --no-cache openssh-client

COPY dist/ dist/
RUN python3 -m pip install --upgrade pip && \
    pip install dist/*.whl

WORKDIR /opt/resource/
COPY concourse.py ./concourse.py
COPY packer.py ./packer.py
COPY io_utils.py ./io_utils.py

# Install the pinned Packer Amazon plugin and generate concoursetools asset scripts
ARG PACKER_PLUGIN_AMAZON_VERSION
RUN packer plugins install github.com/hashicorp/amazon "v${PACKER_PLUGIN_AMAZON_VERSION}"
RUN python3 -m concoursetools assets . -r concourse.py

ENTRYPOINT ["python3"]
