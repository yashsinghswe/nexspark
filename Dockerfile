FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# All user data (accounts, resumes, keys, jobs) lives here: mount a persistent disk at /data
ENV JOBAGENT_DATA=/data COOKIE_SECURE=1 PORT=8000
VOLUME /data
EXPOSE 8000
# one worker (runs are tracked in memory), many threads; long timeout for resume uploads
CMD gunicorn -w 1 --threads 8 --timeout 300 -b 0.0.0.0:$PORT server:app
