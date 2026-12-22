"""Read-only script for observing selected markets and verifying the script runner."""
async def run(context, settings):
    await context.monitor_loop(settings)
