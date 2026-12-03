"""Browser construction; the public wrapper always creates an anonymous context."""


_BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}


def _block_heavy_resources(route):
    if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
        return route.abort()
    return route.continue_()


def create_browser_context(playwright, storage_state=None):
    browser = playwright.chromium.launch(headless=True, args=[
        "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
        "--disable-extensions", "--disable-background-networking",
        "--disable-default-apps", "--mute-audio",
    ])
    version = browser.version
    if not isinstance(version, str):
        version = "131.0.0.0"
    options = {"viewport": {"width": 1280, "height": 800}, "locale": "vi-VN",
               "user_agent": f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36"}
    if storage_state is not None:
        options["storage_state"] = storage_state
    try:
        context = browser.new_context(**options)
        context.route("**/*", _block_heavy_resources)
        return context
    except Exception:
        browser.close()
        raise


def create_public_context(playwright, platform: str):
    return create_browser_context(playwright)
