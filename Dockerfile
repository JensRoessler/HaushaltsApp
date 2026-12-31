FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app
COPY config /app/config
COPY static /app/static
COPY run.sh /app/run.sh
RUN chmod +x /app/run.sh

ENV HAUSHALTSBUCH_DB=/data/haushaltsbuch.db
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

CMD ["/app/run.sh"]
