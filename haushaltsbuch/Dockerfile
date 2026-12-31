FROM python:3.12-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/JensRoessler/HaushaltsApp.git /tmp/repo \
    && cp -r /tmp/repo/app /app/app \
    && cp -r /tmp/repo/config /app/config \
    && cp -r /tmp/repo/static /app/static \
    && cp /tmp/repo/requirements.txt /app/requirements.txt \
    && rm -rf /tmp/repo

RUN pip install --no-cache-dir -r /app/requirements.txt

COPY run.sh /app/run.sh
RUN chmod +x /app/run.sh

ENV HAUSHALTSBUCH_DB=/data/haushaltsbuch.db
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

CMD ["/app/run.sh"]
