import os

# The test suite must never report to a real Sentry project, even when the
# terminal that runs it still has TRAMO_SENTRY_DSN set for the server.
os.environ["TRAMO_SENTRY_DSN"] = ""