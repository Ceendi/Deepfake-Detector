# syntax=docker/dockerfile:1.7
FROM maven:3.9.16-eclipse-temurin-21-alpine@sha256:308cba8b638ed7e4658cea3f8399066219466211c805f6d5728c3c9c7614661b AS builder
WORKDIR /source
RUN apk add --no-cache python3
# v6.5.1, pinned to its commit and archive checksum rather than a moving tag.
ADD --checksum=sha256:9bd4eaa2c3b1ddad8b071b9c4cfcd30c81205954a6ed63672c34dc3c4801d0ce https://codeload.github.com/adorsys/keycloak-config-cli/legacy.tar.gz/90c97fc0f8968286400be7bcb27f8165581003f2 /tmp/source.tar.gz
RUN tar -xzf /tmp/source.tar.gz --strip-components=1 && rm /tmp/source.tar.gz
COPY patch_dependencies.py /tmp/patch_dependencies.py
RUN python3 /tmp/patch_dependencies.py pom.xml \
    && mvn -B -ntp package -Dlicense.skip=true -Dlicense.skipCheckFileHeader=true -Dmaven.test.skip=true -Dlicense.skipCheckLicense \
        -Dcheckstyle.skip -Dmaven.site.skip=true -Dmaven.javadoc.skip=true -Dmaven.gitcommitid.skip=true

FROM eclipse-temurin:21-jre-alpine@sha256:5d7689f47d670aca766b9503a70bccc2d73b4eb9221ae8f714ae958313c4ce70
# Takes Alpine security fixes released after the base image was built.
RUN apk upgrade --no-cache
COPY --from=builder /source/target/keycloak-config-cli.jar /app/keycloak-config-cli.jar
ENV KEYCLOAK_SSL_VERIFY=true IMPORT_FILES_LOCATIONS=file:/config/*
USER 65534:65534
ENTRYPOINT ["java", "-jar", "/app/keycloak-config-cli.jar"]
