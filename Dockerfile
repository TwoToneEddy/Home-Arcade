FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENV HOMEARCADE_CLIENT_DIR=/opt/homearcade/dist/clients
WORKDIR /opt/homearcade
COPY . .
# Debian distributes the upstream RAR decoder in its non-free component.
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends unrar \
    && rm -rf /var/lib/apt/lists/*
RUN python -m pip install --no-cache-dir '.[server]' \
    && groupadd --gid 10001 homearcade \
    && useradd --system --uid 10001 --gid homearcade --no-create-home homearcade \
    && install -d -m 0700 -o homearcade -g homearcade /var/lib/homearcade

USER homearcade
EXPOSE 48960/tcp 48961/udp
ENTRYPOINT ["homearcade-server"]
CMD ["--bind", "0.0.0.0", "--data", "/var/lib/homearcade", "--library", "/library"]
