FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем только код приложения; .env, data и legacy в образ не попадают.
COPY *.py ./

RUN mkdir -p /app/data

CMD ["python", "main.py"]
