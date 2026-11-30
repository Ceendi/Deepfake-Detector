FROM postgres:19.0-alpine3.24@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f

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
