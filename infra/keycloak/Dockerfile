# Keycloak with the login theme built from frontend sources (context: frontend/), so the
# auth profile needs neither a committed JAR nor Node.js, Java or Maven on the host.
FROM maven:3.9.16-eclipse-temurin-21-alpine@sha256:308cba8b638ed7e4658cea3f8399066219466211c805f6d5728c3c9c7614661b AS theme
RUN apk add --no-cache nodejs npm
WORKDIR /frontend
COPY package.json package-lock.json ./
# Skips the husky prepare hook: there is no Git checkout inside the build.
RUN npm ci --ignore-scripts
COPY . .
# Type checking stays in the frontend CI job; tests import fixtures outside this context.
RUN ./node_modules/.bin/vite build && ./node_modules/.bin/keycloakify build

FROM quay.io/keycloak/keycloak:26.8.2
COPY --from=theme /frontend/dist_keycloak/keycloak-theme.jar /opt/keycloak/providers/keycloak-theme.jar
USER 1000
# Pre-augment Quarkus with the repo's build-time options so CI and prod can boot with
# `start --optimized`. `docker-compose.yml` still runs `start-dev` for local development.
RUN /opt/keycloak/bin/kc.sh build --db=postgres --health-enabled=true --metrics-enabled=true
