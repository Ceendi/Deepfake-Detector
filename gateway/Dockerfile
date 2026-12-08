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
RUN addgroup -S app && adduser -S app -G app
WORKDIR /app
COPY --from=build /app/extracted/lib ./lib
COPY --from=build /app/extracted/app.jar ./app.jar
# /tmp is a noexec tmpfs, so Netty cannot load its epoll library from there; use NIO from the start.
ENV JAVA_TOOL_OPTIONS="-XX:+UseCompactObjectHeaders -XX:MaxRAMPercentage=75 -Dio.netty.transport.noNative=true"
# JEP 483 AOT cache trained offline on the runtime JRE and flags; -XX:+UseSerialGC matches
# container ergonomics under mem_limit <= 1g so the AOT code cache stays enabled, -Xmx512m
# keeps UseCompressedOops enabled even on high-RAM builders, and 0444 keeps it read-only.
# BuildKit exports its own OTEL_* tracing settings into RUN steps; the app must not see them.
RUN for v in $(env | grep -o '^OTEL_[A-Z_]*'); do unset "$v"; done \
    && REDIS_PASSWORD=aot EUREKA_USER=aot EUREKA_PASSWORD=aot EUREKA_CSRF_TOKEN=aot \
    LOGGING_STRUCTURED_FORMAT_CONSOLE=ecs \
    java -XX:+UseSerialGC -Xmx512m -XX:AOTCacheOutput=app.aot -Dspring.context.exit=onRefresh -jar app.jar \
        --eureka.client.register-with-eureka=false \
        --eureka.client.fetch-registry=false \
    && chmod 444 app.aot \
    && rm -rf /tmp/*
USER app
EXPOSE 8080 9090
ENTRYPOINT ["java", "-XX:AOTCache=app.aot", "-jar", "app.jar"]
