FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ezviz_local ./ezviz_local

ENV PYTHONUNBUFFERED=1
EXPOSE 8666 8820

CMD ["python3", "-m", "ezviz_local.ha_bridge"]
