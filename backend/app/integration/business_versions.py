"""Version selectors for the authorization-bound business research pipeline."""

LEGACY_BUSINESS_VERSION = "business-v3"
EXPERIMENT_PILOT_VERSION = "business-v3-experiment-v1"
EXPERIMENT_REPAIR_VERSION = "business-v3-experiment-v2"
EXPERIMENT_BUSINESS_VERSION = "business-v3-experiment-v3"
EXPERIMENT_REFINEMENT_VERSION = "business-v3-experiment-v4"
EXPERIMENT_DEPTH_VERSION = "business-v3-experiment-v5"
EXPERIMENT_DEPTH_RETRY_VERSION = "business-v3-experiment-v6"
EXPERIMENT_DEPTH_LOCKED_VERSION = "business-v3-experiment-v7"
EXPERIMENT_DEPTH_FINAL_VERSION = "business-v3-experiment-v8"
EXPERIMENT_GROUNDED_RETRY_VERSION = "business-v3-experiment-v9"
EXPERIMENT_BUSINESS_VERSIONS = frozenset({EXPERIMENT_PILOT_VERSION, EXPERIMENT_REPAIR_VERSION,
                                          EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REFINEMENT_VERSION,
                                          EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION,
                                          EXPERIMENT_DEPTH_LOCKED_VERSION, EXPERIMENT_DEPTH_FINAL_VERSION,
                                          EXPERIMENT_GROUNDED_RETRY_VERSION})
ROUTINE_BUSINESS_VERSION = "business-v3-routine-v1"
BUSINESS_VERSIONS = frozenset({LEGACY_BUSINESS_VERSION, ROUTINE_BUSINESS_VERSION, *EXPERIMENT_BUSINESS_VERSIONS})


def business_checkpoint_predecessor(version: str) -> str | None:
    """Controlled upgrades may only read an exact predecessor."""
    return {
        EXPERIMENT_PILOT_VERSION: LEGACY_BUSINESS_VERSION,
        EXPERIMENT_REPAIR_VERSION: EXPERIMENT_PILOT_VERSION,
        EXPERIMENT_BUSINESS_VERSION: EXPERIMENT_REPAIR_VERSION,
        EXPERIMENT_REFINEMENT_VERSION: EXPERIMENT_BUSINESS_VERSION,
        EXPERIMENT_DEPTH_VERSION: EXPERIMENT_REFINEMENT_VERSION,
        EXPERIMENT_DEPTH_RETRY_VERSION: EXPERIMENT_DEPTH_VERSION,
        EXPERIMENT_DEPTH_LOCKED_VERSION: EXPERIMENT_DEPTH_RETRY_VERSION,
        EXPERIMENT_DEPTH_FINAL_VERSION: EXPERIMENT_DEPTH_LOCKED_VERSION,
        EXPERIMENT_GROUNDED_RETRY_VERSION: EXPERIMENT_DEPTH_FINAL_VERSION,
    }.get(version)


def is_experiment_business_job(job_key: str) -> bool:
    return job_key.startswith("outreach-v2:inv-") and any(
        job_key.endswith(":" + version) for version in {ROUTINE_BUSINESS_VERSION, *EXPERIMENT_BUSINESS_VERSIONS}
    )


def is_supported_business_job(job_key: str) -> bool:
    return job_key.startswith("outreach-v2:inv-") and any(
        job_key.endswith(":" + version) for version in BUSINESS_VERSIONS
    )


REVIEWED_STUDY_ORDER = (LEGACY_BUSINESS_VERSION, EXPERIMENT_PILOT_VERSION, EXPERIMENT_REPAIR_VERSION,
                        EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION,
                        EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION, EXPERIMENT_DEPTH_FINAL_VERSION,
                        EXPERIMENT_GROUNDED_RETRY_VERSION)


def allowed_reviewed_sources(version):
    if version == EXPERIMENT_DEPTH_FINAL_VERSION:
        return {EXPERIMENT_DEPTH_VERSION, EXPERIMENT_DEPTH_RETRY_VERSION, EXPERIMENT_DEPTH_LOCKED_VERSION}
    if version == EXPERIMENT_DEPTH_VERSION:
        return {EXPERIMENT_BUSINESS_VERSION, EXPERIMENT_REFINEMENT_VERSION}
    predecessor = business_checkpoint_predecessor(version)
    return {predecessor} if predecessor else set()
