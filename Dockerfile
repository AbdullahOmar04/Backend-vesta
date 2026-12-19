FROM python:3.12-slim

# Don't write .pyc files; print logs straight away instead of buffering them
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

WORKDIR /app

# Install dependencies first so this layer is cached until requirements.txt changes
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Then copy the code (.dockerignore keeps secrets and junk out)
COPY . .

# main.py reads PORT (Render sets it) and defaults to 10000
EXPOSE 10000
CMD ["python", "main.py"]
