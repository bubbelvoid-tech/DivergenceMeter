FROM python:3.12-slim

WORKDIR /app
COPY . .

# --bind 0.0.0.0 so the port is reachable from outside the container
ENV PORT=8000 BIND=0.0.0.0
VOLUME /app/data
EXPOSE 8000

HEALTHCHECK --interval=60s --timeout=5s --start-period=40s \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/divergence',timeout=4)"

CMD ["python3", "divergence-meter-local.py"]
