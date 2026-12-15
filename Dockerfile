FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ai_router.py MUST ship too: main.py imports it lazily on every AI
# endpoint, so omitting it leaves /health green while all AI routes 500
# with ModuleNotFoundError (live incident 2026-12-15).
COPY main.py ai_router.py ./

# SQLite fallback + uploads live here when Supabase is not configured.
# Mount a volume at /app/data on hosts that support it, or set
# SUPABASE_URL/SUPABASE_KEY for durable cloud persistence.
RUN mkdir -p /app/data/uploads
ENV SITESHIELD_DB_PATH=/app/data/siteshield.db
ENV UPLOAD_DIR=/app/data/uploads
ENV PORT=8080

EXPOSE 8080
CMD ["python", "main.py"]
