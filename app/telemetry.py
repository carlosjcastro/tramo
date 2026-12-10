import sentry_sdk

from app.config import Settings


def init_telemetry(settings: Settings) -> bool:
    if not settings.sentry_dsn:
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        traces_sample_rate=1.0,
        send_default_pii=False,
    )
    return True
