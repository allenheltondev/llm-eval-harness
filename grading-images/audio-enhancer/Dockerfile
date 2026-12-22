# What audio-enhancer's hidden tests run in: node and the packages web/'s lockfile names.
# The build context is the repository's manifests alone (grading-images/build.py).
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS deps
WORKDIR /deps
COPY . .
RUN --mount=type=secret,id=ca \
    if [ -s /run/secrets/ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/ca; fi; \
    cd web && npm ci --ignore-scripts --no-audit --no-fund

FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e
# At the root: Node looks for packages in every directory above the importing file, so
# /work/web (and /work/api/src, which it imports) finds them here.
COPY --from=deps /deps/web/node_modules /node_modules
# npx never asks a registry: a package that is not here fails at once.
ENV PATH=/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    NPM_CONFIG_OFFLINE=true NPM_CONFIG_UPDATE_NOTIFIER=false
COPY --from=image entrypoint.sh /usr/local/bin/grading-entrypoint
WORKDIR /work
ENTRYPOINT ["grading-entrypoint"]
