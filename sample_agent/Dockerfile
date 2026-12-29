# Use a Debian Trixie slim Python image with a CVE floor
FROM python:3.12-slim-trixie

# Upgrade OS packages to apply security patches
RUN apt-get update && apt-get upgrade -y && apt-get clean && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Set the working directory
WORKDIR /app

# Copy requirements (Agent only needs Flask, requests, etc.)
COPY requirements.txt .

# Install dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Create non-root user and copy the sample agent code with least-privilege ownership
RUN groupadd --system --gid 10001 agentv \
    && useradd --system --uid 10001 --gid agentv --home-dir /app --shell /usr/sbin/nologin agentv
COPY --chown=agentv:agentv sample_agent/ ./sample_agent/

# Expose the Flask port
EXPOSE 5001

# Set the working directory to where the agent app resides
WORKDIR /app/sample_agent

USER agentv

# Run the flask app bound for container networking
CMD ["flask", "--app", "agent_app:app", "run", "--host", "0.0.0.0", "--port", "5001", "--no-debugger", "--no-reload"]
