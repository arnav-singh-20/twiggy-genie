FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --create-home twiggy && chown twiggy /srv
USER twiggy
ENV PORT=8000
# One worker: the login rate limiter lives in memory. --proxy-headers gives it the real client address.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'"]
