FROM python:3.12-slim-trixie

RUN apt-get update && apt-get upgrade -y && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 agentv \
    && useradd --uid 10001 --gid 10001 --home-dir /app --no-create-home agentv

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sample_agent/ ./sample_agent/
RUN chown -R 10001:10001 /app

EXPOSE 5001
WORKDIR /app/sample_agent
USER agentv

ENV FLASK_RUN_HOST=0.0.0.0
CMD ["flask", "--app", "agent_app", "run", "--host", "0.0.0.0", "--port", "5001"]
