FROM alpine:3.20

RUN apk add --no-cache stress-ng python3

WORKDIR /app
COPY workload_runner.py /app/workload_runner.py

# Default command runs the dynamic workload loop for Kubernetes pods (Phase 4).
# Phase 3 overrides the command to invoke stress-ng directly for pairwise measurements.
CMD ["python3", "/app/workload_runner.py"]
