FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY outreach ./outreach
ENV DATA_DIR=/app/data SESSIONS_DIR=/app/sessions PYTHONUNBUFFERED=1
CMD ["python", "-m", "outreach.main"]
