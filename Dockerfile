FROM python:3.13-alpine
WORKDIR /app
COPY server.py index.html /app/
RUN addgroup -S app && adduser -S -G app -u 10001 app && chown -R app:app /app
ENV DATA_FILE=/data/data.json PORT=8092 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8092
USER app
CMD ["python3", "/app/server.py"]
