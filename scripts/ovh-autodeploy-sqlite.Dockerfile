# syntax=docker/dockerfile:1
ARG NODE_IMAGE=node:24.21.0-trixie-slim@sha256:173f125896c3b47ddf056734c7ea789d04595a6a08769a8f78e0df642781fb66
ARG DOLBOM_BUILD_MODE=hosted

FROM ${NODE_IMAGE} AS dependencies
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
COPY . .
RUN npm install --global --no-audit --no-fund pnpm@10.33.0 && pnpm install --frozen-lockfile

# Build against a fresh schema-only database, never an operational snapshot.
FROM dependencies AS sqlite-draft
RUN --network=none DOLBOM_LOCAL_DRAFT_DB=build.db TURSO_DATABASE_URL=file:./.tmp/build.db node scripts/create-test-db.mjs

FROM dependencies AS builder-base
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 NODE_OPTIONS=--max-old-space-size=1536
RUN pnpm run lint --ignore-pattern healthcheck.cjs && node --check healthcheck.cjs
RUN pnpm exec tsc --noEmit

FROM builder-base AS builder-hosted
RUN --mount=type=secret,id=buildenv,target=/run/secrets/build.json,required=true node -e 'Object.assign(process.env, JSON.parse(require("node:fs").readFileSync("/run/secrets/build.json","utf8"))); require("node:child_process").execFileSync("node",["node_modules/next/dist/bin/next","build"],{stdio:"inherit"})'

FROM builder-base AS builder-sqlite
RUN --network=none --mount=type=bind,from=sqlite-draft,source=/app/.tmp/build.db,target=/run/dolbomjigi/app.sqlite \
    set -eu; db_dir="$(mktemp -d)"; trap 'rm -rf -- "$db_dir"' EXIT; \
    install -m 0600 /run/dolbomjigi/app.sqlite "$db_dir/app.sqlite"; \
    TURSO_DATABASE_URL="file:$db_dir/app.sqlite" TURSO_AUTH_TOKEN=local-file-unused \
    NEXT_PUBLIC_LOCAL_PREVIEW=0 node node_modules/next/dist/bin/next build

FROM builder-${DOLBOM_BUILD_MODE} AS builder

FROM ${NODE_IMAGE} AS runtime
ARG REVISION
LABEL org.opencontainers.image.revision=${REVISION}
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PORT=3000 HOSTNAME=0.0.0.0
RUN groupadd --gid 1001 nextjs && useradd --uid 1001 --gid nextjs --no-create-home nextjs
COPY --from=builder --chown=1001:1001 /app/.next/standalone ./
COPY --from=builder --chown=1001:1001 /app/.next/static ./.next/static
COPY --from=builder --chown=1001:1001 /app/public ./public
COPY --chown=1001:1001 healthcheck.cjs ./healthcheck.cjs
USER 1001:1001
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 CMD ["node","healthcheck.cjs"]
CMD ["node","server.js"]
