"""API Routes Module.

Protocol Version: 1.0
"""
from fastapi import APIRouter

from synapse.api.routes import (
    agents,
    cognition,
    development,
    growth,
    horizon,
    integrations,
    model_governance,
    neural_core,
    providers,
    replication,
    router,
    runtime_config,
    settings,
    taskboard,
    teaching,
    tools_platform,
    training,
)

PROTOCOL_VERSION: str = "1.0"

api_router = APIRouter()

# Include all route modules
api_router.include_router(providers.router, prefix="/providers", tags=["providers"])
api_router.include_router(agents.router, prefix="/agents", tags=["agents"])
api_router.include_router(development.router, prefix="/development", tags=["development"])
api_router.include_router(teaching.router, prefix="/teaching", tags=["teaching"])
api_router.include_router(taskboard.router, prefix="/taskboard", tags=["taskboard"])
api_router.include_router(cognition.router, prefix="/cognition", tags=["cognition"])
api_router.include_router(neural_core.router, prefix="/neural-core", tags=["neural-core"])
api_router.include_router(horizon.router, prefix="/horizon", tags=["horizon"])
api_router.include_router(runtime_config.router, prefix="/runtime-config", tags=["runtime-config"])
api_router.include_router(integrations.router, prefix="/integrations", tags=["integrations"])
api_router.include_router(replication.router, prefix="/replication", tags=["replication"])
api_router.include_router(training.router, prefix="/training", tags=["training"])
api_router.include_router(growth.router, prefix="/growth", tags=["growth"])
api_router.include_router(settings.router, prefix="/settings", tags=["settings"])
api_router.include_router(router.router, prefix="/router", tags=["router"])
api_router.include_router(tools_platform.router, prefix="/platform", tags=["platform"])
api_router.include_router(
    model_governance.router, prefix="/platform/models", tags=["model-governance"]
)
