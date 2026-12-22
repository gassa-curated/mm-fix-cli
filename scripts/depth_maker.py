"""Every-tick maker driven by execution reports on the shared FIX session."""
async def run(context, settings):
    await context.depth_loop(settings)
