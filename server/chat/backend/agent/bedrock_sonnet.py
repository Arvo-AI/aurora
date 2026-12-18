"""Bedrock Sonnet 5.5: one picker row, with a profile chosen by the deployment."""

SONNET_55 = "claude-sonnet-5-5"
SONNET_55_PICK = "bedrock/claude-sonnet-5.5"
_BASE_ID = f"anthropic.{SONNET_55}"

# Source regions for geographic inference in the AWS Sonnet 5.5 model card.
# Prefer the national profile where a country offers more than one choice.
_REGIONS_BY_GEO = {
    "us": {"us-east-1", "us-east-2", "us-west-1", "us-west-2"},
    "eu": {"eu-central-1", "eu-central-2", "eu-north-1", "eu-south-1", "eu-south-2",
           "eu-west-1", "eu-west-2", "eu-west-3"},
    "ca": {"ca-central-1", "ca-west-1"},
    "jp": {"ap-northeast-1", "ap-northeast-3"},
    "au": {"ap-southeast-2", "ap-southeast-4"},
    "us-gov": {"us-gov-east-1", "us-gov-west-1"},
}
_GEO_BY_REGION = {region: geo for geo, regions in _REGIONS_BY_GEO.items() for region in regions}
_GLOBAL_SOURCES = (_GEO_BY_REGION.keys() - _REGIONS_BY_GEO["us-gov"]) | {
    "af-south-1", "ap-east-2", "ap-northeast-2", "ap-south-1", "ap-south-2", "ap-southeast-1",
    "ap-southeast-3", "ap-southeast-5", "ap-southeast-6", "ap-southeast-7", "il-central-1",
    "me-central-1", "me-south-1", "mx-central-1", "sa-east-1",
}
SONNET_55_PROFILE_GEOS = {f"{geo}.{_BASE_ID}": geo for geo in (*_REGIONS_BY_GEO, "global")}


def sonnet_55_profile(region: str | None, client_region: str | None) -> str | None:
    if (region or "").lower() == "global":
        geo = "global" if client_region in _GLOBAL_SOURCES else None
    else:
        geo = _GEO_BY_REGION.get(region)
    return f"{geo}.{_BASE_ID}" if geo else None


def is_bedrock_sonnet_55(model: str) -> bool:
    native = model.removeprefix("bedrock/")
    return model == SONNET_55_PICK or native == _BASE_ID or native in SONNET_55_PROFILE_GEOS
