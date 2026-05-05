FROM python:3.12-slim

RUN useradd -m -u 1000 monitor

WORKDIR /app

RUN pip install --no-cache-dir docker==7.1.0 requests==2.32.3

COPY monitor.py /app/monitor.py

# Note: container needs to be in the docker group on the HOST to read
# /var/run/docker.sock (mounted read-only). The exact gid varies (we set
# group_add: [docker] in compose). Running as non-root user `monitor`.
USER monitor

CMD ["python", "-u", "/app/monitor.py"]
