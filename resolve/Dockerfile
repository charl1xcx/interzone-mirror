# A resolver: the distro's own package manager, used only to list packages.
ARG BASE
FROM ${BASE}
COPY resolve.sh /usr/local/bin/resolve
ENTRYPOINT ["/bin/sh", "/usr/local/bin/resolve"]
