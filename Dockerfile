FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
ARG GIT_COMMIT=
ENV GIT_COMMIT=$GIT_COMMIT
COPY app/ .
CMD ["python", "main.py"]
