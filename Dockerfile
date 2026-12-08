FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY relay ./relay

# 8000 = web trial page, 8025 = sample relay SMTP, 8026 = relay query API
EXPOSE 8000 8025 8026

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
