FROM docker.io/library/python:3.12-alpine
# Nur Python-Standardbibliothek, keine Fremdpakete.
WORKDIR /app
COPY app/ /app/
COPY tests/ /app/tests/
# Tests laufen beim Bauen. Schlägt einer fehl, wird das Add-on nicht gebaut.
RUN cd /app && python3 tests/test_engine.py
CMD ["python3", "-u", "/app/main.py"]
