FROM eclipse-temurin:25-jdk-alpine AS build
WORKDIR /app
COPY mvnw .
COPY .mvn ./.mvn
COPY pom.xml .
RUN chmod +x mvnw && ./mvnw dependency:go-offline -B || true
COPY src ./src
RUN ./mvnw package -DskipTests \
    && java -Djarmode=tools -jar target/*.jar extract --application-filename app.jar --destination extracted

FROM eclipse-temurin:25-jre-alpine
# Takes Alpine security fixes released after the base image was built.
RUN apk upgrade --no-cache
# ffmpeg provides ffprobe, used by the upload validation subprocess. Without it the container
# would throw IOException at runtime even though local tests (host ffprobe) pass.
RUN apk add --no-cache ffmpeg
RUN addgroup -S app && adduser -S app -G app
WORKDIR /app
COPY --from=build /app/extracted/lib ./lib
COPY --from=build /app/extracted/app.jar ./app.jar
ENV JAVA_TOOL_OPTIONS="-XX:+UseCompactObjectHeaders -XX:MaxRAMPercentage=75"
# JEP 483 AOT cache trained offline on the runtime JRE and flags; -XX:+UseSerialGC matches
# container ergonomics under mem_limit <= 1g so the AOT code cache stays enabled, Hibernate
# initializes against a declared PostgreSQL product name without touching Postgres, and 0444
# keeps it read-only.
# BuildKit exports its own OTEL_* tracing settings into RUN steps; the app must not see them.
RUN for v in $(env | grep -o '^OTEL_[A-Z_]*'); do unset "$v"; done \
    && FILE_SERVICE_DB_USER=aot FILE_SERVICE_DB_PASSWORD=aot \
    EUREKA_USER=aot EUREKA_PASSWORD=aot EUREKA_CSRF_TOKEN=aot \
    S3_FILE_SERVICE_KEY=aot S3_FILE_SERVICE_SECRET=aot \
    LOGGING_STRUCTURED_FORMAT_CONSOLE=ecs \
    java -XX:+UseSerialGC -Xmx512m -XX:AOTCacheOutput=app.aot -Dspring.context.exit=onRefresh -jar app.jar \
        --spring.flyway.enabled=false \
        --spring.datasource.hikari.initialization-fail-timeout=-1 \
        --spring.jpa.properties.hibernate.boot.allow_jdbc_metadata_access=false \
        --spring.jpa.properties.jakarta.persistence.database-product-name=PostgreSQL \
        --eureka.client.register-with-eureka=false \
        --eureka.client.fetch-registry=false \
    && chmod 444 app.aot \
    && rm -rf /tmp/*
USER app
EXPOSE 8081
ENTRYPOINT ["java", "-XX:AOTCache=app.aot", "-jar", "app.jar"]
