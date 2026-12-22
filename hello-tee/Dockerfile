FROM python:3.12.16-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
WORKDIR /app
COPY server.py index.html ./
# Stateless example — no VOLUME here. If you add [storage] paths to
# enclava.toml, each path must be declared VOLUME in this image (the workload
# rootfs is read-only; enclava-init bind-mounts into declared volumes only).
EXPOSE 8080
CMD ["python3", "/app/server.py"]
