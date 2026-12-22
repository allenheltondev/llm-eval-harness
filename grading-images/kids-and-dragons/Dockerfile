# What kids-and-dragons' hidden tests run in: node and the packages its lockfile names.
# The build context is the repository's manifests alone (grading-images/build.py).
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS deps
WORKDIR /deps
COPY . .
RUN --mount=type=secret,id=ca \
    if [ -s /run/secrets/ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/ca; fi; \
    npm ci --ignore-scripts --no-audit --no-fund
# npm links each workspace to the copy it installed from. Here they must be the checkout's.
RUN set -eu; \
    for link in node_modules/@kad/*; do \
      test -L "$link"; \
      ln -sfn "/work/packages/$(basename "$(readlink "$link")")" "$link"; \
    done; \
    test "$(readlink node_modules/@kad/shared)" = /work/packages/shared; \
    # A nested one would be hidden by the mount, and its version silently another.
    test -z "$(find packages -name node_modules)"

FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e
# What the repository's own tests start: git, ps, and python3 with the packages its
# requirements-dev.txt names. That file pins nothing; requirements.txt here does.
COPY --from=image kids-and-dragons/requirements.txt /tmp/requirements.txt
RUN --mount=type=secret,id=ca set -eu; \
    if [ -s /run/secrets/ca ]; then export PIP_CERT=/run/secrets/ca; fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends git procps python3 python3-pip; \
    pip3 install --break-system-packages --no-cache-dir --require-hashes --only-binary :all: \
      -r /tmp/requirements.txt; \
    apt-get purge -y --auto-remove python3-pip; \
    rm -rf /var/lib/apt/lists/* /tmp/requirements.txt; \
    python3 -c 'import numpy, PIL'
# At the root: Node looks for packages in every directory above the importing file, so all
# of /work finds them here and mounting a checkout hides nothing.
COPY --from=deps /deps/node_modules /node_modules
# npx never asks a registry: a package that is not here fails at once.
ENV PATH=/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    NPM_CONFIG_OFFLINE=true NPM_CONFIG_UPDATE_NOTIFIER=false
COPY --from=image entrypoint.sh /usr/local/bin/grading-entrypoint
WORKDIR /work
ENTRYPOINT ["grading-entrypoint"]
