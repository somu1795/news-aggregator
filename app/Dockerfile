# --- Backend ---
FROM python:3.14.10-slim-trixie

# Set environment variables to prevent Python from writing .pyc files and to buffer output
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
# Threads share two of the allocator's heaps, not one each: memory they free is used again, and given back
ENV MALLOC_ARENA_MAX=2

# Install curl (Docker healthcheck).
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl && \
    rm -rf /var/lib/apt/lists/*

# Create a non-root user for security
RUN addgroup --system --gid 1001 app && \
    adduser --system --uid 1001 --ingroup app app

# The archive's directory (the refresher's archive_data volume takes its owner from it)
RUN mkdir /archive && chown app:app /archive

WORKDIR /app

# Copy and install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code and static assets, then set ownership
COPY --chown=app:app . .

# Ensure the entrypoint script is executable
RUN chmod +x ./entrypoint.sh

# Switch to the non-root user
USER app

# Expose the port the app runs on
EXPOSE 8989

# The entrypoint script will execute the main command (Uvicorn)
ENTRYPOINT ["./entrypoint.sh"]
