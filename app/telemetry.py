import sentry_sdk

from app.config import Settings


def data_collection(settings: Settings) -> dict:
    return {
        "user_info": False,
        "http_bodies": [],
        "stack_frame_variables": False,
        "gen_ai": {"inputs": settings.trace_content, "outputs": settings.trace_content},
    }


def init_telemetry(settings: Settings) -> bool:
    if not settings.sentry_dsn:
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        traces_sample_rate=1.0,
        data_collection=data_collection(settings),
    )
    return True
