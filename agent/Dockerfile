# IJOMS skincare assistant API. Build and deploy from this folder (agent/):
#     fly deploy --ha=false
# One image, two Fly process groups (fly.toml [processes]): `web` (uvicorn) and `worker`
# (python -m ijoms_agent.worker). With STORE=memory keep exactly one web machine; see fly.toml.
FROM python:3.14-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

# Exact pins from requirements.txt (the versions the tests passed on).
COPY requirements.txt ./requirements.txt
RUN pip install -r requirements.txt

# Code, catalogue data and the SQL migrations (for `python -m ijoms_agent.db migrate`, e.g. as a Fly
# release command). .dockerignore keeps out .env (the key comes from Fly secrets), the venv, tests
# and evals.
COPY ijoms_agent ./ijoms_agent
COPY data ./data
COPY migrations ./migrations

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
