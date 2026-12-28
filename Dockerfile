# Processync worker — the primary install channel.
#
#   docker build -t processync .
#
# pair once (the identity and pairing live in the /data volume):
#   docker run --rm -it -v processync-data:/data \
#       -e PROCESSYNC_SERVER=http://your-server:8008 processync pair
#
# then run it:
#   docker compose up -d        (see docker-compose.yml)
# or
#   docker run -d --name processync --restart unless-stopped \
#       -v processync-data:/data -p 127.0.0.1:8799:8799 processync
#
# the worker is off until it's toggled on at the server
# (Settings → Workers). the status page is on 127.0.0.1:8799.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir .

ENV PROCESSYNC_HOME=/data
VOLUME ["/data"]
EXPOSE 8799

ENTRYPOINT ["processync"]
CMD ["run"]
