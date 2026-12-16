import sentry_sdk

from app.config import Settings

IP_HEADER_TERMS = ("forwarded", "real-ip", "client-ip", "connecting-ip")


def data_collection(settings: Settings) -> dict:
    return {
        "user_info": False,
        "http_headers": {"request": {"mode": "denylist", "terms": list(IP_HEADER_TERMS)}},
        "http_bodies": [],
        "stack_frame_variables": False,
        "gen_ai": {"inputs": settings.trace_content, "outputs": settings.trace_content},
    }


def without_local_paths(event: dict, hint: dict) -> dict:
    for section in ("exception", "threads"):
        for value in (event.get(section) or {}).get("values") or []:
            for frame in (value.get("stacktrace") or {}).get("frames") or []:
                frame.pop("abs_path", None)
    return event


def init_telemetry(settings: Settings) -> bool:
    if not settings.sentry_dsn:
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        traces_sample_rate=1.0,
        server_name="",
        before_send=without_local_paths,
        data_collection=data_collection(settings),
    )
    return True