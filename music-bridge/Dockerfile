FROM python:3.13-alpine

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY music_source.py server.py track_dedup.py ./

EXPOSE 8769
CMD ["python3", "server.py"]
