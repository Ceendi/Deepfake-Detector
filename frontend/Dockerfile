# Production SPA: static Vite build served by unprivileged nginx, /api proxied to the gateway.
FROM node:26.13.1-alpine3.24@sha256:6bd9ab43c0ec0190ca7b2d193906cb8b7edf6e7f4afa43ddeccd6452710bffb5 AS build
WORKDIR /app
COPY package.json package-lock.json ./
# Skips the husky prepare hook: there is no Git checkout inside the build.
RUN npm ci --ignore-scripts
COPY . .
# Fallbacks inlined by Vite; the running container overrides them through /config.js.
ARG VITE_API_BASE_URL=/api
ARG VITE_KEYCLOAK_URL=http://localhost:8180
ARG VITE_KEYCLOAK_REALM=deepfake
ARG VITE_KEYCLOAK_CLIENT_ID=deepfake-web
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL \
    VITE_KEYCLOAK_URL=$VITE_KEYCLOAK_URL \
    VITE_KEYCLOAK_REALM=$VITE_KEYCLOAK_REALM \
    VITE_KEYCLOAK_CLIENT_ID=$VITE_KEYCLOAK_CLIENT_ID
# Type checking and tests stay in the frontend CI job.
RUN ./node_modules/.bin/vite build && \
    node nginx/render-csp.mjs dist/index.html nginx/default.conf.template > /app/default.conf.template

FROM ghcr.io/nginx/nginx-unprivileged:1.31.10-alpine3.24@sha256:2f67b750ab262c5821e067286dd0dc1adaee0ee8418fbe4956e751ac614b668a
# Takes Alpine security fixes released after the base image was built.
USER root
RUN apk upgrade --no-cache
# The image's entrypoint renders templates with envsubst, only for variables that are set.
# API_BASE_URL and KEYCLOAK_* reach the browser as /config.js.
ENV GATEWAY_URL=http://gateway:8080 \
    NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1 \
    API_BASE_URL=/api \
    MEDIA_URL=http://localhost:8333 \
    KEYCLOAK_URL=http://localhost:8180 \
    KEYCLOAK_REALM=deepfake \
    KEYCLOAK_CLIENT_ID=deepfake-web
COPY --from=build /app/default.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
# Back to the base image's nginx user (101); stated explicitly so scanners can verify it.
USER 101
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
