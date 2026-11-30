FROM postgres:18.7-alpine3.24@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71

# Takes Alpine security fixes released after the base image was built.
RUN apk upgrade --no-cache

# The upstream gosu binary embeds an outdated Go standard library. The official
# entrypoint only needs its user-switch-and-exec behavior, provided by su-exec.
RUN apk add --no-cache su-exec \
    && apk upgrade --no-cache su-exec \
    && su_exec_version="$(apk info -v --installed su-exec)" \
    && case "$(apk version -t "${su_exec_version#su-exec-}" 0.3-r0)" in '='|'>') ;; *) exit 1 ;; esac \
    && rm /usr/local/bin/gosu \
    && sed -i 's/exec gosu /exec su-exec /g' /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /var/lib/postgresql/data \
    && chown postgres:postgres /var/lib/postgresql/data

USER postgres
