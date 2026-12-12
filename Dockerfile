FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ARG WITH_REMOTE_BACKUP=0
RUN if [ "$WITH_REMOTE_BACKUP" = "1" ]; then apt-get update && apt-get install -y --no-install-recommends age rclone && rm -rf /var/lib/apt/lists/*; fi
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY *.py catalog.json subgroups.json ./
COPY sources/ ./sources/
CMD ["python", "bot.py"]
