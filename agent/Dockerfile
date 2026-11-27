# IJOMS skincare assistant API. Build and deploy from this folder (agent/):
#     fly deploy --ha=false        (see fly.toml: exactly ONE machine in Phase 1)
FROM python:3.14-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

# Exact pins from requirements.txt (the versions the tests passed on).
COPY requirements.txt ./requirements.txt
RUN pip install -r requirements.txt

# Code and catalogue data only. .dockerignore keeps out .env (the key comes from Fly secrets),
# the venv, tests, evals and migrations.
COPY ijoms_agent ./ijoms_agent
COPY data ./data

# Drop root: this container holds the Gemini key. Code stays root-owned (read-only to the app).
RUN useradd --system --create-home --uid 10001 agent
USER agent

ENV PORT=8080 APP_ENV=production
EXPOSE 8080
# exec: uvicorn becomes PID 1 and receives SIGTERM from Fly, then drains in-flight requests.
# --no-access-log: uvicorn's access log prints client IPs; the app writes a redacted one.
# No --proxy-headers: X-Forwarded-For can be forged. The app reads the client IP only from the
# header named by TRUSTED_PROXY (fly: Fly-Client-IP, cloudflare: CF-Connecting-IP, none: neither).
# --timeout-graceful-shutdown 75 covers the 65 s request budget; fly.toml kill_timeout (85 s) is longer.
CMD ["sh", "-c", "exec uvicorn ijoms_agent.service:app --host 0.0.0.0 --port ${PORT} --no-access-log --timeout-graceful-shutdown 75 --timeout-keep-alive 5"]
