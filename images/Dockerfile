# Copies matrix-docker-ansible-deploy's images into the registry, and
# publishes everything interzone needs to its IPFS swarm.
FROM ipfs/kubo:v0.43.1 AS kubo
FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates git python3 python3-cryptography python3-jinja2 python3-yaml skopeo \
    && rm -rf /var/lib/apt/lists/*
COPY --from=kubo /usr/local/bin/ipfs /usr/local/bin/ipfs
COPY list_mdad_images.py mdad_images.py github_prs.py publish_ipfs.py go_proxy.py apps.py /app/
ENTRYPOINT ["python3", "-u", "/app/mdad_images.py"]
