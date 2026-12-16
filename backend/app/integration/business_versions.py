"""Version selectors for the authorization-bound business research pipeline."""

LEGACY_BUSINESS_VERSION = "business-v3"
EXPERIMENT_BUSINESS_VERSION = "business-v3-experiment-v1"
BUSINESS_VERSIONS = frozenset({LEGACY_BUSINESS_VERSION, EXPERIMENT_BUSINESS_VERSION})


def is_experiment_business_job(job_key: str) -> bool:
    return job_key.startswith("outreach-v2:inv-") and job_key.endswith(":" + EXPERIMENT_BUSINESS_VERSION)


def is_supported_business_job(job_key: str) -> bool:
    return job_key.startswith("outreach-v2:inv-") and any(
        job_key.endswith(":" + version) for version in BUSINESS_VERSIONS
    )
